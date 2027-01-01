"""Creator-facing Reel insights and playback analytics event ingestion."""
import calendar
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import engagement
from app.services.video_settings_service import require_reel_viewable
from app.services.remix_rules import require_author_visible

router = APIRouter(tags=["Reel Insights"])


class ReelInsightEventIn(BaseModel):
    # view / progress / skip: playback. share: sent outside the app (link
    # copied, WhatsApp, ...). share_view: opened from a shared link.
    event_type: Literal["view", "progress", "skip", "share", "share_view"]
    source: Literal[
        "profile", "feed", "reels_tab", "explore", "stories",
        "suggested_content", "search", "other",
    ] | None = None
    watched_seconds: float | None = Field(default=None, ge=0, le=86400)
    progress_percent: float | None = Field(default=None, ge=0, le=100)
    client_event_id: str | None = Field(default=None, min_length=1, max_length=100)


InsightsPeriod = Literal["12h", "24h", "7d", "30d", "6m", "1y", "lifetime"]


def _owned_reel(db: Session, reel_id: int, user: models.User) -> models.Reel:
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")
    if reel.user_id != user.id:
        raise HTTPException(status_code=403, detail="Only the Reel owner can view insights")
    return reel


def _events(db: Session, reel_id: int, audience: str | None = None):
    query = db.query(models.ReelInsightEvent).filter(
        models.ReelInsightEvent.reel_id == reel_id
    )
    if audience == "followers":
        query = query.filter(models.ReelInsightEvent.audience_type == "followers")
    elif audience == "non_followers":
        query = query.filter(models.ReelInsightEvent.audience_type == "non_followers")
    return query


def _count(db: Session, model, *filters) -> int:
    return int(db.query(func.count(model.id)).filter(*filters).scalar() or 0)


def _period_interaction_count(
    db: Session,
    model,
    start: datetime | None,
    *filters,
) -> int:
    """Count persisted Reel interactions within the selected period."""
    query = db.query(func.count(model.id)).filter(*filters)

    if start is not None:
        query = query.filter(model.created_at >= start)

    return int(query.scalar() or 0)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _subtract_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + (value.month - 1) - months
    year, month_zero_based = divmod(month_index, 12)
    month = month_zero_based + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _period_start(period: InsightsPeriod, now: datetime) -> datetime | None:
    if period == "12h":
        return now - timedelta(hours=12)
    if period == "24h":
        return now - timedelta(hours=24)
    if period == "7d":
        return now - timedelta(days=7)
    if period == "30d":
        return now - timedelta(days=30)
    if period == "6m":
        return _subtract_months(now, 6)
    if period == "1y":
        return _subtract_months(now, 12)
    return None


def _period_events(db: Session, reel_id: int, start: datetime | None):
    query = _events(db, reel_id)
    if start is not None:
        query = query.filter(models.ReelInsightEvent.created_at >= start)
    return query


def _timeline_bucket(value: datetime, granularity: str) -> datetime:
    value = _as_utc(value) or datetime.now(timezone.utc)
    if granularity == "hour":
        return value.replace(minute=0, second=0, microsecond=0)
    if granularity == "day":
        return value.replace(hour=0, minute=0, second=0, microsecond=0)
    if granularity == "week":
        day_start = value.replace(hour=0, minute=0, second=0, microsecond=0)
        return day_start - timedelta(days=day_start.weekday())
    return value.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_timeline_bucket(value: datetime, granularity: str) -> datetime:
    if granularity == "hour":
        return value + timedelta(hours=1)
    if granularity == "day":
        return value + timedelta(days=1)
    if granularity == "week":
        return value + timedelta(days=7)
    return _subtract_months(value.replace(day=1), -1)


def _timeline_label(value: datetime, granularity: str) -> str:
    if granularity == "hour":
        return value.strftime("%Y-%m-%dT%H:00:00Z")
    if granularity in ("day", "week"):
        return value.date().isoformat()
    return value.strftime("%Y-%m")


def _timeline_granularity(period: InsightsPeriod) -> str:
    if period in ("12h", "24h"):
        return "hour"
    if period in ("7d", "30d"):
        return "day"
    if period == "6m":
        return "week"
    return "month"


def _followers_gained(
    db: Session,
    reel: models.Reel,
    start: datetime | None,
) -> int:
    """Derive follows occurring after a non-follower's first Reel view."""
    Event = models.ReelInsightEvent
    query = db.query(Event.viewer_id, func.min(Event.created_at)).filter(
        Event.reel_id == reel.id,
        Event.event_type == "view",
        Event.audience_type == "non_followers",
    )
    if start is not None:
        query = query.filter(Event.created_at >= start)

    first_view = {
        viewer_id: _as_utc(timestamp)
        for viewer_id, timestamp in query.group_by(Event.viewer_id).all()
    }
    if not first_view:
        return 0

    follows = db.query(
        models.Follow.follower_id,
        models.Follow.created_at,
    ).filter(
        models.Follow.following_id == reel.user_id,
        models.Follow.follower_id.in_(list(first_view)),
    ).all()

    return sum(
        1
        for follower_id, created in follows
        if _as_utc(created) is not None
        and _as_utc(created) >= first_view[follower_id].replace(microsecond=0)
    )


def _period_interactions(db: Session, reel_id: int, start: datetime | None) -> dict:
    """Return period-filtered interaction counts for the Reel."""
    return {
        "likes": _period_interaction_count(
            db, models.Like, start,
            models.Like.target_type == models.LikeTargetType.reel,
            models.Like.target_id == reel_id,
        ),
        "comments": _period_interaction_count(
            db, models.Comment, start,
            models.Comment.reel_id == reel_id,
        ),
        "shares": engagement.share_stats(db, "reel", reel_id, start)["total_shares"],
        "saves": _period_interaction_count(
            db, models.SavedItem, start,
            models.SavedItem.target_type == models.SavedItemType.reel,
            models.SavedItem.target_id == reel_id,
        ),
    }


def record_reel_insight_event(
    reel_id: int,
    data: ReelInsightEventIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Record playback, share and shared-link events. The Reel owner cannot
    inflate their own insights (only their own `share` counts)."""
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")

    require_author_visible(db, reel.user, user.id)
    require_reel_viewable(db, reel, user.id)

    problem = engagement.share_event_error(data.event_type, data.client_event_id, reel.user_id == user.id)
    if problem:
        raise HTTPException(status_code=problem[0], detail=problem[1])

    follows = db.query(models.Follow.id).filter(
        models.Follow.follower_id == user.id,
        models.Follow.following_id == reel.user_id,
    ).first()

    event = models.ReelInsightEvent(
        reel_id=reel_id,
        viewer_id=user.id,
        event_type=data.event_type,
        audience_type="followers" if follows else "non_followers",
        source=data.source,
        watched_seconds=data.watched_seconds,
        progress_percent=data.progress_percent,
        client_event_id=data.client_event_id,
    )
    db.add(event)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if data.client_event_id:
            existing = db.query(models.ReelInsightEvent.id).filter(
                models.ReelInsightEvent.reel_id == reel_id,
                models.ReelInsightEvent.viewer_id == user.id,
                models.ReelInsightEvent.client_event_id == data.client_event_id,
            ).first()
            if existing:
                return {"recorded": False, "duplicate": True}

        raise HTTPException(
            status_code=409,
            detail="Could not record analytics event",
        )

    db.refresh(event)
    return {
        "recorded": True,
        "event_id": event.id,
        "audience": event.audience_type,
    }


def _share_and_save_totals(db: Session, kind: str, content_id: int, start: datetime | None, saves: int) -> dict:
    """Same block in reel and long-video insights."""
    stats = engagement.share_stats(db, kind, content_id, start)
    return {
        "total_shares": stats["total_shares"],
        "total_share_views": stats["total_share_views"],
        "total_saves": saves,
        "share_breakdown": {k: stats[k] for k in ("in_app_shares", "external_shares", "total_share_views", "unique_share_viewers")},
        "saves_in_collections": engagement.saves_in_collections_count(db, kind, content_id),
    }


def reel_insights_overview(
    reel_id: int,
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    now = datetime.now(timezone.utc)
    start = _period_start(period, now)

    period_q = _period_events(db, reel_id, start)
    view_q = period_q.filter(models.ReelInsightEvent.event_type == "view")

    views = int(view_q.count())
    reach = int(
        view_q.with_entities(
            func.count(func.distinct(models.ReelInsightEvent.viewer_id))
        ).scalar() or 0
    )

    watch_q = view_q.filter(
        models.ReelInsightEvent.watched_seconds.isnot(None)
    )
    total_watch_seconds = float(
        watch_q.with_entities(
            func.coalesce(
                func.sum(models.ReelInsightEvent.watched_seconds), 0
            )
        ).scalar() or 0
    )
    watch_event_count = int(
        watch_q.with_entities(
            func.count(models.ReelInsightEvent.id)
        ).scalar() or 0
    )
    total_watch_seconds = round(total_watch_seconds, 2)

    interactions = _period_interactions(db, reel_id, start)

    return {
        "reel_uid": reel.video_uid,
        "period": period,
        "period_start": start.isoformat() if start else None,
        "views": views,
        "total_views": views,
        "reach": reach,
        "unique_viewers": reach,
        **_share_and_save_totals(db, "reel", reel_id, start, interactions["saves"]),
        "total_watch_time_seconds": total_watch_seconds,
        "average_watch_time_seconds": (
            round(total_watch_seconds / watch_event_count, 2)
            if watch_event_count else None
        ),
        "watch_time_events": watch_event_count,
        "followers_gained": _followers_gained(db, reel, start),
        "revenue": None,
        "engagement": {
            **interactions,
            "reposts": None,
        },
        "availability": {
            "followers_gained": "derived_from_follows_after_first_view",
            "revenue": "unavailable_without_reel_earnings_ledger",
            "reposts": "unavailable_without_repost_tracking",
            "views": "available_from_insight_events",
            "watch_time": "available_from_reel_insight_view_events",
        },
        "created_at": reel.created_at.isoformat() if reel.created_at else None,
    }


def _engagement_counts(db: Session, reel_id: int) -> dict:
    """Lifetime interaction counts; reposts are not tracked."""
    interactions = _period_interactions(db, reel_id, None)
    total = sum(interactions.values())

    return {
        "total_interactions": total,
        **interactions,
        "share_views": engagement.share_stats(db, "reel", reel_id)["total_share_views"],
        "reposts": None,
        "availability": {
            "reposts": "unavailable_without_repost_tracking",
        },
    }


def _reach_counts(db: Session, reel_id: int) -> dict:
    view_events = _events(db, reel_id).filter(
        models.ReelInsightEvent.event_type == "view"
    )
    unique_reach = int(
        view_events.with_entities(
            func.count(func.distinct(models.ReelInsightEvent.viewer_id))
        ).scalar() or 0
    )
    total_views = int(view_events.count())

    return {
        "total_reach": unique_reach,
        "unique_accounts_reached": unique_reach,
        "total_views": total_views,
    }


def _percentage(count: int, total: int):
    return round(count * 100 / total, 2) if total else None


def _view_breakdown(db: Session, reel_id: int) -> dict:
    events = _events(db, reel_id)

    viewed = int(
        events.filter(models.ReelInsightEvent.event_type == "view")
        .with_entities(
            func.count(func.distinct(models.ReelInsightEvent.viewer_id))
        ).scalar() or 0
    )
    skipped = int(
        events.filter(models.ReelInsightEvent.event_type == "skip")
        .with_entities(
            func.count(func.distinct(models.ReelInsightEvent.viewer_id))
        ).scalar() or 0
    )

    classified = viewed + skipped
    return {
        "viewed": viewed,
        "skipped": skipped,
        "viewed_percentage": _percentage(viewed, classified),
        "skipped_percentage": _percentage(skipped, classified),
        "classified_accounts": classified,
        "available": classified > 0,
    }


def _source_breakdown(db: Session, reel_id: int) -> dict:
    rows = _events(db, reel_id).filter(
        models.ReelInsightEvent.event_type == "view",
        models.ReelInsightEvent.source.isnot(None),
    ).order_by(
        models.ReelInsightEvent.created_at.asc(),
        models.ReelInsightEvent.id.asc(),
    ).all()

    first_source_by_viewer: dict[int, str] = {}
    for event in rows:
        first_source_by_viewer.setdefault(event.viewer_id, event.source)

    counts: dict[str, int] = {}
    for source in first_source_by_viewer.values():
        counts[source] = counts.get(source, 0) + 1

    total = sum(counts.values())
    labels = [
        "suggested_content", "search", "feed", "profile",
        "reels_tab", "explore", "stories", "other",
    ]

    return {
        "available": total > 0,
        "total_attributed_accounts": total,
        "data": [
            {
                "source": label,
                "unique_accounts": counts.get(label, 0),
                "percentage": _percentage(counts.get(label, 0), total),
            }
            for label in labels
        ] if total else [],
    }


def reel_insights_engagement(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)

    reach = _reach_counts(db, reel_id)
    views = _view_breakdown(db, reel_id)
    sources = _source_breakdown(db, reel_id)
    interactions = _engagement_counts(db, reel_id)

    engagement_rate = _percentage(
        interactions["total_interactions"],
        reach["unique_accounts_reached"],
    )

    return {
        "reel_uid": reel.video_uid,
        "reach": reach,
        "viewing": views,
        "reach_sources": sources,
        "interactions": interactions,
        "engagement_rate": engagement_rate,
        "engagement_rate_basis": (
            "total_interactions / unique_accounts_reached * 100"
        ),
    }


def reel_insights_reach(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {"reel_uid": reel.video_uid, **_reach_counts(db, reel_id)}


def reel_insights_views(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {"reel_uid": reel.video_uid, **_view_breakdown(db, reel_id)}


def reel_insights_interactions(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {"reel_uid": reel.video_uid, **_engagement_counts(db, reel_id)}


def reel_insights_timeline(
    reel_id: int,
    period: InsightsPeriod = Query("7d"),
    audience: Literal["all", "followers", "non_followers"] = Query("all"),
    days: int | None = Query(None, ge=1, le=90),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    now = datetime.now(timezone.utc)

    if days is not None and period == "7d":
        start = now - timedelta(days=days)
        granularity = "day"
        selected_period = f"{days}d"
    else:
        start = _period_start(period, now)
        granularity = _timeline_granularity(period)
        selected_period = period

    query = _period_events(db, reel_id, start)
    if audience != "all":
        query = query.filter(
            models.ReelInsightEvent.audience_type == audience
        )

    query = query.filter(
        models.ReelInsightEvent.event_type == "view"
    ).order_by(models.ReelInsightEvent.created_at.asc())

    totals: dict[datetime, dict[str, float | int]] = {}
    total_views = 0
    total_watch_time_seconds = 0.0

    for event in query.all():
        created = _as_utc(event.created_at)
        if created is None:
            continue

        watched_seconds = float(event.watched_seconds or 0)
        bucket = _timeline_bucket(created, granularity)
        point = totals.setdefault(
            bucket,
            {"views": 0, "watch_time_seconds": 0.0},
        )
        point["views"] += 1
        point["watch_time_seconds"] += watched_seconds
        total_views += 1
        total_watch_time_seconds += watched_seconds

    first_bucket = _timeline_bucket(start, granularity) if start else None
    current_bucket = _timeline_bucket(now, granularity)

    if first_bucket is None:
        first_bucket = min(totals) if totals else current_bucket

    points = []
    bucket = first_bucket
    max_buckets = 600

    if (
        granularity == "month"
        and (current_bucket.year - bucket.year) * 12
        + current_bucket.month - bucket.month > max_buckets
    ):
        bucket = _subtract_months(current_bucket, max_buckets - 1)

    while bucket <= current_bucket and len(points) < max_buckets:
        point = totals.get(
            bucket,
            {"views": 0, "watch_time_seconds": 0.0},
        )
        points.append({
            "bucket": _timeline_label(bucket, granularity),
            "views": int(point["views"]),
            "watch_time_seconds": round(
                float(point["watch_time_seconds"]), 2
            ),
        })
        bucket = _next_timeline_bucket(bucket, granularity)

    return {
        "reel_uid": reel.video_uid,
        "period": selected_period,
        "audience": audience,
        "granularity": granularity,
        "total_views": total_views,
        "total_watch_time_seconds": round(total_watch_time_seconds, 2),
        "data": points,
    }


def reel_insights_impact_rates(
    reel_id: int,
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Calculate interaction rates using views and interactions in the same period."""
    reel = _owned_reel(db, reel_id, user)

    now = datetime.now(timezone.utc)
    start = _period_start(period, now)
    event_query = _period_events(db, reel_id, start)

    views = int(
        event_query.filter(
            models.ReelInsightEvent.event_type == "view"
        ).count()
    )
    skips = int(
        event_query.filter(
            models.ReelInsightEvent.event_type == "skip"
        ).count()
    )

    interactions = _period_interactions(db, reel_id, start)

    def rate(count):
        return round((count / views) * 100, 2) if views else None

    return {
        "reel_uid": reel.video_uid,
        "period": period,
        "period_start": start.isoformat() if start else None,
        "denominator_views": views,
        "rates_percent": {
            "skip": rate(skips),
            "share": rate(interactions["shares"]),
            "like": rate(interactions["likes"]),
            "save": rate(interactions["saves"]),
            "repost": None,
            "comment": rate(interactions["comments"]),
        },
        "unavailable": {
            "repost": "repost_events_not_tracked",
        },
    }


def reel_insights_retention(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    rows = _events(db, reel_id).filter(
        models.ReelInsightEvent.event_type.in_(("progress", "view")),
        models.ReelInsightEvent.progress_percent.isnot(None),
    ).all()
    if not rows:
        return {"reel_uid": reel.video_uid, "available": False, "data": []}

    def bucket(value) -> int:
        return min(100, int(float(value) // 5) * 5)

    # Points of the curve: the 5 % steps viewers reported (unchanged).
    # Retained at a point = viewers whose FURTHEST progress reached it, so
    # the curve never rises. It used to count a viewer only in the bucket of
    # each event they sent: a viewer who reported just "100 %" was missing
    # at 40 %, and the curve could go up again.
    points = sorted({bucket(row.progress_percent) for row in rows})
    furthest: dict[int, int] = {}
    for row in rows:
        furthest[row.viewer_id] = max(furthest.get(row.viewer_id, 0), bucket(row.progress_percent))
    denominator = int(
        _events(db, reel_id).filter(
            models.ReelInsightEvent.event_type.in_(("view", "progress"))
        ).with_entities(
            func.count(func.distinct(models.ReelInsightEvent.viewer_id))
        ).scalar() or 0
    )

    def pct(count: int):
        return round(count * 100 / denominator, 2) if denominator else None

    data = []
    for point in points:
        retained = sum(1 for top in furthest.values() if top >= point)
        data.append({
            "progress_percent": point,
            "retained_viewers": retained,
            "retention_percent": pct(retained),
        })
    completed = sum(1 for top in furthest.values() if top >= 100)

    return {
        "reel_uid": reel.video_uid,
        "available": bool(data),
        "data": data,
        # Completion = viewers who reached 100 % of the reel (new, additive).
        "completion": {
            "completed_viewers": completed,
            "viewers": denominator,
            "completion_rate_percent": pct(completed),
        },
    }


def reel_insights_sources(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    breakdown = _source_breakdown(db, reel_id)

    data = []
    for item in breakdown["data"]:
        source = item["source"]
        event_count = _count(
            db,
            models.ReelInsightEvent,
            models.ReelInsightEvent.reel_id == reel_id,
            models.ReelInsightEvent.event_type == "view",
            models.ReelInsightEvent.source == source,
        )
        data.append({**item, "views": event_count})

    return {
        "reel_uid": reel.video_uid,
        "available": breakdown["available"],
        "total_attributed_views": sum(item["views"] for item in data),
        "total_attributed_accounts": breakdown["total_attributed_accounts"],
        "data": data,
    }


def _unique_viewers(db: Session, reel_id: int):
    """Return distinct users who generated a recorded view for this Reel."""
    viewer_ids = db.query(
        models.ReelInsightEvent.viewer_id
    ).filter(
        models.ReelInsightEvent.reel_id == reel_id,
        models.ReelInsightEvent.event_type == "view",
    ).distinct().subquery()

    return db.query(models.User).join(
        viewer_ids,
        models.User.id == viewer_ids.c.viewer_id,
    )


def _age_on(dob, today):
    return today.year - dob.year - (
        (today.month, today.day) < (dob.month, dob.day)
    )


def reel_audience_summary(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    viewers = _unique_viewers(db, reel_id).all()

    with_dob = sum(
        1 for viewer in viewers
        if viewer.date_of_birth is not None
    )
    with_gender = sum(
        1 for viewer in viewers
        if viewer.gender is not None
        and getattr(viewer.gender, "value", viewer.gender) != "prefer_not_to_say"
    )

    return {
        "reel_uid": reel.video_uid,
        "unique_viewers": len(viewers),
        "total_views": int(_events(db, reel_id).filter(models.ReelInsightEvent.event_type == "view").count()),
        "audience": engagement.viewer_split(db, reel.user_id, {viewer.id for viewer in viewers}),
        "categories": {
            "age": {
                "available": with_dob > 0,
                "status": "available" if with_dob else "unavailable",
            },
            "country": {
                "available": False,
                "status": "unavailable",
                "reason": "viewer_country_not_collected",
            },
            "gender": {
                "available": with_gender > 0,
                "status": "available" if with_gender else "unavailable",
            },
        },
        "viewers": {
            "available": False,
            "status": "unavailable",
            "reason": "individual_viewer_identities_not_exposed",
        },
    }


def reel_audience_viewers_status(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {
        "reel_uid": reel.video_uid,
        "available": False,
        "status": "unavailable",
        "reason": "individual_viewer_identities_not_exposed",
    }


def age_breakdown(viewers) -> dict:
    """Age groups of the viewers who gave a date of birth (reels and long videos)."""
    today = datetime.now(timezone.utc).date()
    groups = [("13-17", 13, 17), ("18-24", 18, 24), ("25-34", 25, 34), ("35-44", 35, 44),
              ("45-54", 45, 54), ("55-64", 55, 64), ("65+", 65, None)]
    counts = {label: 0 for label, _, _ in groups}
    for viewer in viewers:
        if viewer.date_of_birth is None:
            continue
        age = _age_on(viewer.date_of_birth, today)
        for label, lower, upper in groups:
            if age >= lower and (upper is None or age <= upper):
                counts[label] += 1
                break
    return _breakdown("age_group", counts)


def gender_breakdown(viewers) -> dict:
    counts = {"male": 0, "female": 0, "non_binary": 0}
    for viewer in viewers:
        value = getattr(viewer.gender, "value", viewer.gender)
        if value in counts:
            counts[value] += 1
        elif value == "other":  # listed only when somebody chose it
            counts["other"] = 1
    return _breakdown("gender", counts)


def _breakdown(key: str, counts: dict[str, int]) -> dict:
    total = sum(counts.values())
    return {
        "available": total > 0,
        "status": "available" if total else "unavailable",
        "denominator_viewers": total,
        "data": [{key: label, "viewers": n, "percentage": _percentage(n, total)} for label, n in counts.items()] if total else [],
    }


def reel_audience_age(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {"reel_uid": reel.video_uid, **age_breakdown(_unique_viewers(db, reel_id).all())}


def reel_audience_countries(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {
        "reel_uid": reel.video_uid,
        "available": False,
        "status": "unavailable",
        "reason": "viewer_country_not_collected",
        "denominator_viewers": 0,
        "data": [],
    }


def reel_audience_gender(
    reel_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _owned_reel(db, reel_id, user)
    return {"reel_uid": reel.video_uid, **gender_breakdown(_unique_viewers(db, reel_id).all())}


# UID aliases for every creator-facing analytics operation.
def _reel_by_uid(db: Session, reel_uid: str) -> models.Reel:
    return db.get(models.Reel, engagement.resolve_public_id(db, "reel", reel_uid))


@router.post(
    "/api/reels/uid/{reel_uid}/insights/events",
    status_code=status.HTTP_201_CREATED,
)
def record_reel_insight_event_by_uid(
    reel_uid: str,
    data: ReelInsightEventIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return record_reel_insight_event(reel.id, data, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights")
def reel_insights_overview_by_uid(
    reel_uid: str,
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_overview(reel.id, period, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/engagement")
def reel_insights_engagement_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_engagement(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/reach")
def reel_insights_reach_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_reach(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/views")
def reel_insights_views_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_views(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/interactions")
def reel_insights_interactions_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_interactions(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/timeline")
def reel_insights_timeline_by_uid(
    reel_uid: str,
    period: InsightsPeriod = Query("7d"),
    audience: Literal["all", "followers", "non_followers"] = Query("all"),
    days: int | None = Query(None, ge=1, le=90),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_timeline(
        reel.id, period, audience, days, db, user
    )


@router.get("/api/reels/uid/{reel_uid}/insights/impact-rates")
def reel_insights_impact_rates_by_uid(
    reel_uid: str,
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_impact_rates(
        reel.id, period, db, user
    )


@router.get("/api/reels/uid/{reel_uid}/insights/retention")
def reel_insights_retention_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_retention(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/insights/sources")
def reel_insights_sources_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_insights_sources(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/audience")
def reel_audience_summary_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_audience_summary(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/audience/viewers")
def reel_audience_viewers_status_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_audience_viewers_status(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/audience/age")
def reel_audience_age_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_audience_age(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/audience/countries")
def reel_audience_countries_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_audience_countries(reel.id, db, user)


@router.get("/api/reels/uid/{reel_uid}/audience/gender")
def reel_audience_gender_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    reel = _reel_by_uid(db, reel_uid)
    return reel_audience_gender(reel.id, db, user)


# ==========================================================================
# Post insights — by numeric post_id (primary), with post_uid aliases.
#
# Every endpoint takes the same numeric `post_id` that POST /api/posts
# returns as `id` and that feed, like (/api/likes), save
# (/api/posts/{post_id}/save) and share (/api/share/internal) use. Viewer
# apps record views with POST /api/posts/{post_id}/insights/events (or its
# /api/posts/uid/{post_uid}/... twin), which adds the visibility and
# owner-view rules below; the generic POST
# /api/analytics/content/post/{post_id}/interactions writes the same table.
#
# Posts had no analytics API. Rather than adding a new events table, view
# events reuse `content_interaction_events` (models.ContentInteractionEvent,
# content_type="post") — the same table POST
# /api/analytics/content/post/{post_id}/interactions already writes — and
# interactions are counted from the existing likes / comments / shares /
# saved_items tables, exactly like Reel insights. Period handling and
# timeline bucketing reuse the Reel helpers above, so `period` values and
# bucket labels are identical across Reel, Video and Post insights.
#
# Authorization: every GET is owner-only (404 unknown post, 403 non-owner).
# POST .../insights/events is for viewers: the author must be visible to
# them (blocked -> 404, private account not followed -> 403) and the owner's
# own views are refused (400), as for reels.
# ==========================================================================

POST_CONTENT_TYPE = "post"


class PostInsightEventIn(BaseModel):
    event_type: Literal["view"] = "view"
    watched_seconds: float | None = Field(default=None, ge=0, le=86400)


def _post_by_uid(db: Session, post_uid: str) -> models.Post:
    uid = (post_uid or "").strip()
    post = db.query(models.Post).filter(models.Post.post_uid == uid).first() if uid else None
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")
    return post


def _owned_post(db: Session, post_id: int, user: models.User) -> models.Post:
    """The post by its numeric id (the same `post_id` as create, feed, like,
    save and share). 404 unknown, 403 not the owner."""
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")
    if post.user_id != user.id:
        raise HTTPException(status_code=403, detail="Only the Post owner can view insights")
    return post


def _post_view_events(db: Session, post_id: int, start: datetime | None = None):
    Event = models.ContentInteractionEvent
    query = db.query(Event).filter(
        Event.content_type == POST_CONTENT_TYPE,
        Event.content_id == post_id,
        Event.event_type == "view",
        # The owner's own views never count, whichever route recorded them
        # (POST /api/analytics/content/post/{post_id}/interactions does not
        # refuse them; the UID events route does).
        Event.actor_id != Event.owner_id,
    )
    if start is not None:
        query = query.filter(Event.created_at >= start)
    return query


def _post_interactions(db: Session, post_id: int, start: datetime | None) -> dict:
    return {
        "likes": _period_interaction_count(
            db, models.Like, start,
            models.Like.target_type == models.LikeTargetType.post,
            models.Like.target_id == post_id,
        ),
        "comments": _period_interaction_count(
            db, models.Comment, start, models.Comment.post_id == post_id,
        ),
        "shares": _period_interaction_count(
            db, models.Share, start,
            models.Share.content_type == models.ShareContentType.post,
            models.Share.content_id == post_id,
        ),
        "saves": _period_interaction_count(
            db, models.SavedItem, start,
            models.SavedItem.target_type == models.SavedItemType.post,
            models.SavedItem.target_id == post_id,
        ),
    }


def _post_reach(db: Session, post: models.Post, start: datetime | None) -> dict:
    Event = models.ContentInteractionEvent
    views_q = _post_view_events(db, post.id, start)
    total_views = int(views_q.count())
    viewer_ids = {
        row[0] for row in views_q.with_entities(Event.actor_id).distinct().all()
    }
    follower_ids = {
        row[0] for row in db.query(models.Follow.follower_id).filter(
            models.Follow.following_id == post.user_id,
            models.Follow.follower_id.in_(viewer_ids),
        ).all()
    } if viewer_ids else set()
    reach = len(viewer_ids)
    followers = len(follower_ids)
    return {
        "total_reach": reach,
        "unique_accounts_reached": reach,
        "total_views": total_views,
        "audience": {
            "followers": followers,
            "non_followers": reach - followers,
            "followers_percentage": _percentage(followers, reach),
            "non_followers_percentage": _percentage(reach - followers, reach),
            "basis": "current_follow_status_of_viewers",
        },
    }


def _post_followers_gained(db: Session, post: models.Post, start: datetime | None) -> int:
    """Viewers whose follow of the author was created after their first view
    of this post (same derivation as Reel insights)."""
    Event = models.ContentInteractionEvent
    first_view = {
        actor_id: _as_utc(ts)
        for actor_id, ts in _post_view_events(db, post.id, start)
        .with_entities(Event.actor_id, func.min(Event.created_at))
        .group_by(Event.actor_id)
        .all()
    }
    if not first_view:
        return 0
    follows = db.query(models.Follow.follower_id, models.Follow.created_at).filter(
        models.Follow.following_id == post.user_id,
        models.Follow.follower_id.in_(list(first_view)),
    ).all()
    return sum(
        1 for follower_id, created in follows
        if _as_utc(created) is not None and first_view[follower_id] is not None
        and _as_utc(created) >= first_view[follower_id].replace(microsecond=0)
    )


@router.post(
    "/api/posts/uid/{post_uid}/insights/events",
    status_code=status.HTTP_201_CREATED,
    tags=["Post Insights"],
)
def record_post_insight_event_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    data: PostInsightEventIn | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Record that the current user viewed this post. Body optional
    (defaults to `{"event_type": "view"}`). Same as
    POST /api/posts/{post_id}/insights/events."""
    return _record_post_view(db, _post_by_uid(db, post_uid), data, user)


@router.post(
    "/api/posts/{post_id}/insights/events",
    status_code=status.HTTP_201_CREATED,
    tags=["Post Insights"],
)
def record_post_insight_event(
    post_id: int = Path(..., gt=0),
    data: PostInsightEventIn | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Record that the current user viewed this post, by numeric post_id.
    Same rules, table and response as POST /api/posts/uid/{post_uid}/insights/events."""
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=404, detail="Post not found")
    return _record_post_view(db, post, data, user)


def _record_post_view(db: Session, post: models.Post, data: PostInsightEventIn | None, user: models.User) -> dict:
    data = data or PostInsightEventIn()
    require_author_visible(db, post.user, user.id)
    if post.user_id == user.id:
        raise HTTPException(status_code=400, detail="Creator views are not counted in insights")
    follows = db.query(models.Follow.id).filter(
        models.Follow.follower_id == user.id,
        models.Follow.following_id == post.user_id,
    ).first()
    event = models.ContentInteractionEvent(
        content_type=POST_CONTENT_TYPE,
        content_id=post.id,
        owner_id=post.user_id,
        actor_id=user.id,
        event_type=data.event_type,
        watched_seconds=data.watched_seconds or 0,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return {
        "recorded": True,
        "event_id": event.id,
        "post_id": post.id,
        "post_uid": post.post_uid,
        "audience": "followers" if follows else "non_followers",
    }


@router.get("/api/posts/{post_id}/insights", tags=["Post Insights"])
def post_insights_overview(
    post_id: int = Path(..., gt=0),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _owned_post(db, post_id, user)
    start = _period_start(period, datetime.now(timezone.utc))
    reach = _post_reach(db, post, start)
    interactions = _post_interactions(db, post.id, start)
    total = sum(interactions.values())
    return {
        "post_id": post.id, "post_uid": post.post_uid,
        "period": period,
        "period_start": start.isoformat() if start else None,
        "views": reach["total_views"],
        "reach": reach["unique_accounts_reached"],
        "followers_gained": _post_followers_gained(db, post, start),
        "total_interactions": total,
        "engagement": {**interactions, "reposts": None},
        "engagement_rate": _percentage(total, reach["unique_accounts_reached"]),
        "availability": {
            "views": "available_from_post_view_events",
            "followers_gained": "derived_from_follows_after_first_view",
            "reposts": "unavailable_without_repost_tracking",
        },
        "created_at": post.created_at.isoformat() if post.created_at else None,
    }


@router.get("/api/posts/{post_id}/insights/engagement", tags=["Post Insights"])
def post_insights_engagement(
    post_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _owned_post(db, post_id, user)
    reach = _post_reach(db, post, None)
    interactions = _post_interactions(db, post.id, None)
    total = sum(interactions.values())
    return {
        "post_id": post.id, "post_uid": post.post_uid,
        "reach": reach,
        "interactions": {"total_interactions": total, **interactions, "reposts": None},
        "engagement_rate": _percentage(total, reach["unique_accounts_reached"]),
        "engagement_rate_basis": "total_interactions / unique_accounts_reached * 100",
    }


@router.get("/api/posts/{post_id}/insights/reach", tags=["Post Insights"])
def post_insights_reach(
    post_id: int = Path(..., gt=0),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _owned_post(db, post_id, user)
    start = _period_start(period, datetime.now(timezone.utc))
    return {"post_id": post.id, "post_uid": post.post_uid, "period": period,
            **_post_reach(db, post, start)}


@router.get("/api/posts/{post_id}/insights/interactions", tags=["Post Insights"])
def post_insights_interactions(
    post_id: int = Path(..., gt=0),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _owned_post(db, post_id, user)
    start = _period_start(period, datetime.now(timezone.utc))
    interactions = _post_interactions(db, post.id, start)
    return {
        "post_id": post.id, "post_uid": post.post_uid,
        "period": period,
        "total_interactions": sum(interactions.values()),
        **interactions,
        "reposts": None,
        "availability": {"reposts": "unavailable_without_repost_tracking"},
    }


@router.get("/api/posts/{post_id}/insights/timeline", tags=["Post Insights"])
def post_insights_timeline(
    post_id: int = Path(..., gt=0),
    period: InsightsPeriod = Query("7d"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Views and interactions per bucket (hour for 12h/24h, day for 7d/30d,
    week for 6m, month for 1y/lifetime). Empty buckets are included."""
    post = _owned_post(db, post_id, user)
    now = datetime.now(timezone.utc)
    start = _period_start(period, now)  # None = lifetime (no SQL filter)
    granularity = _timeline_granularity(period)
    series_start = start or _as_utc(post.created_at) or now

    series: dict[datetime, dict] = {}
    bucket = _timeline_bucket(series_start, granularity)
    end = _timeline_bucket(now, granularity)
    while bucket <= end and len(series) < 1000:
        series[bucket] = {"views": 0, "likes": 0, "comments": 0, "shares": 0, "saves": 0}
        bucket = _next_timeline_bucket(bucket, granularity)

    def _add(metric: str, timestamps) -> None:
        for (ts,) in timestamps:
            key = _timeline_bucket(ts, granularity) if ts is not None else None
            if key in series:
                series[key][metric] += 1

    def _since(query, column):
        return query.filter(column >= start) if start is not None else query

    Event = models.ContentInteractionEvent
    _add("views", _post_view_events(db, post.id, start).with_entities(Event.created_at).all())
    _add("likes", _since(db.query(models.Like.created_at).filter(
        models.Like.target_type == models.LikeTargetType.post,
        models.Like.target_id == post.id), models.Like.created_at).all())
    _add("comments", _since(db.query(models.Comment.created_at).filter(
        models.Comment.post_id == post.id), models.Comment.created_at).all())
    _add("shares", _since(db.query(models.Share.created_at).filter(
        models.Share.content_type == models.ShareContentType.post,
        models.Share.content_id == post.id), models.Share.created_at).all())
    _add("saves", _since(db.query(models.SavedItem.created_at).filter(
        models.SavedItem.target_type == models.SavedItemType.post,
        models.SavedItem.target_id == post.id), models.SavedItem.created_at).all())

    return {
        "post_id": post.id, "post_uid": post.post_uid,
        "period": period,
        "granularity": granularity,
        "items": [
            {"bucket": _timeline_label(key, granularity), **values}
            for key, values in sorted(series.items())
        ],
    }


@router.get("/api/posts/{post_id}/audience/viewers", tags=["Post Insights"])
def post_audience_viewers(
    post_id: int = Path(..., gt=0),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Distinct accounts that viewed the post, most recent first (one row
    per viewer, so pages never repeat a viewer)."""
    post = _owned_post(db, post_id, user)
    Event = models.ContentInteractionEvent
    viewer_rows = (
        _post_view_events(db, post.id)
        .with_entities(
            Event.actor_id.label("viewer_id"),
            func.max(Event.created_at).label("last_viewed_at"),
        )
        .group_by(Event.actor_id)
        .subquery()
    )
    total = db.query(func.count()).select_from(viewer_rows).scalar() or 0
    rows = (
        db.query(viewer_rows.c.viewer_id, viewer_rows.c.last_viewed_at)
        .order_by(viewer_rows.c.last_viewed_at.desc(), viewer_rows.c.viewer_id.asc())
        .offset(offset).limit(limit).all()
    )
    ids = [r.viewer_id for r in rows]
    followers = {
        r[0] for r in db.query(models.Follow.follower_id).filter(
            models.Follow.following_id == post.user_id, models.Follow.follower_id.in_(ids)
        ).all()
    } if ids else set()
    users = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()} if ids else {}
    return {
        "post_id": post.id, "post_uid": post.post_uid,
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "user_id": r.viewer_id,
                "username": users[r.viewer_id].username if r.viewer_id in users else None,
                "is_follower": r.viewer_id in followers,
                "last_viewed_at": r.last_viewed_at,
            }
            for r in rows
        ],
    }


# --------------------------------------------------------------------------
# UID aliases of the post analytics above (added with post_uid support).
# They resolve the post by UID and call the numeric handler, so ID and UID
# return the same body: both carry `post_id` and `post_uid` (same keys, same
# order, same numbers). The numeric /api/posts/{post_id}/... routes are the
# primary API.
# --------------------------------------------------------------------------

def _with_post_uid(body: dict, post: models.Post) -> dict:
    return {**body, "post_uid": post.post_uid}


@router.get("/api/posts/uid/{post_uid}/insights", tags=["Post Insights"])
def post_insights_overview_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_insights_overview(post.id, period, db, user), post)


@router.get("/api/posts/uid/{post_uid}/insights/engagement", tags=["Post Insights"])
def post_insights_engagement_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_insights_engagement(post.id, db, user), post)


@router.get("/api/posts/uid/{post_uid}/insights/reach", tags=["Post Insights"])
def post_insights_reach_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_insights_reach(post.id, period, db, user), post)


@router.get("/api/posts/uid/{post_uid}/insights/interactions", tags=["Post Insights"])
def post_insights_interactions_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    period: InsightsPeriod = Query("lifetime"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_insights_interactions(post.id, period, db, user), post)


@router.get("/api/posts/uid/{post_uid}/insights/timeline", tags=["Post Insights"])
def post_insights_timeline_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    period: InsightsPeriod = Query("7d"),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_insights_timeline(post.id, period, db, user), post)


@router.get("/api/posts/uid/{post_uid}/audience/viewers", tags=["Post Insights"])
def post_audience_viewers_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    post = _post_by_uid(db, post_uid)
    return _with_post_uid(post_audience_viewers(post.id, limit, offset, db, user), post)
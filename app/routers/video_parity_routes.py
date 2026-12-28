"""Long-form Video API parity routes. Video data remains separate from Reels."""
from datetime import datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from app.services.engagement import shares_count
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app import models
from app.services.long_video_visibility import can_view_video, visible_videos_clause
from app.auth import get_current_user
from app.database import get_db
from app.services import content_audio_service, tag_service, remix_rules
from app.routers.long_video_routes import _out, delete_video as _delete_video_by_id

router = APIRouter(tags=["Videos", "Video Insights"])


def _video(db: Session, video_id: int):
    row = db.query(models.Video).filter(models.Video.id == video_id).first()
    if row is None:
        raise HTTPException(404, "Video not found")
    return row




def _video_by_uid(db: Session, video_uid: str):
    row = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if row is None:
        raise HTTPException(404, "Video not found")
    return row

def _with_video_uid(result, video):
    """Echo the video's public UID next to the numeric `video_id`. The
    insights/audience ID handlers already return both, so for those the ID
    and UID routes give the same body (same keys, order and numbers)."""
    if isinstance(result, dict):
        result = {**result, "video_uid": video.video_uid}
    return result


def _owned(db: Session, video_id: int, user):
    row = _video(db, video_id)
    if row.user_id != user.id:
        raise HTTPException(403, "Only the Video owner can view or manage this resource")
    return row


def _public_clause(user_id: int):
    # Public AND published for everyone else; owners also see their drafts.
    return visible_videos_clause(user_id)


def _visible_or_404(video, user, db):
    """Same rule as opening the video everywhere else: draft / private /
    scheduled -> 404, and blocked either way or a private account not
    followed -> 404 too (blocks were not checked here)."""
    from app.routers.chat_routes import _video_visible_to
    if video is None or not _video_visible_to(db, video, user.id):
        raise HTTPException(404, "Video not found")
    return video


def _page(db, query, limit, offset, viewer_id):
    total = query.count()
    rows = query.order_by(models.Video.created_at.desc(), models.Video.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [_out(v, db, viewer_id) for v in rows]}


@router.get("/api/videos/home")
def video_home(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
               db: Session = Depends(get_db), user=Depends(get_current_user)):
    q = db.query(models.Video).filter(_public_clause(user.id))
    return _page(db, q, limit, offset, user.id)


@router.get("/api/videos/feed")
def video_feed(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
               db: Session = Depends(get_db), user=Depends(get_current_user)):
    # Chronological public feed; private videos are visible only to their owner.
    q = db.query(models.Video).filter(_public_clause(user.id))
    return _page(db, q, limit, offset, user.id)


@router.get("/api/videos/trending")
def trending_videos(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                    db: Session = Depends(get_db), user=Depends(get_current_user)):
    likes = db.query(models.VideoLike.video_id, func.count(models.VideoLike.id).label("likes")).group_by(models.VideoLike.video_id).subquery()
    views = db.query(models.VideoInsightEvent.video_id, func.count(models.VideoInsightEvent.id).label("views")).filter(models.VideoInsightEvent.event_type == "view").group_by(models.VideoInsightEvent.video_id).subquery()
    q = db.query(models.Video).filter(_public_clause(user.id)).outerjoin(likes, likes.c.video_id == models.Video.id).outerjoin(views, views.c.video_id == models.Video.id)
    q = q.order_by((func.coalesce(likes.c.likes, 0) + func.coalesce(views.c.views, 0)).desc(), models.Video.created_at.desc())
    return _page(db, q, limit, offset, user.id)


@router.post("/api/videos/{video_id}/save", status_code=201)
def save_video(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _visible_or_404(_video(db, video_id), user, db)
    saved = db.query(models.VideoSavedItem).filter_by(video_id=video_id, user_id=user.id).first()
    if saved is None:
        db.add(models.VideoSavedItem(video_id=video_id, user_id=user.id))
        try:
            db.commit()
        except IntegrityError:
            # A second save sent at the same moment hit uq_video_saved_user: one save stays.
            db.rollback()
    count = db.query(models.VideoSavedItem).filter_by(video_id=video_id).count()
    hidden = bool(video.user.hide_saved_count and user.id != video.user_id)
    return {"message": "Video saved", "video_id": video_id, "saved": True,
            "saves_count": None if hidden else count, "save_count_hidden": hidden}


@router.delete("/api/videos/{video_id}/save")
def unsave_video(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    _video(db, video_id)
    saved = db.query(models.VideoSavedItem).filter_by(video_id=video_id, user_id=user.id).first()
    if saved:
        db.delete(saved); db.commit()
    count = db.query(models.VideoSavedItem).filter_by(video_id=video_id).count()
    video = _video(db, video_id)
    hidden = bool(video.user.hide_saved_count and user.id != video.user_id)
    return {"message": "Video unsaved", "video_id": video_id, "saved": False,
            "saves_count": None if hidden else count, "save_count_hidden": hidden}


# Get a single long video by UID
@router.get("/api/videos/uid/{video_uid}")
def get_video_by_uid(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    video = _visible_or_404(_video_by_uid(db, video_uid), user, db)

    return _out(video, db, user.id)


# Get all videos saved by the logged-in user
@router.get("/api/videos/saved")
def get_saved_videos(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    query = (
        db.query(models.Video)
        .join(
            models.VideoSavedItem,
            models.VideoSavedItem.video_id == models.Video.id,
        )
        .filter(
            models.VideoSavedItem.user_id == user.id,
            visible_videos_clause(user.id),
        )
    )

    total = query.count()

    rows = (
        query
        .order_by(
            models.VideoSavedItem.created_at.desc(),
            models.Video.id.desc(),
        )
        .offset(offset)
        .limit(limit)
        .all()
    )

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_saved_video_out(row, db, user.id) for row in rows],
    }


def _saved_video_out(row: models.Video, db: Session, viewer_id: int) -> dict:
    out = _out(row, db, viewer_id)
    owner = row.user
    out["user"] = (
        {"id": owner.id, "username": owner.username, "full_name": owner.full_name,
         "avatar_url": owner.avatar_url}
        if owner is not None else None
    )
    return out


# Like a long video using UID
@router.post("/api/videos/uid/{video_uid}/like")
def like_video_by_uid(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    video = _video_by_uid(db, video_uid)

    if not can_view_video(video, user.id):
        raise HTTPException(404, "Video not found")

    row = db.query(models.VideoLike).filter_by(
        video_id=video.id,
        user_id=user.id,
    ).first()

    if row is None:
        db.add(models.VideoLike(video_id=video.id, user_id=user.id))
        db.commit()

    count = db.query(models.VideoLike).filter_by(
        video_id=video.id
    ).count()

    return {
        "message": "Video liked",
        "video_uid": video_uid,
        "video_id": video.id,
        "liked": True,
        "likes_count": count,
    }


# Unlike a long video using UID
@router.delete("/api/videos/uid/{video_uid}/like")
def unlike_video_by_uid(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    video = _video_by_uid(db, video_uid)

    if video.visibility != "public" and video.user_id != user.id:
        raise HTTPException(404, "Video not found")

    row = db.query(models.VideoLike).filter_by(
        video_id=video.id,
        user_id=user.id,
    ).first()

    if row is not None:
        db.delete(row)
        db.commit()

    count = db.query(models.VideoLike).filter_by(
        video_id=video.id
    ).count()

    return {
        "message": "Video unliked",
        "video_uid": video_uid,
        "video_id": video.id,
        "liked": False,
        "likes_count": count,
    }


# Get likes of a long video using UID
@router.get("/api/videos/uid/{video_uid}/likes")
def list_video_likes_by_uid(
    video_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    video = _video_by_uid(db, video_uid)

    if not can_view_video(video, user.id):
        raise HTTPException(404, "Video not found")

    query = db.query(models.VideoLike).filter_by(video_id=video.id)

    total = query.count()

    # One query for the likes with their users, one for the viewer's follows:
    # no per-row lookups.
    rows = (
        db.query(models.VideoLike, models.User)
        .join(models.User, models.User.id == models.VideoLike.user_id)
        .filter(models.VideoLike.video_id == video.id)
        .order_by(models.VideoLike.created_at.desc(), models.VideoLike.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    liker_ids = [liker.id for _, liker in rows]
    followed = {
        fid for (fid,) in db.query(models.Follow.following_id).filter(
            models.Follow.follower_id == user.id, models.Follow.following_id.in_(liker_ids)
        )
    } if liker_ids else set()

    return {
        "video_uid": video_uid,
        "video_id": video.id,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "user_id": like.user_id,
                "username": liker.username,
                "full_name": liker.full_name or None,
                "avatar_url": liker.avatar_url or None,
                "is_following": like.user_id in followed,
                "created_at": like.created_at,
            }
            for like, liker in rows
        ],
    }

# Public UID endpoints for long-form Video records (not Reel records).
@router.post("/api/videos/uid/{video_uid}/save", status_code=201)
def save_video_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    if not can_view_video(video, user.id):
        raise HTTPException(404, "Video not found")
    saved = db.query(models.VideoSavedItem).filter_by(video_id=video.id, user_id=user.id).first()
    if saved is None:
        db.add(models.VideoSavedItem(video_id=video.id, user_id=user.id))
        db.commit()
    count = db.query(models.VideoSavedItem).filter_by(video_id=video.id).count()
    hidden = bool(video.user.hide_saved_count and user.id != video.user_id)
    return {"message": "Video saved", "video_uid": video_uid, "video_id": video.id,
            "saved": True, "saves_count": None if hidden else count,
            "save_count_hidden": hidden}


@router.delete("/api/videos/uid/{video_uid}/save")
def unsave_video_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)

    if video.visibility != "public" and video.user_id != user.id:
        raise HTTPException(404, "Video not found")
    saved = db.query(models.VideoSavedItem).filter_by(video_id=video.id, user_id=user.id).first()
    if saved is not None:
        db.delete(saved)
        db.commit()
    count = db.query(models.VideoSavedItem).filter_by(video_id=video.id).count()
    hidden = bool(video.user.hide_saved_count and user.id != video.user_id)
    return {"message": "Video unsaved", "video_uid": video_uid, "video_id": video.id,
            "saved": False, "saves_count": None if hidden else count,
            "save_count_hidden": hidden}


@router.delete("/api/videos/uid/{video_uid}")
def delete_video_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    if video.user_id != user.id:
        raise HTTPException(403, "You can only delete your own videos")
    return _delete_video_by_id(video.id, db, user)


class VideoTagIn(BaseModel):
    user_id: int = Field(gt=0)
    x_position: float | None = Field(default=None, ge=0, le=1)
    y_position: float | None = Field(default=None, ge=0, le=1)


@router.post("/api/videos/{video_id}/tags", status_code=201)
async def add_video_tag(video_id: int, payload: VideoTagIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user)
    created = tag_service.add_tags(db, "video", video, user,
                                   [(payload.user_id, payload.x_position, payload.y_position)])
    db.commit()
    await tag_service.notify_new_tags(db, "video", video.id, user, created)
    row = db.query(models.VideoTag).filter_by(video_id=video_id, user_id=payload.user_id).first()
    return {"id": row.id, "video_id": video_id, "user_id": row.user_id,
            "x_position": row.x_position, "y_position": row.y_position,
            "tagged_at": row.tagged_at, "is_approved": row.is_approved}


@router.get("/api/videos/{video_id}/tags")
def list_video_tags(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    _video(db, video_id)
    rows = db.query(models.VideoTag).filter_by(video_id=video_id).filter(
        (models.VideoTag.is_approved.is_(True)) | (models.Video.user_id == user.id)
    ).join(models.Video, models.Video.id == models.VideoTag.video_id).order_by(models.VideoTag.tagged_at.asc()).all()
    return {"total": len(rows), "items": [{"id": r.id, "video_id": r.video_id, "user_id": r.user_id, "x_position": r.x_position, "y_position": r.y_position, "tagged_at": r.tagged_at, "is_approved": r.is_approved} for r in rows]}


@router.delete("/api/videos/{video_id}/tags/{user_id}")
def remove_video_tag(video_id: int, user_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    _owned(db, video_id, user)
    row = db.query(models.VideoTag).filter_by(video_id=video_id, user_id=user_id).first()
    if row is None:
        raise HTTPException(404, "Video tag not found")
    db.delete(row); db.commit()
    return {"message": "Tag removed", "video_id": video_id, "user_id": user_id}


def _visible_video(db: Session, video_id: int, viewer_id: int):
    """Same rule as the UID remix paths: private / unpublished long videos
    of other users look like they don't exist."""
    row = _video(db, video_id)
    if not can_view_video(row, viewer_id):
        raise HTTPException(404, "Video not found")
    return row


class VideoRemixIn(BaseModel):
    audio_id: int = Field(gt=0)


def create_video_remix(video_id: int, payload: VideoRemixIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    _visible_video(db, video_id, user.id)
    audio = db.query(models.Audio).filter(models.Audio.id == payload.audio_id).first()
    if audio is None:
        raise HTTPException(404, "Audio not found")
    content_audio_service.require_audio_usable(db, audio, user.id)
    row = db.query(models.VideoAudioRemix).filter_by(video_id=video_id, user_id=user.id).first()
    if row is None:
        row = models.VideoAudioRemix(video_id=video_id, user_id=user.id, audio_id=payload.audio_id)
        db.add(row)
    else:
        row.audio_id = payload.audio_id
    row.audio_source = audio.audio_source
    row.audio_start_seconds = None
    db.commit(); db.refresh(row)
    return {"id": row.id, "video_id": video_id, "user_id": user.id, "audio_id": row.audio_id, "created_at": row.created_at}


def list_video_remixes(video_id: int, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                       db: Session = Depends(get_db), user=Depends(get_current_user)):
    _visible_video(db, video_id, user.id)
    q = db.query(models.VideoAudioRemix).filter_by(video_id=video_id)
    total = q.count()
    rows = q.order_by(models.VideoAudioRemix.created_at.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [{"id": r.id, "video_id": r.video_id, "user_id": r.user_id, "audio_id": r.audio_id, "created_at": r.created_at} for r in rows]}


class VideoInsightIn(BaseModel):
    event_type: Literal["view", "progress", "skip"]
    source: Literal["profile", "feed", "videos_tab", "explore", "search", "suggested_content", "other"] | None = None
    watched_seconds: float | None = Field(default=None, ge=0, le=86400)
    progress_percent: float | None = Field(default=None, ge=0, le=100)
    client_event_id: str | None = Field(default=None, min_length=1, max_length=100)


def _events(db, video_id):
    return db.query(models.VideoInsightEvent).filter(models.VideoInsightEvent.video_id == video_id)


def _period_start(period: str):
    now = datetime.now(timezone.utc)
    delta = {"12h": timedelta(hours=12), "24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30), "6m": timedelta(days=183), "1y": timedelta(days=365)}.get(period)
    return now - delta if delta else None


@router.post("/api/videos/{video_id}/insights/events", status_code=201)
def record_video_insight(video_id: int, payload: VideoInsightIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video(db, video_id)
    # Do not allow analytics events to be recorded for content the viewer
    # cannot access (private videos and unpublished uploads remain hidden).
    remix_rules.require_author_visible(db, video.user, user.id)
    _visible_or_404(video, user, db)
    if video.user_id == user.id:
        raise HTTPException(400, "Creator playback is not counted in insights")
    row = models.VideoInsightEvent(video_id=video_id, viewer_id=user.id, event_type=payload.event_type, source=payload.source,
                                   watched_seconds=payload.watched_seconds, progress_percent=payload.progress_percent,
                                   client_event_id=payload.client_event_id)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # A repeated client_event_id is an idempotent retry, not a second view.
        if payload.client_event_id and _events(db, video_id).filter_by(viewer_id=user.id, client_event_id=payload.client_event_id).first():
            return {"recorded": False, "duplicate": True, "video_id": video_id, "video_uid": video.video_uid}
        raise HTTPException(409, "Could not record analytics event")
    db.refresh(row)
    return {"recorded": True, "event_id": row.id, "video_id": video_id, "video_uid": video.video_uid}


def _insight_data(db, video_id, period):
    start = _period_start(period)

    q = _events(db, video_id)

    if start:
        q = q.filter(
            models.VideoInsightEvent.created_at >= start
        )

    rows = q.all()

    # Views
    views = [
        row for row in rows
        if row.event_type == "view"
    ]

    # Watch time
    watch = [
        row.watched_seconds
        for row in views
        if row.watched_seconds is not None
    ]

    # Unique viewers
    reach = len({
        row.viewer_id
        for row in views
    })

    # Likes, comments, saves and shares use the same period as the views
    # (they were always lifetime totals, so ?period=7d mixed two windows).
    def _in_period(model, *criteria):
        q = db.query(model).filter(*criteria)
        if start:
            q = q.filter(model.created_at >= start)
        return q.count()

    likes = _in_period(models.VideoLike, models.VideoLike.video_id == video_id)
    comments = _in_period(models.VideoComment, models.VideoComment.video_id == video_id)
    saves = _in_period(models.VideoSavedItem, models.VideoSavedItem.video_id == video_id)
    shares = (
        _in_period(models.Share, models.Share.content_type == models.ShareContentType.video,
                   models.Share.content_id == video_id)
        if start else shares_count(db, models.ShareContentType.video, video_id)
    )

    total_interactions = likes + comments + shares + saves

    return {
        "video_id": video_id,
        "period": period,
        "period_start": start.isoformat() if start else None,

        "views": len(views),
        "reach": reach,

        "total_watch_time_seconds": round(
            sum(watch), 2
        ),

        "average_watch_time_seconds": (
            round(sum(watch) / len(watch), 2)
            if watch else None
        ),

        "watch_time_events": len(watch),

        "engagement": {
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "saves": saves,
            "reposts": None
        },

        "availability": {
            "shares": "tracked",
            "reposts": "not_tracked_for_videos",
            "followers_gained": "not_attributed",
            "revenue": "no_video_earnings_ledger"
        }
    }

@router.get("/api/videos/{video_id}/insights")
def video_insights(video_id: int, period: Literal["12h","24h","7d","30d","6m","1y","lifetime"] = "lifetime",
                   db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user)
    return {"video_id": video_id, "video_uid": video.video_uid, **_insight_data(db, video_id, period)}


@router.get("/api/videos/{video_id}/insights/engagement")
def video_insight_engagement(
    video_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user)
):
    video = _owned(db, video_id, user)

    data = _insight_data(
        db,
        video_id,
        "lifetime"
    )

    engagement = data["engagement"]

    total_interactions = (
        engagement["likes"]
        + engagement["comments"]
        + engagement["shares"]
        + engagement["saves"]
    )

    return {
        "video_id": video_id,
        "video_uid": video.video_uid,
        "total_interactions": total_interactions,
        "likes": engagement["likes"],
        "comments": engagement["comments"],
        "shares": engagement["shares"],
        "saves": engagement["saves"],
        "reposts": None
    }

@router.get("/api/videos/{video_id}/insights/reach")
def video_insight_reach(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); d = _insight_data(db, video_id, "lifetime")
    return {"video_id": video_id, "video_uid": video.video_uid, "total_reach": d["reach"], "unique_accounts_reached": d["reach"], "total_views": d["views"]}


@router.get("/api/videos/{video_id}/insights/views")
def video_insight_views(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); d = _insight_data(db, video_id, "lifetime")
    return {"video_id": video_id, "video_uid": video.video_uid, "total_views": d["views"], "period": "lifetime"}


@router.get("/api/videos/{video_id}/insights/interactions")
def video_insight_interactions(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); d = _insight_data(db, video_id, "lifetime")
    return {"video_id": video_id, "video_uid": video.video_uid, "engagement": d["engagement"], "availability": d["availability"]}


@router.get("/api/videos/{video_id}/insights/timeline")
def video_insight_timeline(video_id: int, period: Literal["12h","24h","7d","30d","6m","1y","lifetime"] = "30d",
                           db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); start = _period_start(period)
    q = _events(db, video_id).filter(models.VideoInsightEvent.event_type == "view")
    if start: q = q.filter(models.VideoInsightEvent.created_at >= start)
    rows = q.order_by(models.VideoInsightEvent.created_at.asc()).all()
    buckets = {}
    for r in rows:
        key = r.created_at.date().isoformat() if r.created_at else "unknown"
        buckets[key] = buckets.get(key, 0) + 1
    return {"video_id": video_id, "video_uid": video.video_uid, "period": period, "items": [{"date": k, "views": v} for k,v in sorted(buckets.items())]}


@router.get("/api/videos/{video_id}/insights/impact-rates")
def video_insight_impact_rates(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); d = _insight_data(db, video_id, "lifetime")
    return {"video_id": video_id, "video_uid": video.video_uid, "views": d["views"], "reach": d["reach"], "engagement_rate": None,
            "availability": "engagement_rate_not_calculated_without_impression_denominator"}


@router.get("/api/videos/{video_id}/insights/retention")
def video_insight_retention(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user)
    base = _events(db, video_id).filter(models.VideoInsightEvent.progress_percent.isnot(None))
    samples, average = base.with_entities(
        func.count(models.VideoInsightEvent.id), func.avg(models.VideoInsightEvent.progress_percent)
    ).one()
    # Latest 100 samples in a stable order (oldest first), aggregated in SQL.
    latest = base.order_by(models.VideoInsightEvent.created_at.desc(), models.VideoInsightEvent.id.desc()).limit(100).all()
    latest.reverse()
    return {"video_id": video_id, "video_uid": video.video_uid, "average_progress_percent": round(float(average), 2) if samples else None,
            "samples": int(samples), "items": [{"progress_percent": r.progress_percent, "watched_seconds": r.watched_seconds, "created_at": r.created_at} for r in latest]}


@router.get("/api/videos/{video_id}/insights/sources")
def video_insight_sources(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user)
    rows = _events(db, video_id).filter(models.VideoInsightEvent.event_type == "view").all()
    counts = {}
    for r in rows: counts[r.source or "unknown"] = counts.get(r.source or "unknown", 0) + 1
    return {"video_id": video_id, "video_uid": video.video_uid, "total_views": len(rows), "items": [{"source": k, "views": v} for k,v in sorted(counts.items())]}


@router.get("/api/videos/{video_id}/audience")
def video_audience(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user)
    return {"video_id": video_id, "video_uid": video.video_uid, "unique_viewers": _events(db, video_id).filter_by(event_type="view").with_entities(func.count(func.distinct(models.VideoInsightEvent.viewer_id))).scalar() or 0,
            "demographics": {"age": None, "gender": None, "countries": None},
            "availability": {"age": "not_collected", "gender": "not_collected", "countries": "not_collected"}}


@router.get("/api/videos/{video_id}/audience/viewers")
def video_audience_viewers(video_id: int, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                           db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Paginate distinct viewers, not raw view events.

    Applying LIMIT/OFFSET before de-duplicating raw events caused short pages
    and could repeat a viewer on later pages when that viewer watched more
    than once. Aggregate to one row per viewer before counting and paging.
    """
    video = _owned(db, video_id, user)
    q = _events(db, video_id).filter_by(event_type="view")
    viewer_rows = (
        q.with_entities(
            models.VideoInsightEvent.viewer_id.label("viewer_id"),
            func.max(models.VideoInsightEvent.created_at).label("last_viewed_at"),
        )
        .group_by(models.VideoInsightEvent.viewer_id)
        .subquery()
    )
    total = db.query(func.count()).select_from(viewer_rows).scalar() or 0
    rows = (
        db.query(viewer_rows.c.viewer_id, viewer_rows.c.last_viewed_at)
        .order_by(viewer_rows.c.last_viewed_at.desc(), viewer_rows.c.viewer_id.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    items = [
        {"user_id": row.viewer_id, "last_viewed_at": row.last_viewed_at}
        for row in rows
    ]
    return {"video_id": video_id, "video_uid": video.video_uid, "total": total, "limit": limit, "offset": offset, "items": items}


@router.get("/api/videos/{video_id}/audience/age")
def video_audience_age(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); return {"video_id": video_id, "video_uid": video.video_uid, "available": False, "reason": "Viewer age demographics are not collected"}


@router.get("/api/videos/{video_id}/audience/countries")
def video_audience_countries(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); return {"video_id": video_id, "video_uid": video.video_uid, "available": False, "reason": "Viewer country analytics are not collected"}


@router.get("/api/videos/{video_id}/audience/gender")
def video_audience_gender(video_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _owned(db, video_id, user); return {"video_id": video_id, "video_uid": video.video_uid, "available": False, "reason": "Viewer gender analytics are not collected"}


# UID analytics aliases delegate to the numeric handlers so response formats,
# query semantics and owner authorization remain identical for both APIs.
@router.post("/api/videos/uid/{video_uid}/insights/events", status_code=201)
def record_video_insight_by_uid(video_uid: str, payload: VideoInsightIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(record_video_insight(video.id, payload, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights")
def video_insights_by_uid(video_uid: str, period: Literal["12h", "24h", "7d", "30d", "6m", "1y", "lifetime"] = "lifetime", db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insights(video.id, period, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/engagement")
def video_insight_engagement_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_engagement(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/reach")
def video_insight_reach_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_reach(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/views")
def video_insight_views_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_views(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/interactions")
def video_insight_interactions_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_interactions(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/timeline")
def video_insight_timeline_by_uid(video_uid: str, period: Literal["12h", "24h", "7d", "30d", "6m", "1y", "lifetime"] = "30d", db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_timeline(video.id, period, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/impact-rates")
def video_insight_impact_rates_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_impact_rates(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/retention")
def video_insight_retention_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_retention(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/insights/sources")
def video_insight_sources_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_insight_sources(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/audience")
def video_audience_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_audience(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/audience/viewers")
def video_audience_viewers_by_uid(video_uid: str, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_audience_viewers(video.id, limit, offset, db, user), video)


@router.get("/api/videos/uid/{video_uid}/audience/age")
def video_audience_age_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_audience_age(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/audience/countries")
def video_audience_countries_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_audience_countries(video.id, db, user), video)


@router.get("/api/videos/uid/{video_uid}/audience/gender")
def video_audience_gender_by_uid(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    video = _video_by_uid(db, video_uid)
    return _with_video_uid(video_audience_gender(video.id, db, user), video)
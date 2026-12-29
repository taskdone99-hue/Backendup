"""Creator analytics content picker across posts, reels and long-form videos.

This endpoint powers the searchable content list in the Analytics UI. Detailed
Reel analytics remain available from reel_insights_routes; this picker does not
pretend that post/video playback analytics exist where no event source is stored.
"""
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import engagement
from app.routers.explore_routes import _count_sq, _n, _pattern, _tag_pattern

router = APIRouter(prefix="/api/analytics", tags=["Creator Analytics"])
ContentType = Literal["all", "post", "reel", "video"]
SortKey = Literal["latest", "most_viewed", "most_liked", "most_commented"]


def _hashtag_list(value) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _post_item(row: models.Post, likes: int, comments: int, hashtags: list[str]) -> dict:
    return {
        "content_type": "post", "id": row.id, "uid": None, "title": None,
        "caption": row.caption, "hashtags": hashtags, "media_url": row.media_url,
        "thumbnail_url": row.media_url, "created_at": row.created_at,
        # posts have no view tracking
        "views_count": None, "likes_count": likes, "comments_count": comments,
    }


def _reel_item(row: models.Reel, views: int, likes: int, comments: int) -> dict:
    return {
        # reels, like long videos: uid only
        "content_type": "reel", "uid": row.video_uid, "title": row.title,
        "caption": row.caption, "hashtags": _hashtag_list(row.hashtags), "media_url": row.video_url,
        "thumbnail_url": row.thumbnail_url, "created_at": row.created_at,
        "views_count": views, "likes_count": likes, "comments_count": comments,
    }


def _video_item(row: models.Video, views: int, likes: int, comments: int) -> dict:
    return {
        # long videos: uid only (no numeric id in public responses)
        "content_type": "video", "uid": row.video_uid, "title": row.title,
        "caption": row.description, "hashtags": _hashtag_list(row.tags), "media_url": row.video_url,
        "thumbnail_url": row.thumbnail_url, "created_at": row.created_at,
        "views_count": views, "likes_count": likes, "comments_count": comments,
    }


def _order(sort: str, created, views, likes, comments, ident):
    return {
        "latest": [created.desc()],
        "most_viewed": [views.desc(), created.desc()],
        "most_liked": [likes.desc(), created.desc()],
        "most_commented": [comments.desc(), created.desc()],
    }[sort] + [ident.desc()]


def _merge_key(sort: str):
    field = {"most_viewed": "views_count", "most_liked": "likes_count", "most_commented": "comments_count"}.get(sort)
    def key(item):
        # tie-break on the id for posts / reels and the uid for long videos
        # (which have no numeric id in responses)
        created = (item["created_at"] is not None, item["created_at"], item.get("id") or 0, item.get("uid") or "")
        return ((item[field] or 0), *created) if field else created
    return key


def _add_share_and_save_counts(db: Session, items: list[dict]) -> None:
    """Same numbers as each item's insights page (posts have no share-view tracking)."""
    numeric = {}
    for kind, model in engagement.UID_MODELS.items():
        uids = [i["uid"] for i in items if i["content_type"] == kind]
        if uids:
            numeric.update({(kind, uid): pk for uid, pk in db.query(model.video_uid, model.id).filter(model.video_uid.in_(uids))})
    for item in items:
        kind = item["content_type"]
        pk = item["id"] if kind == "post" else numeric[(kind, item["uid"])]
        stats = engagement.share_stats(db, kind, pk)
        item["shares_count"] = stats["total_shares"]
        item["share_views_count"] = None if kind == "post" else stats["total_share_views"]
        item["saves_count"] = (
            db.query(models.VideoSavedItem).filter_by(video_id=pk).count() if kind == "video"
            else db.query(models.SavedItem).filter_by(target_type=models.SavedItemType(kind), target_id=pk).count())


@router.get("/content", summary="Search my posts, reels and videos for analytics")
def search_analytics_content(
    q: str | None = Query(default=None, max_length=150,
                          description="Search title, caption and hashtags ('#tag' or 'tag')"),
    content_type: ContentType = Query(default="all"),
    sort: SortKey = Query(default="latest"),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """The signed-in creator's own posts, reels and videos with their views,
    likes and comments; search and sort. Only your own content is listed.
    Detailed reel analytics: GET /api/reels/{id}/insights.

    Pagination is applied after merging the per-type result sets so mixed
    content has one consistent ordering.
    """
    needle = (q or "").strip()
    pat = _pattern(needle) if needle else None
    tag = _tag_pattern(needle) if needle else None
    items: list[dict] = []
    total = 0
    start = (page - 1) * limit
    # Fetch only enough rows from each content type to construct the requested
    # merged page; this avoids loading a creator's entire library into memory.
    fetch_limit = start + limit
    L = models.Like

    if content_type in ("all", "post"):
        P, C = models.Post, models.Comment
        query = db.query(P).filter(P.user_id == user.id)
        if pat:
            tagged = (select(models.PostHashtag.post_id)
                      .join(models.Hashtag, models.Hashtag.id == models.PostHashtag.hashtag_id)
                      .where(models.Hashtag.name.ilike(tag, escape="\\")))
            query = query.filter(or_(P.caption.ilike(pat, escape="\\"), P.id.in_(tagged)))
        total += query.with_entities(func.count(P.id)).scalar() or 0
        likes = _count_sq(L.id, L.target_id, L.target_type == models.LikeTargetType.post)
        comments = _count_sq(C.id, C.post_id, C.post_id.isnot(None))
        zero = func.coalesce(None, 0)
        rows = (query.outerjoin(likes, likes.c.key == P.id).outerjoin(comments, comments.c.key == P.id)
                .add_columns(_n(likes), _n(comments))
                .order_by(*_order(sort, P.created_at, zero, _n(likes), _n(comments), P.id))
                .limit(fetch_limit).all())
        names: dict[int, list[str]] = {}
        if rows:
            for post_id, name in (db.query(models.PostHashtag.post_id, models.Hashtag.name)
                                  .join(models.Hashtag, models.Hashtag.id == models.PostHashtag.hashtag_id)
                                  .filter(models.PostHashtag.post_id.in_([r[0].id for r in rows])).all()):
                names.setdefault(post_id, []).append(name)
        items.extend(_post_item(r, l, c, sorted(names.get(r.id, []))) for r, l, c in rows)

    if content_type in ("all", "reel"):
        R, E, C = models.Reel, models.ReelInsightEvent, models.Comment
        query = db.query(R).filter(R.user_id == user.id)
        if pat:
            query = query.filter(or_(R.caption.ilike(pat, escape="\\"), R.title.ilike(pat, escape="\\"),
                                     cast(R.hashtags, String).ilike(tag, escape="\\")))
        total += query.with_entities(func.count(R.id)).scalar() or 0
        views = _count_sq(E.id, E.reel_id, E.event_type == "view")
        likes = _count_sq(L.id, L.target_id, L.target_type == models.LikeTargetType.reel)
        comments = _count_sq(C.id, C.reel_id, C.reel_id.isnot(None))
        rows = (query.outerjoin(views, views.c.key == R.id).outerjoin(likes, likes.c.key == R.id)
                .outerjoin(comments, comments.c.key == R.id)
                .add_columns(_n(views), _n(likes), _n(comments))
                .order_by(*_order(sort, R.created_at, _n(views), _n(likes), _n(comments), R.id))
                .limit(fetch_limit).all())
        items.extend(_reel_item(r, v, l, c) for r, v, l, c in rows)

    if content_type in ("all", "video"):
        V, E, VL, VC = models.Video, models.VideoInsightEvent, models.VideoLike, models.VideoComment
        query = db.query(V).filter(V.user_id == user.id)
        if pat:
            query = query.filter(or_(V.title.ilike(pat, escape="\\"), V.description.ilike(pat, escape="\\"),
                                     cast(V.tags, String).ilike(tag, escape="\\")))
        total += query.with_entities(func.count(V.id)).scalar() or 0
        views = _count_sq(E.id, E.video_id, E.event_type == "view")
        likes = _count_sq(VL.id, VL.video_id)
        comments = _count_sq(VC.id, VC.video_id)
        rows = (query.outerjoin(views, views.c.key == V.id).outerjoin(likes, likes.c.key == V.id)
                .outerjoin(comments, comments.c.key == V.id)
                .add_columns(_n(views), _n(likes), _n(comments))
                .order_by(*_order(sort, V.created_at, _n(views), _n(likes), _n(comments), V.id))
                .limit(fetch_limit).all())
        items.extend(_video_item(r, v, l, c) for r, v, l, c in rows)

    items.sort(key=_merge_key(sort), reverse=True)
    selected = items[start:start + limit]
    _add_share_and_save_counts(db, selected)
    return {
        "items": selected,
        "pagination": {
            "page": page, "limit": limit, "total": total,
            "total_pages": (total + limit - 1) // limit,
            "has_next": start + limit < total,
            "has_previous": page > 1,
        },
        "filters": {"query": needle or None, "content_type": content_type, "sort": sort},
        "supported_content_types": ["post", "reel", "video"],
        "supported_sorts": ["latest", "most_viewed", "most_liked", "most_commented"],
    }

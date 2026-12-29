import re

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models


# ==========================================================================
# Public ids (CLAUDE.md "ID and Save Rules"): videos and reels are addressed
# by UID only, everything else by its numeric id. This is the one place that
# checks an id and converts UID <-> numeric id; routes and schemas call it.
# ==========================================================================

UID_MODELS = {"reel": models.Reel, "video": models.Video}
_UID_RE = re.compile(r"[A-Za-z0-9_-]{1,36}")
MAX_NUMERIC_ID = 2 ** 31 - 1


def _type_name(target_type) -> str:
    return str(getattr(target_type, "value", target_type))


def check_public_id(target_type, value) -> int | str:
    """`value` in the only form allowed for `target_type`: a UID string for a
    reel / video, a positive int for anything else. ValueError otherwise (the
    callers turn it into a 422)."""
    kind = _type_name(target_type)
    if kind in UID_MODELS:
        text = value.strip() if isinstance(value, str) else ""
        if not isinstance(value, str) or text.isdigit():
            raise ValueError(f"Use the {kind}'s UID, not a numeric id")
        if not _UID_RE.fullmatch(text):
            raise ValueError(f"Invalid {kind} UID")
        return text
    text = value.strip() if isinstance(value, str) else value
    if isinstance(text, str) and text.isascii() and text.isdigit() and len(text) <= 10:
        text = int(text)
    if isinstance(text, bool) or not isinstance(text, int) or not 0 < text <= MAX_NUMERIC_ID:
        raise ValueError(f"Use the {kind}'s numeric id")
    return text


def resolve_public_id(db: Session, target_type, value) -> int:
    """Public id from a request -> numeric database id. Wrong or badly
    formatted id: 422. Unknown reel / video UID: 404. (Numeric ids are only
    checked for format here; the caller looks the row up.)"""
    kind = _type_name(target_type)
    try:
        ref = check_public_id(kind, value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    model = UID_MODELS.get(kind)
    if model is None:
        return ref
    row = db.query(model.id).filter(model.video_uid == ref).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"{kind.capitalize()} not found")
    return row[0]


def public_ids(db: Session, refs) -> dict[tuple[str, int], int | str | None]:
    """{(target_type, numeric id): public id} for a page of rows, with at
    most one query for reels and one for videos. A deleted reel / video maps
    to None (its numeric id is never returned instead)."""
    refs = {(_type_name(t), i) for t, i in refs if t is not None and i is not None}
    out: dict = {ref: (None if ref[0] in UID_MODELS else ref[1]) for ref in refs}
    for kind, model in UID_MODELS.items():
        ids = [i for t, i in refs if t == kind]
        if ids:
            for row_id, uid in db.query(model.id, model.video_uid).filter(model.id.in_(ids)):
                out[(kind, row_id)] = uid
    return out


def public_id(db: Session, target_type, numeric_id: int | None) -> int | str | None:
    """public_ids for a single row."""
    if target_type is None or numeric_id is None:
        return None
    return public_ids(db, [(target_type, numeric_id)])[(_type_name(target_type), numeric_id)]


def content_ref(db: Session, content_type, numeric_id: int | None) -> dict:
    """The `content_*` key of a response: content_uid for a reel / video,
    content_id for a post."""
    key = "content_uid" if _type_name(content_type) in UID_MODELS else "content_id"
    return {key: public_id(db, content_type, numeric_id)}


def likes_count(
    db: Session,
    target_type: models.LikeTargetType,
    target_id: int
) -> int:
    return (
        db.query(models.Like)
        .filter(
            models.Like.target_type == target_type,
            models.Like.target_id == target_id
        )
        .count()
    )


def is_liked_by(
    db: Session,
    user_id: int | None,
    target_type: models.LikeTargetType,
    target_id: int,
) -> bool:
    if user_id is None:
        return False

    return (
        db.query(models.Like)
        .filter(
            models.Like.target_type == target_type,
            models.Like.target_id == target_id,
            models.Like.user_id == user_id,
        )
        .first()
        is not None
    )


def get_like_id(
    db: Session,
    user_id: int | None,
    target_type: models.LikeTargetType,
    target_id: int,
) -> int | None:
    """Returns the viewer's own Like.id for this target, or None if they
    haven't liked it — lets a response include the id a client would need
    to call DELETE /api/likes/{like_id} without a separate lookup."""
    if user_id is None:
        return None

    like = (
        db.query(models.Like.id)
        .filter(
            models.Like.target_type == target_type,
            models.Like.target_id == target_id,
            models.Like.user_id == user_id,
        )
        .first()
    )
    return like[0] if like else None


def comments_count(
    db: Session,
    post_id: int | None = None,
    reel_id: int | None = None,
    *,
    owner_id: int | None = None,
    viewer_id: int | None = None,
) -> int:
    """Comments (incl. replies) on a post or reel. Pass `owner_id` to count
    only what `viewer_id` can actually see (Hidden Words + Restrict), so the
    count matches the comment list."""
    query = db.query(models.Comment)
    if reel_id is not None:
        query = query.filter(models.Comment.reel_id == reel_id)
    else:
        query = query.filter(models.Comment.post_id == post_id)
    if owner_id is not None:
        from app.services.privacy_service import filter_visible_comments
        query = filter_visible_comments(
            db, query, owner_id, viewer_id, models.Comment.content, models.Comment.user_id
        )
    return query.count()


def shares_count(db: Session, content_type: models.ShareContentType, content_id: int) -> int:
    """Times this content was shared: in the app (POST /api/share/internal)
    plus, for reels / long videos, outside it ("share" insight events)."""
    return share_stats(db, content_type, content_id)["total_shares"]


def _insight_model(kind: str):
    """(event model, its content column) of a reel / long video."""
    if kind == "reel":
        return models.ReelInsightEvent, models.ReelInsightEvent.reel_id
    if kind == "video":
        return models.VideoInsightEvent, models.VideoInsightEvent.video_id
    return None, None


def share_stats(db: Session, content_type, content_ids, start=None, end=None) -> dict:
    """The one place shares and shared-link opens are counted, for one id or
    a list / subquery of ids, optionally within [start, end).

    A share is a share, an opened shared link is a `share_view`, and a
    playback is a `view`: none of the three is ever counted as another."""
    kind = _type_name(content_type)
    many = not isinstance(content_ids, int)

    def pick(column, created, query):
        query = query.filter(column.in_(content_ids) if many else column == content_ids)
        if start is not None:
            query = query.filter(created >= start)
        return query.filter(created < end) if end is not None else query

    in_app = pick(models.Share.content_id, models.Share.created_at,
                  db.query(func.count(models.Share.id)).filter(
                      models.Share.content_type == models.ShareContentType(kind))).scalar() or 0
    external = views = viewers = 0
    Event, column = _insight_model(kind)
    if Event is not None:
        rows = pick(column, Event.created_at, db.query(
            Event.event_type, func.count(Event.id), func.count(func.distinct(Event.viewer_id)),
        ).filter(Event.event_type.in_(("share", "share_view")))).group_by(Event.event_type).all()
        found = {name: (total, people) for name, total, people in rows}
        external = found.get("share", (0, 0))[0]
        views, viewers = found.get("share_view", (0, 0))
    return {"total_shares": int(in_app + external), "in_app_shares": int(in_app), "external_shares": int(external),
            "total_share_views": int(views), "unique_share_viewers": int(viewers)}


def saves_in_collections_count(db: Session, content_type, content_id: int) -> int:
    """People who filed this content in at least one collection. A number
    only: collections are private, their names and owners are never shown."""
    return int(
        db.query(func.count(func.distinct(models.SavedItem.user_id)))
        .join(models.SavedCollectionItem, models.SavedCollectionItem.saved_item_id == models.SavedItem.id)
        .filter(models.SavedItem.target_type == models.SavedItemType(_type_name(content_type)),
                models.SavedItem.target_id == content_id)
        .scalar() or 0
    )


def share_event_error(event_type: str, client_event_id: str | None, is_owner: bool) -> tuple[int, str] | None:
    """Rules shared by the reel and long-video event endpoints."""
    if event_type in ("share", "share_view") and not client_event_id:
        return 400, f"client_event_id is required for '{event_type}' events (a new UUID per action), so a retry is not counted twice"
    if is_owner and event_type != "share":
        return 400, "Creator playback is not counted in insights"
    return None


def liker_profile(user: models.User, is_following: bool) -> dict:
    """What a likes list shows of one account. A deactivated or suspended one
    keeps its row (the like still counts) without its name or picture."""
    if not user.is_active or user.is_suspended:
        return {"username": "unavailable", "full_name": None, "avatar_url": None, "is_following": False, "is_available": False}
    return {"username": user.username, "full_name": user.full_name or None, "avatar_url": user.avatar_url or None,
            "is_following": is_following, "is_available": True}


def viewer_split(db: Session, owner_id: int, viewer_ids: set[int]) -> dict:
    """Viewers who follow the owner now / don't."""
    followers = db.query(func.count(models.Follow.id)).filter(
        models.Follow.following_id == owner_id, models.Follow.follower_id.in_(viewer_ids)).scalar() if viewer_ids else 0
    total = len(viewer_ids)
    pct = (lambda n: round(n * 100 / total, 2) if total else None)
    return {"followers": int(followers), "non_followers": total - int(followers),
            "followers_percentage": pct(int(followers)), "non_followers_percentage": pct(total - int(followers)),
            "basis": "current_follow_status_of_viewers"}


def is_saved_by(
    db: Session,
    user_id: int | None,
    target_id: int,
    target_type: "models.SavedItemType" = None,
) -> bool:
    if user_id is None:
        return False
    if target_type is None:
        target_type = models.SavedItemType.post

    return (
        db.query(models.SavedItem)
        .filter(
            models.SavedItem.user_id == user_id,
            models.SavedItem.target_type == target_type,
            models.SavedItem.target_id == target_id,
        )
        .first()
        is not None
    )


def replies_count(db: Session, comment_id: int) -> int:
    return (
        db.query(models.Comment)
        .filter(models.Comment.parent_id == comment_id)
        .count()
    )


def drop_saved_rows(db: Session, target_type: "models.SavedItemType", target_id: int,
                    user_id: int | None = None) -> None:
    """Remove the saved rows of one post / reel / video, and their places in
    collections, for one user (unsave) or for everyone (the original was
    deleted). The caller commits."""
    query = db.query(models.SavedItem.id).filter(
        models.SavedItem.target_type == target_type, models.SavedItem.target_id == target_id)
    if user_id is not None:
        query = query.filter(models.SavedItem.user_id == user_id)
    ids = [row[0] for row in query]
    if ids:
        db.query(models.SavedCollectionItem).filter(
            models.SavedCollectionItem.saved_item_id.in_(ids)).delete(synchronize_session=False)
        db.query(models.SavedItem).filter(models.SavedItem.id.in_(ids)).delete(synchronize_session=False)

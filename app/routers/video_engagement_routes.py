"""Long-form video comments/likes and owner analytics interaction events."""
from datetime import datetime, timezone
from typing import Literal
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app import models, schemas
from app.services.long_video_visibility import can_view_video
from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app.routers.comment_routes import _enforce_owner_comment_settings
from app.services.media_service import delete_media_file, save_upload_file
from app.services import comment_automation_service, engagement, notification_events
from app.services.privacy_service import filter_visible_comments, is_blocked

router = APIRouter(tags=["Video Engagement", "Content Interactions"])

class VideoCommentIn(BaseModel):
    content: str = Field(min_length=1, max_length=2200)

class InteractionIn(BaseModel):
    event_type: Literal["view", "progress", "share", "save"]
    watched_seconds: float = Field(default=0, ge=0, le=86400)

def _video(db: Session, video_id: int):
    row = db.query(models.Video).filter_by(id=video_id).first()
    if row is None:
        raise HTTPException(404, "Video not found")
    return row

def _comment_dict(row: models.VideoComment, user: models.User | None = None, video_uid: str | None = None,
                  replies_count: int = 0) -> dict:
    """Single JSON shape for every video-comment response (id- and uid-based).
    `parent_id` is null for a top-level comment; `replies_count` counts the
    replies the viewer can see (always 0 on a reply)."""
    out = {
        "id": row.id,          # the comment's own id (comments keep numeric ids)
        "user_id": row.user_id,
        "parent_id": row.parent_id,
        "content": row.content,
        "media_url": row.media_url,
        "media_type": row.media_type,
        "created_at": row.created_at,
        "edited_at": row.edited_at,   # null until the author edits it
        "replies_count": replies_count,
    }
    if video_uid is not None:
        out["video_uid"] = video_uid
    if user is not None:
        out["user"] = schemas.UserSummaryOut.model_validate(user).model_dump()
    return out


def _delete_video_comment_row(db: Session, row: models.VideoComment) -> None:
    """Delete a comment; a top-level comment takes its replies with it.
    Replies are deleted first, in their own statement: parent_id is a
    self-referencing column and MySQL/InnoDB checks it row by row, so a
    parent must never be removed before its replies."""
    replies = []
    if row.parent_id is None:
        replies = db.query(models.VideoComment).filter(models.VideoComment.parent_id == row.id).all()
    media_urls = [r.media_url for r in replies if r.media_url] + ([row.media_url] if row.media_url else [])
    if replies:
        db.query(models.VideoComment).filter(models.VideoComment.parent_id == row.id).delete(
            synchronize_session=False
        )
    db.delete(row); db.commit()
    for url in media_urls:
        delete_media_file(url)  # photo/GIF comments: remove the files too

# ==========================================================================
# UID-based video comments — same behaviour as /api/reels/uid/{reel_uid}/comments
# ==========================================================================

def _video_for_comments(db: Session, video_uid: str, viewer_id: int | None) -> models.Video:
    """Resolve a video by its UID for comment access. 404 (never 403) when the
    viewer may not see it: unknown UID, an unpublished draft, a non-public video
    that is not theirs, or the owner blocked them."""
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    return _check_video_for_comments(db, video, viewer_id)


def _check_video_for_comments(db: Session, video: models.Video | None, viewer_id: int | None) -> models.Video:
    """Same visibility rules for the id- and uid-based comment routes."""
    if video is None or video.upload_status != "PUBLISHED":
        raise HTTPException(404, "Video not found")
    if viewer_id != video.user_id:
        # not public, or still waiting for its scheduled publish time
        if not can_view_video(video, viewer_id):
            raise HTTPException(404, "Video not found")
        if viewer_id is not None and is_blocked(db, viewer_id, video.user_id):
            raise HTTPException(404, "Video not found")
    return video


def _require_video_comments_open(video: models.Video) -> None:
    if not video.allow_comments:
        raise HTTPException(403, "Comments are disabled for this video")


@router.post("/api/videos/uid/{video_uid}/comments", status_code=201)
async def create_video_comment_by_uid(
    video_uid: str,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    video = _video_for_comments(db, video_uid, user.id)
    _require_video_comments_open(video)
    _enforce_owner_comment_settings(db, video.user_id, user.id)
    row = models.VideoComment(video_id=video.id, user_id=user.id, content=payload.content)
    db.add(row); db.commit(); db.refresh(row)
    await notification_events.in_thread(notification_events.comment_created, db, row, user)
    await comment_automation_service.on_video_comment_created(db, row)
    db.refresh(row)
    return _comment_dict(row, user, video_uid)


@router.patch("/api/videos/uid/{video_uid}/comments/{comment_id}")
def edit_video_comment_by_uid(
    video_uid: str,
    comment_id: int,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Edit the text of your own comment or reply (same content rules as
    creating one). Only the author can edit; the video must still be visible
    to them and have comments on. A photo/GIF comment keeps its media and gets
    a new caption. Sets `edited_at`."""
    video = _video_for_comments(db, video_uid, user.id)
    row = db.query(models.VideoComment).filter_by(id=comment_id, video_id=video.id).first()
    if row is None:
        raise HTTPException(404, "Comment not found")
    if row.user_id != user.id:
        raise HTTPException(403, "You can only edit your own comments")
    _require_video_comments_open(video)
    if payload.content != row.content:
        row.content = payload.content
        row.edited_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(row)
    replies = 0
    if row.parent_id is None:   # same count (and visibility rules) as GET .../comments
        replies = _visible_reply_counts(db, video, user.id, [row.id]).get(row.id, 0)
    return _comment_dict(row, user, video_uid, replies)


@router.delete("/api/videos/uid/{video_uid}/comments/{comment_id}")
def delete_video_comment_by_uid(
    video_uid: str,
    comment_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Delete a video comment or reply. Allowed for the comment's author and
    for the video's owner (moderation). Deleting a top-level comment also
    deletes its replies. Photo/GIF comments also lose their file."""
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if video is None:
        raise HTTPException(404, "Video not found")
    row = db.query(models.VideoComment).filter_by(id=comment_id, video_id=video.id).first()
    if row is None:
        raise HTTPException(404, "Comment not found")
    if row.user_id != user.id and video.user_id != user.id:
        raise HTTPException(403, "Not allowed to delete this comment")
    _delete_video_comment_row(db, row)
    return {"message": "Comment deleted", "comment_id": comment_id, "video_uid": video_uid}


def _visible_video_comments(db: Session, video: models.Video, viewer_id: int | None, parent_id: int | None = None):
    """Hidden Words + Restrict, shared with post / reel comments. Top-level
    comments when parent_id is None, otherwise the replies to parent_id."""
    q = db.query(models.VideoComment).filter(models.VideoComment.video_id == video.id)
    if parent_id is None:
        q = q.filter(models.VideoComment.parent_id.is_(None))
    else:
        q = q.filter(models.VideoComment.parent_id == parent_id)
    return filter_visible_comments(
        db, q, video.user_id, viewer_id, models.VideoComment.content, models.VideoComment.user_id
    )


def _visible_reply_counts(db: Session, video: models.Video, viewer_id: int | None, parent_ids: list[int]) -> dict[int, int]:
    """replies_count per top-level comment, with the same visibility rules as
    GET .../replies, so the count and the replies list always agree."""
    if not parent_ids:
        return {}
    from sqlalchemy import func
    q = db.query(models.VideoComment.parent_id, func.count(models.VideoComment.id)).filter(
        models.VideoComment.video_id == video.id, models.VideoComment.parent_id.in_(parent_ids)
    )
    q = filter_visible_comments(
        db, q, video.user_id, viewer_id, models.VideoComment.content, models.VideoComment.user_id
    )
    return dict(q.group_by(models.VideoComment.parent_id).all())


def _require_video_comments_visible(db: Session, video: models.Video, viewer_id: int | None) -> None:
    owner = db.query(models.User).filter(models.User.id == video.user_id).first()
    if owner is not None and owner.hide_comments and viewer_id != video.user_id:
        raise HTTPException(403, "Comments are hidden on this video")


@router.get("/api/videos/uid/{video_uid}/comments")
def list_video_comments_by_uid(
    video_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: models.User | None = Depends(get_current_user_optional),
):
    """Top-level comments (replies are listed by GET .../{comment_id}/replies
    and counted in each item's replies_count)."""
    viewer_id = user.id if user else None
    video = _video_for_comments(db, video_uid, viewer_id)
    _require_video_comments_visible(db, video, viewer_id)

    q = _visible_video_comments(db, video, viewer_id)
    total = q.count()
    rows = (
        q.order_by(models.VideoComment.created_at.desc(), models.VideoComment.id.desc())
        .offset(offset).limit(limit).all()
    )
    users = {
        u.id: u for u in db.query(models.User).filter(models.User.id.in_({r.user_id for r in rows})).all()
    } if rows else {}
    counts = _visible_reply_counts(db, video, viewer_id, [r.id for r in rows])
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [_comment_dict(r, users.get(r.user_id), video_uid, counts.get(r.id, 0)) for r in rows],
    }


# --------------------------------------------------------------------------
# Replies — one level deep, same rules as post / reel comment replies.
#   POST /api/videos/uid/{video_uid}/comments/{comment_id}/reply
#   GET  /api/videos/uid/{video_uid}/comments/{comment_id}/replies
# Delete a reply with DELETE /api/videos/uid/{video_uid}/comments/{comment_id}.
# --------------------------------------------------------------------------

def _video_comment_or_404(db: Session, video: models.Video, comment_id: int) -> models.VideoComment:
    row = db.query(models.VideoComment).filter_by(id=comment_id, video_id=video.id).first()
    if row is None:
        raise HTTPException(404, "Comment not found")
    return row


@router.post("/api/videos/uid/{video_uid}/comments/{comment_id}/reply", status_code=201)
def reply_to_video_comment(
    video_uid: str,
    comment_id: int,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Reply to a top-level comment of a long video (`{"content": "..."}`,
    1–2200 chars). Same checks as commenting on the video: login, video
    visible (404), comments on (403), owner's comment audience (403)."""
    video = _video_for_comments(db, video_uid, user.id)
    _require_video_comments_open(video)
    _enforce_owner_comment_settings(db, video.user_id, user.id)
    parent = _video_comment_or_404(db, video, comment_id)
    if parent.parent_id is not None:
        raise HTTPException(400, "Replies can only be made to top-level comments")
    row = models.VideoComment(video_id=video.id, user_id=user.id, parent_id=parent.id, content=payload.content)
    db.add(row); db.commit(); db.refresh(row)
    notification_events.comment_created(db, row, user)
    return _comment_dict(row, user, video_uid)


@router.get("/api/videos/uid/{video_uid}/comments/{comment_id}/replies")
def list_video_comment_replies(
    video_uid: str,
    comment_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: models.User | None = Depends(get_current_user_optional),
):
    """Replies to one comment, oldest first: `{total, limit, offset, items}`."""
    viewer_id = user.id if user else None
    video = _video_for_comments(db, video_uid, viewer_id)
    _require_video_comments_visible(db, video, viewer_id)
    parent = _video_comment_or_404(db, video, comment_id)
    q = _visible_video_comments(db, video, viewer_id, parent_id=parent.id)
    total = q.count()
    rows = (
        q.order_by(models.VideoComment.created_at.asc(), models.VideoComment.id.asc())
        .offset(offset).limit(limit).all()
    )
    users = {
        u.id: u for u in db.query(models.User).filter(models.User.id.in_({r.user_id for r in rows})).all()
    } if rows else {}
    return {
        "total": total, "limit": limit, "offset": offset,
        "items": [_comment_dict(r, users.get(r.user_id), video_uid) for r in rows],
    }


@router.post("/api/videos/uid/{video_uid}/comments/media", status_code=201)
async def create_video_media_comment_by_uid(
    video_uid: str,
    media: UploadFile = File(...),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    video = _video_for_comments(db, video_uid, user.id)
    _require_video_comments_open(video)

    content_type = (media.content_type or "").lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
        raise HTTPException(400, "Only JPEG, PNG, WebP, and GIF comments are supported")
    is_gif = content_type == "image/gif"
    settings = db.query(models.UserCommentSettings).filter_by(user_id=video.user_id).first()
    if is_gif and settings and not settings.allow_gif_comments:
        raise HTTPException(403, "GIF comments are disabled")
    if not is_gif and settings and not settings.allow_photo_comments:
        raise HTTPException(403, "Photo comments are disabled")
    _enforce_owner_comment_settings(db, video.user_id, user.id)

    media_url, _kind = await run_in_threadpool(save_upload_file, media, "comments")
    row = models.VideoComment(
        video_id=video.id, user_id=user.id, content=(caption or "").strip(),
        media_url=media_url, media_type="gif" if is_gif else "photo",
    )
    try:
        db.add(row); db.commit(); db.refresh(row)
    except Exception:
        # Don't leave an orphaned upload on disk if the row can't be stored.
        db.rollback()
        delete_media_file(media_url)
        raise
    await notification_events.in_thread(notification_events.comment_created, db, row, user)
    await comment_automation_service.on_video_comment_created(db, row)
    db.refresh(row)
    return _comment_dict(row, user, video_uid)


# Internal helpers by database id, behind POST / DELETE
# /api/videos/uid/{video_uid}/like (video_parity_routes.py).
def like_video(video_id: int, db: Session, user: models.User):
    # Same access rule as opening the video: a blocked user (either way) or a
    # non-follower of a private account can't like it (blocks were not checked).
    from app.routers.chat_routes import _video_visible_to
    if not _video_visible_to(db, _video(db, video_id), user.id):
        raise HTTPException(404, "Video not found")
    row = db.query(models.VideoLike).filter_by(video_id=video_id, user_id=user.id).first()
    if row is None:
        db.add(models.VideoLike(video_id=video_id, user_id=user.id))
        try:
            db.commit()
        except IntegrityError:
            # A second like sent at the same moment hit uq_video_like_user: one like stays.
            db.rollback()
        notification_events.liked(db, "video", video_id, user)
    count = db.query(models.VideoLike).filter_by(video_id=video_id).count()
    return {"message": "Video liked", "video_uid": _video(db, video_id).video_uid, "liked": True, "likes_count": count}

def unlike_video(video_id: int, db: Session, user: models.User):
    video = _video(db, video_id)
    row = db.query(models.VideoLike).filter_by(video_id=video_id, user_id=user.id).first()
    if row is not None: db.delete(row); db.commit()
    count = db.query(models.VideoLike).filter_by(video_id=video_id).count()
    return {"message": "Video unliked", "video_uid": video.video_uid, "liked": False, "likes_count": count}

def _content(db: Session, content_type: str, content_id: str):
    """A post by its numeric id, a reel or long video by its UID."""
    model = {"post": models.Post, "reel": models.Reel, "video": models.Video}[content_type]
    row = db.get(model, engagement.resolve_public_id(db, content_type, content_id))
    if row is None: raise HTTPException(404, f"{content_type.title()} not found")
    return row


def _require_openable(db: Session, content_type: str, row, viewer_id: int) -> None:
    """Events are only taken for content the viewer can open (they were
    accepted for private and blocked content too)."""
    from app.routers.chat_routes import _video_visible_to
    from app.services.remix_rules import require_author_visible
    from app.services.video_settings_service import require_reel_viewable
    if content_type == "video":
        if not _video_visible_to(db, row, viewer_id):
            raise HTTPException(404, "Video not found")
        return
    require_author_visible(db, row.user, viewer_id)
    if content_type == "reel":
        require_reel_viewable(db, row, viewer_id)


def _content_ref(content_type: str, row) -> dict:
    return {"content_id": row.id} if content_type == "post" else {"content_uid": row.video_uid}

@router.post("/api/analytics/content/{content_type}/{content_id}/interactions", status_code=201)
def record_interaction(content_type: Literal["post", "reel", "video"], content_id: str, payload: InteractionIn, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    content = _content(db, content_type, content_id)
    _require_openable(db, content_type, content, user.id)
    row = models.ContentInteractionEvent(content_type=content_type, content_id=content.id, owner_id=content.user_id, actor_id=user.id, event_type=payload.event_type, watched_seconds=payload.watched_seconds)
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "content_type": content_type, **_content_ref(content_type, content), "event_type": row.event_type, "watched_seconds": row.watched_seconds, "created_at": row.created_at}

@router.get("/api/analytics/content/{content_type}/{content_id}/interactions")
def get_interactions(content_type: Literal["post", "reel", "video"], content_id: str, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    content = _content(db, content_type, content_id)
    if content.user_id != user.id: raise HTTPException(403, "Only the content owner can view interactions")
    rows = db.query(models.ContentInteractionEvent).filter_by(content_type=content_type, content_id=content.id, owner_id=user.id).all()
    counts = {kind: sum(1 for r in rows if r.event_type == kind) for kind in ("view", "progress", "share", "save")}
    return {"content_type": content_type, **_content_ref(content_type, content), "events_count": len(rows), "counts": counts, "watch_time_seconds": round(sum(r.watched_seconds for r in rows), 2), "items": [{"actor_id": r.actor_id, "event_type": r.event_type, "watched_seconds": r.watched_seconds, "created_at": r.created_at} for r in rows[-100:]]}

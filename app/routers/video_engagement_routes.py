"""Long-form video comments/likes and owner analytics interaction events."""
from datetime import datetime, timezone
from typing import Literal
from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session
from app import models, schemas
from app.services.long_video_visibility import can_view_video
from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app.routers.comment_routes import _enforce_owner_comment_settings
from app.services.media_service import delete_media_file, save_upload_file
from app.services import comment_automation_service
from app.services.privacy_service import hidden_words_clause, is_blocked, restricted_user_ids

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

def _comment_dict(row: models.VideoComment, user: models.User | None = None, video_uid: str | None = None) -> dict:
    """Single JSON shape for every video-comment response (id- and uid-based)."""
    out = {
        "id": row.id,
        "video_id": row.video_id,
        "user_id": row.user_id,
        "content": row.content,
        "media_url": row.media_url,
        "media_type": row.media_type,
        "created_at": row.created_at,
    }
    if video_uid is not None:
        out["video_uid"] = video_uid
    if user is not None:
        out["user"] = schemas.UserSummaryOut.model_validate(user).model_dump()
    return out

@router.post("/api/videos/{video_id}/comments", status_code=201)
async def create_video_comment(video_id: int, payload: VideoCommentIn, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    # Same access rules as the uid route: hidden / private / blocked -> 404,
    # and the owner's comment audience + blocked commenters apply.
    video = _check_video_for_comments(db, db.get(models.Video, video_id), user.id)
    _require_video_comments_open(video)
    _enforce_owner_comment_settings(db, video.user_id, user.id)
    row = models.VideoComment(video_id=video_id, user_id=user.id, content=payload.content.strip())
    if not row.content:
        raise HTTPException(400, "Comment cannot be empty")
    db.add(row); db.commit(); db.refresh(row)
    await comment_automation_service.on_video_comment_created(db, row)
    db.refresh(row)
    return _comment_dict(row)

@router.get("/api/videos/{video_id}/comments")
def list_video_comments(video_id: int, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    video = _check_video_for_comments(db, db.get(models.Video, video_id), user.id)
    q = _visible_video_comments(db, video, user.id)
    total = q.count()
    rows = q.order_by(models.VideoComment.created_at.desc(), models.VideoComment.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [_comment_dict(r) for r in rows]}

@router.delete("/api/videos/{video_id}/comments/{comment_id}")
def delete_video_comment(video_id: int, comment_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    row = db.query(models.VideoComment).filter_by(id=comment_id, video_id=video_id).first()
    if row is None: raise HTTPException(404, "Comment not found")
    video = _video(db, video_id)
    if row.user_id != user.id and video.user_id != user.id: raise HTTPException(403, "Not allowed to delete this comment")
    _delete_video_comment_row(db, row)
    return {"message": "Comment deleted"}


def _delete_video_comment_row(db: Session, row: models.VideoComment) -> None:
    media_url = row.media_url
    db.delete(row); db.commit()
    if media_url:
        delete_media_file(media_url)  # photo/GIF comment: remove the file too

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
        if video.visibility != "public":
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
    await comment_automation_service.on_video_comment_created(db, row)
    db.refresh(row)
    return _comment_dict(row, user, video_uid)


@router.delete("/api/videos/uid/{video_uid}/comments/{comment_id}")
def delete_video_comment_by_uid(
    video_uid: str,
    comment_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Delete a video comment. Allowed for the comment's author and for the
    video's owner (moderation). Photo/GIF comments also lose their file."""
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


def _visible_video_comments(db: Session, video: models.Video, viewer_id: int | None):
    q = db.query(models.VideoComment).filter(models.VideoComment.video_id == video.id)
    # Hidden Words: hidden from everyone but the comment's author.
    hidden = hidden_words_clause(db, video.user_id, viewer_id, models.VideoComment.content, models.VideoComment.user_id)
    if hidden is not None:
        q = q.filter(hidden)
    # Restricted commenters are only visible to the owner and to themselves.
    if viewer_id != video.user_id:
        restricted = restricted_user_ids(db, video.user_id)
        if restricted:
            q = q.filter(or_(models.VideoComment.user_id.notin_(restricted), models.VideoComment.user_id == viewer_id))
    return q


@router.get("/api/videos/uid/{video_uid}/comments")
def list_video_comments_by_uid(
    video_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: models.User | None = Depends(get_current_user_optional),
):
    viewer_id = user.id if user else None
    video = _video_for_comments(db, video_uid, viewer_id)
    owner = db.query(models.User).filter(models.User.id == video.user_id).first()
    if owner is not None and owner.hide_comments and viewer_id != video.user_id:
        raise HTTPException(403, "Comments are hidden on this video")

    q = _visible_video_comments(db, video, viewer_id)
    total = q.count()
    rows = (
        q.order_by(models.VideoComment.created_at.desc(), models.VideoComment.id.desc())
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
    await comment_automation_service.on_video_comment_created(db, row)
    db.refresh(row)
    return _comment_dict(row, user, video_uid)


@router.post("/api/videos/{video_id}/like")
def like_video(video_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    if not can_view_video(_video(db, video_id), user.id):
        raise HTTPException(404, "Video not found")
    row = db.query(models.VideoLike).filter_by(video_id=video_id, user_id=user.id).first()
    if row is None:
        row = models.VideoLike(video_id=video_id, user_id=user.id); db.add(row); db.commit()
    count = db.query(models.VideoLike).filter_by(video_id=video_id).count()
    return {"message": "Video liked", "video_id": video_id, "liked": True, "likes_count": count}

@router.delete("/api/videos/{video_id}/like")
def unlike_video(video_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _video(db, video_id)
    row = db.query(models.VideoLike).filter_by(video_id=video_id, user_id=user.id).first()
    if row is not None: db.delete(row); db.commit()
    count = db.query(models.VideoLike).filter_by(video_id=video_id).count()
    return {"message": "Video unliked", "video_id": video_id, "liked": False, "likes_count": count}

@router.get("/api/videos/{video_id}/likes")
def list_video_likes(video_id: int, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0), db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    if not can_view_video(_video(db, video_id), user.id):
        raise HTTPException(404, "Video not found")
    q = db.query(models.VideoLike).filter_by(video_id=video_id)
    total = q.count()
    rows = q.order_by(models.VideoLike.created_at.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [{"user_id": r.user_id, "created_at": r.created_at} for r in rows]}

def _content(db: Session, content_type: str, content_id: int):
    model = {"post": models.Post, "reel": models.Reel, "video": models.Video}[content_type]
    row = db.query(model).filter_by(id=content_id).first()
    if row is None: raise HTTPException(404, f"{content_type.title()} not found")
    return row

@router.post("/api/analytics/content/{content_type}/{content_id}/interactions", status_code=201)
def record_interaction(content_type: Literal["post", "reel", "video"], content_id: int, payload: InteractionIn, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    content = _content(db, content_type, content_id)
    row = models.ContentInteractionEvent(content_type=content_type, content_id=content_id, owner_id=content.user_id, actor_id=user.id, event_type=payload.event_type, watched_seconds=payload.watched_seconds)
    db.add(row); db.commit(); db.refresh(row)
    return {"id": row.id, "content_type": content_type, "content_id": content_id, "event_type": row.event_type, "watched_seconds": row.watched_seconds, "created_at": row.created_at}

@router.get("/api/analytics/content/{content_type}/{content_id}/interactions")
def get_interactions(content_type: Literal["post", "reel", "video"], content_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    content = _content(db, content_type, content_id)
    if content.user_id != user.id: raise HTTPException(403, "Only the content owner can view interactions")
    rows = db.query(models.ContentInteractionEvent).filter_by(content_type=content_type, content_id=content_id, owner_id=user.id).all()
    counts = {kind: sum(1 for r in rows if r.event_type == kind) for kind in ("view", "progress", "share", "save")}
    return {"content_type": content_type, "content_id": content_id, "events_count": len(rows), "counts": counts, "watch_time_seconds": round(sum(r.watched_seconds for r in rows), 2), "items": [{"actor_id": r.actor_id, "event_type": r.event_type, "watched_seconds": r.watched_seconds, "created_at": r.created_at} for r in rows[-100:]]}

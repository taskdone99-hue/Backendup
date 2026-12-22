"""
Comments (on posts) and the generic like system (posts, reels, and comments
can all be liked through the same /api/likes endpoints — see models.Like).
"""

from typing import Literal

from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app import models, schemas
from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app.services.media_service import save_upload_file
from app.services import engagement
from app.services.mention_service import sync_mentions
from app.services.notification_service import notify_user
from app.services.privacy_service import filter_visible_comments, is_blocked
from app.services.video_settings_service import (
    likes_hidden_from,
    require_comments_open,
    require_comments_visible,
    require_reel_viewable,
)

router = APIRouter(tags=["comments"])


# ---- internal helpers ----

def _restrict_filtered(query, owner_id: int, viewer_id: int | None, db: Session):
    """Hidden Words + Restrict for post / reel comments (see
    privacy_service.filter_visible_comments). Used by every list here and by
    `replies_count`, so totals, pages and counts always agree."""
    return filter_visible_comments(
        db, query, owner_id, viewer_id, models.Comment.content, models.Comment.user_id
    )


def _comment_owner_id(db: Session, comment: models.Comment) -> int | None:
    """User id of the post / reel owner whose Hidden Words apply to `comment`."""
    if comment.post_id is not None:
        post = db.get(models.Post, comment.post_id)
        return post.user_id if post else None
    if comment.reel_id is not None:
        reel = db.get(models.Reel, comment.reel_id)
        return reel.user_id if reel else None
    return None


def _visible_replies_count(db: Session, comment: models.Comment, viewer_id: int | None,
                           owner_id: int | None = None) -> int:
    query = db.query(models.Comment).filter(models.Comment.parent_id == comment.id)
    owner_id = owner_id if owner_id is not None else _comment_owner_id(db, comment)
    if owner_id is not None:
        query = _restrict_filtered(query, owner_id, viewer_id, db)
    return query.count()


def _get_post_or_404(db: Session, post_id: int) -> models.Post:
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


def _get_reel_or_404(db: Session, reel_id: int) -> models.Reel:
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reel not found")
    return reel


def _get_comment_or_404(db: Session, comment_id: int) -> models.Comment:
    comment = db.query(models.Comment).filter(models.Comment.id == comment_id).first()
    if comment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    return comment


def _require_author_visible_for(db: Session, author: models.User | None, viewer_id: int | None) -> None:
    """The post / reel detail rule (content_routes._require_author_visible),
    applied to every comment action on that content: a block in either
    direction -> 404, a private account the viewer doesn't follow -> 403
    "This account is private". The owner always passes."""
    if author is None or author.id == viewer_id:
        return
    if viewer_id is not None and is_blocked(db, viewer_id, author.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if author.is_private:
        follows = viewer_id is not None and db.query(models.Follow.id).filter(
            models.Follow.follower_id == viewer_id, models.Follow.following_id == author.id
        ).first() is not None
        if not follows:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is private")


def _guard_reel_comment(
    db: Session,
    comment: models.Comment,
    viewer_id: int | None,
    *,
    writing: bool = False,
    reading_thread: bool = False,
) -> None:
    """Applies the content's rules to an action on one of its comments
    (reply, like, list replies). The post / reel author must be visible to
    the viewer (blocked -> 404, private account not followed -> 403), as on
    the detail page. Reels also apply their upload-page settings: `writing`
    = adding a reply (refused while comments are off); `reading_thread` =
    listing replies (refused while comments are hidden); the reel itself
    must be viewable (not-yet-published reels 404)."""
    if comment.post_id is not None:
        _require_author_visible_for(db, _get_post_or_404(db, comment.post_id).user, viewer_id)
    elif comment.reel_id is not None:
        _require_author_visible_for(db, _get_reel_or_404(db, comment.reel_id).user, viewer_id)
    if comment.reel_id is None:
        if comment.post_id is not None and reading_thread:
            # Posts: only the owner's GLOBAL hide-comments switch applies.
            require_comments_visible(_get_post_or_404(db, comment.post_id), viewer_id)
        return
    reel = _get_reel_or_404(db, comment.reel_id)
    require_reel_viewable(db, reel, viewer_id)
    if writing:
        require_comments_open(reel)
    if reading_thread:
        require_comments_visible(reel, viewer_id)


def _to_comment_out(
    db: Session, comment: models.Comment, viewer_id: int | None, owner_id: int | None = None
) -> schemas.CommentOut:
    out = schemas.CommentOut.model_validate(comment)
    out.user = schemas.UserSummaryOut.model_validate(comment.user)
    out.likes_count = engagement.likes_count(db, models.LikeTargetType.comment, comment.id)
    out.replies_count = _visible_replies_count(db, comment, viewer_id, owner_id)
    out.like_id = engagement.get_like_id(db, viewer_id, models.LikeTargetType.comment, comment.id)
    out.is_liked = out.like_id is not None
    return out


TARGET_MODELS = {
    models.LikeTargetType.post: models.Post,
    models.LikeTargetType.reel: models.Reel,
    models.LikeTargetType.comment: models.Comment,
}


def _target_exists(db: Session, target_type: models.LikeTargetType, target_id: int) -> bool:
    model = TARGET_MODELS[target_type]
    return db.query(model).filter(model.id == target_id).first() is not None


async def _notify_comment_mentions(db: Session, comment: models.Comment, author: models.User) -> None:
    newly_mentioned = sync_mentions(
        db, models.MentionTargetType.comment, comment.id, comment.content, author.id
    )
    for user in newly_mentioned:
        await notify_user(
            db,
            user_id=user.id,
            actor=author,
            notif_type=models.NotificationType.mention,
            message=f"{author.username} mentioned you in a comment",
            target_type="comment",
            target_id=comment.id,
        )
    if newly_mentioned:
        db.commit()
    # Every new post/reel comment flows through here (add, media, reply,
    # uid variants), so this is the single trigger point for Comment-to-DM
    # automation. It never raises.
    from app.services import comment_automation_service
    await comment_automation_service.on_comment_created(db, comment)


# ==========================================================================
def _enforce_owner_comment_settings(db: Session, owner_id: int, commenter_id: int) -> None:
    """Apply the content owner's comment audience and blocked-commenter list."""
    if owner_id == commenter_id:
        return
    blocked = db.query(models.UserCommentBlock).filter_by(
        owner_id=owner_id, blocked_user_id=commenter_id
    ).first()
    if blocked:
        raise HTTPException(status_code=403, detail="You are not allowed to comment on this content")
    settings = db.query(models.UserCommentSettings).filter_by(user_id=owner_id).first()
    audience = settings.allow_comments_from if settings else "everyone"
    if audience == "everyone":
        return
    if audience == "off":
        raise HTTPException(status_code=403, detail="Comments are turned off for this account")
    # The setting belongs to the content OWNER, so "following" / "people you
    # follow" = accounts the owner follows, and "followers" = accounts that
    # follow the owner. Same meaning as the owner's mention setting
    # (privacy_service: people_you_follow -> owner follows the author).
    # These were swapped before, so "following" let anyone who simply
    # followed the creator comment, i.e. effectively everyone.
    commenter_follows_owner = db.query(models.Follow).filter_by(
        follower_id=commenter_id, following_id=owner_id
    ).first() is not None
    owner_follows_commenter = db.query(models.Follow).filter_by(
        follower_id=owner_id, following_id=commenter_id
    ).first() is not None
    allowed = {
        "following": owner_follows_commenter,
        "people_you_follow": owner_follows_commenter,
        "followers": commenter_follows_owner,
        "your_followers": commenter_follows_owner,
        "mutuals": commenter_follows_owner and owner_follows_commenter,
        "people_you_follow_and_your_followers": commenter_follows_owner and owner_follows_commenter,
    }.get(audience, False)
    if not allowed:
        detail = {
            "following": "Only people this creator follows can comment",
            "people_you_follow": "Only people this creator follows can comment",
            "followers": "Only followers of this creator can comment",
            "your_followers": "Only followers of this creator can comment",
        }.get(audience, "You are not allowed to comment on this content")
        raise HTTPException(status_code=403, detail=detail)


# Comments
# ==========================================================================

@router.post(
    "/api/posts/{post_id}/comments",
    response_model=schemas.CommentOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_comment(
    post_id: int,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_or_404(db, post_id)
    if is_blocked(db, current_user.id, post.user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not found")
    _require_author_visible_for(db, post.user, current_user.id)
    _enforce_owner_comment_settings(db, post.user_id, current_user.id)
    comment = models.Comment(post_id=post_id, user_id=current_user.id, content=payload.content)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    await _notify_comment_mentions(db, comment, current_user)
    return _to_comment_out(db, comment, current_user.id)


async def _create_media_comment(db: Session, owner_id: int, post_id: int | None, reel_id: int | None,
                                current_user: models.User, media: UploadFile, caption: str):
    content_type = (media.content_type or "").lower()
    is_gif = content_type == "image/gif"
    if content_type not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, WebP, and GIF comments are supported")
    _require_author_visible_for(db, db.get(models.User, owner_id), current_user.id)
    settings = db.query(models.UserCommentSettings).filter_by(user_id=owner_id).first()
    if is_gif and settings and not settings.allow_gif_comments:
        raise HTTPException(status_code=403, detail="GIF comments are disabled")
    if not is_gif and settings and not settings.allow_photo_comments:
        raise HTTPException(status_code=403, detail="Photo comments are disabled")
    _enforce_owner_comment_settings(db, owner_id, current_user.id)
    media_url, kind = await run_in_threadpool(save_upload_file, media, "comments")
    comment = models.Comment(post_id=post_id, reel_id=reel_id, user_id=current_user.id,
                             content=caption.strip(), media_url=media_url,
                             media_type="gif" if is_gif else "photo")
    db.add(comment)
    db.commit()
    db.refresh(comment)
    await _notify_comment_mentions(db, comment, current_user)
    return _to_comment_out(db, comment, current_user.id)


@router.post("/api/posts/{post_id}/comments/media", response_model=schemas.CommentOut, status_code=status.HTTP_201_CREATED)
async def add_post_media_comment(post_id: int, media: UploadFile = File(...), caption: str = Form(""),
                                 db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    post = _get_post_or_404(db, post_id)
    if is_blocked(db, current_user.id, post.user_id):
        raise HTTPException(status_code=403, detail="Not found")
    return await _create_media_comment(db, post.user_id, post_id, None, current_user, media, caption)


@router.post("/api/reels/{reel_id}/comments/media", response_model=schemas.CommentOut, status_code=status.HTTP_201_CREATED)
async def add_reel_media_comment(reel_id: int, media: UploadFile = File(...), caption: str = Form(""),
                                 db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    reel = _get_reel_or_404(db, reel_id)
    if is_blocked(db, current_user.id, reel.user_id):
        raise HTTPException(status_code=403, detail="Not found")
    require_reel_viewable(db, reel, current_user.id)
    require_comments_open(reel)
    return await _create_media_comment(db, reel.user_id, None, reel_id, current_user, media, caption)


@router.get("/api/posts/{post_id}/comments", response_model=schemas.PaginatedCommentsResponse)
def get_comments(
    post_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """
    Top-level comments only (paginated). Each item's `replies_count` tells
    the client whether there's a thread worth fetching via
    POST /api/comments/:id/reply's replies — one level deep, no nested pagination.
    """
    query = db.query(models.Comment).options(joinedload(models.Comment.user)).filter(
        models.Comment.post_id == post_id, models.Comment.parent_id.is_(None)
    )
    viewer_id = current_user.id if current_user else None
    post = _get_post_or_404(db, post_id)
    _require_author_visible_for(db, post.user, viewer_id)
    require_comments_visible(post, viewer_id)
    query = _restrict_filtered(query, post.user_id, viewer_id, db)
    total = query.count()
    comments = query.order_by(models.Comment.created_at.asc(), models.Comment.id.asc()).offset(offset).limit(limit).all()
    items = [_to_comment_out(db, c, viewer_id, post.user_id) for c in comments]
    return schemas.PaginatedCommentsResponse(total=total, limit=limit, offset=offset, items=items)


@router.post(
    "/api/reels/{reel_id}/comments",
    response_model=schemas.CommentOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_reel_comment(
    reel_id: int,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_or_404(db, reel_id)
    if is_blocked(db, current_user.id, reel.user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not found")
    _require_author_visible_for(db, reel.user, current_user.id)
    require_reel_viewable(db, reel, current_user.id)
    require_comments_open(reel)
    _enforce_owner_comment_settings(db, reel.user_id, current_user.id)
    comment = models.Comment(reel_id=reel_id, user_id=current_user.id, content=payload.content)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    await _notify_comment_mentions(db, comment, current_user)
    return _to_comment_out(db, comment, current_user.id)


@router.get("/api/reels/{reel_id}/comments", response_model=schemas.PaginatedCommentsResponse)
def get_reel_comments(
    reel_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    query = db.query(models.Comment).options(joinedload(models.Comment.user)).filter(
        models.Comment.reel_id == reel_id,
        models.Comment.parent_id.is_(None),
    )
    viewer_id = current_user.id if current_user else None
    reel = _get_reel_or_404(db, reel_id)
    _require_author_visible_for(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    require_comments_visible(reel, viewer_id)
    query = _restrict_filtered(query, reel.user_id, viewer_id, db)
    total = query.count()
    comments = query.order_by(models.Comment.created_at.asc(), models.Comment.id.asc()).offset(offset).limit(limit).all()
    items = [_to_comment_out(db, c, viewer_id, reel.user_id) for c in comments]
    return schemas.PaginatedCommentsResponse(total=total, limit=limit, offset=offset, items=items)


@router.post(
    "/api/comments/{comment_id}/reply",
    response_model=schemas.CommentOut,
    status_code=status.HTTP_201_CREATED,
)
async def reply_to_comment(
    comment_id: int,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    parent = _get_comment_or_404(db, comment_id)
    _guard_reel_comment(db, parent, current_user.id, writing=True)
    owner_id = None
    if parent.post_id is not None:
        owner_id = _get_post_or_404(db, parent.post_id).user_id
    elif parent.reel_id is not None:
        owner_id = _get_reel_or_404(db, parent.reel_id).user_id
    if owner_id is not None:
        _enforce_owner_comment_settings(db, owner_id, current_user.id)
    if parent.parent_id is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Replies can only be made to top-level comments")
    reply = models.Comment(
        post_id=parent.post_id,
        reel_id=parent.reel_id,
        user_id=current_user.id,
        parent_id=parent.id,
        content=payload.content,
    )
    db.add(reply)
    db.commit()
    db.refresh(reply)
    await _notify_comment_mentions(db, reply, current_user)
    return _to_comment_out(db, reply, current_user.id)


@router.get("/api/comments/{comment_id}/replies", response_model=schemas.PaginatedCommentsResponse)
def get_comment_replies(
    comment_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    comment = _get_comment_or_404(db, comment_id)
    _guard_reel_comment(
        db, comment, current_user.id if current_user else None, reading_thread=True
    )
    query = db.query(models.Comment).options(joinedload(models.Comment.user)).filter(
        models.Comment.parent_id == comment_id
    )
    viewer_id = current_user.id if current_user else None
    # same restrict / Hidden Words rules as the top-level list
    parent_content = (db.get(models.Post, comment.post_id) if comment.post_id
                      else db.get(models.Reel, comment.reel_id) if comment.reel_id else None)
    if parent_content is not None:
        query = _restrict_filtered(query, parent_content.user_id, viewer_id, db)
    total = query.count()
    replies = query.order_by(models.Comment.created_at.asc(), models.Comment.id.asc()).offset(offset).limit(limit).all()
    owner_id = parent_content.user_id if parent_content is not None else None
    items = [_to_comment_out(db, c, viewer_id, owner_id) for c in replies]
    return schemas.PaginatedCommentsResponse(total=total, limit=limit, offset=offset, items=items)


@router.post("/api/comments/{comment_id}/like", response_model=schemas.LikeActionResponse)
def like_comment(
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Idempotent — liking an already-liked comment just returns the existing like."""
    comment = _get_comment_or_404(db, comment_id)
    _guard_reel_comment(db, comment, current_user.id)
    existing = (
        db.query(models.Like)
        .filter(
            models.Like.user_id == current_user.id,
            models.Like.target_type == models.LikeTargetType.comment,
            models.Like.target_id == comment_id,
        )
        .first()
    )
    if existing is None:
        existing = models.Like(
            user_id=current_user.id,
            target_type=models.LikeTargetType.comment,
            target_id=comment_id,
        )
        db.add(existing)
        db.commit()
        db.refresh(existing)

    count = engagement.likes_count(db, models.LikeTargetType.comment, comment_id)
    like_out = schemas.LikeOut.model_validate(existing)
    like_out.user = schemas.UserSummaryOut.model_validate(existing.user)
    return schemas.LikeActionResponse(message="Comment liked", like=like_out, likes_count=count)


@router.delete("/api/comments/{comment_id}", response_model=schemas.MessageResponse)
def delete_comment(
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    comment = _get_comment_or_404(db, comment_id)
    if comment.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own comments"
        )

    # Replies are one level deep in this API (see get_comments), so a
    # comment's children are exactly the rows with parent_id == comment.id.
    reply_ids = [
        row[0]
        for row in db.query(models.Comment.id)
        .filter(models.Comment.parent_id == comment_id)
        .all()
    ]
    all_ids = [comment_id] + reply_ids

    db.query(models.Like).filter(
        models.Like.target_type == models.LikeTargetType.comment,
        models.Like.target_id.in_(all_ids),
    ).delete(synchronize_session=False)

    # Replies first, parent second — two statements, not one combined
    # `id IN (...)` delete. parent_id is a self-referencing FK with no
    # ON DELETE CASCADE, so on MySQL/InnoDB a single multi-row DELETE that
    # includes both a comment and its own reply can fail with a foreign key
    # constraint violation depending on row-deletion order within that
    # statement. Deleting children before the parent, as separate
    # statements, sidesteps that ordering issue entirely.
    if reply_ids:
        db.query(models.Comment).filter(models.Comment.id.in_(reply_ids)).delete(
            synchronize_session=False
        )
    db.query(models.Comment).filter(models.Comment.id == comment_id).delete(
        synchronize_session=False
    )
    db.commit()
    return schemas.MessageResponse(message="Comment deleted")


# ==========================================================================
# Likes (generic — post / reel / comment)
# ==========================================================================

@router.post(
    "/api/likes", response_model=schemas.LikeActionResponse, status_code=status.HTTP_201_CREATED
)
def like_target(
    payload: schemas.LikeCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Idempotent — liking something twice just returns the existing like, no duplicate row."""
    if not _target_exists(db, payload.target_type, payload.target_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{payload.target_type.value.capitalize()} not found",
        )

    liked_reel = None
    if payload.target_type == models.LikeTargetType.post:
        liked_reel = _get_post_or_404(db, payload.target_id)  # (a post: only its like-hiding is used below)
    elif payload.target_type == models.LikeTargetType.reel:
        liked_reel = _get_reel_or_404(db, payload.target_id)
        require_reel_viewable(db, liked_reel, current_user.id)
    elif payload.target_type == models.LikeTargetType.comment:
        _guard_reel_comment(
            db, _get_comment_or_404(db, payload.target_id), current_user.id
        )

    existing = (
        db.query(models.Like)
        .filter(
            models.Like.user_id == current_user.id,
            models.Like.target_type == payload.target_type,
            models.Like.target_id == payload.target_id,
        )
        .first()
    )
    if existing is None:
        existing = models.Like(
            user_id=current_user.id,
            target_type=payload.target_type,
            target_id=payload.target_id,
        )
        db.add(existing)
        try:
            db.commit()
        except IntegrityError:
            # Two near-simultaneous taps (e.g. a rapid double-tap-to-like)
            # both passed the check above and both tried to insert — the
            # unique constraint on (user_id, target_type, target_id) caught
            # the second one. Not an error from the client's point of view;
            # fall through to the row the other request just created.
            db.rollback()
            existing = (
                db.query(models.Like)
                .filter(
                    models.Like.user_id == current_user.id,
                    models.Like.target_type == payload.target_type,
                    models.Like.target_id == payload.target_id,
                )
                .first()
            )
        else:
            db.refresh(existing)

    count = engagement.likes_count(db, payload.target_type, payload.target_id)
    if liked_reel is not None and likes_hidden_from(liked_reel, current_user.id):
        count = None  # owner hid the like count — the liker doesn't get it back either
    like_out = schemas.LikeOut.model_validate(existing)
    like_out.user = schemas.UserSummaryOut.model_validate(existing.user)
    return schemas.LikeActionResponse(message="Liked", like=like_out, likes_count=count)


@router.delete("/api/likes/{like_id}", response_model=schemas.MessageResponse)
def unlike(
    like_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    like = db.query(models.Like).filter(models.Like.id == like_id).first()
    if like is None:
        # Already gone — unliking twice shouldn't be an error for the client.
        return schemas.MessageResponse(message="Already unliked")
    if like.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only remove your own like"
        )

    db.delete(like)
    db.commit()
    return schemas.MessageResponse(message="Unliked")


@router.delete("/api/likes", response_model=schemas.MessageResponse)
def unlike_target(
    target_type: models.LikeTargetType = Query(...),
    target_id: int = Query(..., gt=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Unlike by (target_type, target_id) instead of like_id — a post/reel/
    comment's `is_liked: true` doesn't come with its like_id attached, so a
    client showing a filled-in heart on a feed item had no id to call
    DELETE /api/likes/{like_id} with. This is the endpoint for that case;
    /api/likes/{like_id} is kept for callers that do have the id.
    """
    like = (
        db.query(models.Like)
        .filter(
            models.Like.user_id == current_user.id,
            models.Like.target_type == target_type,
            models.Like.target_id == target_id,
        )
        .first()
    )
    if like is not None:
        db.delete(like)
        db.commit()

    return schemas.MessageResponse(message="Unliked")


@router.get("/api/posts/{post_id}/likes", response_model=schemas.PaginatedLikesResponse)
def get_post_likes(
    post_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    post = _get_post_or_404(db, post_id)
    if likes_hidden_from(post, current_user.id if current_user else None):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Likes are hidden on this post"
        )
    query = (
        db.query(models.User)
        .join(models.Like, models.Like.user_id == models.User.id)
        .filter(
            models.Like.target_type == models.LikeTargetType.post,
            models.Like.target_id == post_id,
        )
        .order_by(models.Like.created_at.desc())
    )
    total = query.count()
    users = query.offset(offset).limit(limit).all()
    viewer_id = current_user.id if current_user else None

    items = []
    for user in users:
        summary = schemas.UserSummaryOut.model_validate(user)
        if viewer_id is not None and viewer_id != user.id:
            summary.is_following = (
                db.query(models.Follow)
                .filter(
                    models.Follow.follower_id == viewer_id,
                    models.Follow.following_id == user.id,
                )
                .first()
                is not None
            )
        items.append(summary)

    return schemas.PaginatedLikesResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/api/reels/{reel_id}/likes", response_model=schemas.PaginatedLikesResponse)
def get_reel_likes(
    reel_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    reel = _get_reel_or_404(db, reel_id)
    viewer_id = current_user.id if current_user else None
    require_reel_viewable(db, reel, viewer_id)
    if likes_hidden_from(reel, viewer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Likes are hidden on this reel"
        )
    query = (
        db.query(models.User)
        .join(models.Like, models.Like.user_id == models.User.id)
        .filter(
            models.Like.target_type == models.LikeTargetType.reel,
            models.Like.target_id == reel_id,
        )
        .order_by(models.Like.created_at.desc())
    )
    total = query.count()
    users = query.offset(offset).limit(limit).all()
    viewer_id = current_user.id if current_user else None
    items = []
    for user in users:
        summary = schemas.UserSummaryOut.model_validate(user)
        if viewer_id is not None and viewer_id != user.id:
            summary.is_following = db.query(models.Follow).filter(
                models.Follow.follower_id == viewer_id,
                models.Follow.following_id == user.id,
            ).first() is not None
        items.append(summary)
    return schemas.PaginatedLikesResponse(total=total, limit=limit, offset=offset, items=items)


# ==========================================================================
# UID-based Reel engagement endpoints
# ==========================================================================

def _find_reel_by_uid(db: Session, reel_uid: str) -> models.Reel | None:
    """Reel by its public `video_uid`, falling back to the numeric reel id."""
    uid = (reel_uid or "").strip()
    if not uid:
        return None
    reel = db.query(models.Reel).filter(models.Reel.video_uid == uid).first()
    if reel is None:
        reel_id = _numeric_id(uid)
        if reel_id is not None:
            reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    return reel


def _get_reel_by_uid_or_404(db: Session, reel_uid: str) -> models.Reel:
    reel = _find_reel_by_uid(db, reel_uid)
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")
    return reel


@router.post("/api/reels/uid/{reel_uid}/like",
             response_model=schemas.LikeActionResponse,
             status_code=status.HTTP_201_CREATED)
def like_reel_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)
    require_reel_viewable(db, reel, current_user.id)

    filters = (
        models.Like.user_id == current_user.id,
        models.Like.target_type == models.LikeTargetType.reel,
        models.Like.target_id == reel.id,
    )
    existing = db.query(models.Like).filter(*filters).first()

    if existing is None:
        existing = models.Like(
            user_id=current_user.id,
            target_type=models.LikeTargetType.reel,
            target_id=reel.id,
        )
        db.add(existing)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = db.query(models.Like).filter(*filters).first()
        else:
            db.refresh(existing)

    if existing is None:
        raise HTTPException(status_code=409, detail="Could not create like")

    count = engagement.likes_count(db, models.LikeTargetType.reel, reel.id)
    if likes_hidden_from(reel, current_user.id):
        count = None

    like_out = schemas.LikeOut.model_validate(existing)
    like_out.user = schemas.UserSummaryOut.model_validate(existing.user)
    return schemas.LikeActionResponse(message="Liked", like=like_out, likes_count=count)


@router.delete("/api/reels/uid/{reel_uid}/like",
               response_model=schemas.MessageResponse)
def unlike_reel_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)
    require_reel_viewable(db, reel, current_user.id)

    like = db.query(models.Like).filter(
        models.Like.user_id == current_user.id,
        models.Like.target_type == models.LikeTargetType.reel,
        models.Like.target_id == reel.id,
    ).first()

    if like is not None:
        db.delete(like)
        db.commit()

    return schemas.MessageResponse(message="Unliked")


@router.get("/api/reels/uid/{reel_uid}/likes",
            response_model=schemas.PaginatedLikesResponse)
def get_reel_likes_by_uid(
    reel_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)
    viewer_id = current_user.id if current_user else None
    require_reel_viewable(db, reel, viewer_id)

    if likes_hidden_from(reel, viewer_id):
        raise HTTPException(status_code=403, detail="Likes are hidden on this reel")

    query = (
        db.query(models.User)
        .join(models.Like, models.Like.user_id == models.User.id)
        .filter(
            models.Like.target_type == models.LikeTargetType.reel,
            models.Like.target_id == reel.id,
        )
        .order_by(models.Like.created_at.desc())
    )
    total = query.count()
    users = query.offset(offset).limit(limit).all()

    items = []
    for user in users:
        summary = schemas.UserSummaryOut.model_validate(user)
        if viewer_id is not None and viewer_id != user.id:
            summary.is_following = db.query(models.Follow).filter(
                models.Follow.follower_id == viewer_id,
                models.Follow.following_id == user.id,
            ).first() is not None
        items.append(summary)

    return schemas.PaginatedLikesResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@router.post("/api/reels/uid/{reel_uid}/comments",
             response_model=schemas.CommentOut,
             status_code=status.HTTP_201_CREATED)
async def add_reel_comment_by_uid(
    reel_uid: str,
    payload: schemas.CommentCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)

    if is_blocked(db, current_user.id, reel.user_id):
        raise HTTPException(status_code=403, detail="Not found")

    _require_author_visible_for(db, reel.user, current_user.id)
    require_reel_viewable(db, reel, current_user.id)
    require_comments_open(reel)
    _enforce_owner_comment_settings(db, reel.user_id, current_user.id)

    comment = models.Comment(
        reel_id=reel.id,
        user_id=current_user.id,
        content=payload.content,
    )
    db.add(comment)
    db.commit()
    db.refresh(comment)
    await _notify_comment_mentions(db, comment, current_user)
    return _to_comment_out(db, comment, current_user.id)


@router.delete("/api/reels/uid/{reel_uid}/comments/{comment_id}", response_model=schemas.MessageResponse)
def delete_reel_comment_by_uid(
    reel_uid: str,
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """UID twin of DELETE /api/comments/{comment_id}: same rules (own
    comments only) and same cleanup (replies and likes)."""
    reel = _get_reel_by_uid_or_404(db, reel_uid)
    comment = db.query(models.Comment).filter(models.Comment.id == comment_id).first()
    if comment is None or comment.reel_id != reel.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    return delete_comment(comment_id, db, current_user)


@router.get("/api/reels/uid/{reel_uid}/comments",
            response_model=schemas.PaginatedCommentsResponse)
def get_reel_comments_by_uid(
    reel_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)
    viewer_id = current_user.id if current_user else None

    _require_author_visible_for(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    require_comments_visible(reel, viewer_id)

    query = db.query(models.Comment).options(
        joinedload(models.Comment.user)
    ).filter(
        models.Comment.reel_id == reel.id,
        models.Comment.parent_id.is_(None),
    )
    query = _restrict_filtered(query, reel.user_id, viewer_id, db)

    total = query.count()
    comments = query.order_by(
        models.Comment.created_at.asc(), models.Comment.id.asc()
    ).offset(offset).limit(limit).all()

    items = [_to_comment_out(db, comment, viewer_id, reel.user_id) for comment in comments]
    return schemas.PaginatedCommentsResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@router.post("/api/reels/uid/{reel_uid}/comments/media",
             response_model=schemas.CommentOut,
             status_code=status.HTTP_201_CREATED)
async def add_reel_media_comment_by_uid(
    reel_uid: str,
    media: UploadFile = File(...),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_uid_or_404(db, reel_uid)

    if is_blocked(db, current_user.id, reel.user_id):
        raise HTTPException(status_code=403, detail="Not found")

    require_reel_viewable(db, reel, current_user.id)
    require_comments_open(reel)

    return await _create_media_comment(
        db, reel.user_id, None, reel.id, current_user, media, caption
    )


# ==========================================================================
# Post comments by post_uid — UID twins of /api/posts/{post_id}/comments.
# They delegate to the numeric handlers above, so the request/response
# formats, Hidden Words / Restrict filtering, owner comment settings,
# mentions and Comment-to-DM automation are identical. On top of that, the
# post author's visibility is enforced (blocked -> 404, private account you
# don't follow -> 403), matching GET /api/posts/uid/{post_uid}.
# ==========================================================================

def _uid_path():
    """A fresh Path() per endpoint (FastAPI annotates the FieldInfo it is given)."""
    return Path(..., min_length=1, max_length=64, description="Public UID of the content")


def _numeric_id(value: str) -> int | None:
    """`value` as a numeric primary key, or None. Public UIDs are uuid4
    strings (always contain '-'), so an all-digit value can never be a UID."""
    if value and value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def _find_post_by_uid(db: Session, post_uid: str) -> models.Post | None:
    """Shared post resolver for every /uid/ comment route.

    Post create/feed/detail responses carry only the numeric `id` (post_uid is
    deliberately not exposed), so clients only ever have that id. Accept the
    real `post_uid` first, then fall back to the numeric post id."""
    uid = (post_uid or "").strip()
    if not uid:
        return None
    post = db.query(models.Post).filter(models.Post.post_uid == uid).first()
    if post is None:
        post_id = _numeric_id(uid)
        if post_id is not None:
            post = db.query(models.Post).filter(models.Post.id == post_id).first()
    return post


def _get_post_by_uid_or_404(db: Session, post_uid: str) -> models.Post:
    post = _find_post_by_uid(db, post_uid)
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


def _require_post_author_visible(db: Session, post: models.Post, viewer_id: int | None) -> None:
    _require_author_visible_for(db, post.user, viewer_id)


@router.post("/api/posts/uid/{post_uid}/comments",
             response_model=schemas.CommentOut,
             status_code=status.HTTP_201_CREATED,
             tags=["comments"])
async def add_post_comment_by_uid(
    payload: schemas.CommentCreate,
    post_uid: str = _uid_path(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_by_uid_or_404(db, post_uid)
    _require_post_author_visible(db, post, current_user.id)
    return await add_comment(post.id, payload, db, current_user)


@router.get("/api/posts/uid/{post_uid}/comments",
            response_model=schemas.PaginatedCommentsResponse,
            tags=["comments"])
def get_post_comments_by_uid(
    post_uid: str = _uid_path(),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    post = _get_post_by_uid_or_404(db, post_uid)
    _require_post_author_visible(db, post, current_user.id if current_user else None)
    return get_comments(post.id, limit, offset, db, current_user)


@router.post("/api/posts/uid/{post_uid}/comments/media",
             response_model=schemas.CommentOut,
             status_code=status.HTTP_201_CREATED,
             tags=["comments"])
async def add_post_media_comment_by_uid(
    post_uid: str = _uid_path(),
    media: UploadFile = File(...),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_by_uid_or_404(db, post_uid)
    _require_post_author_visible(db, post, current_user.id)
    return await add_post_media_comment(post.id, media, caption, db, current_user)


@router.delete("/api/posts/uid/{post_uid}/comments/{comment_id}",
               response_model=schemas.MessageResponse,
               tags=["comments"])
def delete_post_comment_by_uid(
    comment_id: int = Path(..., gt=0),
    post_uid: str = _uid_path(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """UID twin of DELETE /api/comments/{comment_id}: same rules (own
    comments only) and same cleanup (replies and likes). 404 if the comment
    does not belong to this post."""
    post = _get_post_by_uid_or_404(db, post_uid)
    comment = db.query(models.Comment).filter(models.Comment.id == comment_id).first()
    if comment is None or comment.post_id != post.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")
    return delete_comment(comment_id, db, current_user)


# ==========================================================================
# Global comments — one UID-based API for Post, Reel and Video comments.
#
#   GET    /api/comments/{content_type}/uid/{content_uid}
#   POST   /api/comments/{content_type}/uid/{content_uid}
#   POST   /api/comments/{content_type}/uid/{content_uid}/media
#   DELETE /api/comments/{content_type}/uid/{content_uid}/{comment_id}
#
# content_type is post | reel | video. Each call is routed to the existing
# per-type UID handler (no logic is duplicated and no table is added), so
# every rule — visibility, comments on/off, hidden comments, owner comment
# audience, blocked commenters, Hidden Words / Restrict — is exactly what the
# per-type route applies. The item shape is the per-type one (post/reel:
# CommentOut; video: the video-comment shape) and two keys are added to every
# response: `content_type` and `content_uid`.
#
# Identifiers: post -> post_uid or the numeric post `id` (the only id post
# responses expose); reel -> video_uid or numeric reel id; video -> video_uid.
# A Reel's video_uid sent under `post` is routed to the reel handler.
# ==========================================================================

GlobalCommentContentType = Literal["post", "reel", "video"]


def _resolve_content_type(db: Session, content_type: str, content_uid: str) -> str:
    """Shared resolver for the global routes. A Reel's `video_uid` sent under
    `post` (Reels live in their own table) is routed to the reel handler, so
    the comment is stored on that Reel and the response says
    `content_type: "reel"`. Numeric ids never cross over (post 5 and reel 5
    are different rows), and an unknown UID still 404s with "Post not found"."""
    if content_type != "post" or _find_post_by_uid(db, content_uid) is not None:
        return content_type
    uid = (content_uid or "").strip()
    if uid and _numeric_id(uid) is None and db.query(models.Reel.id).filter(
        models.Reel.video_uid == uid
    ).first() is not None:
        return "reel"
    return content_type


def _with_content(result, content_type: str, content_uid: str) -> dict:
    data = jsonable_encoder(result)
    data["content_type"] = content_type
    data["content_uid"] = content_uid
    return data


@router.get("/api/comments/{content_type}/uid/{content_uid}", tags=["Global comments"])
def list_global_comments(
    content_type: GlobalCommentContentType,
    content_uid: str = _uid_path(),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Top-level comments of a post, reel or long video, paginated
    (`{total, limit, offset, items, content_type, content_uid}`)."""
    content_type = _resolve_content_type(db, content_type, content_uid)
    if content_type == "post":
        result = get_post_comments_by_uid(content_uid, limit, offset, db, current_user)
    elif content_type == "reel":
        result = get_reel_comments_by_uid(content_uid, limit, offset, db, current_user)
    else:
        from app.routers.video_engagement_routes import list_video_comments_by_uid
        result = list_video_comments_by_uid(content_uid, limit, offset, db, current_user)
    return _with_content(result, content_type, content_uid)


@router.post("/api/comments/{content_type}/uid/{content_uid}",
             status_code=status.HTTP_201_CREATED,
             tags=["Global comments"])
async def add_global_comment(
    content_type: GlobalCommentContentType,
    payload: schemas.CommentCreate,
    content_uid: str = _uid_path(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Add a text comment (`{"content": "..."}`, 1–2200 chars) to a post,
    reel or long video."""
    content_type = _resolve_content_type(db, content_type, content_uid)
    if content_type == "post":
        result = await add_post_comment_by_uid(payload, content_uid, db, current_user)
    elif content_type == "reel":
        result = await add_reel_comment_by_uid(content_uid, payload, db, current_user)
    else:
        from app.routers.video_engagement_routes import create_video_comment_by_uid
        result = await create_video_comment_by_uid(content_uid, payload, db, current_user)
    return _with_content(result, content_type, content_uid)


@router.post("/api/comments/{content_type}/uid/{content_uid}/media",
             status_code=status.HTTP_201_CREATED,
             tags=["Global comments"])
async def add_global_media_comment(
    content_type: GlobalCommentContentType,
    content_uid: str = _uid_path(),
    media: UploadFile = File(...),
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Photo/GIF comment (multipart: `media` JPEG/PNG/WebP/GIF + optional
    `caption`) on a post, reel or long video."""
    content_type = _resolve_content_type(db, content_type, content_uid)
    if content_type == "post":
        result = await add_post_media_comment_by_uid(content_uid, media, caption, db, current_user)
    elif content_type == "reel":
        result = await add_reel_media_comment_by_uid(content_uid, media, caption, db, current_user)
    else:
        from app.routers.video_engagement_routes import create_video_media_comment_by_uid
        result = await create_video_media_comment_by_uid(content_uid, media, caption, db, current_user)
    return _with_content(result, content_type, content_uid)


@router.delete("/api/comments/{content_type}/uid/{content_uid}/{comment_id}",
               tags=["Global comments"])
def delete_global_comment(
    content_type: GlobalCommentContentType,
    comment_id: int = Path(..., gt=0),
    content_uid: str = _uid_path(),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Delete a comment. Post/reel: the comment's author only (same as
    DELETE /api/comments/{comment_id}). Video: the comment's author or the
    video's owner (same as DELETE /api/videos/uid/{video_uid}/comments/{id})."""
    content_type = _resolve_content_type(db, content_type, content_uid)
    if content_type == "post":
        result = delete_post_comment_by_uid(comment_id, content_uid, db, current_user)
    elif content_type == "reel":
        result = delete_reel_comment_by_uid(content_uid, comment_id, db, current_user)
    else:
        from app.routers.video_engagement_routes import delete_video_comment_by_uid
        result = delete_video_comment_by_uid(content_uid, comment_id, db, current_user)
    return _with_content(result, content_type, content_uid)
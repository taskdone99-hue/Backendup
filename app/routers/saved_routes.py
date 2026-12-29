"""
Saved tab: bookmarking posts/reels/audio/series, filterable by category
(All / Posts / Reels / Audio / Series), plus user-created Collections for
organizing them.

Backed by models.SavedItem (a single table keyed by target_type/target_id —
see models.SavedItemType), which replaced the old posts-only SavedPost
table. POST/DELETE /api/posts/:id/save and /api/reels/:id/save also write
to this same table (see content_routes._save_target/_unsave_target), so
everything stays in sync regardless of which endpoint was used to save.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.services.long_video_visibility import can_view_video, visible_videos_clause
from app.auth import get_current_user
from app.services.video_settings_service import require_reel_viewable, viewer_can_view

router = APIRouter(prefix="/api/saved", tags=["saved"])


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


def _get_audio_or_404(db: Session, audio_id: int) -> models.Audio:
    audio = db.query(models.Audio).filter(models.Audio.id == audio_id).first()
    if audio is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    return audio


def _get_series_or_404(db: Session, series_id: int) -> models.Series:
    series = db.query(models.Series).filter(models.Series.id == series_id).first()
    if series is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Series not found")
    return series


def _target_exists(db: Session, target_type: models.SavedItemType, target_id: int) -> bool:
    model = {
        models.SavedItemType.post: models.Post,
        models.SavedItemType.reel: models.Reel,
        models.SavedItemType.audio: models.Audio,
        models.SavedItemType.series: models.Series,
        models.SavedItemType.video: models.Video,
    }[target_type]
    return db.query(model.id).filter(model.id == target_id).first() is not None


# ---- Long videos: stored in the existing video_saved_items table ----

def _saved_video_visibility_clause(viewer_id: int):
    """A saved long video stays listed while the viewer may still open it:
    their own video, or a PUBLISHED public one (same rule as GET
    /api/videos/saved and the video detail APIs)."""
    return visible_videos_clause(viewer_id)  # also hides videos still waiting for their schedule


def _video_id_for_uid(db: Session, video_uid: str) -> int:
    """Long videos are addressed by video_uid; the numeric id stays internal."""
    row = db.query(models.Video.id).filter(models.Video.video_uid == video_uid).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    return row[0]


def _save_video(db: Session, video_id: int, viewer: models.User) -> None:
    video = db.query(models.Video).filter(models.Video.id == video_id).first()
    if not can_view_video(video, viewer.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    exists = db.query(models.VideoSavedItem.id).filter_by(video_id=video_id, user_id=viewer.id).first()
    if exists is None:
        db.add(models.VideoSavedItem(video_id=video_id, user_id=viewer.id))
        db.commit()


def _unsave_video(db: Session, video_id: int, viewer: models.User) -> None:
    row = db.query(models.VideoSavedItem).filter_by(video_id=video_id, user_id=viewer.id).first()
    if row is not None:
        db.delete(row)
        db.commit()


# ---- Uniform preview cards (thumbnail / media URL / creator) ----

def _creator_out(db: Session, user: models.User | None, viewer_id: int) -> schemas.SavedCreatorOut | None:
    if user is None:
        return None
    following = False
    if user.id != viewer_id:
        following = db.query(models.Follow.id).filter_by(
            follower_id=viewer_id, following_id=user.id
        ).first() is not None
    return schemas.SavedCreatorOut(
        id=user.id, username=user.username, full_name=user.full_name,
        avatar_url=user.avatar_url, is_following=following,
    )


def _media_type_str(value) -> str | None:
    if value is None:
        return None
    return getattr(value, "value", value)


def _post_preview(db: Session, post: models.Post, viewer_id: int) -> schemas.SavedPreviewOut:
    items = list(post.media_items or [])
    first = items[0] if items else None
    media_url = first.media_url if first else post.media_url
    media_type = _media_type_str(first.media_type if first else post.media_type)
    if media_type == "video":
        # Never hand a video file to an <img>: use the stored still, if any.
        thumbnail = first.thumbnail_url if first else None
    else:
        thumbnail = media_url
    return schemas.SavedPreviewOut(
        content_type="post", id=post.id, caption=post.caption,
        media_url=media_url, media_type=media_type, thumbnail_url=thumbnail,
        media_count=max(len(items), 1), created_at=post.created_at,
        creator=_creator_out(db, post.user, viewer_id),
    )


def _reel_preview(db: Session, reel: models.Reel, viewer_id: int) -> schemas.SavedPreviewOut:
    return schemas.SavedPreviewOut(
        content_type="reel", id=reel.id, uid=reel.video_uid, title=reel.title,
        caption=reel.caption, media_url=reel.video_url, media_type="video",
        thumbnail_url=reel.thumbnail_url, duration_seconds=reel.duration_seconds,
        created_at=reel.created_at, creator=_creator_out(db, reel.user, viewer_id),
    )


def _video_preview(db: Session, video: models.Video, viewer_id: int) -> schemas.SavedPreviewOut:
    return schemas.SavedPreviewOut(
        content_type="video", uid=video.video_uid, title=video.title,
        caption=video.description, media_url=video.video_url, media_type="video",
        thumbnail_url=video.thumbnail_url, duration_seconds=video.duration_seconds,
        width=video.width, height=video.height, created_at=video.created_at,
        creator=_creator_out(db, video.user, viewer_id),
    )


def _to_saved_video_out(
    db: Session, saved: models.VideoSavedItem, viewer_id: int
) -> schemas.SavedItemOut | None:
    from app.routers.chat_routes import _video_visible_to
    from app.routers.long_video_routes import _out as _video_out

    video = db.query(models.Video).filter(models.Video.id == saved.video_id).first()
    if video is None or not _video_visible_to(db, video, viewer_id):
        return None
    detail = _video_out(video, db, viewer_id)
    detail["user"] = schemas.UserSummaryOut.model_validate(video.user).model_dump()
    return schemas.SavedItemOut(
        type=models.SavedItemType.video, saved_at=saved.created_at,
        video=detail, preview=_video_preview(db, video, viewer_id),
    )


def _to_series_out(db: Session, series: models.Series) -> schemas.SeriesOut:
    out = schemas.SeriesOut.model_validate(series)
    out.reels_count = (
        db.query(models.SeriesReel).filter(models.SeriesReel.series_id == series.id).count()
    )
    return out


def _to_saved_item_out(
    db: Session, item: models.SavedItem, viewer_id: int
) -> schemas.SavedItemOut | None:
    """None if the underlying post/reel/etc has since been deleted (an
    orphaned SavedItem row) — caller filters those out."""
    # Imported here (not at module scope) to avoid a circular import with
    # content_routes, which itself imports from this module's siblings.
    from app.routers.content_routes import _to_post_detail, _to_reel_detail

    out = schemas.SavedItemOut(type=item.target_type, saved_at=item.created_at)

    if item.target_type == models.SavedItemType.post:
        post = db.query(models.Post).filter(models.Post.id == item.target_id).first()
        if post is None:
            return None
        out.post = _to_post_detail(db, post, viewer_id)
        out.preview = _post_preview(db, post, viewer_id)
    elif item.target_type == models.SavedItemType.reel:
        reel = db.query(models.Reel).filter(models.Reel.id == item.target_id).first()
        # A saved reel the owner has since made private / members-only (or
        # that is still waiting on its schedule) drops out of the saved list.
        if reel is None or not viewer_can_view(db, reel, viewer_id):
            return None
        out.reel = _to_reel_detail(db, reel, viewer_id)
        out.preview = _reel_preview(db, reel, viewer_id)
    elif item.target_type == models.SavedItemType.audio:
        audio = db.query(models.Audio).filter(models.Audio.id == item.target_id).first()
        if audio is None:
            return None
        out.audio = schemas.AudioOut.model_validate(audio)
    elif item.target_type == models.SavedItemType.series:
        series = db.query(models.Series).filter(models.Series.id == item.target_id).first()
        if series is None:
            return None
        out.series = _to_series_out(db, series)

    return out


# ---- Save / unsave any target type ----

@router.post("", response_model=schemas.MessageResponse, status_code=status.HTTP_201_CREATED)
def save_item(
    payload: schemas.SaveItemRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if payload.target_type == models.SavedItemType.video:
        _save_video(db, _video_id_for_uid(db, payload.target_uid), current_user)
        return schemas.MessageResponse(message="Video saved")
    if not _target_exists(db, payload.target_type, payload.target_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{payload.target_type.value.capitalize()} not found",
        )
    if payload.target_type == models.SavedItemType.reel:
        require_reel_viewable(db, _get_reel_or_404(db, payload.target_id), current_user.id)

    existing = (
        db.query(models.SavedItem)
        .filter(
            models.SavedItem.user_id == current_user.id,
            models.SavedItem.target_type == payload.target_type,
            models.SavedItem.target_id == payload.target_id,
        )
        .first()
    )
    if existing is None:
        db.add(
            models.SavedItem(
                user_id=current_user.id,
                target_type=payload.target_type,
                target_id=payload.target_id,
            )
        )
        db.commit()

    return schemas.MessageResponse(message=f"{payload.target_type.value.capitalize()} saved")


@router.delete("", response_model=schemas.MessageResponse)
def remove_saved_item(
    target_type: models.SavedItemType = Query(...),
    target_id: int | None = Query(None, gt=0, description="posts / reels / audio / series"),
    target_uid: str | None = Query(None, min_length=1, max_length=36, description="long videos: video_uid"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if target_type == models.SavedItemType.video:
        if target_id is not None or target_uid is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="videos are unsaved by target_uid (their video_uid), not target_id")
        _unsave_video(db, _video_id_for_uid(db, target_uid), current_user)
        return schemas.MessageResponse(message="Video unsaved")
    if target_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="target_id is required")
    existing = (
        db.query(models.SavedItem)
        .filter(
            models.SavedItem.user_id == current_user.id,
            models.SavedItem.target_type == target_type,
            models.SavedItem.target_id == target_id,
        )
        .first()
    )
    if existing is not None:
        db.delete(existing)
        db.commit()

    return schemas.MessageResponse(message=f"{target_type.value.capitalize()} unsaved")


# NOTE: /collections must be registered before nothing conflicts here since
# this router has no other "/{...}" catch-all — but keep collections routes
# grouped below for clarity regardless.

_CATEGORY_ALIASES = {
    "all": "all",
    "posts": "posts", "post": "posts",
    "reels": "reels", "reel": "reels",
    "videos": "videos", "video": "videos",
    "audio": "audio",
    "series": "series",
}
_SAVED_ITEM_CATEGORY = {
    "posts": models.SavedItemType.post,
    "reels": models.SavedItemType.reel,
    "audio": models.SavedItemType.audio,
    "series": models.SavedItemType.series,
}


@router.get("", response_model=schemas.PaginatedSavedResponse)
def get_saved_items(
    category: str = Query(
        "all",
        pattern="^(all|posts?|reels?|videos?|audio|series)$",
        description="all | posts | reels | videos | audio | series (singular also accepted)",
    ),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The Saved tab. `category=all` (default) mixes every saved type —
    posts, reels, long videos, audio, series — newest-saved first; pass a
    category to filter to just one. Long videos come from the existing
    video_saved_items table (POST /api/videos/{id}/save), merged into the
    same ordering in SQL so limit/offset paginate correctly across both.
    Post/reel/video rows carry a uniform `preview` (thumbnail, media URL,
    creator). Collections are a separate view — see GET /collections."""
    category = _CATEGORY_ALIASES[category]

    saved_q = select(
        literal("item").label("src"),
        models.SavedItem.id.label("row_id"),
        models.SavedItem.created_at.label("saved_at"),
    ).where(models.SavedItem.user_id == current_user.id)
    if category in _SAVED_ITEM_CATEGORY:
        saved_q = saved_q.where(models.SavedItem.target_type == _SAVED_ITEM_CATEGORY[category])

    video_q = (
        select(
            literal("video").label("src"),
            models.VideoSavedItem.id.label("row_id"),
            models.VideoSavedItem.created_at.label("saved_at"),
        )
        .join(models.Video, models.Video.id == models.VideoSavedItem.video_id)
        .where(
            models.VideoSavedItem.user_id == current_user.id,
            _saved_video_visibility_clause(current_user.id),
        )
    )

    if category == "all":
        combined = union_all(saved_q, video_q).subquery()
    elif category == "videos":
        combined = video_q.subquery()
    else:
        combined = saved_q.subquery()

    total = db.execute(select(func.count()).select_from(combined)).scalar_one()
    page = db.execute(
        select(combined.c.src, combined.c.row_id)
        .order_by(combined.c.saved_at.desc(), combined.c.row_id.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    item_ids = [r.row_id for r in page if r.src == "item"]
    video_ids = [r.row_id for r in page if r.src == "video"]
    saved_items = {
        r.id: r for r in db.query(models.SavedItem).filter(models.SavedItem.id.in_(item_ids)).all()
    } if item_ids else {}
    saved_videos = {
        r.id: r
        for r in db.query(models.VideoSavedItem).filter(models.VideoSavedItem.id.in_(video_ids)).all()
    } if video_ids else {}

    items = []
    for r in page:
        if r.src == "item":
            row = saved_items.get(r.row_id)
            out = _to_saved_item_out(db, row, current_user.id) if row else None
        else:
            row = saved_videos.get(r.row_id)
            out = _to_saved_video_out(db, row, current_user.id) if row else None
        if out is not None:
            items.append(out)

    return schemas.PaginatedSavedResponse(
        total=total, limit=limit, offset=offset, items=items,
        category=category, has_more=offset + len(page) < total,
    )


# ---- Collections ----

@router.get("/collections", response_model=schemas.SavedCollectionsResponse)
def get_collections(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collections = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.user_id == current_user.id)
        .order_by(models.SavedCollection.created_at.desc())
        .all()
    )
    items = []
    for c in collections:
        out = schemas.SavedCollectionOut.model_validate(c)
        out.items_count = (
            db.query(models.SavedCollectionItem)
            .filter(models.SavedCollectionItem.collection_id == c.id)
            .count()
        )
        items.append(out)
    return schemas.SavedCollectionsResponse(items=items)


@router.post(
    "/collections", response_model=schemas.SavedCollectionOut, status_code=status.HTTP_201_CREATED
)
def create_collection(
    payload: schemas.SavedCollectionCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = models.SavedCollection(
        user_id=current_user.id, name=payload.name, cover_url=payload.cover_url
    )
    db.add(collection)
    db.commit()
    db.refresh(collection)
    out = schemas.SavedCollectionOut.model_validate(collection)
    out.items_count = 0
    return out


@router.delete("/collections/{collection_id}", response_model=schemas.MessageResponse)
def delete_collection(
    collection_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.id == collection_id)
        .first()
    )
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    if collection.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own collections"
        )
    db.delete(collection)  # cascades saved_collection_items
    db.commit()
    return schemas.MessageResponse(message="Collection deleted")


@router.get("/collections/{collection_id}", response_model=schemas.PaginatedSavedResponse)
def get_collection_items(
    collection_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.id == collection_id)
        .first()
    )
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    if collection.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only view your own collections"
        )

    query = (
        db.query(models.SavedItem)
        .join(
            models.SavedCollectionItem,
            models.SavedCollectionItem.saved_item_id == models.SavedItem.id,
        )
        .filter(models.SavedCollectionItem.collection_id == collection_id)
    )
    total = query.count()
    rows = (
        query.order_by(models.SavedCollectionItem.added_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = []
    for row in rows:
        out = _to_saved_item_out(db, row, current_user.id)
        if out is not None:
            items.append(out)

    return schemas.PaginatedSavedResponse(total=total, limit=limit, offset=offset, items=items)


@router.post("/collections/{collection_id}/items", response_model=schemas.MessageResponse)
def add_to_collection(
    collection_id: int,
    payload: schemas.AddToCollectionRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Adds a target to a collection, saving it first if it wasn't already."""
    collection = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.id == collection_id)
        .first()
    )
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    if collection.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only edit your own collections"
        )
    if payload.target_type == models.SavedItemType.video:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Long videos can't be added to collections yet",
        )
    if not _target_exists(db, payload.target_type, payload.target_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{payload.target_type.value.capitalize()} not found",
        )

    saved_item = (
        db.query(models.SavedItem)
        .filter(
            models.SavedItem.user_id == current_user.id,
            models.SavedItem.target_type == payload.target_type,
            models.SavedItem.target_id == payload.target_id,
        )
        .first()
    )
    if saved_item is None:
        saved_item = models.SavedItem(
            user_id=current_user.id,
            target_type=payload.target_type,
            target_id=payload.target_id,
        )
        db.add(saved_item)
        db.flush()

    existing_link = (
        db.query(models.SavedCollectionItem)
        .filter(
            models.SavedCollectionItem.collection_id == collection_id,
            models.SavedCollectionItem.saved_item_id == saved_item.id,
        )
        .first()
    )
    if existing_link is None:
        db.add(
            models.SavedCollectionItem(collection_id=collection_id, saved_item_id=saved_item.id)
        )
    db.commit()
    return schemas.MessageResponse(message="Added to collection")


@router.delete(
    "/collections/{collection_id}/items/{saved_item_id}", response_model=schemas.MessageResponse
)
def remove_from_collection(
    collection_id: int,
    saved_item_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.id == collection_id)
        .first()
    )
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    if collection.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only edit your own collections"
        )

    link = (
        db.query(models.SavedCollectionItem)
        .filter(
            models.SavedCollectionItem.collection_id == collection_id,
            models.SavedCollectionItem.saved_item_id == saved_item_id,
        )
        .first()
    )
    if link is not None:
        db.delete(link)
        db.commit()
    return schemas.MessageResponse(message="Removed from collection")

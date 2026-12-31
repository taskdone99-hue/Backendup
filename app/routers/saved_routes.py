"""
Saved tab: bookmarking posts/reels/audio/series, filterable by category
(All / Posts / Reels / Audio / Series), plus user-created Collections for
organizing them.

Every item is named by `target_type` + `target_id`: a reel's / video's UID,
a post's (audio's, series') numeric id. GET /api/saved is the default "All
Saved" collection: whatever is saved shows there, in a collection or not.

Backed by models.SavedItem (a single table keyed by target_type/target_id —
see models.SavedItemType), which replaced the old posts-only SavedPost
table. Long videos keep their bookmark in video_saved_items; one that is in a
collection also has a SavedItem row for the collection to point at. POST/DELETE /api/posts/:id/save and /api/reels/:id/save also write
to this same table (see content_routes._save_target/_unsave_target), so
everything stays in sync regardless of which endpoint was used to save.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, exists, func, literal, or_, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.services import engagement, notification_events
from app.services.long_video_visibility import visible_videos_clause
from app.auth import get_current_user
from app.services.video_settings_service import require_reel_viewable, viewer_can_view, visible_reels_clause

router = APIRouter(prefix="/api/saved", tags=["saved"])

_MODELS = {
    models.SavedItemType.post: models.Post,
    models.SavedItemType.reel: models.Reel,
    models.SavedItemType.video: models.Video,
    models.SavedItemType.audio: models.Audio,
    models.SavedItemType.series: models.Series,
}


# ---- One saved target: find it, save it, unsave it ----

def _target_id_or_404(db: Session, target_type: models.SavedItemType, target_id: int | str) -> int:
    """Numeric id of the target. 422 wrong kind of id, 404 no such item."""
    numeric_id = engagement.resolve_public_id(db, target_type, target_id)
    model = _MODELS[target_type]
    if db.query(model.id).filter(model.id == numeric_id).first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"{target_type.value.capitalize()} not found")
    return numeric_id


def _require_openable(db: Session, target_type: models.SavedItemType, numeric_id: int, viewer_id: int) -> None:
    """You can only save what you could open: blocked either way 404, private
    account not followed 403 (a long video: 404), unpublished 404."""
    from app.routers.chat_routes import _video_visible_to
    from app.routers.content_routes import _require_author_visible

    if target_type not in (models.SavedItemType.post, models.SavedItemType.reel, models.SavedItemType.video):
        return
    row = db.get(_MODELS[target_type], numeric_id)
    if target_type == models.SavedItemType.video:
        if not _video_visible_to(db, row, viewer_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
        return
    _require_author_visible(db, row.user, viewer_id)
    if target_type == models.SavedItemType.reel:
        require_reel_viewable(db, row, viewer_id)


def _get_or_create(db: Session, model, **key):
    """The row with this unique key. Two identical requests at the same
    moment keep one row."""
    row = db.query(model).filter_by(**key).first()
    if row is None:
        db.add(model(**key))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        row = db.query(model).filter_by(**key).first()
    return row


def _save(db: Session, user_id: int, target_type: models.SavedItemType, numeric_id: int) -> None:
    if target_type == models.SavedItemType.video:
        model, key = models.VideoSavedItem, {"video_id": numeric_id, "user_id": user_id}
    else:
        model, key = models.SavedItem, {"user_id": user_id, "target_type": target_type, "target_id": numeric_id}
    is_new = db.query(model.id).filter_by(**key).first() is None
    _get_or_create(db, model, **key)
    if is_new:
        notification_events.saved(db, target_type.value, numeric_id, db.get(models.User, user_id))


def _unsave(db: Session, user_id: int, target_type: models.SavedItemType, numeric_id: int) -> None:
    """Out of "All Saved" and of every collection; the original is untouched."""
    if target_type == models.SavedItemType.video:
        db.query(models.VideoSavedItem).filter_by(video_id=numeric_id, user_id=user_id).delete(
            synchronize_session=False)
    engagement.drop_saved_rows(db, target_type, numeric_id, user_id)
    db.commit()


def _own_collection_or_error(db: Session, collection_id: int, user_id: int, action: str) -> models.SavedCollection:
    collection = db.query(models.SavedCollection).filter(models.SavedCollection.id == collection_id).first()
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    if collection.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail=f"You can only {action} your own collections")
    return collection


# ---- What a saved list may show ----

def _live_video_clause(db: Session, viewer_id: int):
    """Same rule as opening the video (needs models.User joined as its owner)."""
    from app.routers.content_routes import _visible_authors_clause
    return and_(visible_videos_clause(viewer_id), _visible_authors_clause(db, viewer_id))


def _live_items_clause(db: Session, viewer_id: int):
    """SavedItem rows whose original still exists and can still be opened, so
    a deleted (or since hidden) one is in neither the list nor its total."""
    from app.routers.content_routes import _visible_authors_clause

    kind, target = models.SavedItem.target_type, models.SavedItem.target_id
    T = models.SavedItemType

    def found(model, *rules):
        query = select(model.id).where(model.id == target)
        if rules:
            query = query.join(models.User, models.User.id == model.user_id).where(*rules)
        return exists(query.correlate(models.SavedItem))

    authors = _visible_authors_clause(db, viewer_id)
    return or_(
        and_(kind == T.post, found(models.Post, authors)),
        and_(kind == T.reel, found(models.Reel, authors, visible_reels_clause(db, viewer_id))),
        and_(kind == T.video, found(models.Video, _live_video_clause(db, viewer_id))),
        and_(kind == T.audio, found(models.Audio)),
        and_(kind == T.series, found(models.Series)),
    )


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
        content_type="reel", uid=reel.video_uid, title=reel.title,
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
    db: Session, video_id: int, saved_at, viewer_id: int
) -> schemas.SavedItemOut | None:
    from app.routers.chat_routes import _video_visible_to
    from app.routers.long_video_routes import _out as _video_out

    video = db.get(models.Video, video_id)
    if video is None or not _video_visible_to(db, video, viewer_id):
        return None
    detail = _video_out(video, db, viewer_id)
    detail["user"] = schemas.UserSummaryOut.model_validate(video.user).model_dump()
    return schemas.SavedItemOut(
        type=models.SavedItemType.video, saved_at=saved_at,
        target_type=models.SavedItemType.video, target_id=video.video_uid,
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
    from app.routers.content_routes import _to_post_detail, to_reel_feed_item

    if item.target_type == models.SavedItemType.video:
        return _to_saved_video_out(db, item.target_id, item.created_at, viewer_id)

    out = schemas.SavedItemOut(type=item.target_type, saved_at=item.created_at,
                               target_type=item.target_type, target_id=item.target_id)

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
        out.target_id = reel.video_uid
        out.reel = to_reel_feed_item(db, reel, viewer_id)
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
    """Save to "All Saved" (no collection chosen). Saving twice is fine."""
    numeric_id = _target_id_or_404(db, payload.target_type, payload.target_id)
    _require_openable(db, payload.target_type, numeric_id, current_user.id)
    _save(db, current_user.id, payload.target_type, numeric_id)
    return schemas.MessageResponse(message=f"{payload.target_type.value.capitalize()} saved")


@router.delete("", response_model=schemas.MessageResponse)
def remove_saved_item(
    target_type: models.SavedItemType = Query(...),
    target_id: str | None = Query(None, description="Reel / video: its UID. Post / audio / series: numeric id."),
    target_uid: str | None = Query(None, include_in_schema=False, description="Old name of target_id for a video"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Unsave: out of "All Saved" and every collection. The post / reel /
    video itself is not touched."""
    numeric_id = _target_id_or_404(db, target_type, _query_target_id(target_id, target_uid))
    _unsave(db, current_user.id, target_type, numeric_id)
    return schemas.MessageResponse(message=f"{target_type.value.capitalize()} unsaved")


def _query_target_id(target_id: str | None, target_uid: str | None = None) -> str:
    given = {v for v in (target_id, target_uid) if v is not None}
    if len(given) != 1:
        raise HTTPException(status_code=422, detail="Send one target_id" if given else "target_id is required")
    return given.pop()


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
    """The default "All Saved" collection. `category=all` (default) mixes every saved type —
    posts, reels, long videos, audio, series — newest-saved first; pass a
    category to filter to just one. Long videos come from the existing
    video_saved_items table (POST /api/videos/uid/{video_uid}/save), merged into the
    same ordering in SQL so limit/offset paginate correctly across both.
    Post/reel/video rows carry a uniform `preview` (thumbnail, media URL,
    creator). Collections are a separate view — see GET /collections."""
    category = _CATEGORY_ALIASES[category]

    # A video's SavedItem row only exists for collections: videos are listed
    # from video_saved_items below, so it is left out here.
    saved_q = select(
        literal("item").label("src"),
        models.SavedItem.id.label("row_id"),
        models.SavedItem.created_at.label("saved_at"),
    ).where(
        models.SavedItem.user_id == current_user.id,
        models.SavedItem.target_type != models.SavedItemType.video,
        _live_items_clause(db, current_user.id),
    )
    if category in _SAVED_ITEM_CATEGORY:
        saved_q = saved_q.where(models.SavedItem.target_type == _SAVED_ITEM_CATEGORY[category])

    video_q = (
        select(
            literal("video").label("src"),
            models.VideoSavedItem.id.label("row_id"),
            models.VideoSavedItem.created_at.label("saved_at"),
        )
        .join(models.Video, models.Video.id == models.VideoSavedItem.video_id)
        .join(models.User, models.User.id == models.Video.user_id)
        .where(
            models.VideoSavedItem.user_id == current_user.id,
            _live_video_clause(db, current_user.id),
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
            out = _to_saved_video_out(db, row.video_id, row.created_at, current_user.id) if row else None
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
    """Your collections, newest first, plus `all_saved`: the default one that
    holds everything you saved (GET /api/saved)."""
    collections = (
        db.query(models.SavedCollection)
        .filter(models.SavedCollection.user_id == current_user.id)
        .order_by(models.SavedCollection.created_at.desc())
        .all()
    )
    counts = dict(
        _collection_items_query(db, current_user.id)
        .with_entities(models.SavedCollectionItem.collection_id, func.count(models.SavedCollectionItem.id))
        .filter(models.SavedCollectionItem.collection_id.in_([c.id for c in collections]))
        .group_by(models.SavedCollectionItem.collection_id)
        .all()
    ) if collections else {}
    items = []
    for c in collections:
        out = schemas.SavedCollectionOut.model_validate(c)
        out.items_count = counts.get(c.id, 0)
        items.append(out)
    total = get_saved_items(category="all", limit=1, offset=0, db=db, current_user=current_user).total
    return schemas.SavedCollectionsResponse(all_saved=schemas.AllSavedOut(items_count=total), items=items)


def _collection_items_query(db: Session, viewer_id: int):
    """Saved items that are in collections, without deleted originals."""
    return (
        db.query(models.SavedItem)
        .join(models.SavedCollectionItem, models.SavedCollectionItem.saved_item_id == models.SavedItem.id)
        .filter(_live_items_clause(db, viewer_id))
    )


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


@router.patch("/collections/{collection_id}", response_model=schemas.SavedCollectionOut)
def update_collection(
    collection_id: int,
    payload: schemas.SavedCollectionUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Rename your collection and / or change its cover. Its items stay."""
    collection = _own_collection_or_error(db, collection_id, current_user.id, "edit")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(collection, field, value)
    db.commit()
    db.refresh(collection)
    return _collection_out(db, collection)


def _collection_out(db: Session, collection: models.SavedCollection) -> schemas.SavedCollectionOut:
    out = schemas.SavedCollectionOut.model_validate(collection)
    out.items_count = _collection_items_query(db, collection.user_id).filter(
        models.SavedCollectionItem.collection_id == collection.id).count()
    return out


@router.delete("/collections/{collection_id}", response_model=schemas.MessageResponse)
def delete_collection(
    collection_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = _own_collection_or_error(db, collection_id, current_user.id, "delete")
    db.delete(collection)  # cascades saved_collection_items
    db.commit()
    return schemas.MessageResponse(message="Collection deleted")


@router.get("/collections/{collection_id}", response_model=schemas.SavedCollectionItemsResponse)
def get_collection_items(
    collection_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    collection = _own_collection_or_error(db, collection_id, current_user.id, "view")

    query = _collection_items_query(db, current_user.id).filter(
        models.SavedCollectionItem.collection_id == collection_id
    )
    total = query.count()
    rows = (
        query.order_by(models.SavedCollectionItem.added_at.desc(), models.SavedCollectionItem.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = []
    for row in rows:
        out = _to_saved_item_out(db, row, current_user.id)
        if out is not None:
            items.append(out)

    return schemas.SavedCollectionItemsResponse(
        total=total, limit=limit, offset=offset, items=items, has_more=offset + len(rows) < total,
        collection=_collection_out(db, collection),
    )


@router.post("/collections/{collection_id}/items", response_model=schemas.MessageResponse)
def add_to_collection(
    collection_id: int,
    payload: schemas.AddToCollectionRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Add a reel / video (UID) or post (numeric id) to your collection; it is
    saved first if it wasn't. Adding it twice is fine: one entry stays. The
    same item can be in several collections."""
    _own_collection_or_error(db, collection_id, current_user.id, "edit")
    numeric_id = _target_id_or_404(db, payload.target_type, payload.target_id)
    _require_openable(db, payload.target_type, numeric_id, current_user.id)

    _save(db, current_user.id, payload.target_type, numeric_id)
    saved_item = _get_or_create(db, models.SavedItem, user_id=current_user.id,
                                target_type=payload.target_type, target_id=numeric_id)
    _get_or_create(db, models.SavedCollectionItem, collection_id=collection_id, saved_item_id=saved_item.id)
    return schemas.MessageResponse(message="Added to collection")


@router.delete("/collections/{collection_id}/items", response_model=schemas.MessageResponse)
def remove_target_from_collection(
    collection_id: int,
    target_type: models.SavedItemType = Query(...),
    target_id: str = Query(..., description="Reel / video: its UID. Post / audio / series: numeric id."),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Take an item out of this collection only: it stays in "All Saved" and
    in your other collections, and the original is not touched."""
    _own_collection_or_error(db, collection_id, current_user.id, "edit")
    numeric_id = _target_id_or_404(db, target_type, target_id)
    saved_item = db.query(models.SavedItem).filter_by(
        user_id=current_user.id, target_type=target_type, target_id=numeric_id).first()
    if saved_item is not None:
        return remove_from_collection(collection_id, saved_item.id, db, current_user)
    return schemas.MessageResponse(message="Removed from collection")


@router.delete(
    "/collections/{collection_id}/items/{saved_item_id}", response_model=schemas.MessageResponse
)
def remove_from_collection(
    collection_id: int,
    saved_item_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _own_collection_or_error(db, collection_id, current_user.id, "edit")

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

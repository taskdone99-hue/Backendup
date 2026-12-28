"""Independent long-form Videos API. Videos are stored in the `videos` table,
not in `reels`; Reel endpoints and engagement remain separate.
"""
from pathlib import Path
from typing import Literal
import mimetypes
import json
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models
from app.services.long_video_visibility import can_view_video, is_schedule_pending, visible_videos_clause
from app.auth import get_current_user
from app.database import get_db
from app.services.media_service import (
    STATIC_ROOT, _local_path_from_url, delete_media_file,
    generate_video_thumbnail, get_video_metadata, save_upload_file,
)
from types import SimpleNamespace
from app.services.engagement import shares_count
from app.routers.media_job_routes import accepted_upload_response
from app.services import (
    clip_service,
    content_audio_service,
    editor_filters,
    editor_state_service,
    media_jobs,
    remix_rules,
    tag_service,
    video_render_service,
)

router = APIRouter(prefix="/api/videos", tags=["long-form videos"])
VIDEO_MAX_SECONDS = 420
VIDEO_MAX_BYTES = 500 * 1024 * 1024
# Fields whose change re-renders a published video (video_render_service).
RENDER_FIELDS = {"editor_state", "audio_id", "filter_id", "playback_speed", "audio_start_seconds"}


class VideoCreate(BaseModel):
    video_url: str = Field(..., min_length=1, max_length=500)
    thumbnail_url: str | None = Field(default=None, max_length=500)
    title: str = Field(..., min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=5000)
    visibility: Literal["public", "private"] = "public"
    allow_comments: bool = True
    allow_sharing: bool = True
    location: str | None = Field(default=None, max_length=150)
    category: str | None = Field(default=None, max_length=80)
    tags: list[str] = Field(default_factory=list, max_length=30)
    editor_state: dict | None = None
    audio_id: int | None = Field(default=None, gt=0)
    recording_duration_seconds: float | None = Field(default=None, ge=0, le=3600)
    timer_duration_seconds: float | None = Field(default=None, ge=0, le=60)
    filter_id: int | str | None = Field(default=None, description="Numeric id from GET /api/filters (editor_filters)")
    playback_speed: float | None = Field(default=None, gt=0, le=4)
    audio_start_seconds: float | None = Field(default=None, ge=0)
    tag_user_ids: list[int] = Field(default_factory=list)
    source: str | None = Field(default=None, max_length=30)
    location_id: int | None = Field(default=None, gt=0)
    location_name: str | None = Field(default=None, max_length=150)
    location_coordinates: dict | None = None

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("title is required")
        return value

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip().lstrip("#") for v in values if v.strip()))


class VideoUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=5000)
    visibility: Literal["public", "private"] | None = None
    allow_comments: bool | None = None
    allow_sharing: bool | None = None
    location: str | None = Field(default=None, max_length=150)
    category: str | None = Field(default=None, max_length=80)
    tags: list[str] | None = Field(default=None, max_length=30)
    editor_state: dict | None = None
    audio_id: int | None = Field(default=None, gt=0)
    recording_duration_seconds: float | None = Field(default=None, ge=0, le=3600)
    timer_duration_seconds: float | None = Field(default=None, ge=0, le=60)
    filter_id: int | str | None = Field(default=None, description="Numeric id from GET /api/filters (editor_filters)")
    playback_speed: float | None = Field(default=None, gt=0, le=4)
    audio_start_seconds: float | None = Field(default=None, ge=0)
    tag_user_ids: list[int] | None = None
    source: str | None = Field(default=None, max_length=30)
    location_id: int | None = Field(default=None, gt=0)
    location_name: str | None = Field(default=None, max_length=150)
    location_coordinates: dict | None = None

    @field_validator("title")
    @classmethod
    def clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("title cannot be blank")
        return value

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        return list(dict.fromkeys(v.strip().lstrip("#") for v in values if v.strip()))


def _validate_video_asset(url: str) -> tuple[Path, dict]:
    path = _local_path_from_url(url)
    if path is None:
        raise HTTPException(status_code=400, detail="video_url must reference an uploaded local video")
    try:
        path.resolve().relative_to((STATIC_ROOT / "videos").resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="video_url must reference the videos upload folder")
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=400, detail="Uploaded video file was not found")
    metadata = get_video_metadata(url)
    if metadata is None:
        raise HTTPException(status_code=400, detail="Could not read video metadata; ensure ffprobe is installed")
    duration = metadata["duration_seconds"]
    if duration > VIDEO_MAX_SECONDS:
        raise HTTPException(status_code=400, detail="Videos must be no longer than 420 seconds (7 minutes)")
    if metadata["width"] <= metadata["height"]:
        raise HTTPException(status_code=400, detail="Videos must be horizontal (width must be greater than height)")
    return path, metadata


def _visible_comments_count(db: Session, row: models.Video, viewer_id: int | None) -> int:
    """Comments + replies the viewer can see (Hidden Words / Restrict), the
    same rule as GET /api/videos/uid/{video_uid}/comments."""
    from app.services.privacy_service import filter_visible_comments
    q = db.query(models.VideoComment).filter(models.VideoComment.video_id == row.id)
    return filter_visible_comments(
        db, q, row.user_id, viewer_id, models.VideoComment.content, models.VideoComment.user_id
    ).count()


def _out(row: models.Video, db: Session | None = None, viewer_id: int | None = None) -> dict:
    owner = row.user
    save_count_hidden = bool(owner and owner.hide_saved_count and viewer_id != row.user_id)
    share_count_hidden = bool(owner and owner.hide_share_count and viewer_id != row.user_id)
    saves_count = None
    if db is not None and not save_count_hidden:
        saves_count = db.query(models.VideoSavedItem).filter_by(video_id=row.id).count()
    # Public view count for the video screen: the same "view" events that
    # POST /api/videos/uid/{video_uid}/insights/events records and the
    # owner's .../insights/views reports as total_views.
    views_count = (
        db.query(func.count(models.VideoInsightEvent.id))
        .filter(models.VideoInsightEvent.video_id == row.id, models.VideoInsightEvent.event_type == "view")
        .scalar() or 0
    ) if db is not None else None
    return {
        "id": row.id, "video_uid": row.video_uid, "upload_status": row.upload_status,
        "upload_progress": row.upload_progress, "user_id": row.user_id, "title": row.title,
        "description": row.description, "video_url": row.video_url,
        "thumbnail_url": row.thumbnail_url, "mime_type": row.mime_type,
        "file_size": row.file_size, "duration_seconds": row.duration_seconds,
        "width": row.width, "height": row.height, "aspect_ratio": row.aspect_ratio,
        "orientation": row.orientation, "visibility": row.visibility,
        "allow_comments": row.allow_comments, "allow_sharing": row.allow_sharing,
        "location": row.location,
        "location_id": row.location_id,
        "location_name": row.location_name or row.location,
        "location_coordinates": (
            {"latitude": row.location_latitude, "longitude": row.location_longitude}
            if row.location_latitude is not None or row.location_longitude is not None else None
        ),
        "category": row.category, "tags": row.tags or [],
        "views_count": views_count,
        # Same Share rows POST /api/share/internal writes and the owner's
        # insights count (was always null before).
        "share_count": (
            shares_count(db, models.ShareContentType.video, row.id)
            if db is not None and not share_count_hidden else None
        ),
        "share_count_hidden": share_count_hidden,
        # Live counts for the video screen (additive): they rise and fall with
        # every like / unlike and comment / delete. Null when the creator
        # hides like counts / comments, like share_count above.
        "likes_count": (
            db.query(models.VideoLike).filter(models.VideoLike.video_id == row.id).count()
            if db is not None and not (owner and owner.hide_like_count and viewer_id != row.user_id) else None
        ),
        "is_liked": (
            db.query(models.VideoLike.id).filter(models.VideoLike.video_id == row.id,
                                                 models.VideoLike.user_id == viewer_id).first() is not None
            if db is not None and viewer_id is not None else False
        ),
        # Additive: whether the viewer saved it (POST / DELETE /api/videos/{video_id}/save).
        "is_saved": (
            db.query(models.VideoSavedItem.id).filter(models.VideoSavedItem.video_id == row.id,
                                                      models.VideoSavedItem.user_id == viewer_id).first() is not None
            if db is not None and viewer_id is not None else False
        ),
        "comments_count": (
            _visible_comments_count(db, row, viewer_id)
            if db is not None and not (owner and owner.hide_comments and viewer_id != row.user_id) else None
        ),
        "saved_count": saves_count,
        "save_count_hidden": save_count_hidden,
        "like_count_hidden": bool(owner and owner.hide_like_count and viewer_id != row.user_id),
        "comments_hidden": bool(owner and owner.hide_comments and viewer_id != row.user_id),
        "editor_state": row.editor_state,
        "audio_id": row.audio_id,
        # Additive: none | library | original | voice, plus the sound card
        # with attribution (needs a db session, like the counts above).
        "audio_source": row.audio.audio_source if row.audio_id and row.audio is not None else "none",
        "audio": content_audio_service.audio_summary(db, row.audio) if db is not None and row.audio_id else None,
        "recording_duration_seconds": row.recording_duration_seconds,
        "timer_duration_seconds": row.timer_duration_seconds,
        "filter_id": row.filter_id,
        "playback_speed": row.playback_speed,
        "audio_start_seconds": row.audio_start_seconds,
        "tag_user_ids": tag_service.video_tag_ids(db, row, viewer_id) if db is not None else [],
        "source": row.source,
        # UTC; set while the video waits for its scheduled publish time
        "scheduled_at": row.scheduled_at,
        "is_scheduled": is_schedule_pending(row),
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


def _apply_tag_update(db: Session, row: models.Video, user: models.User, updates: dict) -> list:
    """`tag_user_ids` on update is a full replace through tag_service (403
    when not allowed; pending for people who approve tags manually)."""
    if "tag_user_ids" not in updates:
        return []
    ids = list(dict.fromkeys(updates.pop("tag_user_ids") or []))
    if any(value <= 0 for value in ids):
        raise HTTPException(status_code=422, detail="tag_user_ids must contain positive IDs")
    created = tag_service.replace_tags(db, "video", row, user, ids)
    row.tag_user_ids = ids
    return created


def _check_audio(db: Session, audio_id: int | None, user: models.User, current_audio_id: int | None = None) -> None:
    """Attach / change audio: the sound must exist (an unknown id used to fail
    with a 500 foreign-key error) and be reusable by this user. Keeping the
    sound the video already has is always fine; audio_id=null removes it."""
    if audio_id is None or audio_id == current_audio_id:
        return
    audio = db.query(models.Audio).filter(models.Audio.id == audio_id).first()
    if audio is None:
        raise HTTPException(status_code=404, detail="Audio not found")
    # library / original sounds as before; voice recordings: your own, or one
    # already used on its owner's published content
    content_audio_service.require_audio_usable(db, audio, user.id)


def _owned(db: Session, video_id: int, user: models.User) -> models.Video:
    row = db.query(models.Video).filter(models.Video.id == video_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Video not found")
    if row.user_id != user.id:
        raise HTTPException(status_code=403, detail="You can only manage your own videos")
    return row


def _owned_by_uid(db: Session, video_uid: str, user: models.User) -> models.Video:
    row = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Video not found")
    if row.user_id != user.id:
        raise HTTPException(status_code=403, detail="You can only manage your own videos")
    return row


@router.post("", status_code=status.HTTP_201_CREATED)
def create_video(
    file: UploadFile | None = File(default=None, description="Upload a horizontal video up to 7 minutes (MP4 recommended). "
                                   "Required unless `clips` is sent."),
    clips: list[UploadFile] | None = File(
        default=None, description="Multi-clip editor: 2-10 video files joined in this order (instead of `file`). "
        "The joined video must be horizontal and up to 7 minutes."),
    clip_settings: str | None = Form(default=None, description=clip_service.CLIP_SETTINGS_DESCRIPTION),
    title: str = Form(..., min_length=1, max_length=150),
    description: str | None = Form(default=None, max_length=5000),
    thumbnail: UploadFile | None = File(default=None, description="Optional custom thumbnail; generated automatically if omitted"),
    visibility: Literal["public", "private"] = Form(default="public"),
    allow_comments: bool = Form(default=True),
    allow_sharing: bool = Form(default=True),
    location: str | None = Form(default=None, max_length=150),
    category: str | None = Form(default=None, max_length=80),
    tags: str | None = Form(default=None, description="Comma-separated tags or a JSON string array"),
    editor_state: str | None = Form(default=None, description="JSON object with editor state"),
    audio_id: int | None = Form(default=None, gt=0),
    recording_duration_seconds: float | None = Form(default=None, ge=0, le=3600),
    timer_duration_seconds: float | None = Form(default=None, ge=0, le=60),
    filter_id: str | None = Form(default=None, max_length=50, description="Numeric id from GET /api/filters (editor_filters)"),
    playback_speed: float | None = Form(default=None, gt=0, le=4),
    audio_start_seconds: float | None = Form(default=None, ge=0),
    tag_user_ids: str | None = Form(default=None, description="JSON array or comma-separated user IDs"),
    source: str | None = Form(default=None, max_length=30),
    location_id: int | None = Form(default=None, gt=0),
    location_name: str | None = Form(default=None, max_length=150),
    location_coordinates: str | None = Form(default=None, description="JSON object: latitude, longitude"),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Create a long-form video in one multipart request, like POST /api/reels.

    The client uploads `file`; it does not send a video_url. The server stores
    the file, reads its metadata, generates a thumbnail when needed, and then
    creates the videos-table record.

    **Fast path (recommended):** header `Prefer: respond-async` (or
    `?processing=async`) answers **202** as soon as the file is stored, with
    an `upload_id` to poll at GET /api/media/jobs/{upload_id}. Metadata
    checks (7-minute limit, horizontal) then run in the background; a video
    that fails them ends as status `failed` with the reason and its file is
    removed. The video is PUBLISHED when processing succeeds.
    """
    process_async = request is not None and media_jobs.wants_async(request)
    clean_title = title.strip()
    if not clean_title:
        raise HTTPException(status_code=422, detail="title is required")
    file, clip_files, clip_specs = clip_service.pick_upload(file, clips, clip_settings)

    parsed_tags: list[str] = []
    if tags:
        raw_tags = tags.strip()
        try:
            decoded = json.loads(raw_tags)
            if isinstance(decoded, list):
                parsed_tags = [str(item).strip().lstrip("#") for item in decoded if str(item).strip()]
            else:
                parsed_tags = [part.strip().lstrip("#") for part in raw_tags.split(",") if part.strip()]
        except json.JSONDecodeError:
            parsed_tags = [part.strip().lstrip("#") for part in raw_tags.split(",") if part.strip()]
    parsed_tags = list(dict.fromkeys(parsed_tags))
    if len(parsed_tags) > 30:
        raise HTTPException(status_code=422, detail="A maximum of 30 tags is allowed")

    parsed_editor_state = editor_state_service.parse_form_value(editor_state)
    video_render_service.require_supported_filters(parsed_editor_state)  # 400 before the file is saved
    editor_filters.require_valid(filter_id)   # 400 on unknown ids, before the file is saved; the submitted value is kept
    _check_audio(db, audio_id, current_user)  # before the file is saved
    if audio_start_seconds is not None:
        if audio_id is None:
            raise HTTPException(status_code=400, detail="audio_start_seconds requires audio_id")
        content_audio_service.validate_start(db.get(models.Audio, audio_id), audio_start_seconds)
    parsed_tag_user_ids = []
    if tag_user_ids:
        try:
            raw_ids = json.loads(tag_user_ids)
            if not isinstance(raw_ids, list):
                raise ValueError
            parsed_tag_user_ids = [int(value) for value in raw_ids]
        except (json.JSONDecodeError, TypeError, ValueError):
            try:
                parsed_tag_user_ids = [int(value.strip()) for value in tag_user_ids.split(",") if value.strip()]
            except ValueError:
                raise HTTPException(status_code=422, detail="tag_user_ids must be a JSON array or comma-separated IDs")
    parsed_tag_user_ids = list(dict.fromkeys(parsed_tag_user_ids))
    if any(value <= 0 for value in parsed_tag_user_ids):
        raise HTTPException(status_code=422, detail="tag_user_ids must contain positive IDs")
    if parsed_tag_user_ids:
        # 404 unknown users / 403 not allowed to tag them â€” before the file is saved
        tag_service.assert_can_tag(db, current_user, "video",
                                   SimpleNamespace(user=current_user, visibility=visibility), parsed_tag_user_ids)
    parsed_coordinates = None
    if location_coordinates:
        try:
            parsed_coordinates = json.loads(location_coordinates)
            if not isinstance(parsed_coordinates, dict):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(status_code=422, detail="location_coordinates must be a JSON object")

    video_url = None
    thumbnail_url = None
    try:
        if clip_files:
            # Multi-clip editor: one joined source file, then the usual checks
            joined = clip_service.store_and_join(clip_files, clip_specs, "videos",
                                                 max_total_seconds=VIDEO_MAX_SECONDS, max_video_bytes=VIDEO_MAX_BYTES)
            video_url = joined["video_url"]
            parsed_editor_state = editor_state_service.check_object(
                clip_service.state_with_clips(parsed_editor_state, joined))
        else:
            video_url, kind = save_upload_file(
                file, "videos", allow_video=True, max_video_bytes=VIDEO_MAX_BYTES
            )
            if kind != "video":
                raise HTTPException(status_code=400, detail="File must be a video")

        custom_thumbnail = bool(thumbnail is not None and thumbnail.filename)
        if process_async:
            path = _local_path_from_url(video_url)
            metadata = {"duration_seconds": None, "width": None, "height": None}
        else:
            path, metadata = _validate_video_asset(video_url)
        if custom_thumbnail:
            thumbnail_url, thumb_kind = save_upload_file(
                thumbnail, "video_thumbnails", allow_video=False
            )
            if thumb_kind != "image":
                raise HTTPException(status_code=400, detail="Thumbnail must be an image")
        elif not process_async:
            thumbnail_url = generate_video_thumbnail(video_url, subfolder="video_thumbnails")

        row = models.Video(
            user_id=current_user.id,
            video_uid=str(uuid.uuid4()),
            upload_status="PROCESSING" if process_async else "PUBLISHED", upload_progress=100,
            title=clean_title,
            description=description.strip() if description else None,
            video_url=video_url,
            thumbnail_url=thumbnail_url,
            mime_type=("video/mp4" if clip_files else file.content_type)
            or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            file_size=path.stat().st_size,
            duration_seconds=metadata["duration_seconds"],
            width=metadata["width"],
            height=metadata["height"],
            aspect_ratio=f"{metadata['width']}:{metadata['height']}" if metadata["width"] else None,
            orientation="horizontal",
            visibility=visibility,
            allow_comments=allow_comments,
            allow_sharing=allow_sharing,
            location=location.strip() if location else None,
            location_name=location_name.strip() if location_name else (location.strip() if location else None),
            location_id=location_id,
            location_latitude=(parsed_coordinates or {}).get("latitude"),
            location_longitude=(parsed_coordinates or {}).get("longitude"),
            category=category.strip() if category else None,
            tags=parsed_tags,
            editor_state=parsed_editor_state,
            audio_id=audio_id,
            recording_duration_seconds=recording_duration_seconds,
            timer_duration_seconds=timer_duration_seconds,
            filter_id=filter_id,
            playback_speed=playback_speed,
            audio_start_seconds=audio_start_seconds,
            tag_user_ids=parsed_tag_user_ids,
            source=source,
        )
        db.add(row)
        db.flush()
        new_tags = tag_service.replace_tags(db, "video", row, current_user, parsed_tag_user_ids) \
            if parsed_tag_user_ids else []
        db.commit()
        db.refresh(row)
        if not process_async:
            # Apply editor settings + selected sound (the async job does it
            # in the background). A failed render creates nothing.
            try:
                video_render_service.render_now(db, row, regenerate_thumbnail=not custom_thumbnail)
            except video_render_service.RenderError as exc:
                db.rollback()
                rendered = row.video_url
                db.query(models.MediaProcessingJob).filter_by(target_type="video", target_id=row.id).delete()
                db.query(models.VideoTag).filter_by(video_id=row.id).delete()
                db.delete(row)
                db.commit()
                if rendered and rendered != video_url:
                    delete_media_file(rendered)
                if thumbnail_url:
                    delete_media_file(thumbnail_url)
                raise HTTPException(status_code=422, detail=f"Video could not be rendered: {exc}")
            db.refresh(row)
        tag_service.notify_new_tags_sync(db, "video", row.id, current_user, new_tags)
        if process_async:
            job = media_jobs.enqueue(
                db, user_id=current_user.id, target_type="video", target_id=row.id,
                kind="video_create", source_url=video_url,
                custom_thumbnail_url=thumbnail_url if custom_thumbnail else None,
            )
            return accepted_upload_response(db, job, video=_out(row, db, current_user.id))
        return _out(row, db, current_user.id)
    except Exception:
        db.rollback()
        if video_url:
            delete_media_file(video_url)
        if thumbnail_url:
            delete_media_file(thumbnail_url)
        raise


@router.get("")
def list_videos(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # Drafts (not yet published) are only listed for their owner.
    query = db.query(models.Video).filter(visible_videos_clause(current_user.id))
    total = query.count()
    rows = query.order_by(models.Video.created_at.desc(), models.Video.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [_out(row, db, current_user.id) for row in rows]}


@router.get("/mine")
def my_videos(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.Video).filter(models.Video.user_id == current_user.id)
    total = query.count()
    rows = query.order_by(models.Video.created_at.desc(), models.Video.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [_out(row, db, current_user.id) for row in rows]}


@router.get("/{video_id}/audience-options")
def get_video_audience_options(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Choices used by the Share Video audience picker."""
    _owned(db, video_id, current_user)
    return {
        "audiences": [
            {"value": "everyone", "label": "Everyone"},
            {"value": "followers", "label": "Followers"},
            {"value": "close_friends", "label": "Close Friends"},
        ],
        "age_restrictions": [
            {"value": "below_18", "label": "All ages"},
            {"value": "18_plus", "label": "18+"},
        ],
    }


@router.get("/{video_id}")
def get_video(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = db.query(models.Video).filter(models.Video.id == video_id).first()
    # Same rule as GET /api/videos/uid/{video_uid}: blocked / private account
    # not followed -> 404 too (by numeric id the block was not checked).
    from app.routers.chat_routes import _video_visible_to
    if row is None or not _video_visible_to(db, row, current_user.id):
        raise HTTPException(status_code=404, detail="Video not found")
    return _out(row, db, current_user.id)


@router.patch("/uid/{video_uid}")
@router.put("/uid/{video_uid}")
def update_video_by_uid(
    video_uid: str,
    payload: VideoUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = _owned_by_uid(db, video_uid, current_user)
    updates = payload.model_dump(exclude_unset=True)
    if "filter_id" in updates:
        updates["filter_id"] = editor_filters.require_valid(updates["filter_id"])   # 400 on unknown ids
    if "audio_id" in updates:
        _check_audio(db, updates["audio_id"], current_user, row.audio_id)
    coordinates = updates.pop("location_coordinates", None)
    new_tags = _apply_tag_update(db, row, current_user, updates)

    if "editor_state" in updates and updates["editor_state"] is not None:
        updates["editor_state"] = editor_state_service.check_object(updates["editor_state"])
        video_render_service.require_supported_filters(updates["editor_state"])

    for key, value in updates.items():
        setattr(row, key, value)

    if coordinates is not None:
        row.location_latitude = coordinates.get("latitude")
        row.location_longitude = coordinates.get("longitude")

    if "location_name" in updates:
        row.location = updates["location_name"]

    db.commit()
    db.refresh(row)
    if RENDER_FIELDS & set(updates):
        video_render_service.refresh_after_edit(db, row)  # re-render the published file
        db.refresh(row)
    tag_service.notify_new_tags_sync(db, "video", row.id, current_user, new_tags)
    return _out(row, db, current_user.id)


@router.patch("/{video_id}")
@router.put("/{video_id}")
def update_video(
    video_id: int,
    payload: VideoUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = _owned(db, video_id, current_user)
    updates = payload.model_dump(exclude_unset=True)
    if "filter_id" in updates:
        updates["filter_id"] = editor_filters.require_valid(updates["filter_id"])   # 400 on unknown ids
    if "audio_id" in updates:
        _check_audio(db, updates["audio_id"], current_user, row.audio_id)
    coordinates = updates.pop("location_coordinates", None)
    new_tags = _apply_tag_update(db, row, current_user, updates)
    if "editor_state" in updates and updates["editor_state"] is not None:
        updates["editor_state"] = editor_state_service.check_object(updates["editor_state"])
        video_render_service.require_supported_filters(updates["editor_state"])
    for key, value in updates.items():
        setattr(row, key, value)
    if coordinates is not None:
        row.location_latitude = coordinates.get("latitude")
        row.location_longitude = coordinates.get("longitude")
    if "location_name" in updates:
        row.location = updates["location_name"]
    db.commit()
    db.refresh(row)
    if RENDER_FIELDS & set(updates):
        video_render_service.refresh_after_edit(db, row)  # re-render the published file
        db.refresh(row)
    tag_service.notify_new_tags_sync(db, "video", row.id, current_user, new_tags)
    return _out(row, db, current_user.id)


@router.put("/{video_id}/media")
def replace_video_media(
    video_id: int,
    file: UploadFile = File(...),
    thumbnail: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = _owned(db, video_id, current_user)
    new_url, kind = save_upload_file(file, "videos", allow_video=True, max_video_bytes=VIDEO_MAX_BYTES)
    if kind != "video":
        delete_media_file(new_url)
        raise HTTPException(status_code=400, detail="File must be a video")
    try:
        path, metadata = _validate_video_asset(new_url)
        if thumbnail is not None and thumbnail.filename:
            new_thumb, thumb_kind = save_upload_file(thumbnail, "video_thumbnails", allow_video=False)
            if thumb_kind != "image":
                delete_media_file(new_url)
                raise HTTPException(status_code=400, detail="Thumbnail must be an image")
        else:
            new_thumb = generate_video_thumbnail(new_url, subfolder="video_thumbnails")
        old_url, old_thumb = row.video_url, row.thumbnail_url
        row.video_url = new_url
        row.thumbnail_url = new_thumb
        row.mime_type = file.content_type or "video/mp4"
        row.file_size = path.stat().st_size
        row.duration_seconds = metadata["duration_seconds"]
        row.width, row.height = metadata["width"], metadata["height"]
        row.aspect_ratio = f"{metadata['width']}:{metadata['height']}"
        row.orientation = "horizontal"
        db.commit()
        db.refresh(row)
        # The replacement is the new original: apply the saved edits + sound
        # to it (the previous original is no longer used).
        previous_render_sources = [
            j.source_url for j in db.query(models.MediaProcessingJob)
            .filter_by(target_type="video", target_id=row.id, kind="render").all()
            if j.source_url and j.source_url not in (new_url, old_url)
        ]
    except Exception:
        delete_media_file(new_url)
        raise
    # From here the replacement is stored and in use: a render failure must
    # not delete it (the 422 says the file was saved without the edits).
    render_error = None
    try:
        video_render_service.refresh_after_edit(db, row)
    except HTTPException as exc:
        render_error = exc
    db.refresh(row)
    delete_media_file(old_url)
    for stale in set(previous_render_sources):
        delete_media_file(stale)  # the replaced upload's untouched original
    if old_thumb:
        delete_media_file(old_thumb)
    if render_error is not None:
        raise render_error
    return _out(row, db, current_user.id)


@router.put("/{video_id}/thumbnail")
def replace_video_thumbnail(
    video_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = _owned(db, video_id, current_user)
    url, kind = save_upload_file(file, "video_thumbnails", allow_video=False)
    if kind != "image":
        delete_media_file(url)
        raise HTTPException(status_code=400, detail="Thumbnail must be an image")
    old = row.thumbnail_url
    row.thumbnail_url = url
    db.commit()
    db.refresh(row)
    if old:
        delete_media_file(old)
    return {"message": "Thumbnail updated", "thumbnail_url": url, "video": _out(row, db, current_user.id)}


@router.delete("/{video_id}")
def delete_video(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = _owned(db, video_id, current_user)
    video_url, thumbnail_url = row.video_url, row.thumbnail_url
    # An original sound extracted from this video outlives it (remixes may
    # use it); only the informal back-reference is cleared, as for reels.
    db.query(models.Audio).filter(models.Audio.source_video_id == row.id).update(
        {models.Audio.source_video_id: None}, synchronize_session=False
    )
    db.delete(row)
    db.commit()
    delete_media_file(video_url)
    if thumbnail_url:
        delete_media_file(thumbnail_url)
    return {"message": "Video deleted successfully", "video_id": video_id}


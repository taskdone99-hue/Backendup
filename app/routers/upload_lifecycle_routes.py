"""Stable-ID upload lifecycle endpoints for separate Reel and Video records."""
import json
import subprocess
import uuid
from types import SimpleNamespace

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from sqlalchemy import func

from app.services import notification_events, tag_service
from app.services.hashtag_service import register_hashtags
from app.services.video_settings_service import normalize_age_restriction
from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import clip_service, editor_state_service, media_jobs, media_service, video_render_service
from app.routers.media_job_routes import accepted_upload_response
from app.services.media_service import (
    delete_media_file,
    save_upload_file,
    get_video_metadata,
    generate_video_thumbnail,
    _local_path_from_url,
)

router = APIRouter(tags=["Upload lifecycle"])


def _uid_key(model):
    return "reel_uid" if model is models.Reel else "video_uid"


def _get(db, model, uid, user):
    row = db.query(model).filter(model.video_uid == uid).first()

    if row is None:
        raise HTTPException(404, "Upload not found")

    if row.user_id != user.id:
        raise HTTPException(403, "You can only manage your own uploads")

    return row


def _uid_response(model, uid):
    return {_uid_key(model): uid}


def _parse_form_list(value, field_name, *, lower=False, numeric=False):
    """Accept JSON arrays or comma-separated values from multipart form fields."""
    if value is None or value == "":
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        parsed = [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(parsed, list):
        raise HTTPException(422, f"{field_name} must be a JSON array or comma-separated list")
    result = []
    seen = set()
    for item in parsed:
        if numeric:
            try:
                item = int(item)
            except (TypeError, ValueError):
                raise HTTPException(422, f"{field_name} must contain user IDs")
            if item <= 0:
                raise HTTPException(422, f"{field_name} must contain positive user IDs")
        else:
            item = str(item).strip().lstrip("#")
            if not item:
                continue
            if lower:
                item = item.lower()
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _init(
    db, model, user, title=None, caption=None, location=None,
    tagged_people=None, hashtags=None, age_restriction=None,
):
    # Same limits as the other reel endpoints: title column is VARCHAR(150),
    # captions max 2,200 characters (Share Reel screen).
    if title is not None and len(title) > 150:
        raise HTTPException(422, "title must be at most 150 characters")
    if caption is not None and len(caption) > 2200:
        raise HTTPException(422, "caption must be at most 2200 characters")
    tagged_ids = _parse_form_list(tagged_people, "tagged_people", numeric=True)
    hashtag_names = _parse_form_list(hashtags, "hashtags", lower=True)

    if len(hashtag_names) > 30:
        raise HTTPException(422, "A maximum of 30 hashtags is allowed")
    age_restriction = normalize_age_restriction(age_restriction)
    if age_restriction not in (None, "18_plus", "below_18"):
        raise HTTPException(422, "age_restriction must be '18_plus' (18+) or 'below_18' (All ages)")

    if tagged_ids:
        found_ids = {
            row[0] for row in db.query(models.User.id).filter(models.User.id.in_(tagged_ids)).all()
        }
        missing = sorted(set(tagged_ids) - found_ids)
        if missing:
            raise HTTPException(422, f"Unknown tagged_people user IDs: {missing}")
        # Who may tag whom (blocks, allow_tags_from) before anything is
        # saved: 403 when not allowed. Uploads start private to the owner.
        tag_service.assert_can_tag(db, user, "reel" if model is models.Reel else "video",
                                   SimpleNamespace(user=user, visibility="public"), tagged_ids)

    uid = uuid.uuid4().hex
    common = dict(
        user_id=user.id,
        video_uid=uid,
        upload_status="PENDING",
        upload_progress=0,
        video_url=None,
        title=title,
        caption=caption,
        age_restriction=age_restriction or None,
    )

    if model is models.Reel:
        row = model(
            **common,
            location_name=location,
            hashtags=hashtag_names,
        )
    else:
        # Video uses `description` for caption text and `location` for its
        # upload location; retain the existing schema and field names.
        common.pop("caption")
        common.pop("age_restriction")
        row = model(
            **common,
            description=caption,
            location=location,
            location_name=location,
            tags=hashtag_names,
            tag_user_ids=tagged_ids,
            age_restriction=age_restriction or None,
            mime_type=None,
            duration_seconds=None,
            file_size=0,
        )

    db.add(row)
    db.flush()

    # Tags go through tag_service (ReelTag / VideoTag rows): pending until
    # approved for people who approve tags manually. Video.tag_user_ids
    # keeps the list for existing clients.
    content_type = "reel" if model is models.Reel else "video"
    new_tags = tag_service.add_tags(db, content_type, row, user, [(t, None, None) for t in tagged_ids]) \
        if tagged_ids else []

    db.commit()
    db.refresh(row)
    tag_service.notify_new_tags_sync(db, content_type, row.id, user, new_tags)

    response = {
        "message": "Upload initiated",
        **_uid_response(model, uid),
        "content_type": "reel" if model is models.Reel else "video",
        "upload_status": row.upload_status,
        "upload_progress": 0,
        "title": row.title,
        "caption": row.caption if model is models.Reel else row.description,
        "location": row.location_name if model is models.Reel else row.location,
        "tagged_people": tagged_ids,
        "hashtags": hashtag_names,
        "age_restriction": row.age_restriction,
    }
    return response


@router.post("/api/reels/initiate", status_code=201)
def initiate_reel(
    title: str | None = Form(None),
    caption: str | None = Form(None),
    location: str | None = Form(None),
    tagged_people: str | None = Form(None),
    hashtags: str | None = Form(None),
    age_restriction: str | None = Form(None),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _init(
        db, models.Reel, user, title, caption, location,
        tagged_people, hashtags, age_restriction,
    )


@router.post("/api/videos/initiate", status_code=201)
def initiate_video(
    title: str | None = Form(None),
    caption: str | None = Form(None),
    location: str | None = Form(None),
    tagged_people: str | None = Form(None),
    hashtags: str | None = Form(None),
    age_restriction: str | None = Form(None),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _init(
        db, models.Video, user, title, caption, location,
        tagged_people, hashtags, age_restriction,
    )


def _store_upload(file, clip_files, clip_specs, folder, editor_state=None):
    """Save the single file, or join the multi-clip upload (clip_service:
    order kept, per-clip trim / filter / keep_audio) into one file.
    Returns (url, kind, joined); joined is None for a single file."""
    if clip_files:
        if folder == "videos":   # same limits as POST /api/videos with clips
            from app.routers.long_video_routes import VIDEO_MAX_BYTES, VIDEO_MAX_SECONDS
            joined = clip_service.store_and_join(clip_files, clip_specs, folder, editor_state=editor_state,
                                                 max_total_seconds=VIDEO_MAX_SECONDS, max_video_bytes=VIDEO_MAX_BYTES)
        else:
            joined = clip_service.store_and_join(clip_files, clip_specs, folder, editor_state=editor_state,
                                                 max_total_seconds=clip_service.REEL_MAX_SECONDS)
        return joined["video_url"], "video", joined
    url, kind = save_upload_file(file, folder, allow_video=True, check_video=False)
    return url, kind, None


def _apply_clip_state(row, joined):
    """Record the joined clips in editor_state (the renderer treats them as
    already applied); a later single-file upload drops the old clip list."""
    state = row.editor_state if isinstance(row.editor_state, dict) else None
    if joined is not None:
        row.editor_state = editor_state_service.check_object(clip_service.state_with_clips(state, joined))
    elif state and "clips" in state:
        row.editor_state = {key: value for key, value in state.items() if key != "clips"}


def _upload(db, model, uid, file, user, folder, request=None, clip_files=None, clip_specs=None):
    row = _get(db, model, uid, user)
    if request is not None and media_jobs.wants_async(request):
        return _upload_async(db, model, uid, row, file, user, folder, clip_files, clip_specs)

    # Remember the current state: if this file is rejected, the draft goes
    # back to it (e.g. a draft that already has a good video stays READY /
    # PROCESSING instead of looking like an empty "UPLOADING 0%" upload).
    previous_status, previous_progress = row.upload_status, row.upload_progress
    row.upload_status = "UPLOADING"
    row.upload_progress = 0
    db.commit()

    url = None
    try:
        url, kind, joined = _store_upload(file, clip_files, clip_specs, folder, row.editor_state)

        if kind != "video":
            raise HTTPException(400, "File must be a video")

        meta = get_video_metadata(url)

        if not meta:
            raise HTTPException(
                400,
                "Could not read video metadata; ensure ffprobe is installed",
            )
        try:
            changed = media_service.ensure_playable(url)     # HEVC / HDR / 4K... -> what every phone plays
        except (RuntimeError, OSError, subprocess.SubprocessError):
            raise HTTPException(422, "The video could not be converted for playback. Please try another file")
        if changed:
            meta = changed
    except HTTPException:
        db.rollback()
        if url:
            delete_media_file(url)  # rejected file / joined video: nothing left behind
        row.upload_status, row.upload_progress = previous_status, previous_progress
        db.commit()
        raise

    path = _local_path_from_url(url)
    _apply_clip_state(row, joined)

    row.video_url = url
    row.thumbnail_url = generate_video_thumbnail(
        url,
        subfolder="video_thumbnails",
    )
    row.upload_progress = 100
    row.upload_status = "PROCESSING"

    if model is models.Reel:
        row.duration_seconds = meta["duration_seconds"]
    else:
        row.mime_type = "video/mp4"
        row.file_size = path.stat().st_size if path else 0
        row.duration_seconds = meta["duration_seconds"]
        row.width = meta["width"]
        row.height = meta["height"]
        row.aspect_ratio = f'{meta["width"]}:{meta["height"]}'
        row.orientation = (
            "horizontal"
            if meta["width"] > meta["height"]
            else "vertical"
        )

        if not row.title:
            row.title = ((file.filename if file is not None else None) or "Untitled video")[:150]

    db.commit()
    db.refresh(row)

    return {
        "message": "Upload received",
        **_uid_response(model, uid),
        "upload_status": row.upload_status,
        "upload_progress": row.upload_progress,
        "video_url": row.video_url,
        "thumbnail_url": row.thumbnail_url,
    }


def _upload_async(db, model, uid, row, file, user, folder, clip_files=None, clip_specs=None):
    """Store the file and queue metadata/thumbnail work: answers 202.
    Clips are joined first (in this request), then handled like one file."""
    previous_status, previous_progress = row.upload_status, row.upload_progress
    row.upload_status = "UPLOADING"
    row.upload_progress = 0
    db.commit()
    try:
        url, kind, joined = _store_upload(file, clip_files, clip_specs, folder, row.editor_state)
    except HTTPException:
        row.upload_status, row.upload_progress = previous_status, previous_progress
        db.commit()
        raise
    if kind != "video":
        delete_media_file(url)
        raise HTTPException(400, "File must be a video")
    _apply_clip_state(row, joined)
    old_url = row.video_url
    row.video_url = url
    row.upload_status = "PROCESSING"
    row.upload_progress = 100
    if model is models.Video:
        path = _local_path_from_url(url)
        row.mime_type = (file.content_type if file is not None else None) or "video/mp4"  # clips: the joined MP4
        row.file_size = path.stat().st_size if path else 0
        if not row.title:
            row.title = ((file.filename if file is not None else None) or "Untitled video")[:150]
    db.commit()
    if old_url and old_url != url:
        delete_media_file(old_url)
    job = media_jobs.enqueue(
        db, user_id=user.id, target_type="reel" if model is models.Reel else "video",
        target_id=row.id, kind="lifecycle_upload", source_url=url,
    )
    return accepted_upload_response(
        db, job, **{**_uid_response(model, uid), "video_url": url, "thumbnail_url": None},
    )


_ASYNC_DOC = (
    "Header `Prefer: respond-async` (or `?processing=async`) answers 202 with an `upload_id` "
    "as soon as the file is stored; metadata and thumbnail are produced in the background "
    "(poll GET /api/media/jobs/{upload_id} or the status endpoint). For large files see the "
    "resumable PUT .../upload/chunk endpoints."
)


@router.put(
    "/api/reels/{reel_uid}/upload",
    description=_ASYNC_DOC + " Multi-clip editor: send `clips` (2-10 videos, joined in this order) "
    "and optional `clip_settings` instead of `file`.",
)
def upload_reel(
    reel_uid: str,
    request: Request,
    file: UploadFile | None = File(default=None, description="The video. Required unless `clips` is sent."),
    clips: list[UploadFile] | None = File(
        default=None, description="Multi-clip editor: 2-10 video files joined in this order (instead of `file`).",
    ),
    clip_settings: str | None = Form(default=None, description=clip_service.CLIP_SETTINGS_DESCRIPTION),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    # Same validation and joining as POST /api/reels (before anything is saved).
    file, clip_files, clip_specs = clip_service.pick_upload(file, clips, clip_settings)
    return _upload(db, models.Reel, reel_uid, file, user, "reels", request, clip_files, clip_specs)


@router.put(
    "/api/videos/{video_uid}/upload",
    description=_ASYNC_DOC + " Multi-clip editor: send `clips` (2-10 horizontal videos, joined in this order) "
    "and optional `clip_settings` instead of `file`.",
)
def upload_video(
    video_uid: str,
    request: Request,
    file: UploadFile | None = File(default=None, description="The video. Required unless `clips` is sent."),
    clips: list[UploadFile] | None = File(
        default=None, description="Multi-clip editor: 2-10 video files joined in this order (instead of `file`).",
    ),
    clip_settings: str | None = Form(default=None, description=clip_service.CLIP_SETTINGS_DESCRIPTION),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    # Same validation and joining as POST /api/videos with clips (before anything is saved).
    file, clip_files, clip_specs = clip_service.pick_upload(file, clips, clip_settings)
    return _upload(db, models.Video, video_uid, file, user, "videos", request, clip_files, clip_specs)


# The file was checked and converted inside the upload request: there is no job
# to poll, the app goes on with POST .../complete.
_PROCESSED = {"upload_id": None, "status": "completed", "progress": 100, "attempts": 1, "error": None, "status_url": None}


def _status(db, model, uid, user):
    row = _get(db, model, uid, user)

    body = {
        **_uid_response(model, row.video_uid),
        "upload_status": row.upload_status,
        "upload_progress": row.upload_progress,
        "video_url": row.video_url,
        "thumbnail_url": row.thumbnail_url,
    }
    job = media_jobs.latest_job_for(db, "reel" if model is models.Reel else "video", row.id)
    if job is not None and job.kind == "lifecycle_upload" and row.video_url and job.source_url != row.video_url:
        job = None      # it was for a file that has been replaced since
    if job is None and row.video_url and row.upload_status == "PROCESSING":
        body["processing"] = _PROCESSED
    elif job is not None:
        body["processing"] = {
            "upload_id": job.upload_id, "status": job.status, "progress": job.progress,
            "attempts": job.attempts, "error": job.error if job.status == "failed" else None,
            "status_url": f"/api/media/jobs/{job.upload_id}",
        }
    return body


def _require_processed(db, model, row):
    job = media_jobs.latest_job_for(db, "reel" if model is models.Reel else "video", row.id)
    if job is None or job.source_url != row.video_url:
        return
    if job.status in ("queued", "processing"):
        raise HTTPException(409, "Media is still processing; try again shortly")
    if job.status == "failed":
        raise HTTPException(409, f"Media processing failed: {job.error}")


@router.get("/api/reels/{reel_uid}/status")
def reel_status(
    reel_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _status(db, models.Reel, reel_uid, user)


@router.get("/api/videos/{video_uid}/status")
def video_status(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _status(db, models.Video, video_uid, user)


def _progress(db, model, uid, progress, user):
    row = _get(db, model, uid, user)

    if row.upload_status in {"READY", "PUBLISHED"}:
        raise HTTPException(409, "Upload is already complete")

    row.upload_progress = max(0, min(100, progress))
    row.upload_status = (
        "UPLOADING" if row.upload_progress < 100 else "PROCESSING"
    )

    db.commit()

    return _status(db, model, uid, user)


@router.put("/api/reels/{reel_uid}/progress")
def reel_progress(
    reel_uid: str,
    progress: int = Form(..., ge=0, le=100),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _progress(db, models.Reel, reel_uid, progress, user)


@router.put("/api/videos/{video_uid}/progress")
def video_progress(
    video_uid: str,
    progress: int = Form(..., ge=0, le=100),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _progress(db, models.Video, video_uid, progress, user)


def _complete(db, model, uid, user):
    row = _get(db, model, uid, user)

    if not row.video_url:
        raise HTTPException(
            409,
            "Upload a video file before completing",
        )
    _require_processed(db, model, row)
    path = _local_path_from_url(row.video_url)
    if path is not None and not path.is_file():
        raise HTTPException(409, "The uploaded video file is missing. Upload it again")

    row.upload_status = "READY"
    row.upload_progress = 100

    db.commit()

    return _status(db, model, uid, user)


@router.post("/api/reels/{reel_uid}/complete")
def complete_reel(
    reel_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _complete(db, models.Reel, reel_uid, user)


@router.post("/api/videos/{video_uid}/complete")
def complete_video(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _complete(db, models.Video, video_uid, user)


def _publish(db, model, uid, user):
    row = _get(db, model, uid, user)

    if row.upload_status != "READY":
        raise HTTPException(
            409,
            "Upload must be READY before publishing",
        )

    # Apply the final editor state + selected sound (set with
    # PUT .../editor-state and PUT .../audio) to the published file.
    try:
        render = video_render_service.render_now(db, row, mark_failed=True)
    except video_render_service.RenderError as exc:
        raise HTTPException(422, f"Video could not be rendered: {exc}")

    row.upload_status = "PUBLISHED"
    if model is models.Reel:
        # Make the reel's tags discoverable via /api/hashtags/search.
        register_hashtags(db, row.hashtags, row.caption)
    db.commit()
    notification_events.content_published(db, "reel" if model is models.Reel else "video", row.id)

    out = {
        "message": "Published successfully",
        **_status(db, model, uid, user),
    }
    if render is not None:  # additive: what was rendered into the file
        out["render"] = {"video_url": row.video_url, "applied": render.get("applied", []),
                         "skipped": render.get("skipped", []), "ignored": render.get("ignored", [])}
    return out


@router.post("/api/reels/{reel_uid}/publish")
def publish_reel(
    reel_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _publish(db, models.Reel, reel_uid, user)


@router.post("/api/videos/{video_uid}/publish")
def publish_video(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _publish(db, models.Video, video_uid, user)


def _retry(db, model, uid, user, *, failed_only=False):
    """Retry an upload.

    * If the latest media-processing job belongs to the current file and its
      file is still on disk, that job is re-queued (status PROCESSING) so the
      upload is processed again without a re-upload.
    * Otherwise the upload goes back to PENDING / 0% so the app uploads the
      file again (the original contract of this endpoint).

    Reels (failed_only=True) can only be retried while FAILED. The status check
    is part of the UPDATE itself, so two concurrent or repeated retries can't
    both succeed: the second matches 0 rows and gets a 409.
    """
    row = _get(db, model, uid, user)
    status = (row.upload_status or "").upper()
    retryable = ("FAILED",) if failed_only else ("PENDING", "FAILED", "PROCESSING")
    if status not in retryable:
        detail = (
            f"Only failed uploads can be retried (current status: {row.upload_status})"
            if failed_only else f"Upload cannot be retried (current status: {row.upload_status})"
        )
        raise HTTPException(409, detail)

    job = media_jobs.latest_job_for(
        db,
        "reel" if model is models.Reel else "video",
        row.id,
    )
    job_matches = job is not None and row.video_url and job.source_url == row.video_url
    if job_matches and job.status in ("queued", "processing"):
        raise HTTPException(
            409,
            f"Only failed or completed jobs can be retried (current status: {job.status})",
        )

    # Claim the retry atomically (FAILED -> PENDING for reels).
    claimed = (
        db.query(model)
        .filter(model.id == row.id, func.upper(model.upload_status).in_(retryable))
        .update({"upload_status": "PENDING", "upload_progress": 0}, synchronize_session=False)
    )
    db.commit()
    if claimed == 0:
        db.refresh(row)
        raise HTTPException(
            409,
            f"Only failed uploads can be retried (current status: {row.upload_status})",
        )
    db.refresh(row)

    message = "Retry initialized"
    if job_matches:
        try:
            media_jobs.retry(db, job)  # re-process the stored file (PROCESSING)
            message = "Retry initialized; processing the uploaded file again"
        except FileNotFoundError:
            # The file is gone: stay PENDING so the app uploads it again.
            db.rollback()
            message = "Retry initialized; upload the file again"

    return {
        "message": message,
        **_status(db, model, uid, user),
    }

@router.post("/api/reels/{reel_uid}/retry")
def retry_reel(
    reel_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _retry(db, models.Reel, reel_uid, user, failed_only=True)


@router.post("/api/videos/{video_uid}/retry")
def retry_video(
    video_uid: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return _retry(db, models.Video, video_uid, user)
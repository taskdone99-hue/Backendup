"""Background media processing: a DB-backed job queue plus worker threads.

Why: upload requests used to run ffprobe, thumbnail extraction (FFmpeg) and
metadata validation inline — and POST /api/reels did it inside an `async`
handler, which froze the whole event loop for every other request while it
ran. Now an upload stores the original file, enqueues a MediaProcessingJob
and returns HTTP 202; a worker does the FFmpeg work off the request path.

Design:
  * Queue = the `media_processing_jobs` table (no new infrastructure). A job
    is claimed with `UPDATE ... WHERE status='queued'`, so several API
    processes, or a dedicated `python -m app.media_worker`, can share it
    without double-processing.
  * Workers = daemon threads started with the app (MEDIA_WORKER_THREADS,
    default 2; 0 disables them, e.g. when running the separate worker).
    FFmpeg runs as a subprocess from those threads, never on the event loop.
  * Retries: transient errors retry with backoff (30 s, 2 min, 10 min) up to
    max_attempts; a file that can't be valid (unreadable, too long, wrong
    orientation) fails at once. A running job is marked alive every 30 s;
    after a restart this server re-queues what it left in `processing` within
    minutes, another server's job after MEDIA_JOB_STALE_MINUTES.
  * Cleanup: a permanently invalid upload's files are deleted immediately;
    a job that failed after retries keeps its original for
    MEDIA_FAILED_RETENTION_HOURS so POST /api/media/jobs/{id}/retry can
    re-run it, then the file is removed. Abandoned chunked-upload parts are
    removed after 24 h.
  * Reuses media_service (ffprobe/FFmpeg/storage) and
    video_quality_service (renditions) unchanged.
"""
from __future__ import annotations

import json
import logging
import math
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import models
from app.services import content_audio_service, media_service

logger = logging.getLogger("media_jobs")

BACKOFF_SECONDS = [30, 120, 600]
STALE_AFTER = timedelta(minutes=int(os.getenv("MEDIA_JOB_STALE_MINUTES", "30")))
ALIVE_SECONDS = 30
DEAD_AFTER = timedelta(minutes=2)       # this server's own jobs: 4 missed signs of life
FAILED_RETENTION = timedelta(hours=int(os.getenv("MEDIA_FAILED_RETENTION_HOURS", "24")))
CHUNK_RETENTION = timedelta(hours=24)
POLL_SECONDS = float(os.getenv("MEDIA_WORKER_POLL_SECONDS", "5"))
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

LANGUAGE_JOB = content_audio_service.LANGUAGE_JOB
PUSH_JOB = "story_push"     # notification_service.notify_new_story
CONTENT_JOB = "content_push"    # notification_events.run_content_job (new post / reel)
NOTIFICATION_JOBS = (PUSH_JOB, CONTENT_JOB)     # no media work, run by their own thread
_push_wakeup = threading.Event()
_fan_out_wakeup = threading.Event()

_wakeup = threading.Event()
_active: set[int] = set()       # jobs this process is working on right now


class PermanentMediaError(Exception):
    """The file itself is unusable — retrying can't help."""


class RenderFailed(Exception):
    """FFmpeg could not apply the saved editor settings."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def async_default() -> bool:
    return os.getenv("MEDIA_ASYNC_PROCESSING", "0").lower() in {"1", "true", "yes"}


def wants_async(request) -> bool:
    """Opt-in per request (`Prefer: respond-async` header or
    `?processing=async`), or for every upload with MEDIA_ASYNC_PROCESSING=1.
    `?processing=sync` forces the old inline behavior."""
    mode = (request.query_params.get("processing") or "").lower()
    if mode == "sync":
        return False
    if mode == "async":
        return True
    if "respond-async" in (request.headers.get("prefer") or "").lower():
        return True
    return async_default()


def _target_model(target_type: str):
    return models.Reel if target_type == "reel" else models.Video


# ---------------------------------------------------------------------------
# Enqueue / claim
# ---------------------------------------------------------------------------

def enqueue(db: Session, *, user_id: int, target_type: str, target_id: int, kind: str,
            source_url: str, custom_thumbnail_url: str | None = None,
            not_before: datetime | None = None) -> models.MediaProcessingJob:
    job = models.MediaProcessingJob(
        upload_id=str(uuid.uuid4()), user_id=user_id, target_type=target_type,
        target_id=target_id, kind=kind, source_url=source_url,
        custom_thumbnail_url=custom_thumbnail_url, status="queued", progress=0, next_attempt_at=not_before,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    notify()
    return job


def notify() -> None:
    _wakeup.set()


def latest_job_for(db: Session, target_type: str, target_id: int) -> models.MediaProcessingJob | None:
    return (
        db.query(models.MediaProcessingJob)
        .filter_by(target_type=target_type, target_id=target_id)
        # language tracks are extras: they don't change the video's own status
        .filter(models.MediaProcessingJob.kind.notin_((LANGUAGE_JOB, *NOTIFICATION_JOBS)))
        .order_by(models.MediaProcessingJob.id.desc())
        .first()
    )


def last_language_job(db: Session, target_type: str, target_id: int) -> models.MediaProcessingJob | None:
    return (db.query(models.MediaProcessingJob).filter_by(target_type=target_type, target_id=target_id, kind=LANGUAGE_JOB)
            .order_by(models.MediaProcessingJob.id.desc()).first())


def claim_next(db: Session, kind: str | None = None) -> int | None:
    """The next media job, or the next one of `kind` (notifications to
    followers have their own thread, so a long render never delays them)."""
    now = _now()
    candidates = (
        db.query(models.MediaProcessingJob.id)
        .filter(
            models.MediaProcessingJob.status == "queued",
            models.MediaProcessingJob.kind == kind if kind else models.MediaProcessingJob.kind.notin_(NOTIFICATION_JOBS),
            or_(models.MediaProcessingJob.next_attempt_at.is_(None),
                models.MediaProcessingJob.next_attempt_at <= now),
        )
        .order_by(models.MediaProcessingJob.id)
        .limit(5)
        .all()
    )
    for (job_id,) in candidates:
        claimed = (
            db.query(models.MediaProcessingJob)
            .filter(models.MediaProcessingJob.id == job_id, models.MediaProcessingJob.status == "queued")
            .update({
                "status": "processing", "locked_at": now, "locked_by": WORKER_ID,
                "attempts": models.MediaProcessingJob.attempts + 1, "progress": 5,
            }, synchronize_session=False)
        )
        db.commit()
        if claimed:
            return job_id
    return None


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------

def process(db: Session, job_id: int) -> None:
    job = db.query(models.MediaProcessingJob).filter_by(id=job_id).first()
    if job is None or job.status != "processing":
        return
    if job.kind == UPLOAD_JOB:
        _process_upload(db, job)
        return
    target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
    if target is None:
        _fail(db, job, None, "Upload was deleted before processing finished", permanent=True)
        return
    if job.kind == "render":
        _process_render(db, job, target)
        return
    if job.kind == LANGUAGE_JOB:
        _process_language_tracks(db, job, target)
        return
    try:
        result = _run(db, job, target)
    except RenderFailed as exc:
        # FFmpeg couldn't apply the editor settings: retrying the same command
        # won't help, but the original upload is kept so the user can fix the
        # edit and retry (POST /api/media/jobs/{id}/retry, .../retry).
        db.rollback()
        logger.error("media job %s: render failed: %s", job.upload_id, exc)
        job = db.query(models.MediaProcessingJob).filter_by(id=job_id).first()
        target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
        _fail(db, job, target, f"Rendering failed: {exc}", permanent=False)
        return
    except PermanentMediaError as exc:
        db.rollback()
        _fail(db, job, target, str(exc), permanent=True)
        return
    except Exception as exc:  # noqa: BLE001 — anything else is worth a retry
        db.rollback()
        logger.exception("media job %s attempt %s failed", job.upload_id, job.attempts)
        job = db.query(models.MediaProcessingJob).filter_by(id=job_id).first()
        target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
        if job.attempts < job.max_attempts:
            job.status = "queued"
            job.error = f"attempt {job.attempts}: {exc}"[:500]
            job.next_attempt_at = _now() + timedelta(
                seconds=BACKOFF_SECONDS[min(job.attempts - 1, len(BACKOFF_SECONDS) - 1)])
            job.locked_at = job.locked_by = None
            job.progress = 0
            db.commit()
        else:
            _fail(db, job, target, str(exc), permanent=False)
        return

    job.status, job.progress, job.result = "completed", 100, result
    job.error, job.completed_at, job.locked_at, job.locked_by = None, _now(), None, None
    db.commit()
    _content_job_done(db, job)
    _pregenerate_qualities(db, job)


def _process_language_tracks(db: Session, job: models.MediaProcessingJob, target) -> None:
    """Extra audio languages of a published reel / long video. Whatever
    happens here, the video itself stays live and unchanged."""
    job_id, kind, content_id = job.id, job.target_type, job.target_id
    busy = db.query(models.MediaProcessingJob.id).filter(
        models.MediaProcessingJob.target_type == kind, models.MediaProcessingJob.target_id == content_id,
        models.MediaProcessingJob.kind == LANGUAGE_JOB, models.MediaProcessingJob.status == "processing",
        models.MediaProcessingJob.id < job_id).first()
    if busy:                                   # one at a time per video
        job.status, job.attempts, job.next_attempt_at = "queued", max(0, job.attempts - 1), _now() + timedelta(seconds=5)
        job.locked_at = job.locked_by = None
        db.commit()
        return
    error = None
    try:
        content_audio_service.build_language_tracks(db, kind, target)
    except Exception as exc:  # noqa: BLE001 - disk, FFmpeg...: worth another try
        db.rollback()
        logger.exception("audio tracks of %s %s failed", kind, content_id)
        error = str(exc)[:500]
    job = db.get(models.MediaProcessingJob, job_id)
    job.locked_at = job.locked_by = None
    if error is not None and job.attempts < job.max_attempts:
        job.status, job.error = "queued", error
        job.next_attempt_at = _now() + timedelta(seconds=BACKOFF_SECONDS[min(job.attempts - 1, len(BACKOFF_SECONDS) - 1)])
    else:
        job.status, job.error, job.completed_at = "failed" if error else "completed", error, _now()
        job.progress = job.progress if error else 100
    db.commit()
    if job.status == "failed":
        content_audio_service.fail_language_tracks(db, kind, content_id)


def _run(db: Session, job: models.MediaProcessingJob, target) -> dict:
    path = media_service._local_path_from_url(job.source_url)
    if path is None or not path.is_file():
        raise PermanentMediaError("Uploaded file is missing")

    if job.target_type == "video" and job.kind == "video_create":
        meta = media_service.get_video_metadata(job.source_url)
        if meta is None:
            raise PermanentMediaError("Could not read video metadata")
        from app.routers.long_video_routes import VIDEO_MAX_SECONDS
        if meta["duration_seconds"] > VIDEO_MAX_SECONDS:
            raise PermanentMediaError("Videos must be no longer than 420 seconds (7 minutes)")
        if meta["width"] <= meta["height"]:
            raise PermanentMediaError("Videos must be horizontal (width must be greater than height)")
    elif job.target_type == "video" or job.kind == "lifecycle_upload":
        meta = media_service.get_video_metadata(job.source_url)
        if meta is None:
            raise PermanentMediaError("Could not read video metadata")
    else:  # reel_create: duration is stored on the reel; width/height go in job.result
        meta = media_service.get_video_metadata(job.source_url) or {
            "duration_seconds": media_service.get_video_duration(job.source_url)}
    job.progress = 50
    db.commit()

    if job.custom_thumbnail_url:
        thumbnail_url = job.custom_thumbnail_url
    else:
        folder = "thumbnails" if job.kind == "reel_create" else "video_thumbnails"
        thumbnail_url = media_service.generate_video_thumbnail(job.source_url, subfolder=folder)
    job.progress = 80
    db.commit()

    # Re-read the target: it may have been edited or deleted meanwhile.
    target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
    if target is None:
        if thumbnail_url and thumbnail_url != job.custom_thumbnail_url:
            media_service.delete_media_file(thumbnail_url)
        raise PermanentMediaError("Upload was deleted before processing finished")
    if target.video_url != job.source_url:
        # A newer upload replaced this file; this job's output is obsolete.
        if thumbnail_url and thumbnail_url != job.custom_thumbnail_url:
            media_service.delete_media_file(thumbnail_url)
        return {"superseded": True}

    target.thumbnail_url = thumbnail_url
    target.duration_seconds = meta.get("duration_seconds")
    if job.target_type == "video":
        target.file_size = path.stat().st_size
        target.width, target.height = meta.get("width"), meta.get("height")
        if target.width and target.height:
            target.aspect_ratio = f"{target.width}:{target.height}"
            target.orientation = "horizontal" if target.width > target.height else "vertical"
    if job.kind == "lifecycle_upload":
        # Lifecycle contract: the upload stays PROCESSING after the background
        # work; the app calls POST .../complete to make it READY (complete
        # refuses while the job is still queued/processing, see
        # upload_lifecycle_routes._require_processed).
        # READY must mean "phones can play it", so convert it here.
        from app.services import video_render_service
        try:
            video_render_service.make_playable(target)
        except video_render_service.RenderError as exc:
            raise RenderFailed(str(exc)) from exc

    target.upload_progress = 100
    render = None
    if job.kind in ("reel_create", "video_create"):
        # Apply the editor settings / selected audio saved with the upload.
        from app.services import video_render_service

        try:
            render = video_render_service.apply_to_row(
                db, target, source_url=job.source_url, regenerate_thumbnail=not job.custom_thumbnail_url)
        except video_render_service.RenderError as exc:
            raise RenderFailed(str(exc)) from exc
        if render is not None:
            thumbnail_url = target.thumbnail_url
            # The published file is the render: report its real size (crop /
            # rotation change it; reels have no width/height columns to read).
            rendered = media_service.get_video_metadata(target.video_url) or {}
            meta = {**meta, "duration_seconds": target.duration_seconds,
                    "width": getattr(target, "width", None) or rendered.get("width") or meta.get("width"),
                    "height": getattr(target, "height", None) or rendered.get("height") or meta.get("height")}
    if render is None:      # the upload itself is played, maybe converted: report the real file
        meta = media_service.get_video_metadata(target.video_url) or meta
    if job.kind in ("reel_create", "video_create"):
        target.upload_status = "PUBLISHED"
    db.commit()
    if job.kind in ("reel_create", "video_create"):
        from app.services import notification_events
        notification_events.content_published(db, job.target_type, job.target_id)
    out = {
        "video_url": target.video_url if render else job.source_url, "thumbnail_url": thumbnail_url,
        "duration_seconds": meta.get("duration_seconds"),
        "width": meta.get("width"), "height": meta.get("height"),
    }
    if render is not None:
        out.update({"render": True, "original_url": job.source_url, "fingerprint": render.get("fingerprint"),
                    "applied": render.get("applied", []), "skipped": render.get("skipped", []),
                    "settings": render.get("settings")})
    return out


def _process_render(db: Session, job: models.MediaProcessingJob, target) -> None:
    """Re-render after an edit (queued by video_render_service when the
    request asked for async processing). A failure never takes a published
    upload down: it keeps playing its previous file and the job records why."""
    from app.services import video_render_service

    if target is None:
        _fail(db, job, None, "Upload was deleted before rendering", permanent=False)
        return
    try:
        result = video_render_service.apply_to_row(db, target, source_url=job.source_url)
    except Exception as exc:  # noqa: BLE001 — RenderError or anything unexpected
        db.rollback()
        logger.error("render job %s failed: %s", job.upload_id, exc)
        job = db.query(models.MediaProcessingJob).filter_by(id=job.id).first()
        job.status, job.error = "failed", f"Rendering failed: {exc}"[:500]
        job.locked_at = job.locked_by = None
        job.completed_at = _now()
        db.commit()
        return
    job.status, job.progress = "completed", 100
    job.result = result or {"render": True, "video_url": target.video_url, "applied": [], "skipped": [],
                            "nothing_to_render": True}
    job.error, job.completed_at, job.locked_at, job.locked_by = None, _now(), None, None
    db.commit()
    _pregenerate_qualities(db, job)


# Set while a MediaWorker thread runs a job (see MediaWorker._loop).
_worker_ctx = threading.local()
_quality_pool = None
_quality_pool_lock = threading.Lock()


def _quality_executor():
    """Renditions get their own thread(s) (MEDIA_QUALITY_THREADS, default 1):
    transcoding 144p-720p takes far longer than reading metadata and making a
    thumbnail, and done in the upload workers it kept new uploads queued
    (PROCESSING with no thumbnail/duration) until earlier renditions finished."""
    global _quality_pool
    with _quality_pool_lock:
        if _quality_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _quality_pool = ThreadPoolExecutor(max_workers=max(1, int(os.getenv("MEDIA_QUALITY_THREADS", "1"))),
                                               thread_name_prefix="media-quality")
        return _quality_pool


def _generate_variants_safely(vqs, job_ref: str, *args) -> None:
    try:
        vqs.generate_variants(*args)
    except Exception:  # noqa: BLE001
        logger.exception("quality pre-generation failed for job %s", job_ref)


def _pregenerate_qualities(db: Session, job: models.MediaProcessingJob) -> None:
    """Warm the 144p–720p renditions served by the quality APIs. Best
    effort: a rendition failure never fails the upload. The renditions are
    claimed here ("processing" rows, so GET .../qualities reports them as
    in progress); in a worker thread the transcoding is handed to the
    rendition thread so the upload workers are free for the next upload."""
    if os.getenv("MEDIA_PREGENERATE_QUALITIES", "1").lower() not in {"1", "true", "yes"}:
        return
    if (job.result or {}).get("superseded"):
        return
    try:
        from app.services import video_quality_service as vqs
        # Renditions are made from what is actually published (the render).
        source = (job.result or {}).get("video_url") or job.source_url
        _payload, todo = vqs.describe(db, job.target_type, job.target_id, source)
        if not todo:
            return
        args = (job.target_type, job.target_id, source, todo, db.get_bind())
        if getattr(_worker_ctx, "active", False):
            _quality_executor().submit(_generate_variants_safely, vqs, job.upload_id, *args)
        else:  # inline callers (run_pending from tests / scripts) keep the old behaviour
            _generate_variants_safely(vqs, job.upload_id, *args)
    except Exception:  # noqa: BLE001
        logger.exception("quality pre-generation failed for job %s", job.upload_id)


def _fail(db: Session, job, target, message: str, *, permanent: bool) -> None:
    job.status, job.error = "failed", message[:500]
    job.locked_at = job.locked_by = None
    job.completed_at = _now()
    if target is not None and target.video_url == job.source_url:
        target.upload_status = "FAILED"
    if permanent:
        # Nothing can make this file work: free the disk now.
        media_service.delete_media_file(job.source_url)
        if target is not None and target.video_url == job.source_url:
            target.video_url = None
    db.commit()
    _content_job_done(db, job)


def retry(db: Session, job: models.MediaProcessingJob) -> None:
    path = media_service._local_path_from_url(job.source_url)
    if path is None or not path.is_file():
        raise FileNotFoundError("The original file is no longer available; upload it again")
    target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
    if target is None:
        raise FileNotFoundError("The upload was deleted")
    job.status, job.attempts, job.progress = "queued", 0, 0
    job.error = job.next_attempt_at = job.completed_at = None
    if not (job.kind == "render" and (target.upload_status or "").upper() == "PUBLISHED"):
        # a re-render of a published upload keeps it online meanwhile
        target.upload_status = "PROCESSING"
    db.commit()
    notify()


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------

def keep_alive(db: Session) -> None:
    if _active:
        db.query(models.MediaProcessingJob).filter(
            models.MediaProcessingJob.id.in_(list(_active)), models.MediaProcessingJob.status == "processing",
            models.MediaProcessingJob.locked_by == WORKER_ID,
        ).update({"locked_at": _now()}, synchronize_session=False)
        db.commit()


def recover_stale(db: Session) -> int:
    Job = models.MediaProcessingJob
    # Only this server's jobs are taken over quickly: another server sharing
    # the database may run a version that doesn't mark its jobs alive.
    abandoned = (Job.status == "processing", or_(
        Job.locked_at < _now() - STALE_AFTER,
        and_(Job.locked_by.startswith(f"{socket.gethostname()}:", autoescape=True), Job.locked_at < _now() - DEAD_AFTER)))
    stale = db.query(Job).filter(*abandoned).all()
    for job in stale:
        if job.attempts < job.max_attempts:
            db.query(Job).filter(Job.id == job.id, *abandoned).update({     # unless another process was faster
                "status": "queued", "locked_at": None, "locked_by": None,
                "error": "worker stopped while processing; re-queued"}, synchronize_session=False)
        else:
            target = None if job.kind in (UPLOAD_JOB, *NOTIFICATION_JOBS) else (
                db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first())
            _fail(db, job, target, "worker stopped while processing", permanent=False)
    db.commit()
    _recover_uploads(db)
    return len(stale)


def cleanup(db: Session) -> dict:
    """Remove originals of long-failed jobs and abandoned chunk files."""
    removed_files = 0
    cutoff = _now() - FAILED_RETENTION
    old_failed = (
        db.query(models.MediaProcessingJob)
        .filter(models.MediaProcessingJob.status == "failed",
                models.MediaProcessingJob.completed_at < cutoff)
        .all()
    )
    for job in old_failed:
        path = media_service._local_path_from_url(job.source_url)
        if path is not None and path.is_file():
            target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
            # Never delete a file a (re-)processed record still plays.
            if target is None or target.upload_status == "FAILED":
                media_service.delete_media_file(job.source_url)
                removed_files += 1
    db.commit()
    chunk_root = chunk_dir()
    if chunk_root.is_dir():
        limit = time.time() - CHUNK_RETENTION.total_seconds()
        for part in chunk_root.glob("*.part"):
            try:
                if part.stat().st_mtime < limit:
                    part.unlink()
                    removed_files += 1
            except OSError:
                pass
    return {"removed_files": removed_files}


def chunk_dir():
    # Outside STATIC_ROOT on purpose: partial uploads must not be served.
    return media_service.STATIC_ROOT.parent / "upload_chunks"


# ---------------------------------------------------------------------------
# Background uploads (POST /api/uploads): post, reel, long video, story
#
#   CREATED -> UPLOADING -> UPLOADED -> PROCESSING -> READY
#                                                  -> FAILED (can be retried) | REJECTED
#   CANCELLED by the user, EXPIRED when never finished
#
# The app uploads the parts straight to private object storage. The worker
# then checks and compresses the files and hands them to the same functions
# that serve POST /api/posts, /api/reels, /api/videos and /api/stories, so
# captions, tags, mentions, editor rendering, qualities and the 24-hour story
# life all come from the existing code.
# ---------------------------------------------------------------------------

ACTIVE_UPLOADS = ("CREATED", "UPLOADING", "UPLOADED", "PROCESSING")
UPLOAD_STATUSES = ACTIVE_UPLOADS + ("READY", "FAILED", "REJECTED", "CANCELLED", "EXPIRED")
MB = 1024 * 1024
UPLOAD_PART_BYTES = max(5, int(os.getenv("UPLOAD_PART_MB", "8"))) * MB         # 5 MB is the storage's own minimum
UPLOAD_URL_SECONDS = int(os.getenv("UPLOAD_URL_TTL_SECONDS", "3600"))
UPLOAD_EXPIRES = timedelta(hours=int(os.getenv("UPLOAD_SESSION_TTL_HOURS", "48")))
UPLOAD_RAW_RETENTION = timedelta(hours=int(os.getenv("UPLOAD_RAW_RETENTION_HOURS", "24")))
MAX_ACTIVE_UPLOADS = int(os.getenv("UPLOAD_MAX_ACTIVE_PER_USER", "20"))
MAX_POST_FILES = int(os.getenv("UPLOAD_MAX_POST_FILES", "10"))
UPLOAD_JOB = "upload_session"
_LABELS = {"post": "post", "reel": "reel", "video": "video", "story": "story"}


class UploadRejected(Exception):
    """The file breaks a rule: it can't be published, and retrying won't help."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _JobTaken(Exception):
    """This worker was so slow that the job was given to another one."""


def _create_function(content_type: str):
    """The existing endpoint function that creates this kind of content."""
    from app.routers import content_routes, long_video_routes, story_routes

    return {"post": content_routes.create_post, "reel": content_routes.create_reel,
            "video": long_video_routes.create_video, "story": story_routes.create_story}[content_type]


def _content_model(content_type: str):
    return {"post": models.Post, "reel": models.Reel, "video": models.Video, "story": models.Story}[content_type]


_metadata_models: dict[str, type] = {}


def metadata_model(content_type: str):
    """Pydantic model of the create endpoint's own form fields, so `metadata`
    takes exactly what the normal upload form takes."""
    if content_type not in _metadata_models:
        import inspect

        from pydantic import ConfigDict, create_model

        skip = {"file", "files", "clips", "thumbnail", "request", "db", "current_user"}
        fields = {name: (p.annotation, p.default)
                  for name, p in inspect.signature(_create_function(content_type)).parameters.items() if name not in skip}
        _metadata_models[content_type] = create_model(
            f"{content_type.capitalize()}UploadMetadata", __config__=ConfigDict(extra="forbid"), **fields)
    return _metadata_models[content_type]


def _form_value(name: str, value, annotation: str):
    """Form fields are text; JSON clients may send real lists, objects and numbers."""
    if isinstance(value, dict):
        return json.dumps(value)
    if isinstance(value, list) and "list" not in annotation:
        if name.endswith("_user_ids"):
            return ",".join(str(v) for v in value)
        return json.dumps(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "str" in annotation \
            and "int" not in annotation and "float" not in annotation:
        return str(value)
    return value


def check_metadata(db: Session, user: models.User, content_type: str, metadata: dict, media_count: int) -> dict:
    """The metadata as it will be given to the create function; 400 when a
    field is unknown or wrong, before the user spends time uploading."""
    from types import SimpleNamespace

    from pydantic import ValidationError

    from app.routers import content_routes, story_routes
    from app.services import editor_filters, editor_state_service, tag_service, video_render_service

    model = metadata_model(content_type)
    values = {k: _form_value(k, v, str(model.model_fields[k].annotation) if k in model.model_fields else "")
              for k, v in metadata.items() if v is not None}
    try:
        checked = model.model_validate(values)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(p) for p in ("metadata", *err["loc"]))
        what = "is not a field of this content type" if err["type"] == "extra_forbidden" else err["msg"]
        raise HTTPException(400, f"{where}: {what}")
    if content_type == "reel":
        content_routes.require_title(checked.title)
    if content_type == "video" and not checked.title.strip():
        raise HTTPException(400, "title is required")
    if getattr(checked, "language", None):
        content_audio_service.track_language(checked.language)
    if content_type == "story":
        story_routes._parse_editor_state(checked.editor_state)
    else:
        state = editor_state_service.parse_form_value(checked.editor_state)
        if content_type != "post":
            video_render_service.require_supported_filters(state)
            editor_filters.require_valid(checked.filter_id)
        tag_ids = content_routes._form_id_list(checked.tag_user_ids, "tag_user_ids")
        if tag_ids:
            owner = SimpleNamespace(user=user, visibility=getattr(checked, "visibility", None))
            tag_service.assert_can_tag(db, user, content_type, owner, tag_ids)
    if getattr(checked, "media_captions", None) and len(checked.media_captions) > media_count:
        raise HTTPException(400, "media_captions cannot contain more captions than uploaded files")
    return checked.model_dump(mode="json", exclude_unset=True)


def _file_limit(content_type: str, mime_type: str) -> int:
    """Same limits as the normal upload endpoints."""
    if mime_type in media_service.ALLOWED_IMAGE_TYPES:
        return media_service.MAX_IMAGE_BYTES
    if content_type == "video":
        from app.routers.long_video_routes import VIDEO_MAX_BYTES
        return VIDEO_MAX_BYTES
    return media_service.MAX_VIDEO_BYTES


def _check_files(content_type: str, files: list[dict]) -> None:
    media = [f for f in files if f["role"] == "media"]
    tracks = [f for f in files if f["role"] == "audio"]
    if tracks and content_type not in ("reel", "video"):
        raise HTTPException(400, "Only a reel or a long video takes extra audio tracks")
    if len(tracks) > content_audio_service.MAX_LANGUAGE_TRACKS:
        raise HTTPException(400, f"A video can have at most {content_audio_service.MAX_LANGUAGE_TRACKS} extra audio tracks")
    covers = [f for f in files if f["role"] == "cover"]
    most = {"post": MAX_POST_FILES, "story": 1}.get(content_type, 10)          # reels / long videos: up to 10 clips
    if not 1 <= len(media) <= most:
        raise HTTPException(400, f"A {content_type} takes 1 to {most} media files" if most > 1 else f"A {content_type} takes one media file")
    if covers and (content_type not in ("reel", "video") or len(covers) > 1):
        raise HTTPException(400, "Only a reel or a long video takes a cover, and only one")
    images, videos = media_service.ALLOWED_IMAGE_TYPES, media_service.ALLOWED_VIDEO_TYPES
    for f in files:
        if f["role"] == "audio":
            f["mime_type"] = content_audio_service.audio_mime(f["mime_type"])
            if f["mime_type"] not in media_service.ALLOWED_AUDIO_TYPES:
                raise HTTPException(400, f"Unsupported file type '{f['mime_type']}'. Allowed: {', '.join(sorted(media_service.ALLOWED_AUDIO_TYPES))}")
            if f["size_bytes"] > media_service.MAX_AUDIO_BYTES:
                raise HTTPException(400, f"{f['file_name']} is too large: max {media_service.MAX_AUDIO_BYTES // MB}MB")
            if not f["language_code"]:
                raise HTTPException(400, f"language_code is required for the audio track {f['file_name']}")
            continue
        if f["language_code"]:
            raise HTTPException(400, "language_code belongs to audio files; the video's own language is metadata.language")
        is_image = f["mime_type"] in images
        if not is_image and f["mime_type"] not in videos:
            raise HTTPException(400, f"Unsupported file type '{f['mime_type']}'. Allowed: {', '.join(sorted(images | videos))}")
        if f["role"] == "cover" and not is_image:
            raise HTTPException(400, "The cover must be an image")
        if f["role"] == "media" and is_image and content_type in ("reel", "video"):
            raise HTTPException(400, f"A {content_type} must be a video file")
        limit = _file_limit(content_type, f["mime_type"])
        if f["size_bytes"] > limit:
            raise HTTPException(400, f"{f['file_name']} is too large: max {limit // MB}MB")


def _audio_languages(content_type: str, metadata: dict, files: list[dict]) -> dict[str, str]:
    """{file position: language code} of the extra audio tracks."""
    result = {}
    for position, f in enumerate(files):
        if f["role"] == "audio":
            info = content_audio_service.track_language(f["language_code"])
            if info["language_code"] in result.values():
                raise HTTPException(400, f"There are two {info['language']} audio tracks")
            result[str(position)] = info["language_code"]
    if result:
        if not metadata.get("language"):
            raise HTTPException(400, "metadata.language (the original video language) is required with extra audio tracks")
        original = content_audio_service.track_language(metadata["language"])
        if original["language_code"] in result.values():
            raise HTTPException(400, f"{original['language']} is the original language of this video")
    return result


def create_upload(db: Session, user: models.User, client_upload_id: str, content_type: str,
                  metadata: dict, files: list[dict]) -> tuple[models.UploadSession, bool]:
    """(session, created). The same client_upload_id always gives the same session."""
    from sqlalchemy.exc import IntegrityError

    def existing():
        return db.query(models.UploadSession).filter_by(user_id=user.id, client_upload_id=client_upload_id).first()

    def same_request(row) -> bool:
        return (row.content_type == content_type and row.content_metadata == clean
                and [(f.role, f.file_name, f.mime_type, f.size_bytes) for f in row.files]
                == [(f["role"], f["file_name"], f["mime_type"], f["size_bytes"]) for f in files])

    media_service.raw_storage()                # 503 before anything is stored
    _check_files(content_type, files)
    clean = check_metadata(db, user, content_type, metadata, sum(f["role"] == "media" for f in files))
    languages = _audio_languages(content_type, clean, files)
    if languages:
        clean["_audio_languages"] = languages
    row = existing()
    if row is None:
        active = db.query(models.UploadSession.id).filter(
            models.UploadSession.user_id == user.id, models.UploadSession.status.in_(ACTIVE_UPLOADS)).count()
        if active >= MAX_ACTIVE_UPLOADS:
            raise HTTPException(429, f"You already have {active} uploads in progress")
        uid = str(uuid.uuid4())
        row = models.UploadSession(
            upload_uid=uid, user_id=user.id, client_upload_id=client_upload_id, content_type=content_type,
            status="CREATED", content_metadata=clean, expires_at=_now() + UPLOAD_EXPIRES)
        for position, f in enumerate(files):
            file_uid = str(uuid.uuid4())
            row.files.append(models.UploadSessionFile(
                file_uid=file_uid, position=position, part_size=UPLOAD_PART_BYTES,
                storage_key=f"raw/{user.id}/{uid}/{file_uid}", **{k: v for k, v in f.items() if k != "language_code"}))
        db.add(row)
        try:
            db.commit()
            return row, True
        except IntegrityError:                 # the same create call, twice at once
            db.rollback()
            row = existing()
            if row is None:
                raise
    if not same_request(row):
        raise HTTPException(409, "This clientUploadId was already used for a different upload")
    return row, False


def owned_upload(db: Session, upload_uid: str, user: models.User) -> models.UploadSession:
    row = db.query(models.UploadSession).filter_by(upload_uid=upload_uid).first()
    if row is None or row.user_id != user.id:
        raise HTTPException(404, "Upload not found")
    if row.status in ("CREATED", "UPLOADING") and _aware(row.expires_at) <= _now():
        _set_upload(db, row, ("CREATED", "UPLOADING"), "EXPIRED")
    return row


def part_count(f: models.UploadSessionFile) -> int:
    return max(1, math.ceil(f.size_bytes / f.part_size))


def _part_bytes(f: models.UploadSessionFile, number: int) -> int:
    return f.part_size if number < part_count(f) else f.size_bytes - f.part_size * (part_count(f) - 1)


def received_parts(f: models.UploadSessionFile) -> dict[int, dict]:
    """Complete parts in storage; a part with the wrong size counts as missing."""
    if f.multipart_id is None or f.is_complete:
        return {}
    parts = media_service.raw_uploaded_parts(f.storage_key, f.multipart_id)
    return {n: p for n, p in parts.items() if n <= part_count(f) and p["Size"] == _part_bytes(f, n)}


def refresh_progress(db: Session, row: models.UploadSession) -> dict[int, list[int]]:
    """Ask the storage what arrived. Returns {file row id: part numbers}."""
    found = {}
    for f in row.files:
        if f.is_complete:
            found[f.id] = list(range(1, part_count(f) + 1))
            continue
        parts = received_parts(f)
        found[f.id] = sorted(parts)
        f.uploaded_bytes = sum(p["Size"] for p in parts.values())
    db.commit()
    return found


def sign_parts(db: Session, row: models.UploadSession, file_uid: str | None, numbers: list[int] | None) -> dict:
    """Signed PUT URLs: for the parts asked for, else for the missing ones.
    Calling it again is also how expired URLs are refreshed."""
    if row.status not in ("CREATED", "UPLOADING"):
        raise HTTPException(409, f"This upload is {row.status}: no more parts can be uploaded")
    f = next((f for f in row.files if f.file_uid == file_uid), None) if file_uid else (row.files[0] if len(row.files) == 1 else None)
    if f is None:
        raise HTTPException(404 if file_uid else 400, "File not found" if file_uid else "file_id is required when there are several files")
    total = part_count(f)
    if numbers and (min(numbers) < 1 or max(numbers) > total):
        raise HTTPException(400, f"part_numbers must be between 1 and {total}")
    client, bucket = media_service.raw_storage()
    if f.multipart_id is None:
        made = client.create_multipart_upload(Bucket=bucket, Key=f.storage_key, ContentType=f.mime_type)["UploadId"]
        won = db.query(models.UploadSessionFile).filter_by(id=f.id, multipart_id=None).update(
            {"multipart_id": made}, synchronize_session=False)
        db.commit()
        if not won:                            # two first calls at once: keep one multipart upload
            client.abort_multipart_upload(Bucket=bucket, Key=f.storage_key, UploadId=made)
        db.refresh(f)
    _set_upload(db, row, ("CREATED",), "UPLOADING")
    done = set() if f.is_complete else set(received_parts(f))
    if f.is_complete:
        numbers = []
    elif not numbers:
        numbers = [n for n in range(1, total + 1) if n not in done]
    numbers = sorted(set(numbers))[:100]
    expires = _now() + timedelta(seconds=UPLOAD_URL_SECONDS)
    return {
        "upload_id": row.upload_uid, "file_id": f.file_uid, "status": row.status, "part_size": f.part_size, "part_count": total,
        "uploaded_parts": list(range(1, total + 1)) if f.is_complete else sorted(done),
        "parts": [{
            "part_number": n, "method": "PUT", "offset": (n - 1) * f.part_size, "size_bytes": _part_bytes(f, n), "expires_at": expires,
            "url": client.generate_presigned_url("upload_part", ExpiresIn=UPLOAD_URL_SECONDS, Params={
                "Bucket": bucket, "Key": f.storage_key, "UploadId": f.multipart_id, "PartNumber": n}),
        } for n in numbers],
    }


def complete_upload(db: Session, row: models.UploadSession) -> list[dict]:
    """Join the parts and queue the processing. Returns what is missing
    (then nothing changed). Safe to call again."""
    from botocore.exceptions import ClientError

    if row.status in ("UPLOADED", "PROCESSING", "READY"):
        return []
    if row.status not in ("CREATED", "UPLOADING"):
        raise HTTPException(409, f"This upload is {row.status} and can't be completed")
    arrived = {f.id: received_parts(f) for f in row.files}
    missing = [{"file_id": f.file_uid, "missing_parts": [n for n in range(1, part_count(f) + 1) if n not in arrived[f.id]]}
               for f in row.files if not f.is_complete]
    missing = [m for m in missing if m["missing_parts"]]
    if missing:
        return missing
    client, bucket = media_service.raw_storage()
    for f in row.files:
        if f.is_complete:
            continue
        try:
            client.complete_multipart_upload(Bucket=bucket, Key=f.storage_key, UploadId=f.multipart_id, MultipartUpload={
                "Parts": [{"PartNumber": n, "ETag": p["ETag"]} for n, p in sorted(arrived[f.id].items())]})
        except ClientError as exc:             # another complete call was first
            if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                raise
        if media_service.raw_object_size(f.storage_key) != f.size_bytes:
            raise HTTPException(409, f"{f.file_name}: the stored file doesn't have the announced size")
        f.is_complete, f.uploaded_bytes = True, f.size_bytes
        db.commit()
    if _set_upload(db, row, ("CREATED", "UPLOADING"), "UPLOADED"):
        _queue_upload(db, row)
    return []


def _queue_upload(db: Session, row: models.UploadSession) -> None:
    enqueue(db, user_id=row.user_id, target_type="upload", target_id=row.id, kind=UPLOAD_JOB, source_url=f"upload:{row.upload_uid}")


def _content_job(db: Session, row: models.UploadSession) -> models.MediaProcessingJob | None:
    """The reel / long-video job that renders and publishes this upload."""
    if row.content_id is None or row.content_type not in ("reel", "video"):
        return None
    return (db.query(models.MediaProcessingJob)
            .filter_by(target_type=row.content_type, target_id=row.content_id, kind=f"{row.content_type}_create")
            .order_by(models.MediaProcessingJob.id.desc()).first())


def _recover_uploads(db: Session) -> None:
    """Background uploads the server stopped on between two steps: no job is
    left that would end them, so the app would wait forever."""
    Job = models.MediaProcessingJob
    for row in db.query(models.UploadSession).filter(
            models.UploadSession.status.in_(("UPLOADED", "PROCESSING")),
            models.UploadSession.updated_at < _now() - DEAD_AFTER).limit(200).all():
        upload_job = (db.query(Job).filter_by(target_type="upload", target_id=row.id, kind=UPLOAD_JOB)
                      .order_by(Job.id.desc()).first())
        jobs = [job for job in (upload_job, _content_job(db, row)) if job is not None]
        if any(job.status in ("queued", "processing") for job in jobs):
            continue
        if jobs and jobs[-1].status == "failed":
            _content_job_done(db, jobs[-1])
        else:       # safe to run again: it never creates the content twice
            enqueue(db, user_id=row.user_id, target_type="upload", target_id=row.id, kind=UPLOAD_JOB,
                    source_url=f"upload:{row.upload_uid}")


def retry_upload(db: Session, row: models.UploadSession) -> None:
    if row.status != "FAILED":
        raise HTTPException(409, f"Only failed uploads can be retried (current status: {row.status})")
    job = _content_job(db, row)
    if job is not None and job.status == "failed":
        try:
            retry(db, job)                     # the file is already here: only render / publish again
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc))
        _set_upload(db, row, ("FAILED",), "PROCESSING", step="rendering")
        return
    if row.raw_deleted_at is not None:
        raise HTTPException(409, "The uploaded files were already removed; start a new upload")
    if _set_upload(db, row, ("FAILED",), "UPLOADED"):
        _queue_upload(db, row)


def cancel_upload(db: Session, user: models.User, row: models.UploadSession) -> None:
    if row.status == "CANCELLED":
        return
    before = row.status
    if not _set_upload(db, row, ("CREATED", "UPLOADING", "UPLOADED", "FAILED"), "CANCELLED"):
        raise HTTPException(409, "This upload is being published and can't be cancelled now" if row.status == "PROCESSING"
                            else f"This upload is {row.status} and can't be cancelled")
    if before == "FAILED" and row.content_id is not None and row.content_type in ("reel", "video"):
        # the reel / video that never went live
        from app.routers import content_routes, long_video_routes
        delete = content_routes.delete_reel if row.content_type == "reel" else long_video_routes.delete_video
        if db.get(_content_model(row.content_type), row.content_id) is not None:
            delete(row.content_id, db, user)
    _remove_raw(db, row)


def _remove_raw(db: Session, row: models.UploadSession) -> bool:
    try:
        for f in row.files:
            media_service.raw_delete(f.storage_key, None if f.is_complete else f.multipart_id)
    except Exception:  # noqa: BLE001 - storage unreachable: housekeeping tries again
        logger.exception("could not remove raw files of upload %s", row.upload_uid)
        return False
    row.raw_deleted_at = _now()
    db.commit()
    return True


# ---- state changes, WebSocket and notifications

def _set_upload(db: Session, row: models.UploadSession, before: tuple, after: str, *, step: str | None = None,
                error: tuple[str, str] | None = None) -> bool:
    """Move the upload to a new status if it still has one of the expected
    ones (atomic), then tell the user's open apps."""
    changed = db.query(models.UploadSession).filter(
        models.UploadSession.id == row.id, models.UploadSession.status.in_(before),
    ).update({
        "status": after, "step": step, "error_code": error[0] if error else None,
        "error_message": error[1][:500] if error else None,
        "finished_at": None if after in ACTIVE_UPLOADS else _now(),
    }, synchronize_session=False)
    db.commit()
    db.refresh(row)
    if changed:
        _announce(db, row)
    return bool(changed)


def _announce(db: Session, row: models.UploadSession) -> None:
    """WebSocket event on every change; a notification (list + push) for
    READY, FAILED and REJECTED. Never breaks the upload itself."""
    import asyncio

    from app.services.notification_service import notify_user
    from app.ws_manager import notification_manager

    label = _LABELS[row.content_type]
    message = {"READY": f"Your {label} is live", "REJECTED": f"Your {label} wasn't published: {row.error_message}",
               "FAILED": f"Your {label} couldn't be published. Open it to try again"}.get(row.status)

    async def send():
        await notification_manager.send_to_user(row.user_id, {"type": "upload_status", "upload": _json_ready(upload_payload(db, row))})
        if message:
            ready = row.status == "READY"
            await notify_user(
                db, user_id=row.user_id, actor=db.get(models.User, row.user_id), notif_type=models.NotificationType.other,
                message=message, target_type=row.content_type if ready else "upload", target_id=row.content_id if ready else row.id,
                push_title="Upload finished" if ready else "Upload problem", to_self=True,
                push_data={"upload_id": row.upload_uid, "client_upload_id": row.client_upload_id, "upload_status": row.status})
    try:
        asyncio.run(send())
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not announce upload %s", row.upload_uid)


def _json_ready(value):
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(value)


def upload_payload(db: Session, row: models.UploadSession, parts: dict[int, list[int]] | None = None) -> dict:
    """The one shape of an upload, in every response and WebSocket event."""
    from app.services import engagement

    total, sent = sum(f.size_bytes for f in row.files), sum(f.uploaded_bytes or 0 for f in row.files)
    files, languages = [], (row.content_metadata or {}).get("_audio_languages") or {}
    for f in row.files:
        item = {"file_id": f.file_uid, "role": f.role, "position": f.position, "file_name": f.file_name, "mime_type": f.mime_type,
                "size_bytes": f.size_bytes, "uploaded_bytes": f.uploaded_bytes or 0, "part_size": f.part_size, "part_count": part_count(f),
                "is_complete": f.is_complete}
        if f.role == "audio":
            item["language_code"] = languages.get(str(f.position))
        if parts is not None:
            have = parts.get(f.id, [])
            item["uploaded_parts"] = have
            item["missing_parts"] = [n for n in range(1, part_count(f) + 1) if n not in set(have)]
        files.append(item)
    content, media, processing = None, None, 100 if row.status == "READY" else 0
    job = _content_job(db, row)
    if row.status == "PROCESSING":
        processing = 50 + job.progress // 2 if job is not None else {"compressing": 15, "moderating": 35, "publishing": 40}.get(row.step, 5)
    if row.content_id is not None and db.get(_content_model(row.content_type), row.content_id) is not None:
        ref = engagement.public_id(db, row.content_type, row.content_id)
        content = {"type": row.content_type, "uid" if row.content_type in ("reel", "video") else "id": ref}
        if job is not None:
            from app.routers.media_job_routes import job_status_payload
            media = job_status_payload(db, job)["media"]         # video_url, thumbnail_url, qualities
        else:
            item = db.get(_content_model(row.content_type), row.content_id)
            media = {"media_url": item.media_url, "media_type": item.media_type}
            if row.content_type == "story":
                content["expires_at"] = _aware(item.expires_at)
            else:
                media["items"] = [{"position": m.position, "media_url": m.media_url, "media_type": m.media_type,
                                   "thumbnail_url": m.thumbnail_url} for m in sorted(item.media_items, key=lambda m: m.position)]
    return {
        "upload_id": row.upload_uid, "client_upload_id": row.client_upload_id, "content_type": row.content_type,
        "status": row.status, "step": row.step,
        "upload_progress": 100 if total and sent >= total else int(sent * 100 / total) if total else 0,
        "processing_progress": processing, "uploaded_bytes": sent, "total_bytes": total, "files": files,
        "content": content, "media": media,
        **({"audio_tracks": [content_audio_service.track_out(t) for t in db.query(models.ContentAudioTrack).filter_by(
            content_type=row.content_type, content_id=row.content_id).order_by(models.ContentAudioTrack.id)] if content else []}
           if languages else {}),
        "error": {"code": row.error_code, "message": row.error_message, "can_retry": row.status == "FAILED"} if row.error_code else None,
        "expires_at": _aware(row.expires_at) if row.status in ("CREATED", "UPLOADING") else None,
        "created_at": _aware(row.created_at), "updated_at": _aware(row.updated_at), "finished_at": _aware(row.finished_at),
    }


# ---- worker step

def _process_upload(db: Session, job: models.MediaProcessingJob) -> None:
    job_id = job.id
    row = db.get(models.UploadSession, job.target_id)

    def finish(status: str, error: str | None = None) -> None:
        done = db.get(models.MediaProcessingJob, job_id)
        done.status, done.progress, done.error = status, 100 if status == "completed" else done.progress, error
        done.completed_at, done.locked_at, done.locked_by = _now(), None, None
        db.commit()

    if row is None or not _set_upload(db, row, ("UPLOADED", "PROCESSING"), "PROCESSING", step="validating"):
        finish("completed")                    # cancelled meanwhile
        return
    try:
        published = _publish_upload(db, row, job)
    except _JobTaken:
        db.rollback()
        logger.warning("upload %s was taken over by another worker", row.upload_uid)
        return
    except UploadRejected as exc:
        db.rollback()
        finish("failed", str(exc)[:500])
        _set_upload(db, row, ("PROCESSING",), "REJECTED", error=(exc.code, str(exc)))
        return
    except HTTPException as exc:               # the create function said no (e.g. the sound was deleted meanwhile)
        db.rollback()
        finish("failed", str(exc.detail)[:500])
        _set_upload(db, row, ("PROCESSING",), "FAILED", error=("PUBLISH_FAILED", str(exc.detail)))
        return
    except Exception as exc:  # noqa: BLE001 - storage, disk, FFmpeg: worth another try
        db.rollback()
        job = db.get(models.MediaProcessingJob, job_id)
        logger.exception("upload %s attempt %s failed", row.upload_uid, job.attempts)
        if job.attempts < job.max_attempts:
            job.status, job.error, job.progress = "queued", f"attempt {job.attempts}: {exc}"[:500], 0
            job.next_attempt_at = _now() + timedelta(seconds=BACKOFF_SECONDS[min(job.attempts - 1, len(BACKOFF_SECONDS) - 1)])
            job.locked_at = job.locked_by = None
            db.commit()
            _set_upload(db, row, ("PROCESSING",), "PROCESSING", step="retrying")
        else:
            finish("failed", str(exc)[:500])
            _set_upload(db, row, ("PROCESSING",), "FAILED", error=("PROCESSING_FAILED", "The file could not be processed"))
        return
    finish("completed")
    if published:
        _set_upload(db, row, ("PROCESSING",), "READY")


def _publish_upload(db: Session, row: models.UploadSession, job: models.MediaProcessingJob) -> bool:
    """Files from storage -> checked -> compressed -> moderated -> created.
    True: live now. False: a reel / long video whose own media job (render,
    thumbnail, qualities) publishes it; _content_job_done() follows."""
    import asyncio
    import inspect
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    from sqlalchemy import event
    from starlette.datastructures import Headers, UploadFile

    from app.services import moderation_service

    Model = _content_model(row.content_type)
    if row.content_id is not None and (content := db.get(Model, row.content_id)) is not None:
        # the worker stopped after creating it: never create it twice
        content_audio_service.attach_uploaded_tracks(db, row)
        if row.content_type in ("post", "story"):
            return True
        existing_job = _content_job(db, row)
        if existing_job is None:
            enqueue(db, user_id=row.user_id, target_type=row.content_type, target_id=content.id, kind=f"{row.content_type}_create",
                    source_url=content.video_url, custom_thumbnail_url=content.thumbnail_url)
        _set_upload(db, row, ("PROCESSING",), "PROCESSING", step="rendering")
        return existing_job is not None and existing_job.status == "completed"

    user = db.get(models.User, row.user_id)
    if not user.is_active or user.is_suspended:
        raise UploadRejected("ACCOUNT_UNAVAILABLE", "This account can't publish right now")

    job_pk, attempt = job.id, job.attempts

    def step(name: str) -> None:
        # renew the claim; if the job was re-queued meanwhile, stop before publishing
        if not db.query(models.MediaProcessingJob).filter_by(id=job_pk, status="processing", attempts=attempt).update(
                {"locked_at": _now()}, synchronize_session=False):
            raise _JobTaken()
        db.query(models.UploadSession).filter_by(id=row.id, status="PROCESSING").update({"step": name}, synchronize_session=False)
        db.commit()
        db.refresh(row)
        _announce_step(row)

    root = chunk_dir()
    root.mkdir(parents=True, exist_ok=True)
    handles = []
    with tempfile.TemporaryDirectory(prefix="upload-", dir=root) as folder:
        client, bucket = media_service.raw_storage()
        ready = []
        for f in (f for f in row.files if f.role != "audio"):
            path = Path(folder) / f.file_uid
            client.download_file(bucket, f.storage_key, str(path))
            try:
                if f.mime_type in media_service.ALLOWED_IMAGE_TYPES:
                    media_service.check_raw_image(path)
                    ready.append((f, path, None))
                else:
                    info = media_service.probe_raw_video(path)
                    if row.content_type == "video" and sum(x.role == "media" for x in row.files) == 1:
                        _check_long_video(info)
                    ready.append((f, path, info))
            except ValueError as exc:
                raise UploadRejected("INVALID_MEDIA", f"{f.file_name}: {exc}") from exc
        step("compressing")
        small = [(f, *(media_service.compress_image(path, f.mime_type) if info is None else media_service.compress_video(path, info)))
                 for f, path, info in ready]
        step("moderating")
        for f, path, mime in small:
            reason = moderation_service.moderate_media(path, "image" if mime.startswith("image/") else "video")
            if reason:
                raise UploadRejected("MODERATION", reason)
        step("publishing")

        def upload_file(f, path, mime) -> UploadFile:
            handles.append(open(path, "rb"))
            name = Path(f.file_name).stem + {"image/jpeg": ".jpg", "video/mp4": ".mp4"}.get(mime, "." + mime.split("/")[1])
            return UploadFile(handles[-1], size=path.stat().st_size, filename=name, headers=Headers({"content-type": mime}))

        media = [upload_file(*x) for x in small if x[0].role == "media"]
        cover = next((upload_file(*x) for x in small if x[0].role == "cover"), None)
        values = metadata_model(row.content_type).model_validate(
            {k: v for k, v in (row.content_metadata or {}).items() if not k.startswith("_")}).model_dump()
        if row.content_type == "post":
            values.update(file=None, files=media)
        elif row.content_type == "story":
            values.update(file=media[0])
        else:
            # answers at once and leaves rendering to the reel / video job in this same queue
            values.update(file=media[0] if len(media) == 1 else None, clips=media if len(media) > 1 else None, thumbnail=cover,
                          request=SimpleNamespace(query_params={"processing": "async"}, headers={}))

        def remember(session, _context) -> None:
            # in the same transaction as the new row, so a restart can't publish twice
            for item in session.new:
                if isinstance(item, Model):
                    session.execute(models.UploadSession.__table__.update()
                                    .where(models.UploadSession.id == upload_pk).values(content_id=item.id))

        upload_pk = row.id
        event.listen(db, "after_flush", remember)
        try:
            create = _create_function(row.content_type)
            result = create(**values, db=db, current_user=user)
            if inspect.isawaitable(result):
                async def run():
                    return await result
                asyncio.run(run())
        finally:
            event.remove(db, "after_flush", remember)
            for handle in handles:
                handle.close()
    db.refresh(row)
    if row.content_type in ("post", "story"):
        return True
    content_audio_service.attach_uploaded_tracks(db, row)
    done = _content_job(db, row)               # another worker thread may already be finished with it
    if done is not None and done.status == "completed":
        return True
    if done is None or done.status != "failed":
        step("rendering")
    return False


def _announce_step(row: models.UploadSession) -> None:
    import asyncio

    from app.ws_manager import notification_manager
    try:
        asyncio.run(notification_manager.send_to_user(row.user_id, {"type": "upload_progress", "upload_id": row.upload_uid,
                    "client_upload_id": row.client_upload_id, "status": row.status, "step": row.step}))
    except Exception:  # noqa: BLE001
        logger.exception("could not announce upload step")


def _check_long_video(info: dict) -> None:
    """The long-video rules of POST /api/videos."""
    from app.routers.long_video_routes import VIDEO_MAX_SECONDS
    if info["duration"] > VIDEO_MAX_SECONDS:
        raise UploadRejected("VIDEO_TOO_LONG", f"Videos must be no longer than {VIDEO_MAX_SECONDS:g} seconds")
    if info["width"] <= info["height"]:
        raise UploadRejected("VIDEO_NOT_HORIZONTAL", "Videos must be horizontal (width must be greater than height)")


def _content_job_done(db: Session, job: models.MediaProcessingJob) -> None:
    """A reel / long-video job ended: update the upload it came from."""
    if job.kind == UPLOAD_JOB:                 # the worker died on every attempt
        row = db.get(models.UploadSession, job.target_id)
        if row is not None and job.status == "failed":
            _set_upload(db, row, ("UPLOADED", "PROCESSING"), "FAILED", error=("PROCESSING_FAILED", "The file could not be processed"))
        return
    if job.kind == LANGUAGE_JOB:               # its worker died on every attempt
        content_audio_service.fail_language_tracks(db, job.target_type, job.target_id)
        return
    if job.kind not in ("reel_create", "video_create"):
        return
    content = db.get(_target_model(job.target_type), job.target_id)
    if job.status == "completed" and content is not None and db.query(models.ContentAudioTrack.id).filter_by(
            content_type=job.target_type, content_id=job.target_id, status="PROCESSING").first() is not None:
        content_audio_service.queue_language_job(db, job.target_type, content)
    row = db.query(models.UploadSession).filter_by(content_type=job.target_type, content_id=job.target_id).first()
    if row is None:
        return
    if job.status == "completed":
        _set_upload(db, row, ("PROCESSING", "FAILED"), "READY")
    elif job.status == "failed":
        _set_upload(db, row, ("PROCESSING",), "FAILED", error=("PROCESSING_FAILED", job.error or "Processing failed"))


def cleanup_uploads(db: Session) -> dict:
    """Expire uploads nobody finished, and empty the raw storage of finished ones."""
    counts = {"expired": 0, "raw_removed": 0}
    late = db.query(models.UploadSession).filter(
        models.UploadSession.status.in_(("CREATED", "UPLOADING")), models.UploadSession.expires_at <= _now()).limit(200).all()
    for row in late:
        counts["expired"] += _set_upload(db, row, ("CREATED", "UPLOADING"), "EXPIRED")
    old = db.query(models.UploadSession).filter(
        models.UploadSession.raw_deleted_at.is_(None),
        or_(models.UploadSession.status.in_(("CANCELLED", "EXPIRED")),
            (models.UploadSession.status.in_(("READY", "FAILED", "REJECTED")))
            & (models.UploadSession.finished_at <= _now() - UPLOAD_RAW_RETENTION))).limit(200).all()
    for row in old:
        counts["raw_removed"] += _remove_raw(db, row)
    return counts


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def notify_push() -> None:
    _push_wakeup.set()


def notify_fan_out() -> None:
    _fan_out_wakeup.set()


def push_worker_running() -> bool:
    """Whether this process has a thread that sends prepared pushes."""
    return _worker is not None and _worker.is_running()


def run_push(session_factory) -> int:
    """Everything there is to do for notifications: queued fan-outs, then the
    pushes that are due. Returns how much was done."""
    return run_fan_out(session_factory) + run_due_pushes(session_factory)


def run_due_pushes(session_factory) -> int:
    from app.services import push_service

    db = session_factory()
    try:
        done = 0
        while (count := push_service.run_due(db)):
            done += count
        return done
    finally:
        db.close()


def run_fan_out(session_factory) -> int:
    """Queued notifications to followers: new stories, posts and reels."""
    from app.services import notification_events, notification_service

    done = 0
    db = session_factory()
    try:
        while (job_id := next((i for kind in NOTIFICATION_JOBS if (i := claim_next(db, kind))), None)) is not None:
            job = db.get(models.MediaProcessingJob, job_id)
            _active.add(job_id)
            try:
                if job.kind == PUSH_JOB:
                    count = notification_service.notify_new_story(db, job.target_id)
                else:
                    count = notification_events.run_content_job(db, job.target_type, job.target_id)
                job.status, job.progress, job.completed_at, job.result = "completed", 100, _now(), {"notified": count}
                db.commit()
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.exception("notifications to followers failed (job %s)", job_id)
                job = db.get(models.MediaProcessingJob, job_id)
                if job.attempts < job.max_attempts:     # goes on with whoever wasn't notified yet
                    job.status, job.error = "queued", str(exc)[:500]
                    job.next_attempt_at = _now() + timedelta(seconds=BACKOFF_SECONDS[job.attempts - 1])
                    db.commit()
                else:
                    _fail(db, job, None, str(exc), permanent=False)
            finally:
                _active.discard(job_id)
            done += 1
    finally:
        db.close()
    return done


def run_pending(session_factory, limit: int | None = None) -> int:
    """Process queued jobs until none are due (used by workers and tests)."""
    done = 0
    while limit is None or done < limit:
        db = session_factory()
        try:
            job_id = claim_next(db)
            if job_id is None:
                return done
            _active.add(job_id)
            try:
                process(db, job_id)
            finally:
                _active.discard(job_id)
            done += 1
        finally:
            db.close()
    return done


class MediaWorker:
    def __init__(self, session_factory, threads: int):
        self.session_factory = session_factory
        self.threads = threads
        self._stop = threading.Event()
        self._pool: list[threading.Thread] = []
        self._housekeeping_at = 0.0

    def start(self) -> None:
        for i in range(self.threads):
            t = threading.Thread(target=self._loop, name=f"media-worker-{i}", daemon=True)
            t.start()
            self._pool.append(t)
        # Two threads: a post by someone with many followers must not hold up
        # the push of a direct message.
        for name, run, wakeup in (("push-worker", run_due_pushes, _push_wakeup),
                                  ("fan-out-worker", run_fan_out, _fan_out_wakeup)):
            t = threading.Thread(target=self._notification_loop, args=(run, wakeup), name=name, daemon=True)
            t.start()
            self._pool.append(t)
        t = threading.Thread(target=self._watch, name="job-watch", daemon=True)
        t.start()
        self._pool.append(t)
        logger.info("media worker started with %s thread(s)", self.threads)

    def stop(self) -> None:
        self._stop.set()
        _wakeup.set()
        _push_wakeup.set()
        _fan_out_wakeup.set()

    def is_running(self) -> bool:
        return bool(self._pool) and not self._stop.is_set()

    def _notification_loop(self, run, wakeup: threading.Event) -> None:
        while not self._stop.is_set():
            wakeup.clear()      # before the work: what is added meanwhile wakes it again
            try:
                run(self.session_factory)
            except Exception:  # noqa: BLE001 - a worker thread must never die
                logger.exception("notification worker loop error")
            wakeup.wait(POLL_SECONDS)

    def _watch(self) -> None:
        """Its own thread: the others can be busy with FFmpeg for many minutes."""
        while not self._stop.is_set():
            try:
                db = self.session_factory()
                try:
                    keep_alive(db)
                    recover_stale(db)
                finally:
                    db.close()
            except Exception:  # noqa: BLE001 - a worker thread must never die
                logger.exception("job watch failed")
            self._stop.wait(ALIVE_SECONDS)

    def _housekeeping(self) -> None:
        if time.monotonic() - self._housekeeping_at < 300:
            return
        self._housekeeping_at = time.monotonic()
        db = self.session_factory()
        try:
            cleanup(db)
            cleanup_uploads(db)
        except Exception:  # noqa: BLE001
            logger.exception("media housekeeping failed")
        finally:
            db.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._housekeeping()
                _worker_ctx.active = True
                try:
                    ran = run_pending(self.session_factory, limit=1)
                finally:
                    _worker_ctx.active = False
                if ran == 0:
                    _wakeup.wait(POLL_SECONDS)
                    _wakeup.clear()
            except Exception:  # noqa: BLE001 — a worker thread must never die
                logger.exception("media worker loop error")
                time.sleep(POLL_SECONDS)


_worker: MediaWorker | None = None


def start_worker(session_factory) -> MediaWorker | None:
    global _worker
    threads = int(os.getenv("MEDIA_WORKER_THREADS", "2"))
    if threads <= 0 or _worker is not None:
        return _worker
    _worker = MediaWorker(session_factory, threads)
    _worker.start()
    return _worker


def stop_worker() -> None:
    global _worker
    if _worker is not None:
        _worker.stop()
        _worker = None
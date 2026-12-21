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
    orientation) fails at once. Jobs stuck in `processing` (crashed worker)
    are re-queued after MEDIA_JOB_STALE_MINUTES.
  * Cleanup: a permanently invalid upload's files are deleted immediately;
    a job that failed after retries keeps its original for
    MEDIA_FAILED_RETENTION_HOURS so POST /api/media/jobs/{id}/retry can
    re-run it, then the file is removed. Abandoned chunked-upload parts are
    removed after 24 h.
  * Reuses media_service (ffprobe/FFmpeg/storage) and
    video_quality_service (renditions) unchanged.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models
from app.services import media_service

logger = logging.getLogger("media_jobs")

BACKOFF_SECONDS = [30, 120, 600]
STALE_AFTER = timedelta(minutes=int(os.getenv("MEDIA_JOB_STALE_MINUTES", "30")))
FAILED_RETENTION = timedelta(hours=int(os.getenv("MEDIA_FAILED_RETENTION_HOURS", "24")))
CHUNK_RETENTION = timedelta(hours=24)
POLL_SECONDS = float(os.getenv("MEDIA_WORKER_POLL_SECONDS", "5"))
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

_wakeup = threading.Event()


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
            source_url: str, custom_thumbnail_url: str | None = None) -> models.MediaProcessingJob:
    job = models.MediaProcessingJob(
        upload_id=str(uuid.uuid4()), user_id=user_id, target_type=target_type,
        target_id=target_id, kind=kind, source_url=source_url,
        custom_thumbnail_url=custom_thumbnail_url, status="queued", progress=0,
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
        .order_by(models.MediaProcessingJob.id.desc())
        .first()
    )


def claim_next(db: Session) -> int | None:
    now = _now()
    candidates = (
        db.query(models.MediaProcessingJob.id)
        .filter(
            models.MediaProcessingJob.status == "queued",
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
    target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
    if target is None:
        _fail(db, job, None, "Upload was deleted before processing finished", permanent=True)
        return
    if job.kind == "render":
        _process_render(db, job, target)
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
    _pregenerate_qualities(db, job)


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
        pass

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
    if job.kind in ("reel_create", "video_create"):
        target.upload_status = "PUBLISHED"
    db.commit()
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

def recover_stale(db: Session) -> int:
    cutoff = _now() - STALE_AFTER
    stale = (
        db.query(models.MediaProcessingJob)
        .filter(models.MediaProcessingJob.status == "processing",
                models.MediaProcessingJob.locked_at < cutoff)
        .all()
    )
    for job in stale:
        if job.attempts < job.max_attempts:
            job.status, job.locked_at, job.locked_by = "queued", None, None
            job.error = "worker stopped while processing; re-queued"
        else:
            target = db.query(_target_model(job.target_type)).filter_by(id=job.target_id).first()
            _fail(db, job, target, "worker stopped while processing", permanent=False)
    db.commit()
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
# Worker
# ---------------------------------------------------------------------------

def run_pending(session_factory, limit: int | None = None) -> int:
    """Process queued jobs until none are due (used by workers and tests)."""
    done = 0
    while limit is None or done < limit:
        db = session_factory()
        try:
            job_id = claim_next(db)
            if job_id is None:
                return done
            process(db, job_id)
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
        logger.info("media worker started with %s thread(s)", self.threads)

    def stop(self) -> None:
        self._stop.set()
        _wakeup.set()

    def _housekeeping(self) -> None:
        if time.monotonic() - self._housekeeping_at < 300:
            return
        self._housekeeping_at = time.monotonic()
        db = self.session_factory()
        try:
            recover_stale(db)
            cleanup(db)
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
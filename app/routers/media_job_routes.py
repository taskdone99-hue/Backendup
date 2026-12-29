"""Upload processing status, retry, and resumable chunked uploads.

    GET  /api/media/jobs/{upload_id}            processing status + media URLs
    POST /api/media/jobs/{upload_id}/retry      re-run a failed job

    GET  /api/reels/{reel_uid}/upload/chunk     bytes received so far (resume)
    PUT  /api/reels/{reel_uid}/upload/chunk     append one chunk (raw body)
    GET  /api/videos/{video_uid}/upload/chunk
    PUT  /api/videos/{video_uid}/upload/chunk

Chunked uploads stream the raw request body straight to disk — no multipart
parsing, no spooling the whole file, bounded memory — and can resume after a
dropped connection. They work on records created by
POST /api/reels/initiate and POST /api/videos/initiate. The final chunk
answers HTTP 202 with the processing `upload_id`.
"""
import os
import re
import shutil
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import media_jobs, media_service

router = APIRouter(tags=["Media processing"])

_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_FLUSH_BYTES = 1024 * 1024


def job_status_payload(db: Session, job: models.MediaProcessingJob) -> dict:
    model = models.Reel if job.target_type == "reel" else models.Video
    target = db.query(model).filter_by(id=job.target_id).first()
    qualities = []
    if job.status == "completed":
        rows = (
            db.query(models.MediaVariant)
            .filter_by(content_type=job.target_type, content_id=job.target_id, status="ready")
            .all()
        )
        order = {q: i for i, q in enumerate(["144p", "240p", "360p", "480p", "720p"])}
        qualities = [
            {"quality": r.quality, "url": r.url, "width": r.width, "height": r.height}
            for r in sorted(rows, key=lambda r: order.get(r.quality, 99))
            if target is not None and r.source_url == target.video_url
        ]
    done = job.status == "completed"
    result = job.result if isinstance(job.result, dict) else {}
    # Reels have no width/height columns: the size measured while processing
    # is kept in the job result (renders included).
    width = (getattr(target, "width", None) or result.get("width")) if done else None
    height = (getattr(target, "height", None) or result.get("height")) if done else None
    if not done:
        qualities_status = "pending"
    elif target is not None and db.query(models.MediaVariant.id).filter_by(
            content_type=job.target_type, content_id=job.target_id, status="processing").first() is not None:
        qualities_status = "generating"
    elif qualities:
        qualities_status = "ready"
    else:  # nothing pre-generated: GET .../qualities creates renditions on request
        qualities_status = "on_demand"
    return {
        "upload_id": job.upload_id,
        "status": job.status,
        "progress": job.progress,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "error": job.error if job.status in ("failed", "queued") else None,
        "content_type": job.target_type,
        # reels keep record_id; long videos are identified by content_uid only
        **({} if job.target_type == "video" else {"record_id": job.target_id}),
        "content_uid": target.video_uid if target is not None else None,
        "upload_status": target.upload_status if target is not None else None,
        "media": {
            # The original is playable as soon as it's stored; the rest
            # appears once processing completes.
            "video_url": target.video_url if target is not None else None,
            "thumbnail_url": target.thumbnail_url if (target is not None and (done or job.custom_thumbnail_url)) else None,
            "duration_seconds": target.duration_seconds if (target is not None and done) else None,
            "width": width,
            "height": height,
            "qualities": qualities,
            # Additive: pending (still processing) | generating (renditions being
            # made, poll again) | ready | on_demand (made when first requested).
            "qualities_status": qualities_status,
        },
        # Additive: what the server rendered into the file (editor settings
        # + audio), and anything it could not apply. null for jobs that
        # didn't render.
        "render": ({"applied": job.result.get("applied", []), "skipped": job.result.get("skipped", []),
                    "ignored": job.result.get("ignored", []),
                    "original_url": job.result.get("original_url") or job.source_url}
                   if isinstance(job.result, dict) and job.result.get("render") else None),
        "status_url": f"/api/media/jobs/{job.upload_id}",
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "completed_at": job.completed_at,
    }


def accepted_upload_response(db: Session, job: models.MediaProcessingJob, **extra) -> JSONResponse:
    """HTTP 202 for an upload whose processing was queued. `extra` carries
    the endpoint's usual body (e.g. `reel`/`video`) so clients keep the
    record they already parse."""
    body = {"message": "Upload received; processing in the background",
            **job_status_payload(db, job), **extra}
    return JSONResponse(status_code=202, content=_jsonable(body),
                        headers={"Location": f"/api/media/jobs/{job.upload_id}"})


def _owned_job(db: Session, upload_id: str, user: models.User) -> models.MediaProcessingJob:
    job = db.query(models.MediaProcessingJob).filter_by(upload_id=upload_id).first()
    if job is None or job.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Upload not found")
    return job


@router.get("/api/media/jobs/{upload_id}", summary="Processing status and media URLs for an upload")
def get_media_job(upload_id: str, db: Session = Depends(get_db),
                  current_user: models.User = Depends(get_current_user)):
    return job_status_payload(db, _owned_job(db, upload_id, current_user))


@router.post("/api/media/jobs/{upload_id}/retry", status_code=202,
             summary="Re-run a failed processing job",
             responses={409: {"description": "Not failed, or the original file is gone"}})
def retry_media_job(upload_id: str, db: Session = Depends(get_db),
                    current_user: models.User = Depends(get_current_user)):
    job = _owned_job(db, upload_id, current_user)
    if job.status != "failed":
        raise HTTPException(409, f"Only failed jobs can be retried (current status: {job.status})")
    try:
        media_jobs.retry(db, job)
    except FileNotFoundError as exc:
        raise HTTPException(409, str(exc))
    db.refresh(job)
    return job_status_payload(db, job)


# ---------------------------------------------------------------------------
# Chunked upload
# ---------------------------------------------------------------------------

def _lifecycle_row(db: Session, model, uid: str, user: models.User):
    row = db.query(model).filter(model.video_uid == uid).first()
    if row is None:
        raise HTTPException(404, "Upload not found")
    if row.user_id != user.id:
        raise HTTPException(403, "You can only manage your own uploads")
    return row


def _part_path(model, uid: str):
    safe = re.sub(r"[^A-Za-z0-9-]", "", uid)[:64]
    prefix = "reel" if model is models.Reel else "video"
    return media_jobs.chunk_dir() / f"{prefix}-{safe}.part"


def _chunk_state(model, uid: str, row) -> dict:
    part = _part_path(model, uid)
    received = part.stat().st_size if part.exists() else 0
    key = "reel_uid" if model is models.Reel else "video_uid"
    ref = {key: uid} if model is models.Video else {key: uid, "record_id": row.id}
    return {**ref, "received_bytes": received,
            "upload_status": row.upload_status, "upload_progress": row.upload_progress}


async def _put_chunk(request: Request, db: Session, model, uid: str, user,
                     content_range: str | None, upload_content_type: str | None,
                     file_name: str | None):
    row = _lifecycle_row(db, model, uid, user)
    if row.upload_status in {"READY", "PUBLISHED"}:
        raise HTTPException(409, "Upload is already complete")
    match = _RANGE_RE.match((content_range or "").strip())
    if not match:
        raise HTTPException(400, "Content-Range header must look like 'bytes 0-1048575/52428800'")
    start, end, total = (int(x) for x in match.groups())
    if end < start or end >= total:
        raise HTTPException(400, "Invalid Content-Range")
    content_type = (upload_content_type or "video/mp4").lower()
    if content_type not in media_service.ALLOWED_VIDEO_TYPES:
        raise HTTPException(400, f"Unsupported file type '{content_type}'")
    max_bytes = media_service.MAX_VIDEO_BYTES if model is models.Reel else _video_max_bytes()
    if total > max_bytes:
        raise HTTPException(400, f"File too large — max {max_bytes // (1024 * 1024)}MB")

    part = _part_path(model, uid)
    part.parent.mkdir(parents=True, exist_ok=True)
    received = part.stat().st_size if part.exists() else 0
    if start != received:
        # Tell the client where to resume from.
        return JSONResponse(status_code=409, content={
            "message": f"Expected the chunk starting at byte {received}",
            **_chunk_state(model, uid, row),
        })

    expected = end - start + 1
    written = 0
    buffer = bytearray()
    handle = await run_in_threadpool(open, part, "ab")
    try:
        async for piece in request.stream():
            written += len(piece)
            if written > expected:
                break
            buffer += piece
            if len(buffer) >= _FLUSH_BYTES:
                await run_in_threadpool(handle.write, bytes(buffer))
                buffer.clear()
        if buffer and written <= expected:
            await run_in_threadpool(handle.write, bytes(buffer))
    finally:
        await run_in_threadpool(handle.close)
    if written != expected:
        await run_in_threadpool(os.truncate, part, start)  # drop the partial chunk
        raise HTTPException(400, f"Chunk body has {written} bytes but Content-Range says {expected}")

    if end + 1 < total:
        row.upload_status = "UPLOADING"
        row.upload_progress = min(99, int((end + 1) * 100 / total))
        db.commit()
        return _chunk_state(model, uid, row)

    # Last chunk: move into the public media folder (a rename on the same
    # disk — no second copy) and queue processing.
    folder = "reels" if model is models.Reel else "videos"
    ext = os.path.splitext(file_name or "")[1].lower() or ".mp4"
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
        ext = ".mp4"
    filename = f"{uuid.uuid4().hex}{ext}"
    target_dir = media_service.STATIC_ROOT / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    await run_in_threadpool(shutil.move, str(part), str(target_dir / filename))
    url = media_service._public_url(f"{folder}/{filename}")

    old_url = row.video_url
    row.video_url = url
    row.upload_status = "PROCESSING"
    row.upload_progress = 100
    if model is models.Video:
        row.mime_type = content_type
        row.file_size = total
        if not row.title:
            row.title = (file_name or "Untitled video")[:150]
    db.commit()
    if old_url and old_url != url:
        media_service.delete_media_file(old_url)
    job = media_jobs.enqueue(db, user_id=user.id, target_type="reel" if model is models.Reel else "video",
                             target_id=row.id, kind="lifecycle_upload", source_url=url)
    body = {**_chunk_state(model, uid, row), "received_bytes": total,
            "video_url": url, **job_status_payload(db, job)}
    body["upload_status"] = row.upload_status
    return JSONResponse(status_code=202, content=_jsonable(body))


def _jsonable(body: dict) -> dict:
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(body)


def _video_max_bytes() -> int:
    from app.routers.long_video_routes import VIDEO_MAX_BYTES
    return VIDEO_MAX_BYTES


_CHUNK_DOC = (
    "Raw request body = the bytes of this chunk (Content-Type: application/octet-stream). "
    "Send chunks in order; on a 409 resume from `received_bytes`."
)


@router.get("/api/reels/{reel_uid}/upload/chunk", summary="Chunked upload: bytes received so far")
def reel_chunk_state(reel_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _chunk_state(models.Reel, reel_uid, _lifecycle_row(db, models.Reel, reel_uid, user))


@router.get("/api/videos/{video_uid}/upload/chunk", summary="Chunked upload: bytes received so far")
def video_chunk_state(video_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _chunk_state(models.Video, video_uid, _lifecycle_row(db, models.Video, video_uid, user))


@router.put("/api/reels/{reel_uid}/upload/chunk", summary="Chunked upload: append one chunk",
            description=_CHUNK_DOC)
async def put_reel_chunk(
    reel_uid: str, request: Request,
    content_range: str | None = Header(None, description="bytes <start>-<end>/<total>"),
    x_upload_content_type: str | None = Header(None, description="Media type of the whole file, e.g. video/mp4"),
    x_file_name: str | None = Header(None),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return await _put_chunk(request, db, models.Reel, reel_uid, user,
                            content_range, x_upload_content_type, x_file_name)


@router.put("/api/videos/{video_uid}/upload/chunk", summary="Chunked upload: append one chunk",
            description=_CHUNK_DOC)
async def put_video_chunk(
    video_uid: str, request: Request,
    content_range: str | None = Header(None, description="bytes <start>-<end>/<total>"),
    x_upload_content_type: str | None = Header(None, description="Media type of the whole file, e.g. video/mp4"),
    x_file_name: str | None = Header(None),
    db: Session = Depends(get_db), user=Depends(get_current_user),
):
    return await _put_chunk(request, db, models.Video, video_uid, user,
                            content_range, x_upload_content_type, x_file_name)
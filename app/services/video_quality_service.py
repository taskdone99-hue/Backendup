"""Real multi-quality renditions (144p–720p) for Reels and long-form Videos.

Built on the same pipeline as app/services/media_service.py: the `ffmpeg` /
`ffprobe` binaries run as subprocesses against the locally stored upload,
and outputs are written under app/static/ and served from /static (or
PUBLIC_BASE_URL) exactly like every other upload.

Rules enforced here:
  * Only qualities whose target height is <= the source's short side are
    ever offered — never upscaled. "p" is measured on the short side, so a
    1080x1920 portrait reel and a 1920x1080 landscape video are both
    "1080p" sources; phone rotation metadata doesn't change the short side.
  * A quality is only returned as playable once its file has actually been
    produced by FFmpeg and verified with ffprobe (MediaVariant.status ==
    "ready"). Pending jobs are reported separately; failures are never
    exposed as URLs.
  * If the source file isn't on local storage (e.g. a remote URL) or can't
    be probed, no qualities are offered — the API says why instead of
    inventing URLs.
"""
from __future__ import annotations

import json
import logging
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app.services import engagement
from app.services.media_service import (
    STATIC_ROOT,
    _local_path_from_url,
    _public_url,
    delete_media_file,
)

logger = logging.getLogger("video_quality_service")

# (label, target short-side height, video bitrate cap kbps, audio kbps)
QUALITY_LADDER: list[tuple[str, int, int, int]] = [
    ("144p", 144, 200, 64),
    ("240p", 240, 400, 64),
    ("360p", 360, 800, 96),
    ("480p", 480, 1200, 128),
    ("720p", 720, 2500, 128),
]
SUPPORTED_QUALITIES = [q[0] for q in QUALITY_LADDER]
_LADDER = {q[0]: q for q in QUALITY_LADDER}

STALE_PROCESSING_AFTER = timedelta(minutes=30)
RETRY_FAILED_AFTER = timedelta(minutes=10)
TRANSCODE_TIMEOUT_SECONDS = 60 * 30


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def probe_dimensions(path: Path) -> tuple[int, int] | None:
    """(width, height) of the first video stream as displayed (rotation
    applied), or None if ffprobe can't read it."""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
        "-of", "json", str(path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("ffprobe unavailable for %s: %s", path.name, exc)
        return None
    if result.returncode != 0:
        logger.warning("ffprobe failed for %s: %s", path.name, result.stderr[-300:])
        return None
    try:
        stream = (json.loads(result.stdout or "{}").get("streams") or [{}])[0]
        width, height = int(stream["width"]), int(stream["height"])
    except (KeyError, ValueError, TypeError, IndexError):
        return None
    if width <= 0 or height <= 0:
        return None
    rotation = 0
    try:
        rotation = int(float((stream.get("tags") or {}).get("rotate", 0)))
        for side in stream.get("side_data_list") or []:
            if "rotation" in side:
                rotation = int(float(side["rotation"]))
    except (ValueError, TypeError):
        rotation = 0
    if abs(rotation) % 180 == 90:
        width, height = height, width
    return width, height


def eligible_qualities(width: int, height: int) -> list[str]:
    short_side = min(width, height)
    return [label for label, target, _v, _a in QUALITY_LADDER if target <= short_side]


def _source_label(width: int, height: int) -> str:
    return f"{min(width, height)}p"


def transcode(source: Path, quality: str, out_path: Path) -> None:
    """Run FFmpeg for one rendition. Raises RuntimeError on failure."""
    _label, target, v_kbps, a_kbps = _LADDER[quality]
    # Scale the short side to `target`, keep aspect ratio, even dimensions.
    # Expressions are evaluated on the already auto-rotated frame.
    vf = (
        f"scale='if(gt(iw,ih),-2,{target})':'if(gt(iw,ih),{target},-2)'"
        ":flags=bicubic,format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(source),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-maxrate", f"{v_kbps}k", "-bufsize", f"{v_kbps * 2}k",
        "-c:a", "aac", "-b:a", f"{a_kbps}k", "-ac", "2",
        "-movflags", "+faststart",
        str(out_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=TRANSCODE_TIMEOUT_SECONDS)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        raise RuntimeError(f"ffmpeg unavailable or timed out: {exc}") from exc
    if result.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed: {(result.stderr or '').strip()[-400:]}")


def _local_source(source_url: str | None) -> Path | None:
    if not source_url:
        return None
    path = _local_path_from_url(source_url)
    if path is None or not path.is_file():
        return None
    return path


def describe(
    db: Session, content_type: str, content_id: int, source_url: str | None
) -> tuple[dict, list[str]]:
    """Return (response_payload, qualities_to_generate). Creates/claims
    "processing" rows for every eligible quality that has no current,
    ready rendition, so concurrent requests don't start duplicate jobs."""
    payload: dict = {
        "source": None,
        "supported_qualities": SUPPORTED_QUALITIES,
        "qualities": [],
        "available_qualities": [],
        "processing_qualities": [],
        "failed_qualities": [],
        "unavailable_qualities": [],
        "max_quality": None,
        "status": "unavailable",
        "reason": None,
    }
    source_path = _local_source(source_url)
    if source_path is None:
        payload["unavailable_qualities"] = list(SUPPORTED_QUALITIES)
        payload["reason"] = (
            "Source video is not on local media storage, so no renditions can be generated"
            if source_url else "This content has no video file"
        )
        return payload, []
    dims = probe_dimensions(source_path)
    if dims is None:
        payload["unavailable_qualities"] = list(SUPPORTED_QUALITIES)
        payload["reason"] = "Source video could not be read by ffprobe"
        return payload, []

    width, height = dims
    eligible = eligible_qualities(width, height)
    payload["source"] = {
        "url": source_url, "width": width, "height": height,
        "quality": _source_label(width, height),
    }
    payload["unavailable_qualities"] = [q for q in SUPPORTED_QUALITIES if q not in eligible]
    if not eligible:
        payload["reason"] = "Source resolution is below 144p; only the original is available"
        return payload, []

    now = datetime.now(timezone.utc)
    rows = {
        r.quality: r
        for r in db.query(models.MediaVariant).filter_by(
            content_type=content_type, content_id=content_id
        ).all()
    }
    to_generate: list[str] = []
    for quality in eligible:
        row = rows.get(quality)
        updated = _aware(row.updated_at or row.created_at) if row is not None else None
        if row is None:
            row = models.MediaVariant(
                content_type=content_type, content_id=content_id, quality=quality,
                status="processing", source_url=source_url,
            )
            db.add(row)
            try:
                db.commit()
            except IntegrityError:  # another request claimed it first
                db.rollback()
                continue
            rows[quality] = row
            to_generate.append(quality)
            continue
        stale_source = row.source_url != source_url
        ready_but_missing = row.status == "ready" and _local_source(row.url) is None
        stuck = row.status == "processing" and updated is not None and now - updated > STALE_PROCESSING_AFTER
        retry_failed = row.status == "failed" and updated is not None and now - updated > RETRY_FAILED_AFTER
        if stale_source or ready_but_missing or stuck or retry_failed:
            if row.url and stale_source:
                delete_media_file(row.url)
            row.status, row.source_url, row.url, row.error = "processing", source_url, None, None
            row.width = row.height = row.file_size = row.bitrate_kbps = None
            row.updated_at = now
            db.commit()
            to_generate.append(quality)

    for quality in eligible:
        row = rows.get(quality)
        if row is None or quality in to_generate:
            payload["processing_qualities"].append(quality)
        elif row.status == "ready":
            payload["qualities"].append({
                "quality": quality, "url": row.url, "width": row.width, "height": row.height,
                "bitrate_kbps": row.bitrate_kbps, "file_size": row.file_size,
                "mime_type": "video/mp4",
            })
        elif row.status == "failed":
            payload["failed_qualities"].append(quality)
        else:
            payload["processing_qualities"].append(quality)

    payload["available_qualities"] = [q["quality"] for q in payload["qualities"]]
    payload["max_quality"] = payload["available_qualities"][-1] if payload["qualities"] else None
    if payload["processing_qualities"]:
        payload["status"] = "processing"
    elif payload["qualities"]:
        payload["status"] = "ready"
    else:
        payload["status"] = "failed"
        payload["reason"] = "Transcoding failed; it will be retried automatically"
    return payload, to_generate


def generate_variants(
    content_type: str, content_id: int, source_url: str, qualities: list[str], bind=None
) -> None:
    """Background job: transcode each claimed quality and mark it ready /
    failed. Opens its own DB session (the request's is closed by now) on
    the same engine as the request (`bind`), defaulting to SessionLocal."""
    from app import database

    source = _local_source(source_url)
    db = Session(bind=bind) if bind is not None else database.SessionLocal()
    try:
        for quality in qualities:
            row = db.query(models.MediaVariant).filter_by(
                content_type=content_type, content_id=content_id, quality=quality
            ).first()
            if row is None or row.status != "processing" or row.source_url != source_url:
                continue
            # The folder is part of the public media URL, so it is named by
            # the reel's / video's UID, never its numeric id.
            uid = engagement.public_id(db, content_type, content_id) or "deleted"
            rel_dir = f"variants/{content_type}s/{uid}"
            out_dir = STATIC_ROOT / rel_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{quality}_{uuid.uuid4().hex[:12]}.mp4"
            out_path = out_dir / filename
            try:
                if source is None:
                    raise RuntimeError("source file is no longer available")
                transcode(source, quality, out_path)
                dims = probe_dimensions(out_path)
                if dims is None:
                    raise RuntimeError("rendition could not be verified with ffprobe")
                _l, target, _v, _a = _LADDER[quality]
                if min(dims) != target:
                    raise RuntimeError(f"rendition has unexpected size {dims[0]}x{dims[1]}")
                size = out_path.stat().st_size
                duration = _duration(out_path)
                row.status = "ready"
                row.url = _public_url(f"{rel_dir}/{filename}")
                row.width, row.height = dims
                row.file_size = size
                row.bitrate_kbps = int(size * 8 / 1000 / duration) if duration else None
                row.error = None
            except Exception as exc:  # noqa: BLE001 — record and move on
                out_path.unlink(missing_ok=True)
                logger.warning("Transcode %s %s/%s failed: %s", quality, content_type, content_id, exc)
                row.status = "failed"
                row.error = str(exc)[:500]
            row.updated_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        db.close()


def _duration(path: Path) -> float | None:
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
           "-of", "default=noprint_wrappers=1:nokey=1", str(path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        value = float(result.stdout.strip())
        return value if value > 0 else None
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None

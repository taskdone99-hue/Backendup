"""
Media storage for avatars, posts, reels, and story attachments.

By default this saves files to local disk under app/static/<subfolder>/ and
serves them back via the /static mount in main.py — good enough to run and
test the API with no external account needed. To switch to S3 (recommended
for production/RDS deployments), swap the body of `save_upload_file` for an
S3 `put_object` call and return the resulting object URL/CDN URL instead —
callers only care about getting a URL back, so nothing else needs to change.
"""

import logging
import os
import json
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image, UnidentifiedImageError

from fastapi import HTTPException, UploadFile, status

logger = logging.getLogger("media_service")

STATIC_ROOT = Path(__file__).resolve().parent.parent / "static"

# Keep uploads modest — these are avatars/posts/reels/stories, not raw video masters.
MAX_IMAGE_BYTES = 50 * 1024 * 1024   # 50 MB
MAX_VIDEO_BYTES = 100 * 1024 * 1024  # 100 MB
COPY_CHUNK_BYTES = 4 * 1024 * 1024  # bounded memory, few syscalls
MAX_AUDIO_BYTES = 25 * 1024 * 1024   # 25 MB — voice notes, not music tracks

ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
ALLOWED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm"}
ALLOWED_AUDIO_TYPES = {"audio/mpeg", "audio/mp4", "audio/aac", "audio/wav", "audio/webm", "audio/ogg"}

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")

# File extensions we are willing to store, per kind. The extension of a saved
# file decides the Content-Type /static serves it with, so it must never come
# straight from the client's filename (".html"/".svg" would be served as
# scripts from the API origin).
SAFE_EXTENSIONS = {
    "image": {".jpg", ".jpeg", ".png", ".webp", ".gif"},
    "video": {".mp4", ".mov", ".webm"},
    "audio": {".mp3", ".m4a", ".aac", ".wav", ".webm", ".ogg"},
}
_IMAGE_TYPE_DEFAULT_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
_IMAGE_FORMAT_TO_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
MAX_IMAGE_PIXELS = 40_000_000


def sniff_image_type(head: bytes) -> str | None:
    """Real image type from the first bytes of a file (not the client's claim)."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _public_url(relative_path: str) -> str:
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}/static/{relative_path}"
    return f"/static/{relative_path}"


# Android pickers / recorders often label a normal MP4 as video/3gpp,
# application/octet-stream, video/* or send no type at all. For those labels
# the file's own header decides (ISO-BMFF "ftyp" box = MP4/MOV/3GP, EBML =
# WebM); anything else is still rejected, and the video is probed with
# ffprobe afterwards as before.
_SNIFFABLE_VIDEO_TYPES = {"", "application/octet-stream", "binary/octet-stream", "video/*", "video/3gpp",
                          "video/3gpp2", "video/x-m4v", "video/mp4v-es", "video/mpeg4"}
_AUDIO_ONLY_BRANDS = {b"M4A ", b"M4B ", b"M4P "}


def _sniff_video_container(file: UploadFile) -> str | None:
    """'.mp4' / '.mov' / '.webm' when the upload's first bytes are a video
    container, else None. Leaves the file position at the start."""
    try:
        file.file.seek(0)
        head = file.file.read(32)
        file.file.seek(0)
    except (AttributeError, OSError, ValueError):
        return None
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _AUDIO_ONLY_BRANDS:
            return None
        return ".mov" if brand == b"qt  " else ".mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    return None


def save_upload_file(
    file: UploadFile,
    subfolder: str,
    *,
    allow_video: bool = False,
    allow_audio: bool = False,
    max_video_bytes: int = MAX_VIDEO_BYTES,
    verify_image_content: bool = False,
    max_image_bytes: int | None = None,
) -> tuple[str, str]:
    """
    Validates and saves an uploaded file. Returns (public_url, kind) where
    kind is "image", "video", or "audio" (only reachable when allow_audio=True
    — used for DM voice notes, see chat_routes.send_media_message).
    Raises HTTPException(400) on anything invalid.
    """
    content_type = (file.content_type or "").lower().split(";")[0].strip()
    sniffed_ext = None
    if (allow_video and content_type not in ALLOWED_VIDEO_TYPES and content_type not in ALLOWED_IMAGE_TYPES
            and not (allow_audio and content_type in ALLOWED_AUDIO_TYPES)
            and content_type in _SNIFFABLE_VIDEO_TYPES):
        sniffed_ext = _sniff_video_container(file)
        if sniffed_ext is not None:
            content_type = {".mov": "video/quicktime", ".webm": "video/webm"}.get(sniffed_ext, "video/mp4")

    if content_type in ALLOWED_IMAGE_TYPES:
        kind = "image"
        max_bytes = max_image_bytes or MAX_IMAGE_BYTES
    elif allow_video and content_type in ALLOWED_VIDEO_TYPES:
        kind = "video"
        max_bytes = max_video_bytes
    elif allow_audio and content_type in ALLOWED_AUDIO_TYPES:
        kind = "audio"
        max_bytes = MAX_AUDIO_BYTES
    else:
        allowed = (
            ALLOWED_IMAGE_TYPES
            | (ALLOWED_VIDEO_TYPES if allow_video else set())
            | (ALLOWED_AUDIO_TYPES if allow_audio else set())
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type '{content_type}'. Allowed: {', '.join(sorted(allowed))}",
        )

    ext = sniffed_ext or os.path.splitext(file.filename or "")[1].lower()
    if ext not in SAFE_EXTENSIONS[kind]:
        # Unknown/dangerous extension (".html", ".svg", ".php"...): ignore the
        # client's filename and pick one that matches the declared type.
        ext = (
            _IMAGE_TYPE_DEFAULT_EXT.get(content_type, ".jpg") if kind == "image"
            else ".mp4" if kind == "video" else ".m4a"
        )
    filename = f"{uuid.uuid4().hex}{ext}"

    target_dir = STATIC_ROOT / subfolder
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / filename

    # Starlette knows the size of a fully received upload: reject an
    # oversized file before copying a single byte of it.
    declared = getattr(file, "size", None)
    if declared is not None and declared > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File too large — max {max_bytes // (1024 * 1024)}MB",
        )

    size = 0
    write_started = time.perf_counter()
    try:
        file.file.seek(0)
    except (AttributeError, OSError, ValueError):
        pass
    with open(target_path, "wb", buffering=0) as out:
        while chunk := file.file.read(COPY_CHUNK_BYTES):
            size += len(chunk)
            if size > max_bytes:
                out.close()
                target_path.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"File too large — max {max_bytes // (1024 * 1024)}MB",
                )
            out.write(chunk)
    write_seconds = time.perf_counter() - write_started

    if size == 0:
        target_path.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty file")

    # By the time we get here, the ASGI server has already fully received
    # the upload from the client (FastAPI parses the whole multipart body
    # into `file` before this function is ever called) — so write_seconds
    # below is purely local disk I/O, not client upload time. If a slow
    # upload keeps showing up in reports, compare this number against the
    # client-observed request duration: a big gap between them points at
    # network transfer (client<->server) or reverse-proxy buffering, not
    # anything happening in this function.
    if size > 20 * 1024 * 1024 or write_seconds > 2:
        logger.info(
            "save_upload_file: %s (%.1f MB) written to disk in %.2fs (%s)",
            filename, size / (1024 * 1024), write_seconds, subfolder,
        )

    if verify_image_content and kind == "image":
        # Check both the file signature and a full decoder pass. A matching
        # magic header alone is not enough: truncated or fabricated files
        # must not be published as images.
        try:
            with Image.open(target_path) as image:
                image_format = (image.format or "").upper()
                real_type = _IMAGE_FORMAT_TO_MIME.get(image_format)
                width, height = image.size
                if real_type is None or width <= 0 or height <= 0:
                    raise ValueError("Unsupported image format or dimensions")
                if width * height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image dimensions are too large")
                image.verify()

            # Re-open and force a decode after verify(). This catches files
            # with valid headers but corrupt pixel data.
            with Image.open(target_path) as image:
                image.load()
        except (
            UnidentifiedImageError,
            OSError,
            ValueError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            EOFError,
            SyntaxError,
        ):
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="File is not a valid image (JPEG, PNG, GIF or WebP)",
            )

        if real_type not in ALLOWED_IMAGE_TYPES:
            target_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unsupported image format",
            )

        if real_type != content_type:
            # The actual decoded format wins over the client-provided MIME
            # type and filename extension.
            fixed_name = f"{uuid.uuid4().hex}{_IMAGE_TYPE_DEFAULT_EXT[real_type]}"
            fixed_path = target_dir / fixed_name
            target_path.rename(fixed_path)
            target_path = fixed_path
            filename = fixed_name

    return _public_url(f"{subfolder}/{filename}"), kind


def _local_path_from_url(public_url: str) -> Path | None:
    """Map a /static/ URL to a path safely contained under STATIC_ROOT.

    URLs may include the configured public host (including an older host), but
    their path must point to a local static file. Traversal, absolute paths,
    encoded traversal and paths escaping the static directory are rejected.
    """
    if not isinstance(public_url, str) or not public_url:
        return None

    try:
        parsed = urlsplit(public_url)
        url_path = unquote(parsed.path)
    except (TypeError, ValueError):
        return None

    marker = "/static/"
    idx = url_path.find(marker)
    if idx < 0:
        return None

    relative = url_path[idx + len(marker):]
    if not relative or "\\\\" in relative or "\x00" in relative:
        return None

    relative_path = Path(relative)
    if relative_path.is_absolute() or any(part in {"", ".", ".."} for part in relative.split("/")):
        return None

    root = STATIC_ROOT.resolve()
    candidate = (root / relative_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def generate_video_thumbnail(video_public_url: str, subfolder: str = "thumbnails") -> str | None:
    """
    Extracts a frame from an already-saved video (via the `ffmpeg` binary)
    and saves it as a JPEG thumbnail, so the frontend doesn't have to
    generate or upload one itself.

    Returns the new thumbnail's public URL, or None if generation fails for
    any reason — ffmpeg not installed on this server, a corrupt/unreadable
    video, a video shorter than the grab point, etc. A missing thumbnail
    should never fail the reel upload itself; the caller just gets
    thumbnail_url: null and can fall back to attaching one later via
    POST /api/videos/{id}/thumbnail.

    Requires the `ffmpeg` binary on PATH — install with:
        sudo apt-get install -y ffmpeg
    """
    video_path = _local_path_from_url(video_public_url)
    if video_path is None or not video_path.exists():
        return None

    target_dir = STATIC_ROOT / subfolder
    target_dir.mkdir(parents=True, exist_ok=True)
    thumb_path = target_dir / f"{uuid.uuid4().hex}.jpg"

    # Grab the frame at 1s in (skips an all-black opening frame on most
    # clips); -vf scale caps thumbnail width at 480px, keeping aspect ratio.
    cmd = [
        "ffmpeg", "-y",
        "-ss", "00:00:01.000",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "scale=480:-2",
        str(thumb_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=20)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.warning("Thumbnail generation unavailable/failed for %s: %s", video_path.name, e)
        return None

    if result.returncode != 0 or not thumb_path.exists():
        # Common cause: video is shorter than 1s, so the seek lands past
        # the last frame. Retry grabbing frame 0 instead of giving up.
        cmd_fallback = [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-frames:v", "1",
            "-vf", "scale=480:-2",
            str(thumb_path),
        ]
        try:
            result = subprocess.run(cmd_fallback, capture_output=True, timeout=20)
        except (subprocess.TimeoutExpired, OSError) as e:
            logger.warning("Thumbnail fallback failed for %s: %s", video_path.name, e)
            return None

        if result.returncode != 0 or not thumb_path.exists():
            logger.warning(
                "ffmpeg thumbnail generation failed for %s: %s",
                video_path.name, result.stderr.decode(errors="ignore")[-500:],
            )
            return None

    return _public_url(f"{subfolder}/{thumb_path.name}")
def get_video_duration(video_public_url: str) -> float | None:
    """
    Return the video duration in seconds using ffprobe.
    Returns None if the video cannot be inspected.
    """
    video_path = _local_path_from_url(video_public_url)

    if video_path is None or not video_path.exists():
        return None

    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        logger.warning(
            "Video duration extraction failed for %s: %s",
            video_path.name,
            e,
        )
        return None

    if result.returncode != 0:
        logger.warning(
            "ffprobe failed for %s: %s",
            video_path.name,
            result.stderr[-500:],
        )
        return None

    try:
        duration = float(result.stdout.strip())
        return duration if duration >= 0 else None
    except (ValueError, TypeError):
        return None


def delete_media_file(public_url: str) -> None:
    """Best-effort delete of a previously saved file, given the URL save_upload_file returned."""
    path = _local_path_from_url(public_url)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def get_video_metadata(video_public_url: str) -> dict | None:
    """Read duration and first video-stream dimensions with ffprobe."""
    video_path = _local_path_from_url(video_public_url)
    if video_path is None or not video_path.exists():
        return None
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json", str(video_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Video metadata extraction failed for %s: %s", video_path.name, exc)
        return None
    if result.returncode != 0:
        logger.warning("ffprobe metadata failed for %s: %s", video_path.name, result.stderr[-500:])
        return None
    try:
        payload = json.loads(result.stdout or "{}")
        stream = next((s for s in payload.get("streams", []) if s.get("codec_type") == "video"), {})
        duration = float(payload.get("format", {}).get("duration"))
        width, height = int(stream.get("width")), int(stream.get("height"))
        if duration <= 0 or width <= 0 or height <= 0:
            return None
        return {"duration_seconds": duration, "width": width, "height": height}
    except (ValueError, TypeError, StopIteration):
        return None
"""
Media storage for avatars, posts, reels, and story attachments.

By default this saves files to local disk under app/static/<subfolder>/ and
serves them back via the /static mount in main.py — good enough to run and
test the API with no external account needed. To switch to S3 (recommended
for production/RDS deployments), swap the body of `save_upload_file` for an
S3 `put_object` call and return the resulting object URL/CDN URL instead —
callers only care about getting a URL back, so nothing else needs to change.
"""

import functools
import logging
import os
import json
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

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
# MPO = a JPEG with extra data inside (Samsung / Pixel portrait and HDR photos)
_IMAGE_FORMAT_TO_MIME = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
MAX_IMAGE_PIXELS = 64_000_000        # a 50 MP phone photo fits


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
_SNIFFABLE_IMAGE_TYPES = {"", "application/octet-stream", "binary/octet-stream", "image/*", "image/jpg", "image/pjpeg"}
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
    playable: bool = False,
    check_video: bool = True,
) -> tuple[str, str]:
    """
    Validates and saves an uploaded file. Returns (public_url, kind) where
    kind is "image", "video", or "audio" (only reachable when allow_audio=True
    — used for DM voice notes, see chat_routes.send_media_message).
    Raises HTTPException(400) on anything invalid.

    `playable=True` also converts a video every phone can't play (see
    ensure_playable). Reels and long videos don't need it: they are converted
    when they are rendered / published.

    `check_video=False` stores a video nobody can play too: only for drafts,
    which are checked before they can be published.
    """
    content_type = (file.content_type or "").lower().split(";")[0].strip()
    sniffed_ext = None
    if (allow_video and content_type not in ALLOWED_VIDEO_TYPES and content_type not in ALLOWED_IMAGE_TYPES
            and not (allow_audio and content_type in ALLOWED_AUDIO_TYPES)
            and content_type in _SNIFFABLE_VIDEO_TYPES):
        sniffed_ext = _sniff_video_container(file)
        if sniffed_ext is not None:
            content_type = {".mov": "video/quicktime", ".webm": "video/webm"}.get(sniffed_ext, "video/mp4")
    if sniffed_ext is None and content_type in _SNIFFABLE_IMAGE_TYPES:
        file.file.seek(0)
        real_image = sniff_image_type(file.file.read(32))
        file.file.seek(0)
        if real_image is not None:
            content_type, sniffed_ext = real_image, _IMAGE_TYPE_DEFAULT_EXT[real_image]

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
    if kind == "video":
        # Always published as MP4 (ensure_playable), under the URL the app
        # gets now: a MOV / WebM name would stop matching the file.
        ext = ".mp4"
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

    if kind == "video":
        try:
            if is_cut_off_video(target_path) or (check_video and is_unreadable_video(target_path)):
                raise ValueError("The video file is incomplete or damaged. Please upload it again")
            if playable:
                ensure_playable(_public_url(f"{subfolder}/{filename}"))
        except ValueError as exc:
            target_path.unlink(missing_ok=True)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            logger.error("video %s could not be converted: %s", filename, exc)
            target_path.unlink(missing_ok=True)
            raise HTTPException(status_code=422, detail="The video could not be converted. Please try another file") from exc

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


# ---------------------------------------------------------------------------
# Private object storage for background uploads (DigitalOcean Spaces, or any
# S3-compatible service). Only raw uploads go here: nothing in it is public,
# the app writes with short-lived signed URLs and only the server reads it.
# Published media stays where it always was (/static).
#
#   S3_ENDPOINT_URL        https://blr1.digitaloceanspaces.com
#   S3_REGION              blr1
#   S3_BUCKET              the Space's name (File Listing: Private)
#   S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY
#   S3_ADDRESSING_STYLE    virtual (default) | path
# ---------------------------------------------------------------------------

class RawStorageNotConfigured(Exception):
    pass


_s3_clients: dict[tuple, object] = {}


def raw_storage() -> tuple[object, str]:
    """(S3 client, bucket). Settings are read on every call, clients reused."""
    env = {n: (os.getenv(n) or "").strip() for n in
           ("S3_ENDPOINT_URL", "S3_REGION", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_ADDRESSING_STYLE")}
    missing = [n for n in ("S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY") if not env[n]]
    if missing:
        raise RawStorageNotConfigured(f"missing: {', '.join(missing)}")
    key = tuple(env.values())
    if key not in _s3_clients:
        import boto3
        from botocore.config import Config

        _s3_clients[key] = boto3.client(
            "s3", endpoint_url=env["S3_ENDPOINT_URL"] or None, region_name=env["S3_REGION"] or "us-east-1",
            aws_access_key_id=env["S3_ACCESS_KEY_ID"], aws_secret_access_key=env["S3_SECRET_ACCESS_KEY"],
            config=Config(signature_version="s3v4", s3={"addressing_style": env["S3_ADDRESSING_STYLE"] or "virtual"},
                          # Spaces doesn't take the SDK's newer default checksums
                          request_checksum_calculation="when_required", response_checksum_validation="when_required",
                          connect_timeout=10, read_timeout=60, retries={"max_attempts": 3}))
    return _s3_clients[key], env["S3_BUCKET"]


def raw_uploaded_parts(storage_key: str, multipart_id: str) -> dict[int, dict]:
    """{part number: {"ETag", "Size"}} the storage has received so far."""
    client, bucket = raw_storage()
    parts = {}
    for page in client.get_paginator("list_parts").paginate(Bucket=bucket, Key=storage_key, UploadId=multipart_id):
        for part in page.get("Parts") or []:
            parts[part["PartNumber"]] = {"ETag": part["ETag"], "Size": part["Size"]}
    return parts


def raw_object_size(storage_key: str) -> int | None:
    from botocore.exceptions import ClientError

    client, bucket = raw_storage()
    try:
        return client.head_object(Bucket=bucket, Key=storage_key)["ContentLength"]
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return None
        raise


def raw_delete(storage_key: str, multipart_id: str | None) -> None:
    """Remove a raw file and any unfinished parts of it."""
    from botocore.exceptions import ClientError

    client, bucket = raw_storage()
    if multipart_id:
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=storage_key, UploadId=multipart_id)
        except ClientError as exc:             # already completed or aborted
            if exc.response.get("Error", {}).get("Code") not in ("NoSuchUpload", "404"):
                raise
    client.delete_object(Bucket=bucket, Key=storage_key)


# ---- validation and compression of a raw file (background worker)

MAX_IMAGE_SIDE = 2160
MAX_VIDEO_SHORT_SIDE = 1080
MAX_VIDEO_BITRATE = 12_000_000


def check_raw_image(path: Path) -> None:
    """ValueError when the file isn't a real, complete image."""
    with open(path, "rb") as fh:
        if sniff_image_type(fh.read(32)) is None:
            raise ValueError("File is not a valid image (JPEG, PNG, GIF or WebP)")
    try:
        with Image.open(path) as image:
            if image.size[0] * image.size[1] > MAX_IMAGE_PIXELS:
                raise ValueError("Image dimensions are too large")
            image.load()
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - any decoder error = not a usable image
        raise ValueError("File is not a valid image (JPEG, PNG, GIF or WebP)") from exc


def probe_raw_video(path: Path) -> dict:
    """Codec, display size, duration... ValueError when it isn't a playable video."""
    with open(path, "rb") as fh:
        head = fh.read(12)
    if not (head[4:8] == b"ftyp" and head[8:12] not in _AUDIO_ONLY_BRANDS) and head[:4] != b"\x1a\x45\xdf\xa3":
        raise ValueError("File is not a valid video (MP4, MOV or WebM)")
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                         capture_output=True, text=True, timeout=60)
    try:
        data = json.loads(out.stdout or "{}")
        video = next(s for s in data["streams"] if s["codec_type"] == "video")
        duration = float(data["format"]["duration"])
    except (KeyError, StopIteration, ValueError) as exc:
        raise ValueError("Could not read the video") from exc
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
                             capture_output=True, timeout=120)
    if decoded.returncode or duration <= 0:
        raise ValueError("Could not read the video")
    turn = next((d["rotation"] for d in video.get("side_data_list") or [] if d.get("rotation") is not None), 0)
    width, height = video["width"], video["height"]
    if round(float(turn)) % 180:
        width, height = height, width
    audio = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    top, _, bottom = (video.get("avg_frame_rate") or "0/1").partition("/")
    return {"fps": float(top) / float(bottom or 1) if float(bottom or 1) else 0.0,
            "hdr": video.get("color_transfer") in ("smpte2084", "arib-std-b67"), "width": width, "height": height, "duration": duration, "rotated": bool(round(float(turn)) % 360),
            "codec": video.get("codec_name"), "pix_fmt": video.get("pix_fmt"),
            "audio_codec": audio.get("codec_name") if audio else None,
            "bit_rate": int(data["format"].get("bit_rate") or 0), "mp4": head[8:12] != b"qt  " and head[4:8] == b"ftyp"}


def compress_image(path: Path, mime_type: str) -> tuple[Path, str]:
    """Upright, at most 2160 px, without camera metadata (GPS). GIFs are kept."""
    with Image.open(path) as image:
        if image.format == "GIF" or getattr(image, "is_animated", False):
            return path, _IMAGE_FORMAT_TO_MIME.get(image.format, mime_type)
        kind = image.format if image.format in ("JPEG", "PNG", "WEBP") else "PNG"
        if max(image.size) <= MAX_IMAGE_SIDE and not image.getexif():
            return path, _IMAGE_FORMAT_TO_MIME[kind]
        icc = image.info.get("icc_profile")
        fixed = ImageOps.exif_transpose(image)
        if fixed.mode == "P":                  # palette images can't be resized smoothly
            fixed = fixed.convert("RGBA")
        fixed.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.LANCZOS)
        out = path.with_name(path.name + ".small")
        options = {"PNG": {"optimize": True}}.get(kind, {"quality": 88})
        clean = Image.new(fixed.mode, fixed.size)      # a copy without the metadata
        clean.paste(fixed)
        clean.save(out, kind, **options, **({"icc_profile": icc} if icc else {}))
    return out, _IMAGE_FORMAT_TO_MIME[kind]


def _phone_plays_video(info: dict) -> bool:
    """8-bit H.264 up to 1080p60: decoded by every Android and iPhone. HEVC,
    10-bit / HDR, VP9, AV1 and 4K are not (black screen, sound at most)."""
    return (info["codec"] == "h264" and info["pix_fmt"] in ("yuv420p", "yuvj420p")
            and min(info["width"], info["height"]) <= MAX_VIDEO_SHORT_SIDE + 8 and info["fps"] <= 61)


def _boxes(path: Path) -> tuple[list[bytes], bool]:
    """Top-level MP4 boxes in file order, and whether the last one is complete."""
    size, at, names = path.stat().st_size, 0, []
    with open(path, "rb") as fh:
        while at + 8 <= size and len(names) < 10_000:
            fh.seek(at)
            head = fh.read(16)
            length = int.from_bytes(head[:4], "big")
            if length == 1:
                length = int.from_bytes(head[8:16], "big")
            elif length == 0:
                length = size - at
            if length < 8:
                return names, False
            names.append(head[4:8])
            at += length
    return names, at == size


def is_cut_off_video(path: Path) -> bool:
    """An MP4 / MOV whose upload stopped half way: it starts like a video but
    its index (moov) never arrived, so no player can open it."""
    with open(path, "rb") as fh:
        if fh.read(12)[4:8] != b"ftyp":
            return False
    names, complete = _boxes(path)
    return not complete and b"moov" not in names


def is_unreadable_video(path: Path) -> bool:
    """Not one picture can be decoded. False when FFmpeg itself can't run."""
    try:
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
                              capture_output=True, timeout=60).returncode != 0
    except (OSError, subprocess.SubprocessError):
        return False


def playback_problem(public_url: str) -> str | None:
    """Why phones can't play this stored video, None when they can."""
    path = _local_path_from_url(public_url)
    if path is None or not path.is_file():
        return "file missing (404)"
    try:
        info = probe_raw_video(path)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        return "not a readable video"
    if not _phone_plays_video(info):
        return f"needs converting: {info['codec']} {info['pix_fmt']} {info['width']}x{info['height']} {info['fps']:.0f} fps"
    if info["audio_codec"] not in (None, "aac", "mp3"):
        return f"needs converting: {info['audio_codec']} sound"
    names, _ = _boxes(path) if info["mp4"] else ([], True)
    if not (b"moov" in names and b"mdat" in names and names.index(b"moov") < names.index(b"mdat")):
        return "needs re-packing: not an MP4 with its index at the start"
    return None


def ensure_playable(public_url: str, keep_original_in: Path | None = None) -> dict | None:
    """Make a stored video one that every phone plays: MP4, H.264 8-bit, at
    most 1080p60, AAC, index at the start. Converted in place, so its URL stays
    the same. Returns the new width / height / duration_seconds when it was
    changed, None when it was fine already (or isn't readable at all: those
    uploads are accepted as before). RuntimeError when it can't be converted."""
    path = _local_path_from_url(public_url)
    if path is None or not path.is_file() or path.suffix.lower() not in (".mp4", ".mov"):
        return None
    try:
        info = probe_raw_video(path)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        logger.warning("video %s can't be checked: %s", path.name, exc)
        return None
    if playback_problem(public_url) is None:
        return None
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=".playable-", dir=path.parent) as folder:   # same disk: the swap is atomic
        work = Path(folder) / path.name
        out, _ = compress_video(path, info, keep_video=_phone_plays_video(info), out=work.with_suffix(".mp4"))
        done = probe_raw_video(out)
        if not _phone_plays_video(done) or abs(done["duration"] - info["duration"]) > max(1.0, info["duration"] * 0.05):
            raise RuntimeError("the converted video is not valid")
        if keep_original_in is not None:
            keep_original_in.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, keep_original_in / path.name)
        os.replace(out, path)
    logger.info("video %s: %s %s %sx%s made playable in %.1fs", path.name, info["codec"], info["pix_fmt"],
                info["width"], info["height"], time.perf_counter() - started)
    return {"width": done["width"], "height": done["height"], "duration_seconds": done["duration"]}


# HDR phone video to normal colours; without it the picture looks grey.
_HDR_TO_SDR = ("zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
               "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,")


@functools.lru_cache(maxsize=1)
def _has_tonemap() -> bool:
    try:
        text = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return " zscale " in text and " tonemap " in text


def compress_video(path: Path, info: dict, timeout: int = 1500, *, keep_video: bool | None = None,
                   out: Path | None = None) -> tuple[Path, str]:
    """An MP4 every phone plays (H.264 / AAC, short side at most 1080).
    Files that already are one are only re-packed, without quality loss."""
    short = min(info["width"], info["height"])
    if keep_video is None:
        keep_video = _phone_plays_video(info) and not info["rotated"] and info["bit_rate"] <= MAX_VIDEO_BITRATE
    out = out or path.with_name(path.name + ".mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1"]
    if keep_video:
        cmd += ["-c:v", "copy"]
    else:
        ratio = min(1.0, MAX_VIDEO_SHORT_SIDE / short)
        width, height = (2 * round(n * ratio / 2) for n in (info["width"], info["height"]))
        hdr = info["hdr"] and _has_tonemap()
        rate = ",fps=60" if info["fps"] > 61 else ""
        cmd += ["-vf", f"{_HDR_TO_SDR if hdr else ''}scale={width}:{height},setsar=1{rate}"]
        if hdr:
            cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if info["audio_codec"] == "aac" else ["-c:a", "aac", "-b:a", "160k"]
    result = subprocess.run(cmd + ["-movflags", "+faststart", "-f", "mp4", str(out)], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"ffmpeg could not convert the video: {result.stderr[-300:]}")
    return out, "video/mp4"

"""Audio sources for reels, long videos and their remixes.

Three sources, everywhere a sound can be attached:

* ``library``  - an existing sound by id (POST /api/audio uploads, trending,
                 saved sounds). Same rules as before (remix_rules).
* ``original`` - the soundtrack of a reel / long video, extracted once with
                 FFmpeg into its own audio file and stored as an Audio row
                 (source_type="original", source_reel_id / source_video_id).
                 Extracting the same video again returns the same row.
* ``voice``    - a voice recording uploaded by the user (POST /api/audio/voice
                 or the voice_file form field). Private to its owner until it
                 is used on one of their published reels / long videos.

Attaching a sound is metadata only (audio_id + audio_start_seconds), exactly
like the existing `audio_id` field on POST /api/reels and /api/videos: the
app mixes the sound into the video before upload, the backend does not
re-encode the video.
"""
from __future__ import annotations

import logging
import math
import subprocess
import uuid

from fastapi import HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app import models
from app.services import media_service, remix_rules, remix_service
from app.services.long_video_visibility import can_view_video

logger = logging.getLogger(__name__)

AUDIO_SOURCES = ("library", "original", "voice")
VOICE_MAX_SECONDS = 600            # same ceiling as a reel recording
VOICE_SUBFOLDER = "audio_voice"
ORIGINAL_SUBFOLDER = "audio_original"
FFMPEG_TIMEOUT_SECONDS = 120

VOICE_PRIVATE = "This voice recording is private"
NO_AUDIO_TRACK = "This video has no audio track to extract"


def _bad(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def normalize_source(value: str | None, *, default: str | None = None) -> str | None:
    if value is None or str(value).strip() == "":
        return default
    source = str(value).strip().lower()
    if source not in AUDIO_SOURCES:
        raise _bad(f"audio_source must be one of: {', '.join(AUDIO_SOURCES)}")
    return source


# ---------------------------------------------------------------- FFmpeg

def has_audio_stream(public_url: str | None) -> bool | None:
    """True / False from ffprobe; None when the file can't be probed."""
    path = media_service._local_path_from_url(public_url) if public_url else None
    if path is None or not path.is_file():
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
             "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def extract_audio_track(video_public_url: str | None) -> str | None:
    """Extract the first audio stream of a stored video into an AAC .m4a under
    /static/audio_original/. Returns its public URL, or None when the video
    has no audio stream or FFmpeg is unavailable / fails."""
    path = media_service._local_path_from_url(video_public_url) if video_public_url else None
    if path is None or not path.is_file():
        return None
    if has_audio_stream(video_public_url) is False:
        return None
    target_dir = media_service.STATIC_ROOT / ORIGINAL_SUBFOLDER
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex}.m4a"
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:a:0", "-vn",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(target)]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Audio extraction failed for %s: %s", video_public_url, exc)
        target.unlink(missing_ok=True)
        return None
    if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
        logger.warning("FFmpeg audio extraction failed for %s: %s", video_public_url,
                       result.stderr.decode(errors="ignore")[-500:])
        target.unlink(missing_ok=True)
        return None
    return media_service._public_url(f"{ORIGINAL_SUBFOLDER}/{target.name}")


# ---------------------------------------------------------------- original audio

def _existing_original(db: Session, *, reel: models.Reel | None, video: models.Video | None):
    if reel is not None:
        if reel.audio is not None and reel.audio.source_reel_id == reel.id:
            return reel.audio
        return (db.query(models.Audio).filter(models.Audio.source_reel_id == reel.id)
                .order_by(models.Audio.id).first())
    return (db.query(models.Audio).filter(models.Audio.source_video_id == video.id)
            .order_by(models.Audio.id).first())


def get_or_create_original_audio(
    db: Session, *, reel: models.Reel | None = None, video: models.Video | None = None,
    strict: bool = True,
) -> models.Audio:
    """The "Original Audio" sound of a reel or long video, created on first
    use by extracting the soundtrack with FFmpeg.

    strict=True (explicit extraction): no audio stream / FFmpeg failure ->
    422. strict=False (the legacy reel-remix backfill): fall back to the
    video file itself as the sound, exactly as before this service existed."""
    if (reel is None) == (video is None):
        raise ValueError("pass exactly one of reel / video")
    existing = _existing_original(db, reel=reel, video=video)
    if existing is not None:
        return existing

    content = reel if reel is not None else video
    url = extract_audio_track(content.video_url)
    if url is None:
        if strict:
            raise _bad(NO_AUDIO_TRACK, status.HTTP_422_UNPROCESSABLE_ENTITY)
        url = content.video_url
    if not url:
        raise _bad(NO_AUDIO_TRACK, status.HTTP_422_UNPROCESSABLE_ENTITY)

    title = (content.title or getattr(content, "caption", None) or "").strip()
    if not title:
        title = f"Original audio · {'reel' if reel is not None else 'video'} {content.id}"
    duration = content.duration_seconds
    audio = models.Audio(
        title=title[:150],
        audio_url=url,
        source_type="original",
        source_reel_id=reel.id if reel is not None else None,
        source_video_id=video.id if video is not None else None,
        created_by_user_id=content.user_id,
        duration_seconds=max(1, round(duration)) if duration else None,
    )
    db.add(audio)
    db.flush()
    return audio


# ---------------------------------------------------------------- voice recordings

def create_voice_audio(
    db: Session, file: UploadFile, user: models.User, *, title: str | None = None,
) -> models.Audio:
    """Store an uploaded / recorded voice clip as a private sound. Audio files
    only (mp3, m4a, aac, wav, webm, ogg), max 25 MB and 10 minutes."""
    if file is None or not getattr(file, "filename", None):
        raise _bad("voice_file is required")
    url, kind = media_service.save_upload_file(file, VOICE_SUBFOLDER, allow_audio=True)
    if kind != "audio":
        media_service.delete_media_file(url)
        raise _bad("Voice recording must be an audio file")
    seconds = media_service.get_video_duration(url)
    if seconds is not None and seconds > VOICE_MAX_SECONDS + remix_service.DURATION_TOLERANCE_SECONDS:
        media_service.delete_media_file(url)
        raise _bad(f"Voice recording can be at most {VOICE_MAX_SECONDS} seconds")
    clean_title = (title or "").strip()[:150] or f"Voice recording · {user.username}"
    audio = models.Audio(
        title=clean_title,
        audio_url=url,
        source_type="voice",
        created_by_user_id=user.id,
        duration_seconds=max(1, math.floor(seconds)) if seconds and math.isfinite(seconds) else None,
    )
    db.add(audio)
    db.flush()
    return audio


def voice_in_public_use(db: Session, audio: models.Audio, viewer_id: int | None) -> bool:
    """A voice recording becomes reusable / viewable by others once its owner
    uses it on a reel or long video this viewer can see."""
    from app.routers.content_routes import _visible_authors_clause
    from app.services.video_settings_service import visible_reels_clause

    reel_hit = (
        db.query(models.Reel.id)
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(models.Reel.audio_id == audio.id, models.Reel.user_id == audio.created_by_user_id)
        .filter(_visible_authors_clause(db, viewer_id))
        .filter(visible_reels_clause(db, viewer_id))
        .first()
    )
    if reel_hit is not None:
        return True
    videos = db.query(models.Video).filter(
        models.Video.audio_id == audio.id, models.Video.user_id == audio.created_by_user_id
    ).all()
    return any(can_view_video(v, viewer_id) for v in videos)


def require_audio_visible(db: Session, audio: models.Audio, viewer_id: int | None) -> None:
    """Someone else's unused voice recording looks like it doesn't exist."""
    if audio.audio_source != "voice" or (viewer_id is not None and audio.created_by_user_id == viewer_id):
        return
    if not voice_in_public_use(db, audio, viewer_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")


def require_audio_usable(db: Session, audio: models.Audio, user_id: int) -> None:
    """Every rule for putting `audio` on your own content / remix:
    remix_rules (source reel visible + remixing enabled), the source long
    video still viewable, and voice recordings private to their owner unless
    already used on published content."""
    if audio is None:
        return  # dangling audio_id: nothing to check (same as remix_rules)
    remix_rules.require_audio_reusable(db, audio, user_id)
    if audio.source_video_id:
        source = db.get(models.Video, audio.source_video_id)
        if source is not None and source.user_id != user_id:
            remix_rules.require_author_visible(db, source.user, user_id)
            if not can_view_video(source, user_id):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    if audio.audio_source == "voice" and audio.created_by_user_id != user_id:
        if not voice_in_public_use(db, audio, user_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=VOICE_PRIVATE)


def audio_availability(db: Session, audio: models.Audio, viewer_id: int) -> tuple[bool, bool, str | None]:
    """(shown, can_use, reason) for lists such as song search, using exactly
    the rules of require_audio_usable. Hidden: blocked accounts, a private
    account's reel you don't follow, someone else's unused voice recording,
    a source video you can't view. Shown but not usable: remixing disabled."""
    try:
        require_audio_usable(db, audio, viewer_id)
        return True, True, None
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN and exc.detail == remix_rules.AUDIO_REMIX_DISABLED:
            return True, False, exc.detail
        return False, False, exc.detail


def get_audio_or_404(db: Session, audio_id) -> models.Audio:
    if isinstance(audio_id, bool) or not isinstance(audio_id, int) or audio_id < 1:
        raise _bad("audio_id must be a positive integer")
    audio = db.get(models.Audio, audio_id)
    if audio is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    return audio


def resolve_audio(
    db: Session, user: models.User, source: str, *, audio_id: int | None = None,
    voice_file: UploadFile | None = None, voice_title: str | None = None,
    original_reel: models.Reel | None = None, original_video: models.Video | None = None,
) -> models.Audio:
    """Turn (source, audio_id | voice_file | original content) into an Audio
    row the user may use. Raises 400/403/404/422 with a clear message."""
    if source == "library":
        if audio_id is None:
            raise _bad("audio_id is required when audio_source is library")
        audio = get_audio_or_404(db, audio_id)
        if audio.audio_source == "voice":
            raise _bad("audio_id is a voice recording; send audio_source=voice")
        require_audio_usable(db, audio, user.id)
        return audio
    if source == "voice":
        if voice_file is not None and getattr(voice_file, "filename", None):
            if audio_id is not None:
                raise _bad("Send either voice_file or audio_id for a voice recording, not both")
            return create_voice_audio(db, voice_file, user, title=voice_title)
        if audio_id is None:
            raise _bad("voice_file or audio_id (an uploaded voice recording) is required when audio_source is voice")
        audio = get_audio_or_404(db, audio_id)
        if audio.audio_source != "voice":
            raise _bad("audio_id is not a voice recording")
        require_audio_usable(db, audio, user.id)
        return audio
    if source == "original":
        if original_reel is None and original_video is None:
            raise _bad("Nothing to take the original audio from")
        audio = get_or_create_original_audio(db, reel=original_reel, video=original_video, strict=True)
        require_audio_usable(db, audio, user.id)
        return audio
    raise _bad(f"audio_source must be one of: {', '.join(AUDIO_SOURCES)}")


def validate_start(audio: models.Audio, start: float | None) -> float | None:
    if start is None:
        return None
    try:
        value = float(start)
    except (TypeError, ValueError):
        raise _bad("audio_start_seconds must be a number")
    if not math.isfinite(value) or value < 0:
        raise _bad("audio_start_seconds must be 0 or more")
    if audio.duration_seconds and value >= float(audio.duration_seconds):
        raise _bad(f"audio_start_seconds must be less than the track length ({audio.duration_seconds}s)")
    return value


# ---------------------------------------------------------------- output

def audio_summary(db: Session, audio: models.Audio | None) -> dict | None:
    """Compact sound card with attribution (whose sound it is)."""
    if audio is None:
        return None
    owner = remix_service.audio_owner(db, audio)
    source_reel = db.get(models.Reel, audio.source_reel_id) if audio.source_reel_id else None
    source_video = db.get(models.Video, audio.source_video_id) if audio.source_video_id else None
    return {
        "id": audio.id,
        "title": audio.title,
        "artist": audio.artist,
        "audio_url": audio.audio_url,
        "duration_seconds": audio.duration_seconds,
        "audio_source": audio.audio_source,
        "is_original": audio.audio_source == "original",
        "owner": ({"id": owner.id, "username": owner.username, "full_name": owner.full_name,
                   "avatar_url": owner.avatar_url} if owner is not None else None),
        "source_reel_uid": source_reel.video_uid if source_reel is not None else None,
        "source_video_uid": source_video.video_uid if source_video is not None else None,
        "created_at": audio.created_at,
    }


def content_audio_out(db: Session, kind: str, row) -> dict:
    """GET/PUT/DELETE .../audio response: the current sound plus everything
    the preview player needs (URL, start offset, waveform, track length)."""
    uid_key = "reel_uid" if kind == "reel" else "video_uid"
    audio = db.get(models.Audio, row.audio_id) if row.audio_id else None
    preview = None
    if audio is not None:
        peaks = remix_service.ensure_audio_media_info(db, audio)
        start = row.audio_start_seconds or 0
        track = audio.duration_seconds
        preview = {
            "audio_url": audio.audio_url,
            "start_seconds": start,
            "end_seconds": track,
            "duration_seconds": (max(0, track - start) if track else None),
            "waveform": peaks,
        }
    return {
        uid_key: row.video_uid,
        "audio_source": audio.audio_source if audio is not None else "none",
        "audio_id": row.audio_id,
        "audio_start_seconds": row.audio_start_seconds,
        "audio": audio_summary(db, audio),
        "preview": preview,
    }


def delete_voice_audio(db: Session, audio: models.Audio, user: models.User) -> None:
    """Owner deletes an unused voice recording (file + row)."""
    if audio.audio_source != "voice":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Only voice recordings can be deleted")
    if audio.created_by_user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="You can only delete your own voice recordings")
    in_use = (
        db.query(models.Reel.id).filter(models.Reel.audio_id == audio.id).first()
        or db.query(models.Video.id).filter(models.Video.audio_id == audio.id).first()
        or db.query(models.VideoAudioRemix.id).filter(models.VideoAudioRemix.audio_id == audio.id).first()
        or db.query(models.ReelDraft.id).filter(models.ReelDraft.audio_id == audio.id).first()
    )
    if in_use:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This voice recording is in use; remove it from your reels / videos / drafts first")
    url = audio.audio_url
    db.query(models.AudioWaveform).filter(models.AudioWaveform.audio_id == audio.id).delete()
    db.query(models.SavedAudio).filter(models.SavedAudio.audio_id == audio.id).delete()
    db.delete(audio)
    db.commit()
    media_service.delete_media_file(url)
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

import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app import models
from app.services import media_service, remix_rules, remix_service, video_settings_service as vss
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


# ---------------------------------------------------------------- language tracks (multi-audio)
#
# One video, several spoken languages. The uploaded video and its own sound
# are never touched. Each extra track becomes an AAC file exactly as long as
# the video (`audio_url`), and all of them together an HLS playlist
# (`hls_url`): the player shows the languages and switches without losing sync.
#
#   static/hls/<reels|videos>/<uid>/<key of the video file>/
#       master-xxxx.m3u8   video/   original/   <track_uid>/
#
# The key changes when the video file changes (editor edit, replaced file):
# the old playlist is then no longer handed out and a new one is made.

LANGUAGE_JOB = "audio_tracks"
MAX_LANGUAGE_TRACKS = int(os.getenv("MAX_AUDIO_TRACKS_PER_VIDEO", "10"))
LENGTH_TOLERANCE_SECONDS = float(os.getenv("AUDIO_TRACK_TOLERANCE_SECONDS", "2"))
LANGUAGE_FOLDER = "audio_tracks"
# names phones and browsers use for the same formats
_AUDIO_ALIASES = {"audio/mp3": "audio/mpeg", "audio/x-mpeg": "audio/mpeg", "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4",
                  "audio/x-wav": "audio/wav", "audio/wave": "audio/wav", "audio/vnd.wave": "audio/wav", "audio/x-aac": "audio/aac"}


class AudioLengthMismatch(Exception):
    def __init__(self, audio_seconds: float, video_seconds: float):
        super().__init__(f"The audio is {audio_seconds:.1f} seconds but the video is {video_seconds:.1f} seconds")
        self.audio_seconds, self.video_seconds = round(audio_seconds, 2), round(video_seconds, 2)


def audio_mime(value: str | None) -> str:
    mime = (value or "").lower().split(";")[0].strip()
    return _AUDIO_ALIASES.get(mime, mime)


def track_language(raw: str) -> dict:
    try:
        return vss.language_info(raw)
    except ValueError as exc:
        raise _bad(str(exc))


def _tracks(db: Session, kind: str, content_id: int):
    return db.query(models.ContentAudioTrack).filter_by(content_type=kind, content_id=content_id).order_by(models.ContentAudioTrack.id)


def _long_video_settings(db: Session, video_id: int):
    return db.query(models.UploadUIDSettings).filter_by(content_type="video", content_id=video_id).first()


def original_language(db: Session, kind: str, row) -> dict | None:
    """The spoken language of the video itself, or None when never chosen."""
    if kind == "reel":
        raw = row.language
    else:
        saved = _long_video_settings(db, row.id)
        raw = (saved.settings or {}).get("language") if saved is not None else None
    try:
        return vss.language_info(raw) if raw else None
    except ValueError:                         # free text saved before languages were checked
        return None


def set_original_language(db: Session, kind: str, row, raw: str) -> dict:
    """Save it (no commit). ValueError: unknown language; 409: a track has it."""
    info = vss.language_info(raw)
    if row.id and _tracks(db, kind, row.id).filter_by(language_code=info["language_code"]).first() is not None:
        raise _bad(f"{info['language']} is already an audio track of this video; remove that track first", 409)
    if kind == "reel":
        row.language = info["language"]
    else:
        saved = _long_video_settings(db, row.id)
        if saved is None:
            saved = models.UploadUIDSettings(content_type="video", content_id=row.id, settings={})
            db.add(saved)
        saved.settings = {**(saved.settings or {}), "language": info["language"]}
    return info


def probe_audio(path: Path) -> float:
    """Length in seconds. ValueError when there is no playable sound in it."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type:format=duration",
                              "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
        data = json.loads(out.stdout or "{}")
        if not data.get("streams"):
            raise ValueError
        # decode it: headers can lie about the length, and a broken file must fail here
        decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "null", "-progress", "-", "-nostats", "-"],
                                 capture_output=True, text=True, timeout=300)
        seconds = max((int(line.split("=")[1]) / 1e6 for line in decoded.stdout.splitlines()
                       if line.startswith("out_time_us=") and line.split("=")[1].lstrip("-").isdigit()), default=0.0)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        raise ValueError("This file is not a valid audio file") from exc
    if decoded.returncode or seconds <= 0:
        raise ValueError("This file is not a valid audio file")
    return seconds


def _video_file(row) -> tuple[Path, float] | None:
    """The published file and its length."""
    from app.services import video_render_service

    path = media_service._local_path_from_url(row.video_url) if row.video_url else None
    info = video_render_service.probe(path) if path is not None and path.is_file() else None
    return (path, info["duration"]) if info and info.get("duration") else None


def _check_length(audio_seconds: float, video_seconds: float) -> None:
    if abs(audio_seconds - video_seconds) > LENGTH_TOLERANCE_SECONDS:
        raise AudioLengthMismatch(audio_seconds, video_seconds)


def _check_new_language(db: Session, kind: str, row, code: str, *, skip_id: int | None = None) -> None:
    original = original_language(db, kind, row)
    name = vss.language_info(code)["language"]
    if original is None:
        raise _bad("Choose the original video language first")
    if original["language_code"] == code:
        raise _bad(f"{name} is the original language of this video", 409)
    same = _tracks(db, kind, row.id).filter_by(language_code=code).first()
    if same is not None and same.id != skip_id:
        if same.status != "FAILED":
            raise _bad(f"This video already has a {name} audio track", 409)
        _remove_track(db, same)                # a failed try doesn't block the next one


def add_language_track(db: Session, kind: str, row, user: models.User, language_code: str, file: UploadFile) -> models.ContentAudioTrack:
    from sqlalchemy.exc import IntegrityError
    from starlette.datastructures import Headers

    code = track_language(language_code)["language_code"]
    if row.upload_status == "PROCESSING" or not row.video_url:
        raise _bad("The video is still being processed; add audio tracks when it is ready", 409)
    mime = audio_mime(file.content_type)
    if mime not in media_service.ALLOWED_AUDIO_TYPES:
        raise _bad(f"Unsupported file type '{mime}'. Allowed: {', '.join(sorted(media_service.ALLOWED_AUDIO_TYPES))}")
    _check_new_language(db, kind, row, code)
    if _tracks(db, kind, row.id).count() >= MAX_LANGUAGE_TRACKS:
        raise _bad(f"A video can have at most {MAX_LANGUAGE_TRACKS} extra audio tracks", 409)
    video = _video_file(row)
    if video is None:
        raise _bad("The video file could not be read", 409)
    named = UploadFile(file.file, size=file.size, filename=file.filename, headers=Headers({"content-type": mime}))
    url, _ = media_service.save_upload_file(named, LANGUAGE_FOLDER, allow_audio=True)
    path = media_service._local_path_from_url(url)
    try:
        seconds = probe_audio(path)
        _check_length(seconds, video[1])
        track = models.ContentAudioTrack(
            track_uid=str(uuid.uuid4()), content_type=kind, content_id=row.id, user_id=user.id, language_code=code,
            file_name=(file.filename or "audio")[:255], mime_type=mime, size_bytes=path.stat().st_size, duration_seconds=round(seconds, 2),
            source_url=url, status="PROCESSING")
        db.add(track)
        db.commit()
    except IntegrityError:                     # the same language added twice at once
        db.rollback()
        media_service.delete_media_file(url)
        raise _bad(f"This video already has a {vss.language_info(code)['language']} audio track", 409)
    except ValueError as exc:
        media_service.delete_media_file(url)
        raise _bad(str(exc))
    except Exception:
        media_service.delete_media_file(url)
        raise
    queue_language_job(db, kind, row)
    db.refresh(track)
    return track


def attach_uploaded_tracks(db: Session, upload: models.UploadSession) -> None:
    """Audio files of a background upload: they get their track rows as soon
    as the reel / video exists. Safe to run again after a restart."""
    languages = (upload.content_metadata or {}).get("_audio_languages") or {}
    row = db.get(models.Reel if upload.content_type == "reel" else models.Video, upload.content_id) if languages else None
    if row is None:
        return
    client, bucket = media_service.raw_storage()
    folder = media_service.STATIC_ROOT / LANGUAGE_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    for f in upload.files:
        if f.role != "audio" or db.query(models.ContentAudioTrack.id).filter_by(track_uid=f.file_uid).first() is not None:
            continue
        name = f"{uuid.uuid4().hex}{ {'audio/mpeg': '.mp3', 'audio/wav': '.wav', 'audio/aac': '.aac', 'audio/ogg': '.ogg', 'audio/webm': '.webm'}.get(f.mime_type, '.m4a') }"
        client.download_file(bucket, f.storage_key, str(folder / name))
        db.add(models.ContentAudioTrack(
            track_uid=f.file_uid, content_type=upload.content_type, content_id=row.id, user_id=upload.user_id,
            language_code=languages[str(f.position)], file_name=f.file_name, mime_type=f.mime_type, size_bytes=f.size_bytes,
            source_url=media_service._public_url(f"{LANGUAGE_FOLDER}/{name}"), status="PROCESSING"))
        db.commit()
    db.refresh(row)
    if row.upload_status == "PUBLISHED":       # else the video's own job queues it when it is done
        queue_language_job(db, upload.content_type, row)


def queue_language_job(db: Session, kind: str, row) -> None:
    from app.services import media_jobs

    if db.query(models.MediaProcessingJob.id).filter_by(target_type=kind, target_id=row.id, kind=LANGUAGE_JOB, status="queued").first() is None:
        media_jobs.enqueue(db, user_id=row.user_id, target_type=kind, target_id=row.id, kind=LANGUAGE_JOB, source_url=f"{LANGUAGE_JOB}:{row.video_uid}")


def get_language_track(db: Session, kind: str, row, track_uid: str) -> models.ContentAudioTrack:
    track = _tracks(db, kind, row.id).filter_by(track_uid=track_uid).first()
    if track is None:
        raise _bad("Audio track not found", 404)
    return track


def change_track_language(db: Session, kind: str, row, track: models.ContentAudioTrack, language_code: str) -> None:
    code = track_language(language_code)["language_code"]
    if code != track.language_code:
        _check_new_language(db, kind, row, code, skip_id=track.id)
        track.language_code = code
        db.commit()
        write_playlist(db, kind, row)


def delete_language_track(db: Session, kind: str, row, track: models.ContentAudioTrack) -> None:
    folder = _hls_folder(kind, row)
    track_uid = track.track_uid
    _remove_track(db, track)
    write_playlist(db, kind, row)              # first the playlist without it, then its segments
    shutil.rmtree(folder / track_uid, ignore_errors=True)


def _remove_track(db: Session, track: models.ContentAudioTrack) -> None:
    urls = [track.source_url, track.audio_url]
    db.delete(track)
    db.commit()
    for url in urls:
        if url:
            media_service.delete_media_file(url)


def drop_language_tracks(db: Session, kind: str, row) -> None:
    """The reel / video is being deleted."""
    for track in _tracks(db, kind, row.id).all():
        _remove_track(db, track)
    shutil.rmtree(_hls_root(kind, row), ignore_errors=True)


# ---- files and playlist

def _hls_root(kind: str, row) -> Path:
    return media_service.STATIC_ROOT / "hls" / f"{kind}s" / row.video_uid


def _video_key(row) -> str:
    return hashlib.sha256((row.video_url or "").encode()).hexdigest()[:12]


def _hls_folder(kind: str, row) -> Path:
    return _hls_root(kind, row) / _video_key(row)


def _ffmpeg(args: list[str], timeout: int = 1500) -> None:
    result = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"ffmpeg: {result.stderr[-300:]}")


def _segment(folder: Path, args: list[str]) -> None:
    """Cut one stream into HLS segments; the folder appears only when complete."""
    if (folder / "index.m3u8").is_file():
        return
    part = folder.with_name(f"{folder.name}.{uuid.uuid4().hex[:8]}.part")
    part.mkdir(parents=True)
    try:
        _ffmpeg([*args, "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
                 "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", str(part / "s%04d.m4s"), str(part / "index.m3u8")])
        part.rename(folder)
    finally:
        shutil.rmtree(part, ignore_errors=True)


def _peak_bits(folder: Path) -> int:
    lines, peak = (folder / "index.m3u8").read_text().splitlines(), 0.0
    for i, line in enumerate(lines[:-1]):
        if line.startswith("#EXTINF:"):
            seconds = float(line[8:].split(",")[0])
            peak = max(peak, (folder / lines[i + 1]).stat().st_size * 8 / max(seconds, 0.1))
    return int(peak)


def write_playlist(db: Session, kind: str, row) -> str | None:
    """Master playlist of the current languages. A new name every time, so no
    player or CDN keeps an old list. None when there is nothing to switch."""
    folder = _hls_folder(kind, row)
    db.expire_all()
    tracks = [t for t in _tracks(db, kind, row.id).filter_by(status="READY") if (folder / t.track_uid / "index.m3u8").is_file()]
    url = None
    old = list(folder.glob("master-*.m3u8")) if folder.is_dir() else []
    if tracks and (folder / "video" / "index.m3u8").is_file() and (folder / "original" / "index.m3u8").is_file():
        first = original_language(db, kind, row) or {"language_code": "und", "language": "Original", "native_name": "Original"}
        media = [(first, "original", "YES")] + [(vss.language_info(t.language_code), t.track_uid, "NO") for t in tracks]
        init = (folder / "video" / "init.mp4").read_bytes()
        at = init.find(b"avcC") + 5            # profile, compatibility, level
        width, height = _size(folder / "video" / "init.mp4")
        bits = _peak_bits(folder / "video") + max(_peak_bits(folder / name) for _, name, _ in media)
        lines = ["#EXTM3U", "#EXT-X-VERSION:7"] + [
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{lang["language"]}",LANGUAGE="{lang["language_code"]}",'
            f'DEFAULT={default},AUTOSELECT=YES,CHANNELS="2",URI="{name}/index.m3u8"' for lang, name, default in media
        ] + [f'#EXT-X-STREAM-INF:BANDWIDTH={bits},RESOLUTION={width}x{height},CODECS="avc1.{init[at:at + 3].hex()},mp4a.40.2",AUDIO="audio"',
             "video/index.m3u8", ""]
        name = f"master-{uuid.uuid4().hex[:8]}.m3u8"
        (folder / name).write_text("\n".join(lines), encoding="utf-8")
        url = media_service._public_url(f"hls/{kind}s/{row.video_uid}/{folder.name}/{name}")
    _tracks(db, kind, row.id).order_by(None).update({"hls_url": url}, synchronize_session=False)
    db.commit()
    for path in old:
        path.unlink(missing_ok=True)
    return url


def _size(path: Path) -> tuple[int, int]:
    from app.services.video_quality_service import probe_dimensions
    return probe_dimensions(path) or (0, 0)


def build_language_tracks(db: Session, kind: str, row) -> None:
    """Worker step: prepare every track that isn't ready for the current video
    file, then write the playlist. Errors of one track don't stop the others;
    anything else is raised and retried by the queue."""
    tracks = _tracks(db, kind, row.id).all()
    folder = _hls_folder(kind, row)
    todo = [t for t in tracks if t.status == "PROCESSING" or (t.status == "READY" and not (folder / t.track_uid / "index.m3u8").is_file())]
    if todo:
        found = _video_file(row)
        if found is None:
            raise RuntimeError("the video file could not be read")
        video, seconds = found
        info = media_service.probe_raw_video(video)
        copy = info["codec"] == "h264" and info["pix_fmt"] in ("yuv420p", "yuvj420p") and not info["rotated"]
        length = ["-t", f"{seconds:.3f}"]
        _segment(folder / "video", ["-i", str(video), "-map", "0:v:0", "-an", *(["-c:v", "copy"] if copy else [
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"])])
        source = ["-i", str(video), "-map", "0:a:0"] if info["audio_codec"] else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:a:0"]
        _segment(folder / "original", [*source, "-af", "aresample=async=1:first_pts=0,apad", *length, "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000"])
        for track in todo:
            _build_track(db, track, folder, seconds)
    write_playlist(db, kind, row)
    root = _hls_root(kind, row)
    for other in root.iterdir() if root.is_dir() else []:
        if other.name != folder.name:          # playlists of an earlier version of the video
            shutil.rmtree(other, ignore_errors=True)


def _build_track(db: Session, track: models.ContentAudioTrack, folder: Path, video_seconds: float) -> None:
    track_id, track_uid = track.id, track.track_uid
    before = [track.source_url, track.audio_url]
    source = media_service._local_path_from_url(track.source_url or track.audio_url or "")
    values: dict = {}
    try:
        if source is None or not source.is_file():
            raise ValueError("The audio file is missing; upload it again")
        seconds = probe_audio(source)
        _check_length(seconds, video_seconds)
        out = media_service.STATIC_ROOT / LANGUAGE_FOLDER / f"{uuid.uuid4().hex}.m4a"
        _ffmpeg(["-i", str(source), "-map", "0:a:0", "-vn", "-map_metadata", "-1", "-af", "apad", "-t", f"{video_seconds:.3f}",
                 "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000", "-movflags", "+faststart", str(out)])
        _segment(folder / track_uid, ["-i", str(out), "-map", "0:a:0", "-c:a", "copy"])
        values = {"status": "READY", "audio_url": media_service._public_url(f"{LANGUAGE_FOLDER}/{out.name}"), "source_url": None,
                  "duration_seconds": round(video_seconds, 2), "error_code": None, "error_message": None}
    except AudioLengthMismatch as exc:
        values = {"status": "FAILED", "error_code": "DURATION_MISMATCH", "error_message": str(exc), "source_url": None, "audio_url": None,
                  "duration_seconds": exc.audio_seconds}
    except ValueError as exc:
        values = {"status": "FAILED", "error_code": "INVALID_AUDIO", "error_message": str(exc), "source_url": None, "audio_url": None}
    kept = db.query(models.ContentAudioTrack).filter_by(id=track_id).update(values, synchronize_session=False)
    db.commit()
    if not kept:                               # removed by the user meanwhile
        shutil.rmtree(folder / track_uid, ignore_errors=True)
        before.append(values.get("audio_url"))
    for url in before:
        if url:
            media_service.delete_media_file(url)


def fail_language_tracks(db: Session, kind: str, content_id: int) -> None:
    """Every attempt of the job failed."""
    _tracks(db, kind, content_id).order_by(None).filter_by(status="PROCESSING").update(
        {"status": "FAILED", "error_code": "PROCESSING_FAILED", "error_message": "The audio could not be processed; add it again"},
        synchronize_session=False)
    db.commit()


# ---- responses

def track_out(track: models.ContentAudioTrack, *, is_owner: bool = True) -> dict:
    out = {
        "track_uid": track.track_uid, **vss.language_info(track.language_code), "status": track.status,
        "duration_seconds": track.duration_seconds, "audio_url": track.audio_url if track.status == "READY" else None,
    }
    if is_owner:
        out.update(file_name=track.file_name, mime_type=track.mime_type, size_bytes=track.size_bytes,
                   error={"code": track.error_code, "message": track.error_message} if track.error_code else None, created_at=track.created_at)
    return out


def language_tracks_out(db: Session, kind: str, row, viewer_id: int | None) -> dict:
    is_owner = viewer_id == row.user_id
    tracks = _tracks(db, kind, row.id).all()
    ready = [t for t in tracks if t.status == "READY"]
    hls_url = next((t.hls_url for t in ready if t.hls_url and f"/{_video_key(row)}/" in t.hls_url), None)
    if ready and hls_url is None and row.upload_status == "PUBLISHED":
        # the video file changed (edited or replaced): make the playlist again, unless that just failed
        from app.services import media_jobs
        last = media_jobs.last_language_job(db, kind, row.id)
        if last is None or last.status == "completed":
            queue_language_job(db, kind, row)
    return {
        "reel_uid" if kind == "reel" else "video_uid": row.video_uid,
        "original_language": original_language(db, kind, row),
        "video_url": row.video_url, "hls_url": hls_url,
        "tracks": [track_out(t, is_owner=is_owner) for t in (tracks if is_owner else ready)],
    }

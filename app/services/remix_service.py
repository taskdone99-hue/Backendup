"""Shared logic for the Audio & Remixes hub and the Remix Camera screens.

* REMIX_* constants: the options the camera offers (speed, filter);
  returned to the app in the audio's `remix_options` and validated on publish.
* Waveform peaks for the audio player (FFmpeg -> numpy), cached on Audio.
* Counts: plays (reel "view" insight events) and remixes per audio / reel,
  computed in batched GROUP BY queries.
* Verified badge: an approved KPP (creator partner program) application.
"""
from __future__ import annotations

import logging
import math
import subprocess

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import models
from app.services import editor_filters, media_service

logger = logging.getLogger(__name__)

# Remix layouts (pip / top_bottom / sequence, and side_by_side before them)
# were removed: a remix is the remixer's own clip with the chosen sound, speed
# and filter. Older reels keep their stored remix_layout value; it is no
# longer returned or rendered.
REMIX_SPEEDS = (0.5, 1.0, 2.0)
REMIX_FILTERS = ("natural", "warm", "neon", "raw")
DEFAULT_SPEED, DEFAULT_FILTER = 1.0, "natural"
LAYOUT_REMOVED = "layout is not supported: remix layouts were removed"
WAVEFORM_BARS = 48
# a recorded clip may run this much past the track (encoder padding)
DURATION_TOLERANCE_SECONDS = 1.0
MAX_REMIX_SECONDS_WITHOUT_TRACK_LENGTH = 90
MAX_REMIX_SCREEN_LIMIT_SECONDS = 600  # same ceiling as a reel recording (recording_duration_seconds)


def remix_options(audio: models.Audio) -> dict:
    duration = audio.duration_seconds
    return {
        "max_duration_seconds": duration or MAX_REMIX_SECONDS_WITHOUT_TRACK_LENGTH,
        "track_duration_seconds": duration,
        "speeds": list(REMIX_SPEEDS),
        "filters": list(REMIX_FILTERS),
        "default_speed": DEFAULT_SPEED,
        "default_filter": DEFAULT_FILTER,
    }


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def reject_layout(layout) -> None:
    """A remix request that still names a layout gets a clear 400 instead of
    being published without it."""
    if layout is not None and str(layout).strip() != "":
        raise _bad(LAYOUT_REMOVED)


def validate_remix_params(
    speed: float | None, filter_name: str | None,
    audio_start_seconds: float | None, audio_duration: int | float | None,
) -> tuple[float, str, float]:
    """Normalise and check the camera choices sent with a remix."""
    speed = DEFAULT_SPEED if speed is None else float(speed)
    if speed not in REMIX_SPEEDS:
        raise _bad("speed must be one of: " + ", ".join(f"{s:g}" for s in REMIX_SPEEDS))
    filter_name = (filter_name or DEFAULT_FILTER).strip().lower()
    # The camera filters are entries 1-4 of the editor catalog (GET /api/filters):
    # accept their numeric id or an alias too ("2" -> "warm"); the name is stored.
    entry = editor_filters.lookup(filter_name)
    if entry is not None and entry.key in REMIX_FILTERS:
        filter_name = entry.key
    if filter_name not in REMIX_FILTERS:
        raise _bad(f"filter must be one of: {', '.join(REMIX_FILTERS)} (or their ids 1-4 from GET /api/filters)")
    start = float(audio_start_seconds or 0)
    if not math.isfinite(start):
        raise _bad("audio_start_seconds must be a number")
    if start < 0:
        raise _bad("audio_start_seconds can't be negative")
    if audio_duration and start >= float(audio_duration):
        raise _bad(f"audio_start_seconds must be less than the track length ({audio_duration}s)")
    return speed, filter_name, start


def _track_seconds(audio_duration) -> float | None:
    """The track length as a positive finite number of seconds, or None when
    it is missing or unusable (None, 0, negative, NaN/inf, not a number)."""
    try:
        value = float(audio_duration)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def track_max_seconds(audio_duration) -> int:
    """The longest remix the Remix screen may offer for this track (the
    `max_duration_seconds` in remix_options, used by preview and as the
    publish default). Whole seconds, rounded down so it never promises more
    than the track holds, at least 1. Unknown track -> the 90s default."""
    track = _track_seconds(audio_duration)
    if track is None:
        return MAX_REMIX_SECONDS_WITHOUT_TRACK_LENGTH
    return max(1, math.floor(track))


def validate_remix_timing(
    seconds: float | None, max_duration_seconds: int | float | None,
    audio_duration: int | float | None, start: float,
) -> tuple[float | None, int]:
    """Check the Remix screen's `seconds` (chosen clip length) and
    `max_duration_seconds` (recording limit). max_duration_seconds defaults
    to the track limit (remix_options) and is 1-600; seconds must be > 0, within
    max_duration_seconds and within what's left of the track after
    audio_start_seconds (1s tolerance, as for the uploaded clip)."""
    if max_duration_seconds is None:
        max_d = track_max_seconds(audio_duration)
    else:
        value = float(max_duration_seconds)
        if (not math.isfinite(value) or value != int(value)
                or not 1 <= value <= MAX_REMIX_SCREEN_LIMIT_SECONDS):
            raise _bad(f"max_duration_seconds must be a whole number from 1 to {MAX_REMIX_SCREEN_LIMIT_SECONDS}")
        # Saved as sent (the screen's 15/30/60/90 choice). It can be longer
        # than the track: the clip itself is still held to the track below.
        max_d = int(value)
    if seconds is not None:
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds <= 0:
            raise _bad("seconds must be greater than 0")
        if seconds > max_d + DURATION_TOLERANCE_SECONDS:
            raise _bad(f"seconds can be at most max_duration_seconds ({max_d})")
        # audio_start_seconds + seconds must fit in the track (1s tolerance).
        track = _track_seconds(audio_duration)
        available = track if track is not None else start + MAX_REMIX_SECONDS_WITHOUT_TRACK_LENGTH
        if start + seconds > available + DURATION_TOLERANCE_SECONDS:
            raise _bad(f"seconds can be at most {available - start:g} after audio_start_seconds")
    return seconds, max_d


def validate_clip_duration(clip_seconds: float | None, audio_duration: int | float | None, start: float) -> None:
    """The recording is synced to the track, so it can't outlast what's left of it."""
    if clip_seconds is None:
        return  # couldn't probe the file: don't block the upload
    limit = (float(audio_duration) - start) if audio_duration else MAX_REMIX_SECONDS_WITHOUT_TRACK_LENGTH
    if clip_seconds > limit + DURATION_TOLERANCE_SECONDS:
        raise _bad(f"Remix is {clip_seconds:.1f}s but the track allows at most {limit:.1f}s")


# ---------------------------------------------------------------- waveform

def compute_waveform(public_url: str, bars: int = WAVEFORM_BARS) -> list[float] | None:
    """Generate exactly `bars` normalized waveform peaks from real audio samples."""
    if not isinstance(bars, int) or bars <= 0:
        return None

    path = media_service._local_path_from_url(public_url) if public_url else None
    if path is None or not path.is_file():
        return None

    cmd = [
        "ffmpeg", "-v", "error",
        "-i", str(path),
        "-map", "0:a:0",
        "-vn",
        "-ac", "1",
        "-ar", "8000",
        "-c:a", "pcm_s16le",
        "-f", "s16le",
        "pipe:1",
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Waveform generation failed for %s: %s", public_url, exc)
        return None

    if result.returncode != 0 or not result.stdout:
        logger.warning(
            "FFmpeg waveform failed for %s: %s",
            public_url,
            result.stderr.decode(errors="ignore")[-500:],
        )
        return None

    import sys
    from array import array

    raw = result.stdout[:len(result.stdout) // 2 * 2]
    samples = array("h")
    samples.frombytes(raw)

    if sys.byteorder == "big":
        samples.byteswap()

    if not samples:
        return None

    base, extra = divmod(len(samples), bars)
    peaks = []
    start = 0

    for index in range(bars):
        size = base + (1 if index < extra else 0)
        chunk = samples[start:start + size]
        start += size

        if size:
            peak = max(abs(min(chunk)), abs(max(chunk)))
        else:
            peak = 0

        peaks.append(float(peak))

    maximum = max(peaks)

    if maximum <= 0:
        return [0.0] * bars

    normalized = [round(value / maximum, 3) for value in peaks]
    normalized[peaks.index(maximum)] = 1.0

    return normalized
    


def ensure_audio_media_info(db: Session, audio: models.Audio) -> list[float] | None:
    """Fill duration and cache waveform peaks for an audio track."""
    changed = False

    if audio.duration_seconds is None:
        seconds = media_service.get_video_duration(audio.audio_url)

        if seconds is not None and math.isfinite(float(seconds)) and seconds > 0:
            # Original audio follows whole-second rounding.
            # Uploaded sounds use floor so 1.5 seconds becomes 1.
            is_original = bool(audio.source_reel_id or audio.source_post_id)

            if is_original:
                duration = round(float(seconds))
            else:
                duration = math.floor(float(seconds))

            audio.duration_seconds = max(1, duration)
            db.add(audio)
            changed = True

    cached = db.get(models.AudioWaveform, audio.id)
    peaks = cached.peaks if cached is not None else None

    if peaks is None:
        peaks = compute_waveform(audio.audio_url, bars=WAVEFORM_BARS)

        if peaks is not None and len(peaks) == WAVEFORM_BARS:
            db.add(models.AudioWaveform(audio_id=audio.id, peaks=peaks))
            changed = True

    if changed:
        db.commit()

    return peaks


# ---------------------------------------------------------------- owner / cover

def audio_owner(db: Session, audio: models.Audio) -> models.User | None:
    if audio.created_by_user_id:
        return db.get(models.User, audio.created_by_user_id)
    if audio.source_reel_id:
        reel = db.get(models.Reel, audio.source_reel_id)
        return reel.user if reel is not None else None
    if audio.source_post_id:
        post = db.get(models.Post, audio.source_post_id)
        return post.user if post is not None else None
    return None


def audio_cover_url(db: Session, audio: models.Audio, owner: models.User | None) -> str | None:
    if audio.source_reel_id:
        reel = db.get(models.Reel, audio.source_reel_id)
        if reel is not None and reel.thumbnail_url:
            return reel.thumbnail_url
    if audio.source_post_id:
        post = db.get(models.Post, audio.source_post_id)
        if post is not None and getattr(post, "media_url", None):
            return post.media_url
    return owner.avatar_url if owner is not None else None


def verified_user_ids(db: Session, user_ids) -> set[int]:
    ids = {i for i in user_ids if i}
    if not ids:
        return set()
    rows = db.query(models.KPPApplication.user_id).filter(
        models.KPPApplication.user_id.in_(ids), models.KPPApplication.status == "approved"
    ).all()
    return {r[0] for r in rows}


# ---------------------------------------------------------------- counts

def reel_plays(db: Session, reel_ids) -> dict[int, int]:
    ids = list({i for i in reel_ids if i})
    if not ids:
        return {}
    E = models.ReelInsightEvent
    rows = db.query(E.reel_id, func.count(E.id)).filter(
        E.reel_id.in_(ids), E.event_type == "view"
    ).group_by(E.reel_id).all()
    return {rid: n for rid, n in rows}


def audio_counts(db: Session, audio: models.Audio, visible_reel_filters) -> tuple[int, int]:
    """(remixes, plays) for one audio. Remixes = visible reels using the sound
    other than the one it came from; plays = views of every visible reel
    using it (the original included)."""
    R = models.Reel
    base = db.query(R.id).filter(R.audio_id == audio.id, *visible_reel_filters)
    remixes = (base.filter(R.id != audio.source_reel_id) if audio.source_reel_id else base).count()
    reel_ids = select(base.subquery().c.id)
    E = models.ReelInsightEvent
    plays = db.query(func.count(E.id)).filter(E.event_type == "view", E.reel_id.in_(reel_ids)).scalar() or 0
    return remixes, plays
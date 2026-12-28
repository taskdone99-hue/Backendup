"""Server-side rendering of editor settings into the published video.

Before this module existed every editor setting was metadata only: trim,
crop, zoom, rotation, filters, effects, text, playback speed, the selected
sound and the remix layout were stored on the reel / video (editor_state and
columns) but nothing ever applied them, so the published file was the raw
upload. This is the single renderer used by every path that produces a
playable file:

  * POST /api/reels, POST /api/videos          (sync, or inside the async create job)
  * upload lifecycle: POST .../publish          (reels and long videos)
  * remixes: POST /api/reels[/uid]/{id}/audio-remix (+ legacy /api/videos/uid alias)
  * edits after publish: PUT/POST/DELETE .../audio, PUT/DELETE .../editor-state,
    PUT /api/reels/{id}, PUT /api/reels/uid/{uid}/metadata, PATCH/PUT /api/videos/...

What is read (existing contract only — editor_state examples in the tests and
docs, the existing form fields and columns):

  editor_state.trim {start, end}            -> trim (seconds)
  editor_state.crop {x, y, width, height}   -> crop (0..1 fractions)
  editor_state.zoom                         -> zoom (1..5)
  editor_state.position {x, y}              -> centre of the zoomed view (0..1 fractions, default 0.5, 0.5)
  editor_state.rotation                     -> rotation (degrees)
  editor_state.filters [{name, intensity}]  -> colour filters
  editor_state.filter {name, intensity}     -> colour filter (story-style shape)
  editor_state.effects {blur, vignette, grain, ...} or [{name}]
  editor_state.texts [{text, x, y, color, size|fontSize, bold, background|backgroundColor, start, end}]
  editor_state.stickers [{kind: "text" | "emoji" | "sticker" | "image", value|text|sticker_id|url,
                          x, y, size|scale, rotation, start, end}]
      text    -> drawn like a text layer
      emoji   -> rasterised with the colour-emoji font (RENDER_EMOJI_FONT)
      sticker -> a sticker from the sticker library (sticker_id; yours, or public + approved)
      image   -> an image already stored on this server (url under /static/)
    x, y = centre (0..1), size = width as a fraction of the frame (default 0.18),
    start / end = seconds on the final video's timeline (optional)
  editor_state.playback_speed / filter_id   (merged in by POST /api/reels)
  editor_state.audio {volume, original_volume, mute_original}
  Video.filter_id / playback_speed / audio_start_seconds / audio_id
  Reel.audio_id / audio_start_seconds / remix_layout / remix_speed / remix_filter / remix_seconds
  editor_state.client_rendered = true      -> the app already baked the edits in: no render

Malformed or unsupported edits (an unknown filter, a zoom that isn't a
number, a crop outside the frame, position without zoom, ...) answer 400
before anything is saved (require_supported_filters / editor_state_errors).
Anything that still can't be drawn at render time (a sticker whose image is
gone) is listed under `skipped` in the render result
(GET /api/media/jobs/{upload_id}).

Output: H.264 (yuv420p, +faststart) + AAC, validated with ffprobe (video
stream present, audio stream present when a sound was expected, duration as
planned). The original upload is kept so later edits re-render from it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from app import models
from app.services import editor_filters, media_service

logger = logging.getLogger("video_render")

RENDER_TIMEOUT_SECONDS = int(os.getenv("RENDER_TIMEOUT_SECONDS", "900"))
RENDER_PRESET = os.getenv("RENDER_X264_PRESET", "veryfast")
RENDER_CRF = os.getenv("RENDER_X264_CRF", "23")
REMIX_CANVAS = (720, 1280)
DURATION_TOLERANCE = 0.6
MIN_SPEED, MAX_SPEED = 0.25, 4.0
FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/google-fonts/ofl/opensans/OpenSans[wdth,wght].ttf",
    "/usr/share/fonts/opentype/inter/Inter-Regular.otf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
)


# editor_state keys the renderer reads (anything else is reported under
# "ignored" so a contract mismatch with the app is visible, not silent).
KNOWN_STATE_KEYS = {
    "trim", "crop", "zoom", "position", "rotation", "filters", "filter", "filter_id", "effects", "texts", "stickers",
    "playback_speed", "audio", "client_rendered",
    "clips",   # multi-clip metadata: already applied when the clips were joined (clip_service)
}
# keys inside editor_state.effects that are player settings, not effects
EFFECT_CONTROL_KEYS = ("playback_speed", "speed", "mute", "muted")


class RenderError(Exception):
    """FFmpeg could not produce a valid output (message is user-safe; the
    full stderr is logged)."""


def enabled() -> bool:
    return os.getenv("VIDEO_RENDER_ENABLED", "1").lower() in {"1", "true", "yes"}


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


# ---------------------------------------------------------------- probing

def probe(path: Path | str) -> dict | None:
    """{duration, has_video, has_audio, width, height} or None when the file
    is not a readable media file."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,width,height:format=duration", "-of", "json", str(path)],
            capture_output=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or b"{}")
    except ValueError:
        return None
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    if video is None and not any(s.get("codec_type") == "audio" for s in streams):
        return None
    return {
        "duration": duration if duration and math.isfinite(duration) else None,
        "has_video": video is not None,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "width": int(video["width"]) if video and video.get("width") else None,
        "height": int(video["height"]) if video and video.get("height") else None,
    }


# ---------------------------------------------------------------- settings

@dataclass
class RenderSettings:
    trim_start: float | None = None
    trim_end: float | None = None
    crop: tuple[float, float, float, float] | None = None
    zoom: float | None = None
    position: tuple[float, float] | None = None   # centre of the zoomed view (0..1)
    rotation: float | None = None
    filters: list[tuple[str, float]] = field(default_factory=list)
    effects: list[tuple[str, float]] = field(default_factory=list)
    texts: list[dict] = field(default_factory=list)
    overlays: list[dict] = field(default_factory=list)  # emoji / image stickers (resolved)
    speed: float | None = None
    audio_url: str | None = None
    audio_id: int | None = None
    audio_source: str | None = None
    audio_start: float = 0.0
    audio_volume: float = 1.0
    original_volume: float = 1.0
    remix_layout: str | None = None
    remix_original_url: str | None = None
    remix_original_start: float = 0.0
    client_rendered: bool = False
    skipped: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)   # editor_state keys the renderer doesn't use

    def visual_edits(self) -> bool:
        return bool(
            self.trim_start or self.trim_end is not None or self.crop or (self.zoom and self.zoom > 1)
            or self.rotation or self.filters or self.effects or self.texts or self.overlays
            or (self.speed and self.speed != 1)
        )

    def needs_render(self) -> bool:
        if self.client_rendered:
            return False
        return (
            self.visual_edits() or self.audio_url is not None or self.original_volume != 1.0
            or self.remix_layout is not None
        )

    def describe(self) -> dict:
        return {
            "trim": [self.trim_start, self.trim_end] if (self.trim_start or self.trim_end is not None) else None,
            "crop": list(self.crop) if self.crop else None,
            "zoom": self.zoom, "position": list(self.position) if self.position else None, "rotation": self.rotation,
            "filters": [{"name": n, "intensity": i} for n, i in self.filters],
            "effects": [{"name": n, "value": v} for n, v in self.effects],
            "texts": len(self.texts),
            "stickers": [{k: o.get(k) for k in ("kind", "value", "sticker_id", "url", "x", "y", "size")}
                         for o in self.overlays],
            "speed": self.speed,
            "original_muted": self.original_volume == 0,
            "audio": ({"audio_id": self.audio_id, "audio_source": self.audio_source,
                       "start_seconds": self.audio_start, "volume": self.audio_volume}
                      if self.audio_url else None),
            "original_volume": self.original_volume,
            "remix_layout": self.remix_layout,
        }


def _num(value, name: str, skipped: list[str], *, low=None, high=None):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        skipped.append(f"{name}: not a number ({value!r})")
        return None
    if not math.isfinite(number):
        skipped.append(f"{name}: not a finite number")
        return None
    if (low is not None and number < low) or (high is not None and number > high):
        skipped.append(f"{name}: {number:g} is outside {low}..{high}")
        return None
    return number


def parse_frame_edits(src: dict, prefix: str, errors: list[str]):
    """crop {x, y, width, height}, zoom, position {x, y} and rotation from an
    editor_state (prefix "") or one clip's settings (prefix "clip_settings[i]."),
    validated. Returns (crop, zoom, position, rotation); problems go to
    `errors`. Shared by the single-video renderer and the multi-clip joiner."""
    crop = None
    raw = src.get("crop")
    if isinstance(raw, dict):
        vals = [_num(raw.get(k), f"{prefix}crop.{k}", errors, low=0, high=1) for k in ("x", "y", "width", "height")]
        if None in vals and not any(f"{prefix}crop." in e for e in errors):
            errors.append(f"{prefix}crop: needs numbers x, y, width and height (0..1)")
        elif None not in vals and vals[2] > 0 and vals[3] > 0 and vals[0] + vals[2] <= 1.0001 and vals[1] + vals[3] <= 1.0001:
            if not (vals[0] == 0 and vals[1] == 0 and vals[2] >= 0.999 and vals[3] >= 0.999):
                crop = tuple(vals)
        elif None not in vals:
            errors.append(f"{prefix}crop: the box must lie inside the frame")
    elif raw is not None:
        errors.append(f"{prefix}crop: must be an object {{x, y, width, height}}")

    if isinstance(src.get("zoom"), bool):
        errors.append(f"{prefix}zoom: must be a number from 1 to 5")
    zoom = _num(src.get("zoom"), f"{prefix}zoom", errors, low=1, high=5)
    zoom = zoom if zoom and zoom > 1 else None

    position = None
    raw = src.get("position")
    if isinstance(raw, dict):
        px = _num(raw.get("x", 0.5), f"{prefix}position.x", errors, low=0, high=1)
        py = _num(raw.get("y", 0.5), f"{prefix}position.y", errors, low=0, high=1)
        if px is not None and py is not None and (abs(px - 0.5) > 1e-6 or abs(py - 0.5) > 1e-6):
            if zoom is None:
                errors.append(f"{prefix}position: moving the frame needs zoom > 1 (there is nothing to move otherwise)")
            else:
                position = (px, py)
    elif raw is not None:
        errors.append(f"{prefix}position: must be an object {{x, y}} (0..1, centre of the view)")

    if isinstance(src.get("rotation"), bool):
        errors.append(f"{prefix}rotation: must be a number of degrees")
    rotation = _num(src.get("rotation"), f"{prefix}rotation", errors, low=-360, high=360)
    rotation = rotation if rotation and rotation % 360 else None
    return crop, zoom, position, rotation


def frame_edit_filters(crop, zoom, position, rotation) -> tuple[list[str], list[str]]:
    """FFmpeg filters for crop -> zoom (+ position) -> rotation, and their labels."""
    chains: list[str] = []
    labels: list[str] = []
    if crop:
        x, y, w, h = crop
        chains.append(f"crop=iw*{w:.5f}:ih*{h:.5f}:iw*{x:.5f}:ih*{y:.5f}")
        labels.append("crop")
    if zoom:
        z = zoom
        px, py = position or (0.5, 0.5)
        # left / top edge of the visible window, as a fraction of the scaled frame
        left = min(max(px - 0.5 / z, 0.0), 1 - 1 / z)
        top = min(max(py - 0.5 / z, 0.0), 1 - 1 / z)
        zoom_chain = f"scale=iw*{z:.4f}:ih*{z:.4f},crop=iw/{z:.4f}:ih/{z:.4f}"
        if position:   # (no position: the crop stays centred, as before)
            zoom_chain += f":iw*{left:.5f}:ih*{top:.5f}"
        chains.append(zoom_chain)
        labels.append(f"zoom x{z:g}" + (f" at ({px:g}, {py:g})" if position else ""))
    if rotation:
        r = rotation % 360
        if abs(r - 90) < 0.01:
            chains.append("transpose=1")
        elif abs(r - 180) < 0.01:
            chains.append("hflip,vflip")
        elif abs(r - 270) < 0.01:
            chains.append("transpose=2")
        else:
            chains.append(f"rotate={math.radians(rotation):.5f}:fillcolor=black")
        labels.append(f"rotate {rotation:g}°")
    return chains, labels


def editor_state_errors(state) -> list[str]:
    """Edits in an editor_state that can't be applied as sent: malformed or
    out-of-range trim / crop / zoom / position / rotation / speed / audio
    values, texts without text, effects the renderer doesn't draw. Checked
    before anything is saved, so a selected edit is never dropped silently."""
    if not isinstance(state, dict):
        return []
    errors: list[str] = []
    trim = state.get("trim")
    if isinstance(trim, dict):
        start = _num(trim.get("start"), "trim.start", errors, low=0)
        end = _num(trim.get("end"), "trim.end", errors, low=0)
        if start is not None and end is not None and end <= start:
            errors.append(f"trim: end ({end:g}) must be after start ({start:g})")
    elif trim is not None:
        errors.append("trim: must be an object {start, end}")
    parse_frame_edits(state, "", errors)
    speed = state.get("playback_speed")
    if speed not in (None, 1, "1"):
        _num(speed, "playback_speed", errors, low=MIN_SPEED, high=MAX_SPEED)
    audio = state.get("audio")
    if isinstance(audio, dict):
        _num(audio.get("volume"), "audio.volume", errors, low=0, high=2)
        _num(audio.get("original_volume"), "audio.original_volume", errors, low=0, high=2)
    elif audio is not None:
        errors.append("audio: must be an object {volume, original_volume, mute_original}")
    for i, item in enumerate(state.get("texts") or []):
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            errors.append(f"texts[{i}]: no text")
    effects = state.get("effects")
    if isinstance(effects, dict):
        effects = {k: v for k, v in effects.items() if k not in EFFECT_CONTROL_KEYS}
    for name, value in _effect_items(effects, errors):
        if _effect_chain(name, value) is None:
            errors.append(f"effects: '{name}' is not supported by the server renderer")
    return errors


def _filter_items(value, skipped: list[str]) -> list[tuple[str, float]]:
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        if item in (None, "", {}):
            continue
        if isinstance(item, str):
            name, intensity = item, 1.0
        elif isinstance(item, int) and not isinstance(item, bool):
            # a bare catalog id: "filter": 2 / "filters": [2] (GET /api/filters)
            name, intensity = str(item), 1.0
        elif isinstance(item, dict):
            # a numeric catalog id (GET /api/filters) or a name; first one the catalog knows wins,
            # otherwise the old order (name, id, type) so unknown names are still reported
            candidates = [item.get(k) for k in ("filter_id", "id", "name", "type")]
            candidates = [str(c) if isinstance(c, int) and not isinstance(c, bool) else c for c in candidates]
            name = next((c for c in candidates if editor_filters.lookup(c) is not None), None) \
                or next((c for c in (candidates[2], candidates[1], candidates[3], candidates[0])
                         if isinstance(c, str) and c.strip()), None)
            # (name, id, type as before; an unknown numeric id is reported, not dropped)
            intensity = _num(item.get("intensity", 1.0), f"filter {name} intensity", skipped, low=0, high=1)
            intensity = 1.0 if intensity is None else intensity
        else:
            skipped.append(f"filters: unsupported item {item!r}")
            continue
        if not isinstance(name, str) or not name.strip():
            skipped.append(f"filters: item without a name {item!r}")
            continue
        entry = editor_filters.lookup(name)
        out.append((entry.key if entry else name.strip().lower(), intensity))
    return out


def unsupported_filters(state) -> list[str]:
    """Colour filters in an editor_state (filters / filter / filter_id) that
    the catalog (GET /api/filters) doesn't know."""
    if not isinstance(state, dict):
        return []
    names = [name for name, _ in _filter_items(state.get("filters"), []) + _filter_items(state.get("filter"), [])]
    filter_id = state.get("filter_id")
    if isinstance(filter_id, int) and not isinstance(filter_id, bool):
        filter_id = str(filter_id)
    if isinstance(filter_id, str) and filter_id.strip():
        names.append(filter_id.strip())
    for clip in state.get("clips") or []:
        if isinstance(clip, dict) and clip.get("filter") not in (None, ""):
            names.append(str(clip["filter"]))
    return [name for name in names
            if editor_filters.lookup(name) is None and name.strip().lower() not in EFFECT_NAMES]


def require_supported_filters(state) -> None:
    """400 before anything is saved when editor_state names a filter the
    server renderer can't apply (reels / long videos)."""
    unknown = unsupported_filters(state)
    if unknown:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=400,
            detail=f"Unknown editor filter '{unknown[0]}' in editor_state. See GET /api/filters.",
        )
    problems = editor_state_errors(state)
    if problems:
        from fastapi import HTTPException

        # every editor_state entry point calls this: an edit that can't be
        # applied is refused here instead of being skipped at render time
        raise HTTPException(status_code=400, detail="editor_state: " + "; ".join(problems[:5]))


def _effect_items(value, skipped: list[str]) -> list[tuple[str, float]]:
    out = []
    if isinstance(value, dict):
        for name, raw in value.items():
            if raw in (None, False, 0, "", [], {}):
                continue
            amount = 1.0 if raw is True else _num(raw, f"effects.{name}", skipped, low=0, high=100)
            if amount:
                out.append((str(name).lower(), amount))
    elif isinstance(value, list):
        for name, intensity in _filter_items(value, skipped):
            out.append((name, intensity))
    elif value not in (None, ""):
        skipped.append(f"effects: unsupported value {value!r}")
    return out


def _texts(state: dict, skipped: list[str]) -> list[dict]:
    out = []
    for i, item in enumerate(state.get("texts") or []):
        if not isinstance(item, dict) or not str(item.get("text") or "").strip():
            skipped.append(f"texts[{i}]: no text")
            continue
        out.append(item)
    for i, item in enumerate(state.get("stickers") or []):
        if not isinstance(item, dict):
            continue  # reported by _stickers
        kind = str(item.get("kind") or item.get("type") or "").lower()
        text = item.get("text") or item.get("value")
        if kind == "text" and isinstance(text, str) and text.strip():
            out.append({**item, "text": text})
    return out


def _static_file(url) -> Path | None:
    if not isinstance(url, str):
        return None
    path = media_service._local_path_from_url(url)
    return path if path is not None and path.is_file() else None


def _stickers(db: Session, state: dict, owner_id: int, skipped: list[str]) -> list[dict]:
    """Emoji / library / image stickers, resolved to something drawable."""
    out = []
    for i, item in enumerate(state.get("stickers") or []):
        if not isinstance(item, dict):
            skipped.append(f"stickers[{i}]: unsupported item")
            continue
        kind = str(item.get("kind") or item.get("type") or "").lower()
        if kind == "text":
            continue  # rendered with the text layers
        if kind == "emoji":
            value = item.get("value") or item.get("text") or item.get("emoji")
            if not isinstance(value, str) or not value.strip() or len(value) > 16:
                skipped.append(f"stickers[{i}]: emoji sticker without a valid emoji")
                continue
            out.append({**item, "kind": "emoji", "value": value.strip()})
        elif kind in ("sticker", "gif", "image"):
            sticker_id = item.get("sticker_id") if item.get("sticker_id") is not None else (
                item.get("id") if kind == "sticker" and isinstance(item.get("id"), int) else None)
            path = None
            if sticker_id is not None:
                row = db.get(models.Sticker, sticker_id) if isinstance(sticker_id, int) and not isinstance(sticker_id, bool) else None
                if row is None or not (row.owner_id == owner_id or (
                        row.visibility == "public" and row.approval_status == "approved")):
                    skipped.append(f"stickers[{i}]: sticker {sticker_id!r} not found or not available")
                    continue
                path = _static_file(row.sticker_url)
            else:
                path = _static_file(item.get("url") or item.get("sticker_url") or item.get("value"))
            if path is None:
                skipped.append(f"stickers[{i}]: the sticker image is not stored on this server")
                continue
            out.append({**item, "kind": kind, "path": str(path)})
        else:
            skipped.append(f"stickers[{i}]: unknown sticker kind {kind or '(none)'!r}")
    return out


def _audio_is_own_original(audio: models.Audio, kind: str, row) -> bool:
    if kind == "reel":
        return bool(audio.source_reel_id) and audio.source_reel_id == row.id
    return bool(audio.source_video_id) and audio.source_video_id == row.id


def collect_settings(db: Session, kind: str, row) -> RenderSettings:
    """Everything the editor saved for this reel / long video, validated."""
    state = row.editor_state if isinstance(row.editor_state, dict) else {}
    s = RenderSettings()
    sk = s.skipped
    s.client_rendered = state.get("client_rendered") is True

    trim = state.get("trim")
    if isinstance(trim, dict):
        start = _num(trim.get("start"), "trim.start", sk, low=0)
        end = _num(trim.get("end"), "trim.end", sk, low=0)
        if start is not None and end is not None and end <= start:
            sk.append(f"trim: end ({end:g}) must be after start ({start:g})")
        else:
            s.trim_start = start if start else None
            s.trim_end = end
    elif trim is not None:
        sk.append("trim: must be an object {start, end}")

    s.crop, s.zoom, s.position, s.rotation = parse_frame_edits(state, "", sk)

    s.filters = _filter_items(state.get("filters"), sk) + _filter_items(state.get("filter"), sk)
    filter_id = getattr(row, "filter_id", None) or state.get("filter_id")
    if isinstance(filter_id, int) and not isinstance(filter_id, bool):
        filter_id = str(filter_id)
    if isinstance(filter_id, str) and filter_id.strip():
        entry = editor_filters.lookup(filter_id)   # numeric id or name -> catalog key
        s.filters.append((entry.key if entry else filter_id.strip().lower(), 1.0))
    if kind == "reel" and getattr(row, "remix_filter", None):
        s.filters.append((row.remix_filter.lower(), 1.0))
    # The app sends some player controls inside `effects` (e.g.
    # effects.playback_speed); they are settings, not visual effects.
    raw_effects = state.get("effects")
    effect_controls = {}
    if isinstance(raw_effects, dict):
        effect_controls = {k: raw_effects[k] for k in EFFECT_CONTROL_KEYS if k in raw_effects}
        raw_effects = {k: v for k, v in raw_effects.items() if k not in EFFECT_CONTROL_KEYS}
    s.effects = _effect_items(raw_effects, sk)
    s.texts = _texts(state, sk)
    s.overlays = _stickers(db, state, row.user_id, sk)
    s.ignored = sorted(k for k in state if k not in KNOWN_STATE_KEYS)

    # Speed, first one that is set (1 = not set): remix speed, the video's
    # playback_speed column / form field, editor_state.playback_speed,
    # editor_state.effects.playback_speed (or .speed).
    candidates = []
    if kind == "reel" and getattr(row, "remix_speed", None):
        candidates.append(("remix speed", row.remix_speed))
    candidates += [("playback_speed", getattr(row, "playback_speed", None)),
                   ("editor_state.playback_speed", state.get("playback_speed")),
                   ("effects.playback_speed", effect_controls.get("playback_speed")),
                   ("effects.speed", effect_controls.get("speed"))]
    s.speed = None
    for label, value in candidates:
        if value is None or value == 1 or value == "1":
            continue
        speed = _num(value, label, sk, low=MIN_SPEED, high=MAX_SPEED)
        if speed is not None:
            s.speed = speed if speed != 1 else None
            break

    audio_cfg = state.get("audio") if isinstance(state.get("audio"), dict) else {}
    volume = _num(audio_cfg.get("volume"), "audio.volume", sk, low=0, high=2)
    original_volume = _num(audio_cfg.get("original_volume"), "audio.original_volume", sk, low=0, high=2)
    if audio_cfg.get("mute_original") is True or effect_controls.get("mute") is True \
            or effect_controls.get("muted") is True:
        original_volume = 0.0
    s.audio_volume = 1.0 if volume is None else volume
    s.original_volume = 1.0 if original_volume is None else original_volume

    if row.audio_id:
        audio = db.get(models.Audio, row.audio_id)
        if audio is None:
            raise RenderError("The selected audio no longer exists")
        if not _audio_is_own_original(audio, kind, row):
            if media_service._local_path_from_url(audio.audio_url) is None:
                raise RenderError("The selected audio file is not stored on this server")
            s.audio_url = audio.audio_url
            s.audio_id = audio.id
            s.audio_source = audio.audio_source
            start = _num(row.audio_start_seconds, "audio_start_seconds", sk, low=0)
            s.audio_start = start or 0.0

    if kind == "reel" and getattr(row, "remixed_from_id", None) and getattr(row, "remix_layout", None):
        original = db.get(models.Reel, row.remixed_from_id)
        if original is None or not original.video_url:
            sk.append("remix layout: the original reel is no longer available")
        elif row.remix_layout not in ("pip", "top_bottom", "sequence"):
            sk.append(f"remix layout: {row.remix_layout} is not rendered (supported: pip, top_bottom, sequence)")
        else:
            s.remix_layout = row.remix_layout
            s.remix_original_url = original.video_url
            # The original's picture stays in sync with its own sound.
            if s.audio_url and original.audio_id == s.audio_id:
                s.remix_original_start = s.audio_start
    return s


# ---------------------------------------------------------------- filters

def _filter_chain(name: str, i: float) -> str | None:
    """Colour filter by catalog name / alias / numeric id (see editor_filters,
    which GET /api/filters also serves). "" = no change, None = unknown."""
    return editor_filters.chain(name, i)


# Effects the renderer draws itself; the app may also list them under `filters`.
EFFECT_NAMES = frozenset({"blur", "gaussian_blur", "vignette", "grain", "noise", "sharpen", "sharp"})


def _effect_chain(name: str, value: float) -> str | None:
    if name in ("blur", "gaussian_blur"):
        return f"gblur=sigma={min(max(value, 0.5), 30):.2f}"
    if name == "vignette":
        angle = math.pi / 4 if value >= 1 else max(0.1, value * math.pi / 2)
        return f"vignette=angle={angle:.3f}"
    if name in ("grain", "noise"):
        return f"noise=alls={max(1, min(100, round(value if value > 1 else 25 * value)))}:allf=t"
    if name in ("sharpen", "sharp"):
        return f"unsharp=5:5:{min(max(value, 0.2), 3):.2f}"
    return _filter_chain(name, min(value, 1.0))


def _atempo_chain(speed: float) -> list[str]:
    parts = []
    while speed > 2.0:
        parts.append("atempo=2.0")
        speed /= 2.0
    while speed < 0.5:
        parts.append("atempo=0.5")
        speed /= 0.5
    parts.append(f"atempo={speed:.4f}")
    return parts


def _windows_font_dirs() -> list[Path]:
    """System and per-user font folders on Windows (empty elsewhere unless WINDIR
    / LOCALAPPDATA are set). C:\\Windows\\Fonts is used even when the process
    was started without WINDIR / SystemRoot (some service managers strip them)."""
    dirs: list[Path] = []
    for windir in (os.getenv("WINDIR"), os.getenv("SystemRoot"), "C:\\Windows" if os.name == "nt" else None):
        if windir and Path(windir) / "Fonts" not in dirs:
            dirs.append(Path(windir) / "Fonts")
    local = os.getenv("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
    return dirs


WINDOWS_TEXT_FONTS = ("arial.ttf", "segoeui.ttf", "calibri.ttf", "tahoma.ttf")
WINDOWS_EMOJI_FONTS = ("seguiemj.ttf",)   # Segoe UI Emoji (colour, COLR) ships with Windows 10/11


def font_candidates() -> tuple[str, ...]:
    windows = tuple(str(d / name) for d in _windows_font_dirs() for name in WINDOWS_TEXT_FONTS)
    return FONT_CANDIDATES + windows


def find_font() -> str | None:
    configured = os.getenv("RENDER_FONT_FILE")
    for candidate in ((configured,) if configured else ()) + font_candidates():
        if candidate and Path(candidate).is_file():
            return candidate
    return None


EMOJI_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "/usr/share/fonts/truetype/ancient-scripts/Symbola_hint.ttf",   # monochrome last resort
)


def emoji_font_candidates() -> tuple[str, ...]:
    windows = tuple(str(d / name) for d in _windows_font_dirs() for name in WINDOWS_EMOJI_FONTS)
    return windows + EMOJI_FONT_CANDIDATES


def find_emoji_font() -> str | None:
    configured = os.getenv("RENDER_EMOJI_FONT")
    for candidate in ((configured,) if configured else ()) + emoji_font_candidates():
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _timing(item: dict, label: str, skipped: list[str]) -> str | None:
    """enable= expression for an optional start / end (seconds, final timeline)."""
    start = _num(item.get("start", item.get("start_seconds")), f"{label}.start", skipped, low=0)
    end = _num(item.get("end", item.get("end_seconds")), f"{label}.end", skipped, low=0)
    if start is None and end is None:
        return None
    if start is not None and end is not None and end <= start:
        skipped.append(f"{label}: end must be after start; shown for the whole video")
        return None
    if end is None:
        return f"gte(t,{start:.3f})"
    return f"between(t,{start or 0:.3f},{end:.3f})"


def _sticker_png(item: dict, width_px: int, out: Path, skipped: list[str], label: str) -> bool:
    """Rasterise one emoji / image sticker to a transparent PNG of the size it
    must appear at (rotation applied)."""
    from PIL import Image, ImageDraw, ImageFont

    try:
        if item["kind"] == "emoji":
            font_path = find_emoji_font()
            if font_path is None:
                skipped.append(f"{label}: no emoji font on the server (set RENDER_EMOJI_FONT)")
                return False
            try:
                # 109 px is Noto Color Emoji's only bitmap size; scalable colour
                # fonts (Segoe UI Emoji's COLR glyphs) draw at any size.
                font = ImageFont.truetype(font_path, 109)
            except OSError:
                font = ImageFont.truetype(font_path, 96)
            canvas = Image.new("RGBA", (160 * max(1, len(item["value"])), 160))
            ImageDraw.Draw(canvas).text((10, 10), item["value"], font=font, embedded_color=True)
            box = canvas.getbbox()
            if box is None:
                skipped.append(f"{label}: the emoji font has no glyph for {item['value']!r}")
                return False
            img = canvas.crop(box)
        else:
            with Image.open(item["path"]) as src:
                src.seek(0)  # first frame of an animated sticker
                img = src.convert("RGBA")
        target_w = max(8, int(width_px))
        target_h = max(8, round(img.height * target_w / max(1, img.width)))
        img = img.resize((target_w, target_h), Image.LANCZOS)
        rotation = _num(item.get("rotation"), f"{label}.rotation", skipped, low=-360, high=360)
        if rotation:
            img = img.rotate(-rotation, expand=True, resample=Image.BICUBIC)
        img.save(out, "PNG")
        return True
    except (OSError, ValueError) as exc:
        skipped.append(f"{label}: could not draw the sticker ({exc.__class__.__name__})")
        return False


_COLOR = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _ff_color(value) -> str:
    if isinstance(value, str):
        match = _COLOR.match(value.strip())
        if match:
            hexv = match.group(1)
            if len(hexv) == 3:
                hexv = "".join(c * 2 for c in hexv)
            return f"0x{hexv.lower()}"
        if re.fullmatch(r"[a-zA-Z]{3,20}", value.strip()):
            return value.strip().lower()
    return "white"


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+)")


def _check_path(path: str, windows: bool | None = None) -> str:
    """Validate a file path the renderer hands to FFmpeg (a temp file it made
    or a file under STATIC_ROOT): it must be absolute and contain no control
    characters (a newline would end the filtergraph option). Windows paths
    (C:\\..., \\\\server\\share\\...) and POSIX paths are both accepted."""
    if windows is None:
        windows = os.name == "nt"
    if not isinstance(path, str) or not path or _CONTROL_CHARS.search(path):
        raise RenderError("Internal render path is empty or contains control characters")
    absolute = _WINDOWS_ABSOLUTE.match(path) if windows else path.startswith("/")
    if not absolute:
        raise RenderError(f"Internal render path must be absolute: {path!r}")
    return path


def _ff_escape(value: str, specials: str) -> str:
    return "".join("\\" + ch if ch in specials or ch == "\\" else ch for ch in value)


def _escape_path(path: str, windows: bool | None = None) -> str:
    """Path as a filter option value inside -filter_complex (drawtext textfile /
    fontfile). FFmpeg unescapes twice: the option value (\\ ' :) and then the
    filtergraph (\\ ' [ ] , ;), so both levels are applied, value level first.
    On Windows the separators become "/" (FFmpeg accepts them), so only the
    drive colon needs escaping: C:\\Temp\\a.txt -> C\\\\:/Temp/a.txt."""
    if windows is None:
        windows = os.name == "nt"
    _check_path(path, windows)
    if windows:
        path = path.replace("\\", "/")
    return _ff_escape(_ff_escape(path, "':"), "'[],;")


def _input_path(path: str, windows: bool | None = None) -> str:
    """Path passed as its own argv item (-i): validated, never escaped —
    FFmpeg reads it verbatim, so escaping would corrupt it."""
    return _check_path(path, windows)


# ---------------------------------------------------------------- command

def _edited_size(info: dict, s: RenderSettings) -> tuple[int, int]:
    """Frame size after crop / zoom / rotation (zoom keeps the size)."""
    w, h = info.get("width") or 720, info.get("height") or 1280
    if s.crop:
        w, h = w * s.crop[2], h * s.crop[3]
    if s.rotation and abs((s.rotation % 180) - 90) < 0.01:
        w, h = h, w
    return int(w), int(h)


@dataclass
class RenderPlan:
    command: list[str]
    duration: float
    expects_audio: bool
    applied: list[str]
    skipped: list[str]


def build_plan(settings: RenderSettings, source: Path, output: Path, workdir: Path) -> RenderPlan:
    info = probe(source)
    if info is None or not info["has_video"]:
        raise RenderError("The uploaded file is not a readable video")
    applied: list[str] = []
    skipped = list(settings.skipped)
    src_duration = info["duration"] or 0.0

    start = settings.trim_start or 0.0
    end = settings.trim_end
    if src_duration:
        if start >= src_duration:
            skipped.append(f"trim.start {start:g}s is past the end of the video ({src_duration:.2f}s)")
            start = 0.0
        if end is not None and end > src_duration:
            end = src_duration
    if end is None:
        end = src_duration or None
    clip_len = (end - start) if end is not None else None
    speed = settings.speed or 1.0
    duration = (clip_len / speed) if clip_len else None

    inputs = ["-i", str(source)]
    audio_input = original_input = None
    if settings.audio_url and not duration:
        raise RenderError("Could not read the video duration needed to fit the selected audio")
    if settings.audio_url:
        apath = media_service._local_path_from_url(settings.audio_url)
        if apath is None or not apath.is_file():
            raise RenderError("The selected audio file is missing on the server")
        ainfo = probe(apath)
        if ainfo is None or not ainfo["has_audio"]:
            raise RenderError("The selected audio file has no readable audio stream")
        audio_input = len(inputs) // 2
        inputs += ["-i", str(apath)]
    if settings.remix_layout:
        opath = media_service._local_path_from_url(settings.remix_original_url)
        oinfo = probe(opath) if opath is not None and opath.is_file() else None
        if oinfo is None or not oinfo["has_video"]:
            skipped.append("remix layout: the original reel's video file is missing")
        else:
            original_input = len(inputs) // 2
            inputs += ["-i", str(opath)]

    graph: list[str] = []
    v = ["setpts=PTS-STARTPTS"]
    if start or settings.trim_end is not None:
        v.insert(0, f"trim=start={start:.3f}" + (f":end={end:.3f}" if end is not None else ""))
        applied.append(f"trim {start:g}-{end:g}s" if end is not None else f"trim from {start:g}s")
    chains, labels = frame_edit_filters(settings.crop, settings.zoom, settings.position, settings.rotation)
    v.extend(chains)
    applied.extend(labels)
    for name, intensity in settings.filters:
        chain = _filter_chain(name, intensity)
        if chain is None and name in EFFECT_NAMES:
            chain = _effect_chain(name, intensity)   # e.g. "grain" sent under filters
        if chain is None:
            # Never publish without a filter the user picked (it used to be
            # skipped and the reel went out unfiltered with a warning).
            raise RenderError(f"filter '{name}' is not supported by the server renderer (see GET /api/filters)")
        elif chain:
            v.append(chain)
            applied.append(f"filter {name}")
        else:
            applied.append(f"filter {name} (no-op)")
    for name, value in settings.effects:
        chain = _effect_chain(name, value)
        if chain is None:
            skipped.append(f"effect '{name}' is not supported by the server renderer")
        elif chain:
            v.append(chain)
            applied.append(f"effect {name}")
    if settings.speed:
        v.append(f"setpts=PTS/{speed:.4f}")
        applied.append(f"speed x{speed:g}")

    if settings.texts:
        font_src = find_font()
        if font_src is None:
            skipped.append("texts: no font file on the server (set RENDER_FONT_FILE)")
        else:
            # Copy the font next to the text files (short path, same folder);
            # every path in the graph goes through _escape_path either way.
            font = str(workdir / ("font" + Path(font_src).suffix.lower()))
            shutil.copyfile(font_src, font)
            for n, item in enumerate(settings.texts):
                tfile = workdir / f"text{n}.txt"
                tfile.write_text(str(item["text"]), encoding="utf-8")
                fx = _num(item.get("x", 0.5), "text.x", skipped, low=0, high=1)
                fy = _num(item.get("y", 0.5), "text.y", skipped, low=0, high=1)
                fx = 0.5 if fx is None else fx
                fy = 0.5 if fy is None else fy
                raw_size = _num(item.get("size", item.get("fontSize")), "text.size", skipped, low=0, high=500)
                size = (f"h*{raw_size:.4f}" if raw_size and raw_size < 1 else
                        f"{raw_size:.0f}" if raw_size else "h*0.06")
                opts = [f"textfile={_escape_path(str(tfile))}", f"fontfile={_escape_path(font)}",
                        "expansion=none", f"fontsize={size}", f"fontcolor={_ff_color(item.get('color'))}",
                        f"x=w*{fx:.4f}-text_w/2", f"y=h*{fy:.4f}-text_h/2"]
                background = item.get("background") or item.get("backgroundColor") or item.get("background_color")
                if item.get("bold"):
                    opts += ["borderw=2", f"bordercolor={_ff_color(item.get('color'))}"]
                elif not background:
                    # thin dark outline keeps text readable on the video; with a
                    # background box it would only darken the box around each glyph
                    opts += ["borderw=1", "bordercolor=black@0.6"]
                if background:
                    opacity = _num(item.get("background_opacity", item.get("backgroundOpacity")),
                                   f"texts[{n}].background_opacity", skipped, low=0, high=1)
                    opacity = 1.0 if opacity is None else opacity
                    opts += ["box=1", f"boxcolor={_ff_color(background)}@{opacity:.2f}", "boxborderw=12"]
                enable = _timing(item, f"texts[{n}]", skipped)
                if enable:
                    opts.append(f"enable='{enable}'")
                v.append("drawtext=" + ":".join(opts))
            applied.append(f"{len(settings.texts)} text layer(s)")

    # Stickers (emoji / images) are overlays on the edited picture, before a
    # remix layout puts it next to the original.
    out_w, out_h = _edited_size(info, settings)
    overlay_inputs = []
    for n, item in enumerate(settings.overlays):
        size = _num(item.get("size", item.get("scale")), f"stickers[{n}].size", skipped, low=0.01, high=3)
        size = 0.18 if size is None else (size * 0.18 if "size" not in item else size)
        png = workdir / f"sticker{n}.png"
        if _sticker_png(item, out_w * min(size, 1.0), png, skipped, f"stickers[{n}]"):
            overlay_inputs.append((item, png))
    if overlay_inputs:
        graph.append(f"[0:v]{','.join(v)}[base0]")
        label = "[base0]"
        for n, (item, png) in enumerate(overlay_inputs):
            idx = len(inputs) // 2
            inputs += ["-i", _input_path(str(png))]
            fx = _num(item.get("x", 0.5), "sticker.x", skipped, low=0, high=1)
            fy = _num(item.get("y", 0.5), "sticker.y", skipped, low=0, high=1)
            fx = 0.5 if fx is None else fx
            fy = 0.5 if fy is None else fy
            enable = _timing(item, f"stickers[{n}]", skipped)
            graph.append(f"{label}[{idx}:v]overlay=x=W*{fx:.4f}-w/2:y=H*{fy:.4f}-h/2:eof_action=repeat"
                         + (f":enable='{enable}'" if enable else "") + f"[base{n + 1}]")
            label = f"[base{n + 1}]"
        graph.append(f"{label}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p[main]")
        applied.append(f"{len(overlay_inputs)} sticker(s)")
    else:
        v.append("scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p")
        graph.append(f"[0:v]{','.join(v)}[main]")
    vout = "[main]"

    if original_input is not None:
        W, H = REMIX_CANVAS
        ost = settings.remix_original_start
        fit = lambda w, h: f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
        layout = settings.remix_layout
        if layout == "top_bottom":
            graph.append(f"[{original_input}:v]trim=start={ost:.3f},setpts=PTS-STARTPTS,{fit(W, H // 2)},"
                         f"tpad=stop_mode=clone:stop_duration=3600[orig]")
            graph.append(f"[main]{fit(W, H // 2)}[me]")
            graph.append("[orig][me]vstack=inputs=2:shortest=1,format=yuv420p[vout]")
        elif layout == "pip":
            graph.append(f"[{original_input}:v]trim=start={ost:.3f},setpts=PTS-STARTPTS,{fit(W, H)},"
                         f"tpad=stop_mode=clone:stop_duration=3600[orig]")
            graph.append(f"[main]scale={W // 3}:-2,setsar=1[me]")
            graph.append("[orig][me]overlay=x=W-w-32:y=H-h-32:shortest=1,format=yuv420p[vout]")
        else:  # sequence: the original's segment, then the remix
            seg = min(duration or 3.0, 5.0)
            graph.append(f"[{original_input}:v]trim=start={ost:.3f}:duration={seg:.3f},setpts=PTS-STARTPTS,"
                         f"{fit(W, H)},fps=30[orig]")
            graph.append(f"[main]{fit(W, H)},fps=30[me]")
            graph.append("[orig][me]concat=n=2:v=1:a=0,format=yuv420p[vout]")
            duration = (duration or 0) + seg
        vout = "[vout]"
        applied.append(f"remix layout {layout}")

    # ---- audio
    a_parts = []
    keep_original = info["has_audio"] and settings.original_volume > 0
    if keep_original:
        chain = ["asetpts=PTS-STARTPTS"]
        if start or settings.trim_end is not None:
            chain.insert(0, f"atrim=start={start:.3f}" + (f":end={end:.3f}" if end is not None else ""))
        if settings.speed:
            chain += _atempo_chain(speed)
        if settings.original_volume != 1.0:
            chain.append(f"volume={settings.original_volume:.3f}")
            applied.append(f"original audio volume {settings.original_volume:g}")
        if settings.remix_layout == "sequence" and original_input is not None:
            seg = min((clip_len or 3.0) / speed, 5.0)
            chain.append(f"adelay={int(seg * 1000)}:all=1")
        graph.append(f"[0:a]{','.join(chain)}[orig_a]")
        a_parts.append("[orig_a]")
    elif info["has_audio"]:
        applied.append("original audio muted")
    if audio_input is not None:
        chain = [f"atrim=start={settings.audio_start:.3f}", "asetpts=PTS-STARTPTS"]
        if settings.audio_volume != 1.0:
            chain.append(f"volume={settings.audio_volume:.3f}")
        chain.append("apad")
        if duration:
            chain.append(f"atrim=end={duration:.3f}")
        graph.append(f"[{audio_input}:a]{','.join(chain)}[sel_a]")
        a_parts.append("[sel_a]")
        applied.append(f"audio {settings.audio_source or 'track'} #{settings.audio_id}"
                       f" from {settings.audio_start:g}s" + (f" at volume {settings.audio_volume:g}"
                                                             if settings.audio_volume != 1.0 else ""))
    aout = None
    if len(a_parts) == 2:
        graph.append(f"{a_parts[0]}apad{'' if not duration else f',atrim=end={duration:.3f}'}[orig_p];"
                     f"[orig_p]{a_parts[1]}amix=inputs=2:duration=first:normalize=0[aout]")
        aout = "[aout]"
        applied.append("mixed original audio with the selected audio")
    elif a_parts:
        aout = a_parts[0]

    cmd = ["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", ";".join(graph), "-map", vout]
    if aout:
        cmd += ["-map", aout, "-c:a", "aac", "-b:a", "128k", "-ar", "44100"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-preset", RENDER_PRESET, "-crf", RENDER_CRF, "-pix_fmt", "yuv420p",
            "-movflags", "+faststart"]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd.append(str(output))
    return RenderPlan(command=cmd, duration=duration or 0.0, expects_audio=aout is not None,
                      applied=applied, skipped=skipped)


def run_plan(plan: RenderPlan, output: Path) -> dict:
    """Run FFmpeg and check the result with ffprobe. RenderError on failure."""
    try:
        result = subprocess.run(plan.command, capture_output=True, timeout=RENDER_TIMEOUT_SECONDS)
    except FileNotFoundError:
        raise RenderError("FFmpeg is not installed on the server")
    except subprocess.TimeoutExpired:
        output.unlink(missing_ok=True)
        raise RenderError(f"Rendering took longer than {RENDER_TIMEOUT_SECONDS}s")
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="ignore").strip()
        logger.error("FFmpeg render failed (exit %s): %s\ncommand: %s", result.returncode,
                     stderr[-2000:], " ".join(plan.command))
        output.unlink(missing_ok=True)
        last = stderr.splitlines()[-1] if stderr else f"exit code {result.returncode}"
        raise RenderError(f"FFmpeg failed: {last[:300]}")
    info = probe(output)
    problem = None
    if info is None or not info["has_video"]:
        problem = "output has no video stream"
    elif plan.expects_audio and not info["has_audio"]:
        problem = "output has no audio stream"
    elif plan.duration and info["duration"] and abs(info["duration"] - plan.duration) > max(DURATION_TOLERANCE, plan.duration * 0.05):
        problem = f"output is {info['duration']:.2f}s, expected {plan.duration:.2f}s"
    if problem:
        logger.error("Rendered file failed validation: %s (command: %s)", problem, " ".join(plan.command))
        output.unlink(missing_ok=True)
        raise RenderError(f"Rendered video is invalid: {problem}")
    return info


def fingerprint(settings: RenderSettings, source_url: str) -> str:
    payload = json.dumps({"source": source_url, "settings": settings.describe(), "texts": settings.texts,
                          "audio_url": settings.audio_url, "orig": settings.remix_original_url},
                         sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def render_file(settings: RenderSettings, source_url: str, folder: str) -> dict:
    """Render `source_url` with `settings` into /static/<folder>/r_<uuid>.mp4.
    Returns the render result (video_url, probe, applied, skipped)."""
    source = media_service._local_path_from_url(source_url)
    if source is None or not source.is_file():
        raise RenderError("The original upload is missing on the server")
    target_dir = media_service.STATIC_ROOT / folder
    target_dir.mkdir(parents=True, exist_ok=True)
    output = target_dir / f"r_{uuid.uuid4().hex}.mp4"
    with tempfile.TemporaryDirectory(prefix="render_") as work:
        plan = build_plan(settings, source, output, Path(work))
        info = run_plan(plan, output)
    for item in plan.skipped:
        logger.warning("render of %s: skipped %s", source_url, item)
    return {
        "video_url": media_service._public_url(f"{folder}/{output.name}"),
        "duration_seconds": info["duration"], "width": info["width"], "height": info["height"],
        "has_audio": info["has_audio"], "applied": plan.applied, "skipped": plan.skipped,
        "ignored": settings.ignored, "settings": settings.describe(),
    }


# ---------------------------------------------------------------- records

def _kind(row) -> str:
    return "reel" if isinstance(row, models.Reel) else "video"


def _folder(row) -> str:
    return "reels" if isinstance(row, models.Reel) else "videos"


def last_render_job(db: Session, kind: str, row_id: int):
    jobs = (db.query(models.MediaProcessingJob)
            .filter_by(target_type=kind, target_id=row_id)
            .order_by(models.MediaProcessingJob.id.desc()).limit(20).all())
    for job in jobs:
        if job.kind == "render" or (isinstance(job.result, dict) and job.result.get("render")):
            return job
    return None


def original_source(db: Session, row) -> str | None:
    """The untouched upload a render starts from: kept on the last render
    job, else the current file (never rendered yet)."""
    if not row.id:
        return row.video_url
    jobs = (db.query(models.MediaProcessingJob)
            .filter_by(target_type=_kind(row), target_id=row.id, status="completed")
            .order_by(models.MediaProcessingJob.id.desc()).limit(20).all())
    for job in jobs:
        result = job.result if isinstance(job.result, dict) else {}
        if not (job.kind == "render" or result.get("render")) or not job.source_url:
            continue
        # Only while the file being played is still that render's output (or
        # the original itself): a replaced upload is the new original.
        if row.video_url in (result.get("video_url"), job.source_url):
            path = media_service._local_path_from_url(job.source_url)
            if path is not None and path.is_file():
                return job.source_url
        break
    return row.video_url


def _swap_file(row, new_url: str, original_url: str) -> None:
    old = row.video_url
    row.video_url = new_url
    if old and old not in (new_url, original_url) and Path(str(old)).name.startswith("r_"):
        media_service.delete_media_file(old)  # previous render, not the upload


def apply_to_row(db: Session, row, *, source_url: str | None = None, regenerate_thumbnail: bool = False,
                 force: bool = False) -> dict | None:
    """Render this row's saved settings into its playable file. Returns the
    render result (None when nothing needs rendering). Raises RenderError."""
    if not enabled():
        return None
    kind = _kind(row)
    source_url = source_url or original_source(db, row)
    if not source_url:
        return None
    settings = collect_settings(db, kind, row)
    if not settings.needs_render():
        if settings.skipped:
            logger.warning("render of %s %s: nothing renderable; skipped %s", kind, row.id, settings.skipped)
        if row.video_url != source_url and Path(str(row.video_url or "")).name.startswith("r_"):
            # Edits were removed: play the original upload again.
            _swap_file(row, source_url, source_url)
            return {"render": True, "video_url": source_url, "restored_original": True,
                    "applied": [], "skipped": settings.skipped, "fingerprint": None}
        return None
    if not ffmpeg_available():
        raise RenderError("FFmpeg is not installed on the server")
    source_path = media_service._local_path_from_url(source_url)
    if source_path is None or not source_path.is_file() or probe(source_path) is None:
        # Same leniency as before for files ffprobe can't read (the upload
        # itself was accepted without metadata): keep it, don't render.
        logger.warning("render of %s %s skipped: %s is missing or not a readable video", kind, row.id, source_url)
        return None
    fp = fingerprint(settings, source_url)
    previous = last_render_job(db, kind, row.id) if row.id else None
    if (not force and previous is not None and previous.status == "completed"
            and (previous.result or {}).get("fingerprint") == fp and row.video_url == (previous.result or {}).get("video_url")):
        return {**previous.result, "unchanged": True}
    result = render_file(settings, source_url, _folder(row))
    _swap_file(row, result["video_url"], source_url)
    if result.get("duration_seconds"):
        row.duration_seconds = result["duration_seconds"]
    if kind == "video" and result.get("width"):
        row.width, row.height = result["width"], result["height"]
        row.aspect_ratio = f"{row.width}:{row.height}"
        row.orientation = "horizontal" if row.width > row.height else "vertical"
        path = media_service._local_path_from_url(result["video_url"])
        if path is not None and path.is_file():
            row.file_size = path.stat().st_size
    if regenerate_thumbnail:
        thumb = media_service.generate_video_thumbnail(
            result["video_url"], subfolder="thumbnails" if kind == "reel" else "video_thumbnails")
        if thumb:
            old_thumb = row.thumbnail_url
            row.thumbnail_url = thumb
            if old_thumb and old_thumb != thumb:
                media_service.delete_media_file(old_thumb)  # the auto frame of the raw upload
    return {**result, "render": True, "fingerprint": fp}


def record_job(db: Session, row, *, source_url: str, status: str, result: dict | None = None,
               error: str | None = None) -> models.MediaProcessingJob:
    """Keep the render on the existing job table (no new table): it holds the
    original upload (source_url) and what was applied / skipped."""
    from datetime import datetime, timezone

    job = models.MediaProcessingJob(
        upload_id=str(uuid.uuid4()), user_id=row.user_id, target_type=_kind(row), target_id=row.id,
        kind="render", source_url=source_url, status=status, progress=100 if status == "completed" else 0,
        attempts=1, result=result, error=(error or None) and error[:500],
        completed_at=datetime.now(timezone.utc) if status in ("completed", "failed") else None,
    )
    db.add(job)
    return job


def render_now(db: Session, row, *, regenerate_thumbnail: bool = False, mark_failed: bool = False) -> dict | None:
    """Synchronous render + job record, used by the edit / publish paths.
    On failure the job is stored as failed (with the FFmpeg reason), the row
    keeps playing its previous file, and RenderError is re-raised.
    mark_failed=True also sets upload_status FAILED (unpublished uploads)."""
    source = original_source(db, row)
    try:
        result = apply_to_row(db, row, source_url=source, regenerate_thumbnail=regenerate_thumbnail)
    except RenderError as exc:
        db.rollback()
        record_job(db, row, source_url=source or row.video_url or "", status="failed", error=str(exc))
        if mark_failed:
            row.upload_status = "FAILED"
        db.commit()
        raise
    if result is not None and not result.get("unchanged"):
        record_job(db, row, source_url=source, status="completed", result=result)
    db.commit()
    return result


def refresh_after_edit(db: Session, row, request=None) -> dict | None:
    """Re-render a finished upload after its editor settings or audio
    changed. Uploads still in the lifecycle are rendered when published.
    Async when the request asks for it (Prefer: respond-async)."""
    status = (row.upload_status or "").upper()
    if status not in ("PUBLISHED", "READY") or not row.video_url:
        return None
    if status == "READY":
        return None  # rendered by POST .../publish with the final settings
    from app.services import media_jobs

    if request is not None and media_jobs.wants_async(request):
        job = media_jobs.enqueue(db, user_id=row.user_id, target_type=_kind(row), target_id=row.id,
                                 kind="render", source_url=original_source(db, row))
        return {"render": "queued", "upload_id": job.upload_id}
    try:
        result = render_now(db, row)
    except RenderError as exc:
        from fastapi import HTTPException

        # The new settings are saved; the published file is unchanged.
        raise HTTPException(status_code=422, detail=f"Saved, but the video could not be rendered: {exc}")
    if result is None:
        return None
    return {"render": "unchanged" if result.get("unchanged") else "completed",
            "video_url": row.video_url, "applied": result.get("applied", []),
            "skipped": result.get("skipped", []), "ignored": result.get("ignored", [])}


def environment_report() -> dict:
    """What the renderer can do on this server (startup log / diagnostics).
    Never contains secrets."""
    report = {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe"),
              "enabled": enabled(), "text_font": find_font(), "emoji_font": find_emoji_font(),
              "emoji_font_ok": False, "problems": []}
    if not (report["ffmpeg"] and report["ffprobe"]):
        report["problems"].append("FFmpeg/FFprobe not installed: uploads with edits fail with 422 "
                                  "(sudo apt-get install -y ffmpeg)")
    if report["text_font"] is None:
        report["problems"].append("No text font: texts / text stickers are skipped "
                                  "(Linux: sudo apt-get install -y fonts-dejavu-core; Windows: "
                                  "RENDER_FONT_FILE=C:\\Windows\\Fonts\\arial.ttf)")
    configured = os.getenv("RENDER_EMOJI_FONT")
    if configured and not Path(configured).is_file():
        report["problems"].append(f"RENDER_EMOJI_FONT={configured} does not exist")
    if report["emoji_font"] is None:
        report["problems"].append("No colour emoji font: emoji stickers are skipped "
                                  "(Linux: sudo apt-get install -y fonts-noto-color-emoji, "
                                  "RENDER_EMOJI_FONT=/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf; "
                                  "Windows: RENDER_EMOJI_FONT=C:\\Windows\\Fonts\\seguiemj.ttf)")
    else:
        with tempfile.TemporaryDirectory() as work:
            probe_png = Path(work) / "emoji.png"
            notes: list[str] = []
            ok = _sticker_png({"kind": "emoji", "value": "\U0001F525"}, 64, probe_png, notes, "emoji check")
            if ok:
                from PIL import Image

                with Image.open(probe_png) as img:
                    colours = img.convert("RGB").getcolors(4096) or []
                ok = len(colours) > 8  # a real colour glyph, not a monochrome box
            report["emoji_font_ok"] = bool(ok)
            if not ok:
                report["problems"].append(f"Emoji font {report['emoji_font']} can't draw colour emoji "
                                          f"({'; '.join(notes) or 'monochrome / missing glyph'}); use Noto Color Emoji")
    return report


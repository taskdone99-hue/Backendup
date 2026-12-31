"""Server-side rendering of editor settings into the published video.

Before this module existed every editor setting was metadata only: trim,
crop, zoom, rotation, filters, effects, text, playback speed, the selected
sound and the remix speed / filter were stored on the reel / video (editor_state and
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
  editor_state.videos / overlays            -> the mobile editor's payload (see "mobile editor payload" below)
  Video.filter_id / playback_speed / audio_start_seconds / audio_id
  Reel.audio_id / audio_start_seconds / remix_speed / remix_filter / remix_seconds
  (remix layouts were removed: a remix is the remixer's own clip with the chosen sound; the
  original reel is not composed into the picture. Reel.remix_layout on older rows is ignored.)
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


# the mobile editor's payload, see "mobile editor payload" below
REEL_CANVAS = (1080, 1920)
LONG_VIDEO_CANVAS = (1920, 1080)
PREVIEW_FRAME_W = 360.0          # dp: the app's paddings / corner radii are for a frame about this wide
MAX_LAYERS = 100
_CLIP_KEYS = ("trimStart", "trimEnd", "angle", "panX", "panY")      # only the mobile editor uses these names
_CLIP_FALLBACK_KEYS = _CLIP_KEYS + ("rotation", "zoom", "photo", "crop", "flipX", "flipY", "speed", "playbackSpeed",
                                    "filter", "filterId")

# editor_state keys the renderer reads (anything else is reported under
# "ignored" so a contract mismatch with the app is visible, not silent).
KNOWN_STATE_KEYS = {
    "trim", "crop", "zoom", "position", "rotation", "filters", "filter", "filter_id", "effects", "texts", "stickers",
    "playback_speed", "audio", "client_rendered",
    "videos", "overlays", "layers", "items", "meta", "voice", *_CLIP_FALLBACK_KEYS,   # the mobile editor's names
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
             "stream=codec_type,width,height:stream_side_data=rotation:stream_tags=rotate:format=duration",
             "-of", "json", str(path)],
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
    if video:
        # Phones store a portrait video as a landscape one plus a rotation
        # flag. FFmpeg applies the flag when it decodes, so the size every
        # filter works on is the turned one.
        turn = next((d.get("rotation") for d in video.get("side_data_list") or [] if d.get("rotation") is not None),
                    (video.get("tags") or {}).get("rotate"))
        try:
            if round(float(turn or 0)) % 180:
                video["width"], video["height"] = video.get("height"), video.get("width")
        except (TypeError, ValueError):
            pass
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
    audio_delay: float = 0.0                       # voice-over that starts later than the video
    client_rendered: bool = False
    # mobile editor payload (editor_state.videos / overlays), see parse_mobile_clips
    mobile: list[dict] | None = None
    layers: list[dict] = field(default_factory=list)
    joined_clips: list[dict] = field(default_factory=list)
    canvas: tuple[int, int] = REEL_CANVAS
    skipped: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)   # editor_state keys the renderer doesn't use

    def visual_edits(self) -> bool:
        return bool(
            self.mobile or self.trim_start or self.trim_end is not None or self.crop or (self.zoom and self.zoom > 1)
            or self.rotation or self.filters or self.effects or self.texts or self.overlays
            or (self.speed and self.speed != 1)
        )

    def needs_render(self) -> bool:
        if self.client_rendered:
            return False
        return (
            self.visual_edits() or self.audio_url is not None or self.original_volume != 1.0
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
            **({"canvas": list(self.canvas), "videos": self.mobile, "layers": [l["item"] for l in self.layers],
                "audio_delay": self.audio_delay, "clips": self.joined_clips} if self.mobile else {}),
            "original_muted": self.original_volume == 0,
            "audio": ({"audio_id": self.audio_id, "audio_source": self.audio_source,
                       "start_seconds": self.audio_start, "volume": self.audio_volume}
                      if self.audio_url else None),
            "original_volume": self.original_volume,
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
    if is_mobile_state(state):
        parse_mobile_clips(state, errors)
        return errors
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
    for clip in [*(state.get("videos") if isinstance(state.get("videos"), list) else []), state]:
        if isinstance(clip, dict):
            names += [name for name, _ in _filter_items(_first(clip, "filter", "filterId", "filter_id"), [])]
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


# ---------------------------------------------------------------- mobile editor payload
#
# The app's editor (VideoEditor.js / EditorOverlays.jsx) saves
#   editor_state.videos[]        one entry per clip, in play order:
#       trimStart, trimEnd (s), rotation (0/90/180/270), angle (free degrees), zoom, panX, panY,
#       filter (id from GET /api/filters, "original" = none); photo {x, y, z, r} on photo clips
#   editor_state.overlays.items[]  {kind: "text" | "caption" | "sticker", text, x, y, scale, rotation,
#       color, font, effect, bg, align, start, end}   (also read from meta.overlays / overlays / items / layers)
#   editor_state.overlays.voice    {start, muteOriginal}
# and is drawn in this fixed order: 1 trim, 2 fit + rotate, 3 zoom, 4 position, 5 filter, 6 text + stickers.
# The numbers below are the app's own (getStageGeometry, itemTextStyle, itemBoxStyle, effectShadow), so the
# published file shows what the preview showed.



def _first(item: dict, *names):
    return next((item[n] for n in names if item.get(n) is not None), None)


def _overlay_items(state: dict) -> list[dict] | None:
    """The editor's text / sticker layers, from the first place that has them
    (never two, so nothing is drawn twice). None: not in the mobile format."""
    meta = state.get("meta") if isinstance(state.get("meta"), dict) else {}
    for holder in (state, meta):
        for key in ("overlays", "layers", "items"):
            value = holder.get(key)
            if isinstance(value, dict):
                value = value.get("items")
            if isinstance(value, list) and value:
                return [i for i in value if isinstance(i, dict)]
    return None


def is_mobile_state(state) -> bool:
    if not isinstance(state, dict):
        return False
    videos = state.get("videos")
    return bool(isinstance(videos, list) and any(isinstance(v, dict) for v in videos)) \
        or any(state.get(k) is not None for k in _CLIP_KEYS) or _overlay_items(state) is not None


def _overlay_voice(state: dict) -> dict:
    meta = state.get("meta") if isinstance(state.get("meta"), dict) else {}
    for holder in (state, meta):
        overlays = holder.get("overlays")
        if isinstance(overlays, dict) and isinstance(overlays.get("voice"), dict):
            return overlays["voice"]
        if isinstance(holder.get("voice"), dict):
            return holder["voice"]
    return {}


def parse_mobile_clips(state: dict, errors: list[str]) -> list[dict]:
    """editor_state.videos -> [{start, end, rotation, angle, zoom, pan, filter, speed, crop, flip, photo, volume}]."""
    raw = [v for v in state.get("videos") or [] if isinstance(v, dict)]
    if len(raw) <= 1:
        # one clip: values the app left at the top level belong to it too
        top = {k: state[k] for k in _CLIP_FALLBACK_KEYS if state.get(k) is not None}
        raw = [{**top, **{k: v for k, v in (raw[0] if raw else {}).items() if v is not None}}]
        trim = state.get("trim")
        if isinstance(trim, dict) and raw[0].get("trimStart") is None and raw[0].get("trimEnd") is None:
            raw[0].update(trimStart=trim.get("start"), trimEnd=trim.get("end"))
    clips = []
    for i, item in enumerate(raw):
        at = f"videos[{i}]."
        start = _num(item.get("trimStart"), at + "trimStart", errors, low=0) or 0.0
        end = _num(item.get("trimEnd"), at + "trimEnd", errors, low=0)
        if end == 0 and not start:
            end = None                         # the app hadn't read the duration yet: not trimmed
        if end is not None and end <= start:
            errors.append(f"{at}trimEnd ({end:g}) must be after trimStart ({start:g})")
            end = None
        rotation = _num(item.get("rotation"), at + "rotation", errors, low=-3600, high=3600) or 0.0
        angle = _num(item.get("angle"), at + "angle", errors, low=-3600, high=3600) or 0.0
        zoom = _num(item.get("zoom"), at + "zoom", errors, low=0.05, high=10)
        pan = tuple(_num(item.get(k), at + k, errors, low=-5, high=5) or 0.0 for k in ("panX", "panY"))
        speed = _num(_first(item, "speed", "playbackSpeed", "playback_speed"), at + "speed", errors,
                     low=MIN_SPEED, high=MAX_SPEED)
        crop = parse_frame_edits({"crop": item["crop"]}, at, errors)[0] if isinstance(item.get("crop"), dict) else None
        flip = str(item.get("flip") or "").lower()
        photo = None
        if isinstance(item.get("photo"), dict) and (item.get("isImage") or item["photo"]):
            p = item["photo"]
            photo = {"x": _num(p.get("x"), at + "photo.x", errors) or 0.0, "y": _num(p.get("y"), at + "photo.y", errors) or 0.0,
                     "z": _num(p.get("z"), at + "photo.z", errors, low=0.05, high=20) or 1.0,
                     "r": _num(p.get("r"), at + "photo.r", errors) or 0.0}
        filters = _filter_items(_first(item, "filter", "filterId", "filter_id"), errors)
        entry = editor_filters.lookup(filters[0][0]) if filters else None
        if entry is not None and not entry.ffmpeg_filter:
            filters = []                       # "original" / Natural / Raw: nothing to draw
        volume = _num(item.get("volume"), at + "volume", errors, low=0, high=2)
        clips.append({
            "start": start, "end": end, "duration": _num(item.get("originalDuration"), "", []),
            # exactly the app's normRotation(): nearest quarter turn, the rest is `angle`
            "rotation": (math.floor(rotation / 90 + 0.5) * 90) % 360, "angle": angle, "zoom": zoom, "pan": pan,
            "crop": crop, "flip_x": bool(_first(item, "flipX", "flipHorizontal", "mirrored")) or flip in ("horizontal", "x", "both"),
            "flip_y": bool(_first(item, "flipY", "flipVertical")) or flip in ("vertical", "y", "both"),
            "filter": filters[0] if filters else None, "speed": speed if speed and speed != 1 else None, "photo": photo,
            "volume": 0.0 if item.get("muted") is True or item.get("mute") is True else (1.0 if volume is None else volume),
        })
    return clips


def parse_overlay_layers(state: dict, skipped: list[str]) -> list[dict]:
    layers = []
    for i, item in enumerate((_overlay_items(state) or [])[:MAX_LAYERS]):
        kind = str(item.get("kind") or item.get("type") or "text").lower()
        text = _first(item, "text", "value", "emoji")
        if not isinstance(text, str) or not text.strip():
            if kind not in ("text", "caption"):   # an image sticker: handled by _stickers
                layers.append({"kind": "image", "item": item, "label": f"overlays[{i}]"})
            else:
                skipped.append(f"overlays[{i}]: no text")
            continue
        label = f"overlays[{i}]"
        num = lambda key, default, low=None, high=None: (  # noqa: E731
            lambda v: default if v is None else v)(_num(item.get(key), f"{label}.{key}", skipped, low=low, high=high))
        layers.append({
            "kind": "emoji" if kind in ("sticker", "emoji") else kind, "text": text, "label": label, "item": item,
            "x": num("x", 0.5), "y": num("y", 0.5), "scale": num("scale", 1.0, 0.05, 20), "rotation": num("rotation", 0.0),
            "opacity": num("opacity", 1.0, 0, 1), "start": num("start", 0.0, 0), "end": _num(item.get("end"), f"{label}.end", skipped, low=0),
        })
    return layers


# ---- fonts (EditorOverlays.jsx FONTS): the closest font installed on this server

_FONT_FILES = {
    "modern": ("Roboto-Regular.ttf", "Roboto[wdth,wght].ttf", "LiberationSans-Regular.ttf", "arial.ttf", "DejaVuSans.ttf"),
    "modernBold": ("Roboto-Bold.ttf", "Roboto[wdth,wght].ttf", "LiberationSans-Bold.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"),
    "classic": ("NotoSerif-Bold.ttf", "NotoSerif[wdth,wght].ttf", "Gelasio-Bold.ttf", "georgiab.ttf", "LiberationSerif-Bold.ttf", "DejaVuSerif-Bold.ttf"),
    "classicLight": ("NotoSerif-Regular.ttf", "NotoSerif[wdth,wght].ttf", "Gelasio-Regular.ttf", "georgia.ttf", "LiberationSerif-Regular.ttf", "DejaVuSerif.ttf"),
    "signature": ("DancingScript-Regular.ttf", "DancingScript[wght].ttf", "GreatVibes-Regular.ttf", "segoesc.ttf", "LiberationSerif-Italic.ttf", "DejaVuSans-Oblique.ttf"),
    "editor": ("CutiveMono-Regular.ttf", "RobotoMono-Regular.ttf", "LiberationMono-Regular.ttf", "cour.ttf", "DejaVuSansMono.ttf"),
    "poster": ("NotoSerif-Black.ttf", "NotoSerif[wdth,wght].ttf", "georgiab.ttf", "LiberationSerif-Bold.ttf", "DejaVuSerif-Bold.ttf"),
    "bubble": ("Roboto-Medium.ttf", "Roboto[wdth,wght].ttf", "LiberationSans-Bold.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"),
}
_FONT_WEIGHTS = {"modern": 400, "modernBold": 700, "classic": 700, "classicLight": 400, "signature": 400, "editor": 400,
                 "poster": 900, "bubble": 800}
_font_index: dict[str, str] | None = None


def _installed_fonts() -> dict[str, str]:
    """{file name in lower case: path}; RENDER_FONTS_DIR first. Scanned once."""
    global _font_index
    if _font_index is None:
        found: dict[str, str] = {}
        extra = os.getenv("RENDER_FONTS_DIR")
        dirs = ([Path(extra)] if extra else []) + [Path("/usr/share/fonts"), Path("/usr/local/share/fonts")] + _windows_font_dirs()
        for folder in dirs:
            if folder.is_dir():
                for path in folder.rglob("*"):
                    if path.suffix.lower() in (".ttf", ".otf", ".ttc"):
                        found.setdefault(path.name.lower(), str(path))
        _font_index = found
    return _font_index


def _overlay_font(font_id: str, size: int):
    from PIL import ImageFont

    fonts = _installed_fonts()
    path = next((fonts[n.lower()] for n in _FONT_FILES[font_id] if n.lower() in fonts), None) or find_font()
    if path is None:
        return None
    font = ImageFont.truetype(path, size)
    if "[" in Path(path).name:                 # variable font: pick the weight
        try:
            font.set_variation_by_axes([_FONT_WEIGHTS[font_id] if a["name"] in (b"Weight", "Weight") else a["default"]
                                        for a in font.get_variation_axes()])
        except (OSError, ValueError, KeyError):
            pass
    return font


# Scripts the Latin fonts above have no glyphs for: (first, last code point, Noto name, other files)
_SCRIPT_FONTS = (
    (0x0600, 0x06FF, "Arabic", ()), (0x0900, 0x097F, "Devanagari", ("Lohit-Devanagari.ttf", "Nirmala.ttf")),
    (0x0980, 0x09FF, "Bengali", ("Lohit-Bengali.ttf", "Nirmala.ttf")), (0x0A00, 0x0A7F, "Gurmukhi", ("Lohit-Gurmukhi.ttf", "Nirmala.ttf")),
    (0x0A80, 0x0AFF, "Gujarati", ("Lohit-Gujarati.ttf", "Nirmala.ttf")), (0x0B00, 0x0B7F, "Oriya", ("Lohit-Odia.ttf", "Nirmala.ttf")),
    (0x0B80, 0x0BFF, "Tamil", ("Lohit-Tamil.ttf", "Nirmala.ttf")), (0x0C00, 0x0C7F, "Telugu", ("Lohit-Telugu.ttf", "Nirmala.ttf")),
    (0x0C80, 0x0CFF, "Kannada", ("Lohit-Kannada.ttf", "Nirmala.ttf")), (0x0D00, 0x0D7F, "Malayalam", ("Lohit-Malayalam.ttf", "Nirmala.ttf")),
    (0x0E00, 0x0E7F, "Thai", ()), (0x3040, 0x9FFF, "CJK", ("NotoSansCJK-Regular.ttc", "msyh.ttc")), (0xAC00, 0xD7AF, "CJK", ("NotoSansCJK-Regular.ttc", "malgun.ttf")),
)


def _script_of(ch: str):
    code = ord(ch)
    return next((entry for entry in _SCRIPT_FONTS if entry[0] <= code <= entry[1]), None)


def _script_font(entry, size: int, bold: bool):
    """Font for a non-Latin script, or None when none is installed."""
    from PIL import ImageFont

    name, others, fonts = entry[2], entry[3], _installed_fonts()
    files = (f"NotoSans{name}-{'Bold' if bold else 'Regular'}.ttf", f"NotoSans{name}[wdth,wght].ttf", f"NotoSans{name}[wght].ttf",
             f"NotoSans{name}-Regular.ttf", f"NotoSerif{name}-Regular.ttf", *others)
    path = next((fonts[f.lower()] for f in files if f.lower() in fonts), None)
    if path is None:
        return None
    font = ImageFont.truetype(path, size)
    if "[" in Path(path).name:
        try:
            font.set_variation_by_axes([(700 if bold else 400) if a["name"] in (b"Weight", "Weight") else a["default"]
                                        for a in font.get_variation_axes()])
        except (OSError, ValueError, KeyError):
            pass
    return font


def _rgb(value, default=(255, 255, 255)) -> tuple[int, int, int]:
    from PIL import ImageColor

    try:
        return ImageColor.getrgb(value.strip())[:3] if isinstance(value, str) else default
    except ValueError:
        return default


_EMOJI = re.compile(
    "(?:[\U0001F1E6-\U0001F1FF]{2}|[0-9#*]\ufe0f?\u20e3|"
    "[\u2190-\u21ff\u2300-\u23ff\u2460-\u24ff\u25a0-\u27bf\u2900-\u297f\u2b00-\u2bff\u3030\u303d\u3297\u3299\U0001F000-\U0001FAFF]"
    "[\ufe0f\U0001F3FB-\U0001F3FF]*(?:\u200d[\u2300-\u27bf\U0001F000-\U0001FAFF][\ufe0f\U0001F3FB-\U0001F3FF]*)*)")
EMOJI_ADVANCE = 1.245            # width of an emoji as a multiple of the font size (Noto Color Emoji's own metric)


def _emoji_image(value: str, size: float):
    """One emoji as RGBA, as large as a phone draws it at this font size."""
    from PIL import Image, ImageDraw, ImageFont

    path = find_emoji_font()
    if path is None:
        return None
    try:
        font = ImageFont.truetype(path, 109)
    except OSError:
        font = ImageFont.truetype(path, 96)
    canvas = Image.new("RGBA", (320, 260))
    ImageDraw.Draw(canvas).text((40, 40), value, font=font, embedded_color=True)
    box = canvas.getbbox()
    if box is None:
        return None
    img = canvas.crop(box)
    advance = font.getlength(value) or img.width
    ratio = size * EMOJI_ADVANCE / max(advance, 1)
    return img.resize((max(1, round(img.width * ratio)), max(1, round(img.height * ratio))), Image.LANCZOS)


def _layer_image(layer: dict, frame_w: int, skipped: list[str]):
    """A text / caption / emoji layer drawn like EditorOverlays.jsx draws it
    (font, size, colour, effect, background, alignment, 92 % max width),
    rotated, on a transparent image whose centre is the layer's centre."""
    from PIL import Image, ImageDraw, ImageFilter

    item = layer["item"]
    if layer["kind"] == "emoji":
        size, bg, effect, align, raw = frame_w * 0.18 * layer["scale"], "none", "none", "center", (255, 255, 255)
        font_id = "modernBold"
    else:
        style = item.get("style")
        font_id = item.get("font") if item.get("font") in _FONT_FILES else "modernBold"
        if item.get("font") and font_id != item.get("font"):
            skipped.append(f"{layer['label']}: font {item['font']!r} is unknown; drawn in the default font")
        bg = item.get("bg") or ("soft" if style in ("box", "highlight") else "none")
        effect = item.get("effect") or ("hard" if layer["kind"] == "caption" or style in ("classic", "outline") else "none")
        align = item.get("align") if item.get("align") in ("left", "right", "center") else "center"
        size = frame_w * (0.052 if layer["kind"] == "caption" else 0.075) * layer["scale"]
        raw = _rgb(item.get("color"))
    color = raw
    if bg == "solid":                          # contrast(): black on light colours, white on dark ones
        color = (0, 0, 0) if (0.299 * raw[0] + 0.587 * raw[1] + 0.114 * raw[2]) / 255 > 0.6 else (255, 255, 255)
    font = _overlay_font(font_id, max(4, round(size)))
    if font is None:
        skipped.append(f"{layer['label']}: no font file on the server (set RENDER_FONT_FILE)")
        return None

    dp = frame_w / PREVIEW_FRAME_W
    pad_x, pad_y, radius = (10 * dp, 4 * dp, 8 * dp) if bg in ("solid", "soft") else (0, 0, 0)
    max_w = frame_w * 0.92 - 2 * pad_x

    emoji_cache: dict[str, object] = {}
    script_fonts: dict[str, object] = {}
    bold = _FONT_WEIGHTS[font_id] >= 600

    def plain(text: str):
        """Same-font pieces of a text without emoji."""
        out, piece, current = [], "", None
        for ch in text:
            entry = _script_of(ch)
            # spaces, digits, joiners and punctuation stay with the script around them
            entry = current if entry is None and piece and not ch.isalpha() else entry
            if piece and entry != current:
                out.append((current, piece))
                piece = ""
            piece, current = piece + ch, entry
        if piece:
            out.append((current, piece))
        result = []
        for entry, piece in out:
            use = font
            if entry is not None:
                if entry[2] not in script_fonts:
                    script_fonts[entry[2]] = _script_font(entry, max(4, round(size)), bold)
                    if script_fonts[entry[2]] is None:
                        skipped.append(f"{layer['label']}: no {entry[2]} font on the server (install fonts-noto-core, or set RENDER_FONTS_DIR)")
                use = script_fonts[entry[2]] or font
            result.append((use, piece, use.getlength(piece)))
        return result

    def runs(text: str):
        """[(font or None for an emoji, text, width)]"""
        out, pos = [], 0
        for m in _EMOJI.finditer(text):
            emoji = m.group()
            if emoji not in emoji_cache:
                emoji_cache[emoji] = _emoji_image(emoji, size)
            if emoji_cache[emoji] is None and len(emoji) == 1 and ord(emoji) < 0x10000:
                continue                       # an ordinary symbol (■ → ★): the text font has it
            out += plain(text[pos:m.start()])
            out.append((None, emoji, size * EMOJI_ADVANCE))
            pos = m.end()
        return out + plain(text[pos:])
    width = lambda text: sum(r[2] for r in runs(text))  # noqa: E731

    lines: list[str] = []
    for paragraph in layer["text"].replace("\r\n", "\n").split("\n"):
        line = ""
        for word in re.findall(r"\S+\s*", paragraph) or [""]:
            if line and width((line + word).rstrip()) > max_w:
                lines.append(line.rstrip())
                line = ""
            while width(word.rstrip()) > max_w and len(word) > 1:      # one word wider than the frame
                cut = next((n for n in range(len(word) - 1, 0, -1) if width(word[:n]) <= max_w), 1)
                lines.append(word[:cut])
                word = word[cut:]
            line += word
        lines.append(line.rstrip())

    line_h = size * 1.172                      # Roboto's line height, what the app gets without a lineHeight
    text_w = max((width(l) for l in lines), default=1)
    box_w, box_h = text_w + 2 * pad_x, line_h * len(lines) + 2 * pad_y
    glow = {"neon": (raw, 0.5), "halo": ((255, 255, 255), 0.3), "shimmer": ((255, 255, 255), 0.15),
            "digital": ((0x7D, 0xB6, 0xFF), 0.25), "dreamy": ((255, 255, 255), 0.6)}.get(effect)
    offset = {"hard": 0.06, "block": 0.12}.get(effect, 0) * size
    margin = math.ceil((glow[1] * size * 1.5 if glow else 0) + offset + size * 0.3) + 2
    img = Image.new("RGBA", (math.ceil(box_w) + 2 * margin, math.ceil(box_h) + 2 * margin))
    text_layer = Image.new("RGBA", img.size)
    draw = ImageDraw.Draw(text_layer)
    ascent, descent = font.getmetrics()
    for n, line in enumerate(lines):
        left = {"left": 0, "right": text_w - width(line), "center": (text_w - width(line)) / 2}[align]
        x, y = margin + pad_x + left, margin + pad_y + n * line_h
        baseline = y + (line_h - (ascent + descent)) / 2 + ascent
        for run_font, part, w in runs(line):
            if run_font is None:
                glyph = emoji_cache[part]
                if glyph is None:
                    skipped.append(f"{layer['label']}: no emoji font / glyph for {part!r} (set RENDER_EMOJI_FONT)")
                else:
                    text_layer.alpha_composite(glyph, (max(0, round(x + (w - glyph.width) / 2)), max(0, round(y + (line_h - glyph.height) / 2))))
            else:
                draw.text((x, baseline), part, font=run_font, fill=color + (255,), anchor="ls")
            x += w
    if not text_layer.getbbox():
        return None
    if bg in ("solid", "soft"):
        ImageDraw.Draw(img).rounded_rectangle(
            (margin, margin, margin + box_w, margin + box_h), radius=radius, fill=raw + (255,) if bg == "solid" else (0, 0, 0, 153))
    alpha = text_layer.getchannel("A")
    if offset:
        shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        shadow.paste((0, 0, 0, 255), (round(offset), round(offset)), alpha)
        img.alpha_composite(shadow)
    if glow:
        shadow = Image.new("RGBA", img.size, glow[0] + (0,))
        shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(glow[1] * size / 2)))
        img.alpha_composite(shadow)
    img.alpha_composite(text_layer)
    if layer["opacity"] < 1:
        img.putalpha(img.getchannel("A").point(lambda a: round(a * layer["opacity"])))
    if layer["rotation"] % 360:
        img = img.rotate(-layer["rotation"], expand=True, resample=Image.BICUBIC)
    return img


# ---- the six steps

def clip_geometry(src_w: float, src_h: float, clip: dict, canvas: tuple[int, int]) -> dict:
    """The app's getStageGeometry() on the real canvas: total scale of the
    source, total rotation and offset of its centre, in canvas pixels."""
    W, H = canvas
    if clip.get("photo"):                      # PhotoStatic: contain, then its own scale / rotation / move
        p = clip["photo"]
        return {"scale": min(W / src_w, H / src_h) * p["z"], "degrees": p["r"], "dx": p["x"] * W, "dy": p["y"] * H, "zoom": p["z"]}
    vw, vh = (src_h, src_w) if clip["rotation"] % 180 else (src_w, src_h)
    cover, fit = max(W / vw, H / vh), min(W / vw, H / vh)
    zoom = clip["zoom"] if clip["zoom"] is not None else fit / cover       # nothing saved: whole video visible
    return {"scale": cover * zoom, "degrees": clip["rotation"] + clip["angle"], "dx": clip["pan"][0] * W, "dy": clip["pan"][1] * H,
            "zoom": zoom}


def _even(value: float) -> int:
    return max(2, 2 * round(value / 2))


def clip_transform_filters(src_w: float, src_h: float, clip: dict, canvas: tuple[int, int]) -> tuple[list[str], bool]:
    """FFmpeg filters for steps 2-4 (fit + rotate, zoom, position) and whether
    some of the canvas stays empty. The fit and zoom factors are one scale
    around the centre; enlargement happens after the cut to the visible
    window, so a zoomed 1080p clip never becomes a 7680 px intermediate."""
    W, H = canvas
    g = clip_geometry(src_w, src_h, clip, canvas)
    pre = min(g["scale"], 1.0)                 # shrink before the rotation, enlarge at the end
    post = g["scale"] / pre
    w, h = _even(src_w * pre), _even(src_h * pre)
    empty = not _covers(src_w, src_h, g, canvas)
    # transparency is only needed when part of the canvas stays empty; without it this is much faster
    chain = [f"scale={w}:{h}:flags=bicubic", "setsar=1", "format=rgba" if empty else "format=yuv444p"]
    if clip["flip_x"]:
        chain.append("hflip")
    if clip["flip_y"]:
        chain.append("vflip")
    turn = g["degrees"] % 360
    if abs(turn - 90) < 0.01:
        chain.append("transpose=1"); w, h = h, w
    elif abs(turn - 180) < 0.01:
        chain.append("hflip,vflip")
    elif abs(turn - 270) < 0.01:
        chain.append("transpose=2"); w, h = h, w
    elif 0.01 <= turn <= 359.99:
        a = math.radians(turn)
        rw = _even(abs(w * math.cos(a)) + abs(h * math.sin(a)) + 1)
        rh = _even(abs(w * math.sin(a)) + abs(h * math.cos(a)) + 1)
        chain.append(f"rotate={a:.6f}:ow={rw}:oh={rh}:c=black@0")
        w, h = rw, rh
    # visible window in the rotated picture
    win_w, win_h = W / post, H / post
    left, top = w / 2 - g["dx"] / post - win_w / 2, h / 2 - g["dy"] / post - win_h / 2
    x0, y0, x1, y1 = math.floor(left + 1e-6), math.floor(top + 1e-6), math.ceil(left + win_w - 1e-6), math.ceil(top + win_h - 1e-6)
    pad_l, pad_t, pad_r, pad_b = max(0, -x0), max(0, -y0), max(0, x1 - w), max(0, y1 - h)
    if pad_l or pad_t or pad_r or pad_b:
        chain.append(f"pad={w + pad_l + pad_r}:{h + pad_t + pad_b}:{pad_l}:{pad_t}:color=black@0")
    chain.append(f"crop={x1 - x0}:{y1 - y0}:{x0 + pad_l}:{y0 + pad_t}:exact=1")
    if post != 1 or (x1 - x0, y1 - y0) != (W, H):
        chain.append(f"scale={max(W, round((x1 - x0) * post))}:{max(H, round((y1 - y0) * post))}:flags=bicubic")
        chain.append(f"crop={W}:{H}:{max(0, round((left - x0) * post))}:{max(0, round((top - y0) * post))}:exact=1")
    return chain, empty


def _covers(src_w: float, src_h: float, g: dict, canvas: tuple[int, int]) -> bool:
    """Is every canvas corner inside the placed video (then all of it is)?"""
    a, (W, H) = math.radians(g["degrees"]), canvas
    for x, y in ((0, 0), (W, 0), (0, H), (W, H)):
        x, y = x - W / 2 - g["dx"], y - H / 2 - g["dy"]
        u, v = x * math.cos(a) + y * math.sin(a), y * math.cos(a) - x * math.sin(a)
        if abs(u) > src_w * g["scale"] / 2 + 1.5 or abs(v) > src_h * g["scale"] / 2 + 1.5:
            return False
    return True


def _mobile_segments(settings: RenderSettings, info: dict, skipped: list[str]) -> list[dict]:
    """Where each editor clip lies in the uploaded file: [{clip, from, to, w, h, x, y}] (seconds, picture box)."""
    total, width, height = info["duration"] or 0.0, info["width"], info["height"]
    if not total or not width or not height:
        raise RenderError("Could not read the length and size of the uploaded video")
    clips, joined = settings.mobile, settings.joined_clips
    whole = {"w": width, "h": height, "x": 0, "y": 0}

    def cut(clip, offset, length, box, trimmed_from=0.0):
        a = min(max(clip["start"] - trimmed_from, 0.0), length)
        b = length if clip["end"] is None else min(max(clip["end"] - trimmed_from, 0.0), length)
        if b - a < 0.05:
            skipped.append(f"trim {clip['start']:g}-{clip['end'] or 0:g}s is outside the clip ({length:.2f}s): not trimmed")
            a, b = 0.0, length
        return {"clip": clip, "from": offset + a, "to": offset + b, **box}

    if len(clips) == 1 and not joined:
        return [cut(clips[0], 0.0, total, whole)]
    if joined and len(joined) == len(clips):
        out = []
        for clip, part in zip(clips, joined):
            length = float(part.get("duration_seconds") or 0)
            sw, sh = part.get("source_width") or width, part.get("source_height") or height
            r = min(width / sw, height / sh)
            box = {"w": sw * r, "h": sh * r, "x": (width - sw * r) / 2, "y": (height - sh * r) / 2}
            clip = dict(clip)
            # edits sent as `clip_settings` were already drawn when the clips were joined: not a second time
            if any(part.get(k) for k in ("crop", "zoom", "position", "rotation")):
                clip.update(zoom=None, pan=(0.0, 0.0), rotation=0, angle=0.0, crop=None, photo=None)
                box = dict(whole)
            if part.get("filter"):
                clip["filter"] = None
            out.append(cut(clip, float(part.get("offset_seconds") or 0), length, box, float(part.get("start") or 0)))
        return out
    # One file for several clips, joined by the app: match the durations.
    full = [c["duration"] for c in clips]
    kept = [(c["end"] if c["end"] is not None else (c["duration"] or 0)) - c["start"] for c in clips]
    for lengths, already_trimmed in ((full, False), (kept, True)):
        if all(lengths) and total and abs(sum(lengths) - total) <= max(0.5, 0.1 * len(clips)):
            out, offset = [], 0.0
            for clip, length in zip(clips, lengths):
                length = min(length, total - offset)
                out.append(cut({**clip, "start": 0.0, "end": None} if already_trimmed else clip, offset, length, whole))
                offset += length
            return out
    raise RenderError(f"editor_state.videos has {len(clips)} clips but the upload is one {total:.1f}s video: "
                      "send every clip as its own `clips` file")


def _mobile_graph(settings: RenderSettings, info: dict, workdir: Path, inputs: list[str], graph: list[str],
                  applied: list[str], skipped: list[str]) -> tuple[float, str | None]:
    """Draw the mobile editor's edits: adds the filters that end in [main]
    (and the original sound in the returned label). Returns the duration."""
    W, H = canvas = settings.canvas
    segments = _mobile_segments(settings, info, skipped)
    has_audio = info["has_audio"] and settings.original_volume > 0
    timeline, total, content, labels = [], 0.0, 0.0, []
    for n, seg in enumerate(segments):
        clip = seg["clip"]
        length, speed = seg["to"] - seg["from"], clip["speed"] or settings.speed or 1.0
        timeline.append((content, content + length, total, speed))
        content += length
        total += length / speed
        box_w, box_h = seg["w"], seg["h"]
        v = [f"trim=start={seg['from']:.4f}:end={seg['to']:.4f}", "setpts=PTS-STARTPTS"]           # 1 trim
        x, y = seg["x"], seg["y"]
        if clip["crop"]:
            x, y = x + box_w * clip["crop"][0], y + box_h * clip["crop"][1]
            box_w, box_h = box_w * clip["crop"][2], box_h * clip["crop"][3]
        if (round(box_w), round(box_h)) != (info["width"], info["height"]):
            v.append(f"crop={math.floor(box_w)}:{math.floor(box_h)}:{math.ceil(x)}:{math.ceil(y)}:exact=1")
            box_w, box_h = math.floor(box_w), math.floor(box_h)
        transform, empty = clip_transform_filters(box_w, box_h, clip, canvas)                      # 2 fit + rotate, 3 zoom, 4 position
        v += transform
        look = []                                                                                  # 5 filter
        chosen = clip["filter"] or (settings.filters[0] if settings.filters else None)
        for name, intensity in ([chosen] if chosen else []):
            chain = _filter_chain(name, intensity)
            if chain is None and name in EFFECT_NAMES:
                chain = _effect_chain(name, intensity)
            if chain is None:
                raise RenderError(f"filter '{name}' is not supported by the server renderer (see GET /api/filters)")
            if chain:
                look.append(chain)
        for name, value in settings.effects:
            chain = _effect_chain(name, value)
            if chain is None:
                skipped.append(f"effect '{name}' is not supported by the server renderer")
            elif chain:
                look.append(chain)
        tail = ([f"setpts=PTS/{speed:.4f}"] if speed != 1 else []) + ["setsar=1", "fps=30", "format=yuv420p"]
        if look and empty:
            # the filter colours the video, not the empty (black) part of the
            # canvas: multiply the filtered picture by the video's own outline
            graph.append(f"[0:v]{','.join(v)},format=rgba,split[k{n}][m{n}];[m{n}]alphaextract[a{n}];[k{n}]format=gbrp,{','.join(look)},format=gbrap[f{n}];"
                         f"[f{n}][a{n}]alphamerge,premultiply=inplace=1,{','.join(['format=gbrp'] + tail)}[v{n}]")
        else:
            graph.append(f"[0:v]{','.join(v + (['format=gbrp'] if empty or look else []) + look + tail)}[v{n}]")
        labels.append(f"[v{n}]")
        if has_audio:
            a = [f"atrim=start={seg['from']:.4f}:end={seg['to']:.4f}", "asetpts=PTS-STARTPTS"]
            if speed != 1:
                a += _atempo_chain(speed)
            if clip["volume"] != 1:
                a.append(f"volume={clip['volume']:.3f}")
            a += ["aformat=sample_rates=44100:channel_layouts=stereo", "apad", f"atrim=end={length / speed:.4f}"]
            graph.append(f"[0:a]{','.join(a)}[s{n}]")
            labels.append(f"[s{n}]")
        g = clip_geometry(box_w, box_h, clip, canvas)
        note = (f"clip {n + 1}: trim {seg['from']:.2f}-{seg['to']:.2f}s, fit {W}x{H}, rotate {g['degrees']:g}°, zoom x{g['zoom']:.3g}, "
                f"pan ({g['dx']:.0f}, {g['dy']:.0f}) px, filter {chosen[0] if chosen else 'none'}")
        applied.append(note + (f", speed x{speed:g}" if speed != 1 else "") + (", flipped" if clip["flip_x"] or clip["flip_y"] else ""))
    if len(segments) > 1:
        graph.append(f"{''.join(labels)}concat=n={len(segments)}:v=1:a={1 if has_audio else 0}[base0]" + ("[joined_a]" if has_audio else ""))
        base, sound = "[base0]", "[joined_a]" if has_audio else None
    else:
        base, sound = "[v0]", "[s0]" if has_audio else None

    def at(t: float) -> float:
        """Editor time -> time in the finished video (they differ only with a speed change)."""
        for a, b, out, speed in timeline:
            if t <= b:
                return out + max(0.0, t - a) / speed
        return total

    drawn = 0
    for n, layer in enumerate(settings.layers):                                                    # 6 text + stickers
        if layer["kind"] == "image":
            png = workdir / f"layer{n}.png"
            item = layer["item"]
            size = _num(item.get("scale"), layer["label"], skipped, low=0.05, high=20) or 1.0
            if not item.get("path") or not _sticker_png({**item, "kind": "image"}, W * 0.18 * EMOJI_ADVANCE * size, png, skipped, layer["label"]):
                continue
            x, y = (_num(item.get(k), layer["label"], skipped) for k in ("x", "y"))
            start, end = item.get("start") or 0.0, item.get("end")
            opacity = _num(item.get("opacity"), layer["label"], skipped, low=0, high=1)
            if opacity is not None and opacity < 1:
                from PIL import Image
                with Image.open(png) as img:
                    img = img.convert("RGBA")
                    img.putalpha(img.getchannel("A").point(lambda a: round(a * opacity)))
                    img.save(png, "PNG")
            x, y = 0.5 if x is None else x, 0.5 if y is None else y
        else:
            img = _layer_image(layer, W, skipped)
            if img is None:
                continue
            png = workdir / f"layer{n}.png"
            img.save(png, "PNG")
            x, y, start, end = layer["x"], layer["y"], layer["start"], layer["end"]
        if start >= content or (end is not None and end <= start):
            skipped.append(f"{layer['label']}: its time ({start:g}-{end if end is not None else content:g}s) is outside the {content:.1f}s video")
            continue
        enable = None
        if start > 0 or (end is not None and end < content):
            enable = f"between(t,{at(start):.3f},{at(end) if end is not None else total + 1:.3f})"
        idx = len(inputs) // 2
        inputs += ["-i", _input_path(str(png))]
        graph.append(f"{base}[{idx}:v]overlay=x={x * W:.2f}-w/2:y={y * H:.2f}-h/2:eof_action=repeat"
                     + (f":enable='{enable}'" if enable else "") + f"[o{n}]")
        base = f"[o{n}]"
        drawn += 1
    if drawn:
        applied.append(f"{drawn} text / sticker layer(s)")
    graph.append(f"{base}setsar=1,format=yuv420p[main]")
    return total, sound


def mobile_is_noop(settings: RenderSettings, info: dict) -> bool:
    """The editor was opened but nothing changed, and the upload already has
    the canvas shape: publish it as it is, without another encode."""
    if len(settings.mobile or []) != 1 or settings.layers or settings.effects or settings.filters or settings.speed \
            or settings.audio_url or settings.original_volume != 1 or not info["width"] or not info["height"]:
        return False
    c, W, H = settings.mobile[0], *settings.canvas
    return (not c["start"] and (c["end"] is None or c["end"] >= (info["duration"] or 0) - 0.1) and not c["rotation"] and not c["angle"]
            and (c["zoom"] is None or abs(c["zoom"] - 1) < 1e-3) and not any(c["pan"]) and c["volume"] == 1
            and not any(c[k] for k in ("crop", "flip_x", "flip_y", "filter", "speed", "photo"))
            and abs(info["width"] / info["height"] - W / H) < 0.01)



def _collect_mobile(db: Session, kind: str, row, state: dict, s: RenderSettings) -> None:
    s.mobile = parse_mobile_clips(state, s.skipped)
    s.canvas = REEL_CANVAS if kind == "reel" else LONG_VIDEO_CANVAS
    s.layers = parse_overlay_layers(state, s.skipped)
    if not s.layers and _overlay_items(state) is None:
        # the documented texts / stickers lists next to `videos`: same drawing, app names
        for n, item in enumerate(i for i in state.get("texts") or [] if isinstance(i, dict)):
            s.layers += parse_overlay_layers({"overlays": [{**item, "kind": "text"}]}, s.skipped)
        for item in (i for i in state.get("stickers") or [] if isinstance(i, dict)):
            is_text = str(item.get("kind") or item.get("type") or "").lower() == "text"
            s.layers += parse_overlay_layers({"overlays": [{**item, "kind": "text" if is_text else (item.get("kind") or "sticker")}]}, s.skipped)
    for layer in s.layers:
        if layer["kind"] == "image":           # library / uploaded picture: same access rules as `stickers`
            item = layer["item"]
            wanted = "sticker" if item.get("sticker_id") is not None else "image"
            url = _first(item, "url", "sticker_url", "imageUrl", "image", "uri", "source")
            found = _stickers(db, {"stickers": [{**item, "kind": wanted, "url": url}]}, row.user_id, s.skipped)
            layer["item"] = {**item, "path": found[0]["path"]} if found else item
    clips = state.get("clips")
    if not isinstance(clips, list) and row.id:
        # a later editor_state without the clip list: what the last render used
        job = last_render_job(db, kind, row.id)
        clips = ((job.result or {}).get("settings") or {}).get("clips") if job is not None else None
    s.joined_clips = [c for c in clips or [] if isinstance(c, dict)]


def collect_settings(db: Session, kind: str, row) -> RenderSettings:
    """Everything the editor saved for this reel / long video, validated."""
    state = row.editor_state if isinstance(row.editor_state, dict) else {}
    s = RenderSettings()
    sk = s.skipped
    s.client_rendered = state.get("client_rendered") is True
    mobile = is_mobile_state(state)

    trim = None if mobile else state.get("trim")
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

    if mobile:
        _collect_mobile(db, kind, row, state, s)
    else:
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
    # The same filter named in two places (the form's filter_id and the
    # editor_state) is one choice: drawn once.
    keys = [n for n, _ in s.filters]
    s.filters = [f for i, f in enumerate(s.filters) if f[0] not in keys[:i]]
    if mobile:
        # one look per clip: the clip's own filter, else the first real one here
        s.filters = [f for f in s.filters if _filter_chain(*f) != ""][:1]
    # The app sends some player controls inside `effects` (e.g.
    # effects.playback_speed); they are settings, not visual effects.
    raw_effects = state.get("effects")
    effect_controls = {}
    if isinstance(raw_effects, dict):
        effect_controls = {k: raw_effects[k] for k in EFFECT_CONTROL_KEYS if k in raw_effects}
        raw_effects = {k: v for k, v in raw_effects.items() if k not in EFFECT_CONTROL_KEYS}
    s.effects = _effect_items(raw_effects, sk)
    if not mobile:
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
    voice = _overlay_voice(state)
    if voice.get("muteOriginal") is True:
        original_volume = 0.0
    if voice.get("uri") and not row.audio_id:
        sk.append("overlays.voice: the recording is a file on the phone; upload it with POST /api/audio/voice and send its audio_id")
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
            if audio.audio_source == "voice" and voice:
                s.audio_delay = _num(voice.get("start"), "voice.start", sk, low=0) or 0.0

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
    audio_input = None
    graph: list[str] = []
    mobile_sound = None
    if settings.mobile:
        # PNG layers come first in `inputs`; the selected sound is added after
        duration, mobile_sound = _mobile_graph(settings, info, workdir, inputs, graph, applied, skipped)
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

    if settings.mobile:
        overlay_inputs = []
    if settings.texts and not settings.mobile:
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

    # Stickers (emoji / images) are overlays on the edited picture.
    out_w, out_h = _edited_size(info, settings)
    overlay_inputs = []
    for n, item in enumerate(settings.overlays):
        size = _num(item.get("size", item.get("scale")), f"stickers[{n}].size", skipped, low=0.01, high=3)
        size = 0.18 if size is None else (size * 0.18 if "size" not in item else size)
        png = workdir / f"sticker{n}.png"
        if _sticker_png(item, out_w * min(size, 1.0), png, skipped, f"stickers[{n}]"):
            overlay_inputs.append((item, png))
    if settings.mobile:
        pass                                   # [main] is drawn by _mobile_graph
    elif overlay_inputs:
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

    # ---- audio
    a_parts = []
    keep_original = info["has_audio"] and settings.original_volume > 0
    if mobile_sound:
        level = f"volume={settings.original_volume:.3f}" if settings.original_volume != 1.0 else "anull"
        graph.append(f"{mobile_sound}{level}[orig_a]")
        a_parts.append("[orig_a]")
    elif keep_original and not settings.mobile:
        chain = ["asetpts=PTS-STARTPTS"]
        if start or settings.trim_end is not None:
            chain.insert(0, f"atrim=start={start:.3f}" + (f":end={end:.3f}" if end is not None else ""))
        if settings.speed:
            chain += _atempo_chain(speed)
        if settings.original_volume != 1.0:
            chain.append(f"volume={settings.original_volume:.3f}")
            applied.append(f"original audio volume {settings.original_volume:g}")
        graph.append(f"[0:a]{','.join(chain)}[orig_a]")
        a_parts.append("[orig_a]")
    elif info["has_audio"]:
        applied.append("original audio muted")
    if audio_input is not None:
        chain = [f"atrim=start={settings.audio_start:.3f}", "asetpts=PTS-STARTPTS"]
        if settings.audio_delay:
            chain.append(f"adelay={round(settings.audio_delay * 1000)}:all=1")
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
                          "audio_url": settings.audio_url},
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


def make_playable(row, keep_original_in: Path | None = None) -> None:
    """Nothing to render, so the upload itself is what gets played: convert it
    if phones can't play it (HEVC / HDR / 4K...). The URL stays the same."""
    try:
        changed = media_service.ensure_playable(row.video_url, keep_original_in)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise RenderError(f"The video could not be converted for playback: {str(exc)[:200]}") from exc
    if changed is None:
        return
    row.duration_seconds = changed["duration_seconds"]
    if _kind(row) == "video":
        row.width, row.height, row.mime_type = changed["width"], changed["height"], "video/mp4"
        row.aspect_ratio = f"{row.width}:{row.height}"
        row.orientation = "horizontal" if row.width > row.height else "vertical"
        row.file_size = media_service._local_path_from_url(row.video_url).stat().st_size


def apply_to_row(db: Session, row, *, source_url: str | None = None, regenerate_thumbnail: bool = False,
                 force: bool = False) -> dict | None:
    """Render this row's saved settings into its playable file. Returns the
    render result (None when nothing needs rendering). Raises RenderError."""
    if not enabled():
        make_playable(row)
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
            make_playable(row)
            return {"render": True, "video_url": source_url, "restored_original": True,
                    "applied": [], "skipped": settings.skipped, "fingerprint": None}
        make_playable(row)
        return None
    if not ffmpeg_available():
        raise RenderError("FFmpeg is not installed on the server")
    source_path = media_service._local_path_from_url(source_url)
    source_info = probe(source_path) if source_path is not None and source_path.is_file() else None
    if settings.mobile and source_info is not None and mobile_is_noop(settings, source_info) and row.video_url == source_url:
        make_playable(row)
        return None
    if source_info is None:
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


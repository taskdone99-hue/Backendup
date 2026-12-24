
from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException, status

from app.schemas import (
    EditorFilterOut,
    EditorFilterPreview,
    EditorFilterFfmpeg,
)


@dataclass(frozen=True)
class EditorFilter:
    id: int
    key: str
    name: str
    description: str
    css_filter: str
    ffmpeg_filter: str
    supports_intensity: bool = True
    aliases: tuple[str, ...] = ()

    def chain(self, intensity: float = 1.0) -> str | None:
        """Return this filter's FFmpeg chain."""
        return chain(self.id, intensity)


CATALOG: tuple[EditorFilter, ...] = (
    EditorFilter(
        id=1,
        key="natural",
        name="Natural",
        description="Original colours without additional enhancement.",
        css_filter="none",
        ffmpeg_filter="",
        supports_intensity=False,
        aliases=("original", "normal"),
    ),
    EditorFilter(
        id=2,
        key="warm",
        name="Warm",
        description="Warmer tones with enhanced colour.",
        css_filter="sepia(0.18) saturate(1.15)",
        # Shadows + midtones + highlights: gamma_r/gamma_b alone moved mid-grey
        # footage by only ~8 levels (red vs blue), so Warm was barely visible.
        ffmpeg_filter=(
            "colorbalance=rs=0.080:gs=0.020:bs=-0.080:rm=0.120:gm=0.030:bm=-0.120:rh=0.060:bh=-0.060,"
            "eq=saturation=1.15"
        ),
        aliases=("sunset",),
    ),
    EditorFilter(
        id=3,
        key="neon",
        name="Neon",
        description="Vibrant colours with increased contrast and saturation.",
        css_filter="saturate(1.8) contrast(1.15)",
        # vibrance lifts dull colours most; already saturated ones barely move
        ffmpeg_filter="eq=saturation=1.8:contrast=1.15,vibrance=intensity=0.15",
        aliases=("vivid", "vibrant"),
    ),
    EditorFilter(
        id=4,
        key="raw",
        name="Raw",
        description="Unmodified source appearance.",
        css_filter="none",
        ffmpeg_filter="",
        supports_intensity=False,
        aliases=("none", "off"),
    ),
    EditorFilter(
        id=5,
        key="cool",
        name="Cool",
        description="Cooler, bluer tones.",
        css_filter="hue-rotate(-10deg) saturate(1.05)",
        # Shadows + midtones + highlights: shadows alone (rs/bs) barely
        # change normally exposed footage.
        ffmpeg_filter="colorbalance=rs=-0.070:bs=0.080:rm=-0.100:bm=0.120:rh=-0.050:bh=0.060",
        aliases=("cold",),
    ),
    EditorFilter(
        id=11,
        key="bw",
        name="Black & White",
        description="Black and white monochrome effect.",
        css_filter="grayscale(1)",
        ffmpeg_filter="hue=s=0",
        supports_intensity=True,
        aliases=("black_and_white", "black-and-white", "black and white"),
    ),
)


_BY_ID = {str(item.id): item for item in CATALOG}
_BY_KEY = {item.key: item for item in CATALOG}
_BY_NAME = {item.name.lower(): item for item in CATALOG}
_BY_ALIAS = {
    alias.lower(): item
    for item in CATALOG
    for alias in item.aliases
}

# Backward-compatible exports.
FILTERS = CATALOG
BY_ID = {item.id: item for item in CATALOG}


def lookup(value: object) -> EditorFilter | None:
    """Resolve numeric ID, filter key, name or alias."""
    if value is None or isinstance(value, bool):
        return None

    key = str(value).strip().lower()
    if not key:
        return None

    return (
        _BY_ID.get(key)
        or _BY_KEY.get(key)
        or _BY_NAME.get(key)
        or _BY_ALIAS.get(key)
    )


def require_valid(value: object, field: str = "filter_id") -> int | None:
    """Validate optional editor filter and return its numeric catalog ID."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    entry = lookup(value)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown editor filter '{value}' in {field}. See GET /api/filters.",
        )

    return entry.id


def chain(name: object, intensity: float = 1.0) -> str | None:
    """Return FFmpeg chain, empty string for no-op, None for unknown."""
    entry = lookup(name)
    if entry is None:
        return None

    try:
        amount = float(intensity)
    except (TypeError, ValueError):
        return None

    if not 0.0 <= amount <= 1.0:
        return None

    if not entry.ffmpeg_filter or amount == 0:
        return ""

    if amount == 1:
        return entry.ffmpeg_filter

    if entry.key == "warm":
        saturation = 1.0 + (0.15 * amount)
        return (
            f"colorbalance=rs={0.08 * amount:.4f}:gs={0.02 * amount:.4f}:bs={-0.08 * amount:.4f}:"
            f"rm={0.12 * amount:.4f}:gm={0.03 * amount:.4f}:bm={-0.12 * amount:.4f}:"
            f"rh={0.06 * amount:.4f}:bh={-0.06 * amount:.4f},"
            f"eq=saturation={saturation:.4f}"
        )

    if entry.key == "cool":
        return (
            f"colorbalance=rs={-0.07 * amount:.4f}:bs={0.08 * amount:.4f}:"
            f"rm={-0.10 * amount:.4f}:bm={0.12 * amount:.4f}:"
            f"rh={-0.05 * amount:.4f}:bh={0.06 * amount:.4f}"
        )

    if entry.key == "bw":
        saturation = 1.0 - amount
        return f"hue=s={saturation:.4f}"

    if entry.key == "neon":
        saturation = 1.0 + (0.8 * amount)
        contrast = 1.0 + (0.15 * amount)
        return f"eq=saturation={saturation:.4f}:contrast={contrast:.4f},vibrance=intensity={0.15 * amount:.4f}"

    return entry.ffmpeg_filter


# ---------------------------------------------------------------- previews
# GET /api/filters lists image_url=/api/filters/{id}/preview for every filter:
# a softened colour test card rendered by FFmpeg with the filter's real chain,
# cached under /static/filter_previews/.
PREVIEW_SIZE = "360x360"
PREVIEW_BASE = "eq=saturation=0.45:contrast=0.85"   # mid tones, so every filter's effect shows


class PreviewUnavailable(Exception):
    pass


def render_preview(entry: EditorFilter) -> Path:
    from app.services import media_service

    vf = ",".join(x for x in (PREVIEW_BASE, entry.chain(1.0)) if x)
    digest = hashlib.sha256(f"{PREVIEW_SIZE}|{vf}".encode()).hexdigest()[:12]
    folder = media_service.STATIC_ROOT / "filter_previews"
    path = folder / f"{entry.id}_{digest}.jpg"
    if path.is_file():
        return path
    if shutil.which("ffmpeg") is None:
        raise PreviewUnavailable("Filter previews need FFmpeg on the server")
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f".{uuid.uuid4().hex}.jpg"
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={PREVIEW_SIZE}:rate=1",
               "-frames:v", "1", "-vf", vf, "-q:v", "4", str(tmp)]
    try:
        result = subprocess.run(command, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        tmp.unlink(missing_ok=True)
        raise PreviewUnavailable("Filter preview could not be rendered")
    if result.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise PreviewUnavailable("Filter preview could not be rendered")
    tmp.replace(path)
    return path


def list_filters() -> list[EditorFilterOut]:
    """Build the API response models for the editor filter catalog."""
    return [
        EditorFilterOut(
            id=item.id,
            name=item.name,
            type="color",
            description=item.description,
            preview=EditorFilterPreview(
                image_url=f"/api/filters/{item.id}/preview",
                css_filter=item.css_filter,
            ),
            ffmpeg=EditorFilterFfmpeg(
                filter=item.ffmpeg_filter,
                supports_intensity=item.supports_intensity,
                intensity_range=(
                    [0.0, 1.0] if item.supports_intensity else None
                ),
            ),
        )
        for item in CATALOG
    ]

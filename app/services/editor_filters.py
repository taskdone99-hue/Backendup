
from __future__ import annotations

from dataclasses import dataclass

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
        ffmpeg_filter="eq=saturation=1.15:gamma_r=1.04:gamma_b=0.96",
        aliases=("sunset",),
    ),
    EditorFilter(
        id=3,
        key="neon",
        name="Neon",
        description="Vibrant colours with increased contrast and saturation.",
        css_filter="saturate(1.8) contrast(1.15)",
        ffmpeg_filter="eq=saturation=1.8:contrast=1.15",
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


def require_valid(value: object) -> int | None:
    """Validate optional editor filter and return its numeric catalog ID."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    entry = lookup(value)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown editor filter '{value}'. See GET /api/filters.",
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
        red = 1.0 + (0.04 * amount)
        blue = 1.0 - (0.04 * amount)
        return (
            f"eq=saturation={saturation:.4f}:"
            f"gamma_r={red:.4f}:gamma_b={blue:.4f}"
        )

    if entry.key == "bw":
        saturation = 1.0 - amount
        return f"hue=s={saturation:.4f}"

    if entry.key == "neon":
        saturation = 1.0 + (0.8 * amount)
        contrast = 1.0 + (0.15 * amount)
        return f"eq=saturation={saturation:.4f}:contrast={contrast:.4f}"

    return entry.ffmpeg_filter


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

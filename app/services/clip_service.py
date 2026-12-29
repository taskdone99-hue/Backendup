"""Multi-clip upload validation and FFmpeg joining for reels and long videos."""
from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile

from app.services import editor_filters, media_service, video_render_service


CLIP_SETTINGS_DESCRIPTION = (
    'Optional JSON array with one object per clip, in clip order. Allowed keys: start, end, '
    'filter_id, keep_audio, crop {x, y, width, height} (0..1), zoom (1..5), '
    'position {x, y} (0..1, centre of the zoomed view; needs zoom > 1), rotation (degrees). Example: '
    '[{"start":0,"end":5,"zoom":1.5,"position":{"x":0.3,"y":0.5}},{"filter_id":11,"keep_audio":false,"rotation":90}]'
)
# Reels can contain up to ten minutes of source footage in the multi-clip editor.
REEL_MAX_SECONDS = 600.0
MIN_CLIPS = 2
MAX_CLIPS = 10
DEFAULT_MAX_VIDEO_BYTES = media_service.MAX_VIDEO_BYTES


def _bad(detail: str, status_code: int = 400) -> None:
    raise HTTPException(status_code=status_code, detail=detail)


def _finite_number(value: Any, field: str, index: int, *, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _bad(f"clips[{index}].{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        _bad(f"clips[{index}].{field} must be a finite number")
    return number


def pick_upload(
    file: UploadFile | None,
    clips: list[UploadFile] | None,
    clip_settings: str | None,
) -> tuple[UploadFile | None, list[UploadFile] | None, list[dict[str, Any]] | None]:
    """Validate mutually exclusive single-file and multi-clip upload inputs."""
    clip_list = list(clips or [])
    if file is not None and clip_list:
        _bad("Send either file or clips, not both")
    if not file and not clip_list:
        _bad("file is required, or provide 2-10 clips")
    if not clip_list:
        if clip_settings not in (None, ""):
            _bad("clip_settings can only be used with clips")
        return file, None, None

    if not MIN_CLIPS <= len(clip_list) <= MAX_CLIPS:
        _bad(f"clips must contain between {MIN_CLIPS} and {MAX_CLIPS} files")

    if clip_settings in (None, ""):
        raw_settings: list[Any] = [{} for _ in clip_list]
    else:
        try:
            raw_settings = json.loads(clip_settings)
        except (TypeError, ValueError):
            _bad("clip_settings must be a valid JSON array")
        if not isinstance(raw_settings, list):
            _bad("clip_settings must be a JSON array")
        if len(raw_settings) != len(clip_list):
            _bad(f"clip_settings must contain exactly one object per clip ({len(clip_list)} clips required)")

    specs: list[dict[str, Any]] = []
    allowed = {"start", "end", "filter_id", "keep_audio", "crop", "zoom", "position", "rotation"}
    for index, item in enumerate(raw_settings):
        if not isinstance(item, dict):
            _bad(f"clip_settings[{index}] must be an object")
        unknown = set(item) - allowed
        if unknown:
            _bad(f"clip_settings[{index}] contains unknown field(s): {', '.join(sorted(unknown))}")
        start = _finite_number(item.get("start", 0), "start", index, default=0.0)
        end = _finite_number(item.get("end"), "end", index)
        if start is None or start < 0 or start > 3600:
            _bad(f"clips[{index}].start must be between 0 and 3600 seconds")
        if end is not None and end <= start:
            _bad(f"clip_settings[{index}]: end must be greater than start")
        filter_id = editor_filters.require_valid(item.get("filter_id"))
        keep_audio = item.get("keep_audio", True)
        if not isinstance(keep_audio, bool):
            _bad(f"clips[{index}].keep_audio must be a boolean")
        filter_entry = editor_filters.lookup(filter_id) if filter_id is not None else None
        # zoom / position / rotation / crop per clip (they used to be refused as
        # unknown fields, so the app couldn't send them for multi-clip reels)
        problems: list[str] = []
        crop, zoom, position, rotation = video_render_service.parse_frame_edits(
            item, f"clip_settings[{index}].", problems)
        if problems:
            _bad(problems[0])
        specs.append({
            "start": start,
            "end": end,
            "filter_id": filter_id,
            "filter": filter_entry.key if filter_entry else None,
            "keep_audio": keep_audio,
            "crop": crop,
            "zoom": zoom,
            "position": position,
            "rotation": rotation,
        })
    return None, clip_list, specs


def _run(command: list[str], *, detail: str) -> None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _bad(f"{detail}: {exc}")
    if result.returncode:
        message = (result.stderr or result.stdout or "FFmpeg failed").strip()
        _bad(f"{detail}: {message[-1800:]}")


def store_and_join(
    clip_files: list[UploadFile],
    clip_specs: list[dict[str, Any]],
    subfolder: str,
    *,
    max_total_seconds: float,
    max_video_bytes: int = DEFAULT_MAX_VIDEO_BYTES,
    max_total_bytes: int | None = None,
    require_horizontal: bool = False,
    editor_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save, trim, normalize, filter and concatenate uploaded video clips.

    With the mobile editor's payload (`editor_state.videos`, one entry per
    clip) the clips are joined untouched: video_render_service draws every
    edit from editor_state once, and can draw it again after a later edit."""
    videos = (editor_state or {}).get("videos")
    kept_seconds = None
    if isinstance(videos, list) and videos:
        if len(videos) != len(clip_files):
            _bad(f"editor_state.videos has {len(videos)} entries for {len(clip_files)} clips")
        parsed = video_render_service.parse_mobile_clips(editor_state, [])
        clip_specs = [{"start": 0.0, "end": None, "keep_audio": spec.get("keep_audio", True)} for spec in clip_specs]
        kept_seconds = [(c["start"], c["end"]) for c in parsed]
    if not video_render_service.ffmpeg_available():
        _bad("FFmpeg and ffprobe are required for multi-clip uploads", 503)
    if len(clip_files) != len(clip_specs) or not MIN_CLIPS <= len(clip_files) <= MAX_CLIPS:
        _bad("Invalid clip upload list")

    # Long-form video uploads must remain landscape; reels may be portrait.
    require_horizontal = require_horizontal or subfolder == "videos"
    folder = media_service.STATIC_ROOT / subfolder
    folder.mkdir(parents=True, exist_ok=True)
    max_bytes = max_total_bytes if max_total_bytes is not None else max_video_bytes * len(clip_files)
    saved_paths: list[Path] = []
    final_path: Path | None = None
    segments: list[dict[str, Any]] = []

    try:
        total_bytes = 0
        for index, upload in enumerate(clip_files):
            try:
                public_url, kind = media_service.save_upload_file(
                    upload, subfolder, allow_video=True, max_video_bytes=max_video_bytes
                )
            except HTTPException as exc:
                detail = exc.detail
                if isinstance(detail, str) and detail.startswith("Unsupported file type"):
                    detail = f"clips[{index}]: {detail}"
                raise HTTPException(status_code=exc.status_code, detail=detail) from exc
            if kind != "video":
                _bad(f"clips[{index}]: Unsupported file type; a video is required")
            path = media_service._local_path_from_url(public_url)
            if path is None or not path.is_file():
                _bad(f"clips[{index}]: uploaded video could not be located")
            saved_paths.append(path)
            total_bytes += path.stat().st_size
            if total_bytes > max_bytes:
                _bad(f"Combined clip uploads exceed the {max_bytes // (1024 * 1024)}MB limit")

        probes: list[dict[str, Any]] = []
        for index, path in enumerate(saved_paths):
            info = video_render_service.probe(path)
            if not info or not info.get("has_video") or not info.get("duration"):
                _bad(f"clips[{index}]: uploaded file is not a readable video")
            probes.append(info)

        first_width = int(probes[0].get("width") or 0)
        first_height = int(probes[0].get("height") or 0)
        if first_width <= 0 or first_height <= 0:
            _bad("The first clip has invalid video dimensions")
        if require_horizontal and first_width <= first_height:
            _bad("Long-video clips must be horizontal")
        if require_horizontal:
            for index, info in enumerate(probes):
                width, height = int(info.get("width") or 0), int(info.get("height") or 0)
                if width <= height:
                    _bad(f"clips[{index}] must be horizontal for a long video")

        total_duration = 0.0
        for index, (info, spec) in enumerate(zip(probes, clip_specs)):
            duration = float(info["duration"])
            start = float(spec.get("start", 0.0))
            end = spec.get("end")
            end = duration if end is None else float(end)
            if start >= duration - 0.1:
                _bad(f"clips[{index}]: start is past the end or leaves too little video")
            if end > duration + 0.001:
                _bad(f"clips[{index}]: end ({end:g}s) is past the end of the clip ({duration:g}s)")
            if end <= start:
                _bad(f"clips[{index}]: trim end must be greater than trim start") 
            trimmed = end - start
            if kept_seconds is not None:       # the limit is on what is published
                a, b = kept_seconds[index]
                total_duration += max(0.0, min(duration, duration if b is None else b) - min(a, duration))
            else:
                total_duration += trimmed
            segments.append({
                "start": start,
                "end": end,
                "duration_seconds": round(trimmed, 3),
                "filter": spec.get("filter"),
                "filter_id": spec.get("filter_id"),
                "keep_audio": bool(spec.get("keep_audio", True)) and bool(info.get("has_audio")),
                "has_audio": bool(info.get("has_audio")),
                "source_width": info.get("width"),
                "source_height": info.get("height"),
                "crop": spec.get("crop"),
                "zoom": spec.get("zoom"),
                "position": spec.get("position"),
                "rotation": spec.get("rotation"),
            })
        if total_duration > float(max_total_seconds) + 0.001:
            _bad(f"Combined trimmed clips exceed {max_total_seconds:g} seconds")

        with tempfile.TemporaryDirectory(prefix="clip_join_") as work_dir:
            work = Path(work_dir)
            segment_paths: list[Path] = []
            for index, (source, info, segment) in enumerate(zip(saved_paths, probes, segments)):
                output = work / f"segment_{index:02d}.mp4"
                start = segment["start"]
                duration = segment["duration_seconds"]
                chain = editor_filters.chain(segment["filter_id"]) if segment["filter_id"] is not None else ""
                if chain is None:
                    _bad(f"clips[{index}]: unknown editor filter")
                transforms, _labels = video_render_service.frame_edit_filters(
                    segment["crop"], segment["zoom"], segment["position"], segment["rotation"])
                video_filters = list(transforms)   # crop -> zoom / position -> rotation, then the filter
                if chain:
                    video_filters.append(chain)
                video_filters.extend([
                    f"scale={first_width}:{first_height}:force_original_aspect_ratio=decrease",
                    f"pad={first_width}:{first_height}:(ow-iw)/2:(oh-ih)/2",
                    "setsar=1",
                ])
                command = [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", f"{start:.6f}", "-i", str(source),
                ]
                keep_audio = segment["keep_audio"]
                if not keep_audio:
                    command.extend(["-f", "lavfi", "-t", f"{duration:.6f}",
                                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
                    audio_map = "1:a:0"
                else:
                    audio_map = "0:a:0"
                command.extend([
                    "-t", f"{duration:.6f}",
                    "-map", "0:v:0", "-map", audio_map,
                    "-vf", ",".join(video_filters),
                    "-r", "30", "-c:v", "libx264", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
                    "-ac", "2", "-b:a", "128k", "-shortest",
                    "-movflags", "+faststart", str(output),
                ])
                _run(command, detail=f"Could not render clips[{index}]")
                segment_paths.append(output)

            concat_file = work / "concat.txt"
            concat_file.write_text(
                "".join(f"file '{p.as_posix()}'\n" for p in segment_paths),
                encoding="utf-8",
            )
            final_path = folder / f"c_{uuid.uuid4().hex}.mp4"   # c_ = joined clips (the reel's original)
            _run([
                "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
                "-i", str(concat_file), "-c", "copy", "-movflags", "+faststart",
                str(final_path),
            ], detail="Could not join video clips")

        result_info = video_render_service.probe(final_path)
        if not result_info or not result_info.get("has_video"):
            _bad("The joined video could not be verified")
        relative = final_path.relative_to(media_service.STATIC_ROOT).as_posix()
        # Match the public URL format used by media_service.
        from app.services.media_service import _public_url
        return {
            "video_url": _public_url(relative),
            "metadata": {
                "duration_seconds": float(result_info.get("duration") or total_duration),
                "width": int(result_info.get("width") or first_width),
                "height": int(result_info.get("height") or first_height),
            },
            "clips": [
                {
                    "start": item["start"],
                    "end": item["end"],
                    "duration_seconds": item["duration_seconds"],
                    "duration": item["duration_seconds"],
                    "offset_seconds": round(sum(x["duration_seconds"] for x in segments[:i]), 3),
                    "offset": round(sum(x["duration_seconds"] for x in segments[:i]), 3),
                    "filter": item["filter"],
                    "keep_audio": item["keep_audio"],
                    "audio_kept": item["keep_audio"],
                    "crop": list(item["crop"]) if item["crop"] else None,
                    "zoom": item["zoom"],
                    "position": list(item["position"]) if item["position"] else None,
                    "rotation": item["rotation"],
                    # size of the clip itself: smaller clips are padded to the first one's size
                    "source_width": item["source_width"],
                    "source_height": item["source_height"],
                }
                for i, item in enumerate(segments)
            ],
        }
    except Exception:
        if final_path is not None:
            final_path.unlink(missing_ok=True)
        raise
    finally:
        for path in saved_paths:
            path.unlink(missing_ok=True)


def keep_clips(old_state: Any, new_state: dict[str, Any] | None) -> dict[str, Any] | None:
    """An edit sends the editor's state without `clips` (where each joined
    clip lies in the file, which only the server knows): carry it over."""
    if isinstance(new_state, dict) and "clips" not in new_state and isinstance(old_state, dict) and old_state.get("clips"):
        return {**new_state, "clips": old_state["clips"]}
    return new_state


def state_with_clips(editor_state: dict[str, Any] | None, joined: dict[str, Any]) -> dict[str, Any]:
    """Merge joined clip metadata into the caller's existing editor state."""
    state = dict(editor_state or {})
    state["clips"] = joined.get("clips", [])
    metadata = joined.get("metadata") or {}
    state["duration_seconds"] = metadata.get("duration_seconds")
    state["width"] = metadata.get("width")
    state["height"] = metadata.get("height")
    return state

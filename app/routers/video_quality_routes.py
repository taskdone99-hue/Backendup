"""GET quality (rendition) APIs for Reels and long-form Videos.

    GET /api/reels/{reel_id}/qualities
    GET /api/reels/uid/{reel_uid}/qualities
    GET /api/videos/{video_id}/qualities
    GET /api/videos/uid/{video_uid}/qualities

Optional `?quality=480p` returns just that rendition (404 if it isn't
ready / can't exist for this source). The first request for a piece of
content queues real FFmpeg transcodes in the background (see
app/services/video_quality_service.py); until a rendition is produced it
is listed under `processing_qualities`, never as a URL.
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user_optional
from app.database import get_db
from app.routers.chat_routes import _video_visible_to
from app.routers.content_routes import _require_author_visible
from app.services import video_quality_service as vqs
from app.services.video_settings_service import require_reel_viewable

router = APIRouter(tags=["Video Qualities"])

_QUALITY_PATTERN = "^(" + "|".join(vqs.SUPPORTED_QUALITIES) + ")$"


def _respond(
    db: Session,
    background: BackgroundTasks,
    content_type: str,
    row,
    quality: str | None,
) -> dict:
    payload, to_generate = vqs.describe(db, content_type, row.id, row.video_url)
    if to_generate:
        background.add_task(
            vqs.generate_variants, content_type, row.id, row.video_url, to_generate, db.get_bind()
        )
    body = {
        "content_type": content_type,
        "content_id": row.id,
        "content_uid": row.video_uid,
        "thumbnail_url": row.thumbnail_url,
        "duration_seconds": row.duration_seconds,
        **payload,
    }
    if quality is None:
        return body
    match = next((q for q in payload["qualities"] if q["quality"] == quality), None)
    if match is None:
        if quality in payload["unavailable_qualities"]:
            detail = f"{quality} is not available: the source is {payload['source']['quality'] if payload['source'] else 'unreadable'}"
        elif quality in payload["processing_qualities"]:
            detail = f"{quality} is still being generated"
        else:
            detail = f"{quality} is not available"
        raise HTTPException(404, detail)
    return {**{k: body[k] for k in ("content_type", "content_id", "content_uid", "thumbnail_url",
                                     "duration_seconds", "source", "status")}, **match}


def _reel_response(db, background, reel: models.Reel | None, viewer, quality):
    if reel is None:
        raise HTTPException(404, "Reel not found")
    viewer_id = viewer.id if viewer else None
    _require_author_visible(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    return _respond(db, background, "reel", reel, quality)


def _video_response(db, background, video: models.Video | None, viewer, quality):
    viewer_id = viewer.id if viewer else None
    if video is None or not _video_visible_to(db, video, viewer_id):
        raise HTTPException(404, "Video not found")
    return _respond(db, background, "video", video, quality)


@router.get("/api/reels/uid/{reel_uid}/qualities")
def get_reel_qualities_by_uid(
    reel_uid: str,
    background: BackgroundTasks,
    quality: str | None = Query(None, pattern=_QUALITY_PATTERN),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    reel = db.query(models.Reel).filter(models.Reel.video_uid == reel_uid).first()
    return _reel_response(db, background, reel, viewer, quality)


@router.get("/api/reels/{reel_id}/qualities")
def get_reel_qualities(
    reel_id: int,
    background: BackgroundTasks,
    quality: str | None = Query(None, pattern=_QUALITY_PATTERN),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    return _reel_response(db, background, reel, viewer, quality)


@router.get("/api/videos/uid/{video_uid}/qualities")
def get_video_qualities_by_uid(
    video_uid: str,
    background: BackgroundTasks,
    quality: str | None = Query(None, pattern=_QUALITY_PATTERN),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    return _video_response(db, background, video, viewer, quality)


@router.get("/api/videos/{video_id}/qualities")
def get_video_qualities(
    video_id: int,
    background: BackgroundTasks,
    quality: str | None = Query(None, pattern=_QUALITY_PATTERN),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    video = db.query(models.Video).filter(models.Video.id == video_id).first()
    return _video_response(db, background, video, viewer, quality)


# ---------------------------------------------------------------- 10-second skip (double-tap)
#
#   POST /api/videos/uid/{video_uid}/playback/skip
#   POST /api/videos/{video_id}/playback/skip
#
# Double-tap right = forward 10 s, left = back 10 s. The new position is
# kept between 0 and the video's duration. All renditions are transcodes of
# the same source with the same duration, so the position is valid for every
# quality; the response names the rendition to keep playing.

def _playback_quality(db: Session, video: models.Video, quality: str | None):
    """The rendition being played: read-only (never starts a transcode)."""
    if quality is None or quality.lower() == "auto":
        return None
    quality = quality.lower()
    if quality == "original":
        if not video.video_url:
            raise HTTPException(404, "This video has no playable file")
        return schemas.VideoPlaybackQualityOut(quality="original", url=video.video_url)
    if quality not in vqs.SUPPORTED_QUALITIES:
        raise HTTPException(400, "quality must be auto, original or one of: " + ", ".join(vqs.SUPPORTED_QUALITIES))
    row = db.query(models.MediaVariant).filter_by(content_type="video", content_id=video.id, quality=quality).first()
    if row is None or row.status != "ready" or not row.url or row.source_url != video.video_url:
        detail = (f"{quality} is still being generated" if row is not None and row.status == "processing"
                  else f"{quality} is not available for this video")
        raise HTTPException(404, detail)
    return schemas.VideoPlaybackQualityOut(quality=quality, url=row.url, width=row.width, height=row.height)


def _skip(db: Session, video: models.Video | None, viewer, payload: schemas.VideoSkipRequest) -> schemas.VideoSkipResponse:
    viewer_id = viewer.id if viewer else None
    if video is None or not _video_visible_to(db, video, viewer_id):
        raise HTTPException(404, "Video not found")
    duration = float(video.duration_seconds or 0)
    if duration <= 0:
        raise HTTPException(409, "This video's duration isn't known yet (it may still be processing)")
    current = payload.current_position_seconds
    if current > duration + schemas.SKIP_END_TOLERANCE_SECONDS:
        raise HTTPException(400, f"current_position_seconds is past the end of the video ({duration:g} s)")
    current = min(current, duration)
    playback = _playback_quality(db, video, payload.quality)
    step = schemas.SKIP_SECONDS if payload.direction == "forward" else -schemas.SKIP_SECONDS
    position = round(max(0.0, min(duration, current + step)), 3)
    moved = round(position - current, 3)
    return schemas.VideoSkipResponse(
        message=f"Skipped {'forward' if step > 0 else 'back'} {abs(moved):g} seconds",
        video_id=video.id, video_uid=video.video_uid, direction=payload.direction, side=payload.side,
        previous_position_seconds=round(current, 3), position_seconds=position, skipped_seconds=moved,
        duration_seconds=duration, remaining_seconds=round(duration - position, 3),
        at_start=position <= 0, at_end=position >= duration, clamped=abs(moved) < schemas.SKIP_SECONDS,
        playback=playback,
    )


@router.post("/api/videos/uid/{video_uid}/playback/skip", response_model=schemas.VideoSkipResponse,
             summary="Long video: skip 10 seconds forward / back (double-tap)")
def skip_video_by_uid(
    video_uid: str,
    payload: schemas.VideoSkipRequest,
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    """Double-tap right (`direction: forward` / `side: right`) = +10 s, left = -10 s.
    Returns the updated position, never below 0 or past the duration."""
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    return _skip(db, video, viewer, payload)


@router.post("/api/videos/{video_id}/playback/skip", response_model=schemas.VideoSkipResponse,
             summary="Long video: skip 10 seconds forward / back (double-tap)")
def skip_video(
    video_id: int,
    payload: schemas.VideoSkipRequest,
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    video = db.query(models.Video).filter(models.Video.id == video_id).first()
    return _skip(db, video, viewer, payload)

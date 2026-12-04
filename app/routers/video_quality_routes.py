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

from app import models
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

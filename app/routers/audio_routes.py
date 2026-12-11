"""
Audio ("sounds") — details, which reels use a given sound, and a
trending/discovery list. See models.Audio and Reel.audio_id.

Reels get attached to an Audio row two ways: explicitly on creation
(POST /api/reels with audio_id) or implicitly when remixed
(POST /api/reels/{id}/audio-remix backfills one if the original didn't
have one yet — see content_routes.remix_reel_audio).
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app import models, schemas
from app.routers.content_routes import _to_reel_detail, _visible_authors_clause
from app.services import remix_rules, remix_service
from app.services.media_service import delete_media_file, save_upload_file
from app.services.video_settings_service import visible_reels_clause

router = APIRouter(prefix="/api/audio", tags=["audio"])


def _reels_count(db: Session, audio_id: int) -> int:
    return db.query(models.Reel).filter(models.Reel.audio_id == audio_id).count()


def _get_audio_or_404(db: Session, audio_id: int) -> models.Audio:
    audio = db.query(models.Audio).filter(models.Audio.id == audio_id).first()
    if audio is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
    return audio


@router.get("/trending", response_model=schemas.PaginatedAudioResponse)
def get_trending_audio(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    days: int = Query(7, ge=1, le=90, description="Trending window, in days"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """
    Discovery list of sounds, ranked by how many reels created in the
    trailing `days` window used them — the "audio remixes" / trending-sounds
    surface a client would show when picking a sound to remix.

    NOTE: registered before /{audio_id} for the same route-ordering reason
    documented on the reels feed/trending routes in content_routes.py.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)

    viewer_id = current_user.id if current_user else None
    # Only count reels this viewer may actually see (blocks, private accounts,
    # reel visibility), like /audio/{id} and /audio/{id}/reels do.
    counts_subq = (
        db.query(
            models.Reel.audio_id.label("audio_id"),
            func.count(models.Reel.id).label("usage_count"),
        )
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(models.Reel.audio_id.isnot(None), models.Reel.created_at >= since)
        .filter(_visible_authors_clause(db, viewer_id))
        .filter(visible_reels_clause(db, viewer_id))
        .group_by(models.Reel.audio_id)
        .subquery()
    )

    query = (
        db.query(models.Audio, counts_subq.c.usage_count)
        .join(counts_subq, models.Audio.id == counts_subq.c.audio_id)
    )
    total = query.count()
    rows = (
        query.order_by(counts_subq.c.usage_count.desc(), models.Audio.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = []
    for audio, usage_count in rows:
        out = schemas.AudioDetailOut.model_validate(audio)
        out.reels_count = usage_count
        items.append(out)

    return schemas.PaginatedAudioResponse(total=total, limit=limit, offset=offset, items=items)


@router.post("", response_model=schemas.AudioDetailOut, status_code=status.HTTP_201_CREATED)
def create_audio(
    file: UploadFile,
    title: str = Form(..., min_length=1, max_length=150),
    artist: str | None = Form(default=None, max_length=150),
    duration_seconds: int | None = Form(default=None, ge=1),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Register/upload a new sound — reuses the same storage helper as
    everything else that saves media (see save_upload_file), just with
    allow_audio=True (already used for DM voice notes)."""
    title = title.strip()
    if not title:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Sound title can't be blank")
    url, kind = save_upload_file(file, "audio", allow_audio=True)
    if kind != "audio":
        delete_media_file(url)  # an image is not a sound; don't keep the file
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Sound must be an audio file")

    audio = models.Audio(
        title=title,
        artist=artist,
        audio_url=url,
        duration_seconds=duration_seconds,
        created_by_user_id=current_user.id,
    )
    db.add(audio)
    db.commit()
    db.refresh(audio)
    remix_service.ensure_audio_media_info(db, audio)  # duration (if not sent) + waveform for the player
    db.refresh(audio)

    out = schemas.AudioDetailOut.model_validate(audio)
    out.reels_count = 0
    return out


@router.get("/saved", response_model=schemas.PaginatedSavedAudioResponse)
def get_saved_audio(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """NOTE: registered before /{audio_id} — same route-ordering reason as
    /trending above."""
    query = (
        db.query(models.Audio)
        .join(models.SavedAudio, models.SavedAudio.audio_id == models.Audio.id)
        .filter(models.SavedAudio.user_id == current_user.id)
    )
    total = query.count()
    rows = (
        query.order_by(models.SavedAudio.created_at.desc(), models.SavedAudio.id.desc()).offset(offset).limit(limit).all()
    )
    items = [schemas.AudioOut.model_validate(a) for a in rows]
    return schemas.PaginatedSavedAudioResponse(total=total, limit=limit, offset=offset, items=items)


@router.post("/{audio_id}/save", response_model=schemas.SavedAudioActionResponse)
def save_audio(
    audio_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_audio_or_404(db, audio_id)

    existing = (
        db.query(models.SavedAudio)
        .filter(models.SavedAudio.user_id == current_user.id, models.SavedAudio.audio_id == audio_id)
        .first()
    )
    if existing is None:
        db.add(models.SavedAudio(user_id=current_user.id, audio_id=audio_id))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # a concurrent save won the race: same end state
            existing = True

    return schemas.SavedAudioActionResponse(
        message="Saved" if existing is None else "Already saved", is_saved=True
    )


@router.delete("/{audio_id}/save", response_model=schemas.SavedAudioActionResponse)
def unsave_audio(
    audio_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    existing = (
        db.query(models.SavedAudio)
        .filter(models.SavedAudio.user_id == current_user.id, models.SavedAudio.audio_id == audio_id)
        .first()
    )
    if existing is not None:
        db.delete(existing)
        db.commit()

    return schemas.SavedAudioActionResponse(message="Removed", is_saved=False)


def _visible_reels_query(db: Session, audio_id: int, viewer_id: int | None):
    """Reels using this sound that the viewer may see (same rules as the
    reels feed: blocks, private accounts, reel visibility settings)."""
    return (
        db.query(models.Reel)
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(models.Reel.audio_id == audio_id)
        .filter(_visible_authors_clause(db, viewer_id))
        .filter(visible_reels_clause(db, viewer_id))
    )


def _reel_visible(db: Session, reel_id: int, viewer_id: int | None) -> bool:
    return (
        db.query(models.Reel.id)
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(models.Reel.id == reel_id)
        .filter(_visible_authors_clause(db, viewer_id))
        .filter(visible_reels_clause(db, viewer_id))
        .first()
        is not None
    )


def _share_url(reel_id: int | None) -> str | None:
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    return f"{base}/r/{reel_id}" if base and reel_id else None  # public share page of the original reel


def _audio_detail(db: Session, audio: models.Audio, viewer_id: int | None) -> schemas.AudioDetailOut:
    peaks = remix_service.ensure_audio_media_info(db, audio)
    out = schemas.AudioDetailOut.model_validate(audio)
    out.waveform = peaks
    out.is_original = bool(audio.source_reel_id or audio.source_post_id)
    out.label = "Original Audio" if out.is_original else None

    owner = remix_service.audio_owner(db, audio)
    if owner is not None:
        out.owner = schemas.AudioOwnerOut.model_validate(owner)
        out.owner.is_verified = owner.id in remix_service.verified_user_ids(db, [owner.id])
        if viewer_id is not None and viewer_id != owner.id:
            Follow = models.Follow
            out.owner.is_following = db.query(Follow.id).filter(
                Follow.follower_id == viewer_id, Follow.following_id == owner.id
            ).first() is not None
            out.owner.is_followed_by = db.query(Follow.id).filter(
                Follow.follower_id == owner.id, Follow.following_id == viewer_id
            ).first() is not None
    out.cover_url = remix_service.audio_cover_url(db, audio, owner)

    visible = _visible_reels_query(db, audio.id, viewer_id)
    out.reels_count = visible.count()
    out.remixes_count = (
        visible.filter(models.Reel.id != audio.source_reel_id) if audio.source_reel_id else visible
    ).count()
    E = models.ReelInsightEvent
    out.plays_count = db.query(func.count(E.id)).filter(
        E.event_type == "view", E.reel_id.in_(select(visible.with_entities(models.Reel.id).subquery().c.id))
    ).scalar() or 0
    if viewer_id is not None:
        out.is_saved = db.query(models.SavedAudio.id).filter(
            models.SavedAudio.user_id == viewer_id, models.SavedAudio.audio_id == audio.id
        ).first() is not None

    original = db.get(models.Reel, audio.source_reel_id) if audio.source_reel_id else None
    original_visible = original is not None and _reel_visible(db, original.id, viewer_id)
    if original_visible:
        out.original_reel = schemas.AudioOriginalReelOut.model_validate(original)
        out.share_url = _share_url(original.id)

    # Can this viewer press Remix, and where does it publish?
    reason = None
    if viewer_id is None:
        reason = "login_required"
    elif original is not None and not original_visible:
        reason = "not_available"
    else:
        try:
            if original is not None:
                remix_rules.require_reel_remixable(original, viewer_id)
            remix_rules.require_audio_reusable(db, audio, viewer_id)
        except HTTPException:
            reason = "remixing_disabled"
    out.can_remix = reason is None
    out.remix_disabled_reason = reason
    if original_visible:
        endpoint = (f"/api/reels/uid/{original.video_uid}/audio-remix" if original.video_uid
                    else f"/api/reels/{original.id}/audio-remix")
        out.remix_target = schemas.RemixTargetOut(kind="reel", endpoint=endpoint,
                                                  reel_uid=original.video_uid, audio_id=audio.id)
    elif original is None:
        out.remix_target = schemas.RemixTargetOut(kind="audio", endpoint="/api/reels", audio_id=audio.id)
    out.remix_options = schemas.RemixOptionsOut(**remix_service.remix_options(audio))
    return out


@router.get("/{audio_id}", response_model=schemas.AudioDetailOut)
def get_audio_details(
    audio_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Audio & Remixes hub header, and the Remix Camera's sound in one call:
    title / ORIGINAL AUDIO label, cover, owner (verified badge, follow
    state), remixes and plays, duration, waveform peaks for the player,
    whether you saved it, the original reel (ORIGINAL tile), whether you
    can remix it and where Remix publishes (remix_target), and the camera
    options (max length = track length, layouts, speeds, filters).
    Public; send a token for is_saved / is_following / can_remix."""
    audio = _get_audio_or_404(db, audio_id)
    return _audio_detail(db, audio, current_user.id if current_user else None)


@router.get("/{audio_id}/reels", response_model=schemas.PaginatedReelDetailResponse)
def get_reels_using_audio(
    audio_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    sort: Literal["recent", "popular"] = Query(
        "recent", description="recent = newest first (default); popular = most plays first (the remix grid)"),
    include_original: bool = Query(
        False, description="Pin the reel the sound came from as the first item (the ORIGINAL tile)"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Reels that use this sound (the Audio & Remixes grid) — respects the
    same blocked/private-account visibility rules as the main reels feed.
    Each item carries plays_count, is_original_audio and the remix layout
    (pip / top_bottom / sequence) for the tile label.
    For the hub grid call ?sort=popular&include_original=true."""
    audio = _get_audio_or_404(db, audio_id)
    viewer_id = current_user.id if current_user else None

    query = _visible_reels_query(db, audio_id, viewer_id)
    original = None
    if include_original and audio.source_reel_id:
        original = query.filter(models.Reel.id == audio.source_reel_id).first()
        query = query.filter(models.Reel.id != audio.source_reel_id)
    total = query.count() + (1 if original is not None else 0)

    if sort == "popular":
        E = models.ReelInsightEvent
        plays_sq = (
            select(E.reel_id.label("rid"), func.count(E.id).label("plays"))
            .where(E.event_type == "view").group_by(E.reel_id).subquery()
        )
        query = query.outerjoin(plays_sq, plays_sq.c.rid == models.Reel.id).order_by(
            func.coalesce(plays_sq.c.plays, 0).desc(), models.Reel.created_at.desc(), models.Reel.id.desc())
    else:
        query = query.order_by(models.Reel.created_at.desc(), models.Reel.id.desc())

    if original is not None:  # the ORIGINAL tile takes the first slot of page 1
        if offset == 0:
            reels = [original] + query.limit(limit - 1).all()
        else:
            reels = query.offset(offset - 1).limit(limit).all()
    else:
        reels = query.offset(offset).limit(limit).all()

    plays = remix_service.reel_plays(db, [r.id for r in reels])
    items = []
    for r in reels:
        item = _to_reel_detail(db, r, viewer_id)
        item.plays_count = plays.get(r.id, 0)
        item.is_original_audio = r.id == audio.source_reel_id
        items.append(item)
    return schemas.PaginatedReelDetailResponse(total=total, limit=limit, offset=offset, items=items)

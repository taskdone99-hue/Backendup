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

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, Request, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app import models, schemas
from app.routers.content_routes import _require_author_visible, _to_reel_detail, _visible_authors_clause
from app.services import content_audio_service as cas
from app.services import remix_rules, remix_service, video_render_service
from app.services.long_video_visibility import can_view_video
from app.services.media_service import delete_media_file, save_upload_file
from app.services.video_settings_service import require_reel_viewable, visible_reels_clause

router = APIRouter(prefix="/api/audio", tags=["audio"])
# Per-content audio (attach / replace / remove / preview) for reels and long
# videos, addressed by their public UIDs. No prefix: the paths live under
# /api/reels/uid/... and /api/videos/uid/... next to the other UID APIs.
content_audio_router = APIRouter(tags=["audio"])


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


class AudioExtractIn(BaseModel):
    content_type: Literal["reel", "video"]
    uid: str = Field(..., min_length=1, max_length=64, description="reel_uid or long video_uid")


def _audio_payload(db: Session, audio: models.Audio) -> dict:
    peaks = remix_service.ensure_audio_media_info(db, audio)
    db.refresh(audio)
    return {**cas.audio_summary(db, audio), "waveform": peaks}


@router.post("/voice", status_code=status.HTTP_201_CREATED)
def upload_voice_recording(
    file: UploadFile = File(..., description="Recorded / uploaded voice clip: mp3, m4a, aac, wav, webm or ogg (max 25 MB, 10 min)"),
    title: str | None = Form(default=None, max_length=150),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Upload (or send a recording of) a voice clip. It becomes a private
    sound (`audio_source: voice`) that only you can attach — use its `id` as
    `audio_id` with `audio_source=voice` on PUT .../audio or a remix.
    Response includes the waveform for the preview player."""
    audio = cas.create_voice_audio(db, file, current_user, title=title)
    db.commit()
    return _audio_payload(db, audio)


@router.post("/extract", status_code=status.HTTP_201_CREATED)
def extract_original_audio(
    payload: AudioExtractIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Extract the original soundtrack of a reel or long video (FFmpeg) as a
    reusable sound (`audio_source: original`). Idempotent: the same video
    always returns the same sound. You must be able to see the content, and
    for someone else's reel remixing must be enabled. 422 when the video has
    no audio track."""
    if payload.content_type == "reel":
        reel = db.query(models.Reel).filter(models.Reel.video_uid == payload.uid).first()
        if reel is None:
            raise HTTPException(status_code=404, detail="Reel not found")
        _require_author_visible(db, reel.user, current_user.id)
        require_reel_viewable(db, reel, current_user.id)
        remix_rules.require_reel_remixable(reel, current_user.id)
        audio = cas.get_or_create_original_audio(db, reel=reel, strict=True)
    else:
        video = db.query(models.Video).filter(models.Video.video_uid == payload.uid).first()
        if video is None or not can_view_video(video, current_user.id):
            raise HTTPException(status_code=404, detail="Video not found")
        remix_rules.require_author_visible(db, video.user, current_user.id)
        audio = cas.get_or_create_original_audio(db, video=video, strict=True)
    cas.require_audio_usable(db, audio, current_user.id)
    db.commit()
    return _audio_payload(db, audio)


@router.delete("/{audio_id}")
def delete_voice_recording(
    audio_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Delete one of your own voice recordings that isn't used anywhere (409
    while a reel / video / remix still uses it). Library and original sounds
    can't be deleted here."""
    audio = _get_audio_or_404(db, audio_id)
    cas.require_audio_visible(db, audio, current_user.id)
    cas.delete_voice_audio(db, audio, current_user)
    return {"message": "Voice recording deleted", "audio_id": audio_id}


@router.post("/{audio_id}/save", response_model=schemas.SavedAudioActionResponse)
def save_audio(
    audio_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    cas.require_audio_visible(db, _get_audio_or_404(db, audio_id), current_user.id)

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


def _share_url(reel_uid: str | None) -> str | None:
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    return f"{base}/r/{reel_uid}" if base and reel_uid else None  # public share page of the original reel (by UID)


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
        out.share_url = _share_url(original.video_uid)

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
    viewer_id = current_user.id if current_user else None
    cas.require_audio_visible(db, audio, viewer_id)  # someone else's unused voice recording
    return _audio_detail(db, audio, viewer_id)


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
    cas.require_audio_visible(db, audio, viewer_id)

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


# ---------------------------------------------------------------- per-content audio

class ContentAudioIn(BaseModel):
    """Attach or replace the sound on your reel / long video."""
    audio_source: Literal["library", "original", "voice"]
    audio_id: int | None = Field(default=None, gt=0, description="library sound or your voice recording")
    audio_start_seconds: float | None = Field(default=None, ge=0)
    source_content_type: Literal["reel", "video"] | None = Field(
        default=None, description="original only: take the soundtrack from another reel / video")
    source_uid: str | None = Field(default=None, min_length=1, max_length=64)


def _content_by_uid(db: Session, kind: str, uid: str):
    model = models.Reel if kind == "reel" else models.Video
    row = db.query(model).filter(model.video_uid == uid).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Reel not found" if kind == "reel" else "Video not found")
    return row


def _owned_content(db: Session, kind: str, uid: str, user: models.User):
    row = _content_by_uid(db, kind, uid)
    if row.user_id != user.id:
        raise HTTPException(status_code=403, detail="You can only change the audio of your own uploads")
    return row


def _viewable_content(db: Session, kind: str, uid: str, viewer_id: int | None):
    row = _content_by_uid(db, kind, uid)
    if kind == "reel":
        _require_author_visible(db, row.user, viewer_id)
        require_reel_viewable(db, row, viewer_id)
    elif not can_view_video(row, viewer_id):
        raise HTTPException(status_code=404, detail="Video not found")
    else:
        _require_author_visible(db, row.user, viewer_id)
    return row


def _original_target(db: Session, kind: str, row, payload: ContentAudioIn, user: models.User) -> dict:
    """Which video the `original` source is extracted from: this upload, or
    another visible reel / long video (source_content_type + source_uid)."""
    if payload.source_uid is None:
        if payload.source_content_type is not None:
            raise HTTPException(status_code=400, detail="source_uid is required with source_content_type")
        return {"original_reel": row} if kind == "reel" else {"original_video": row}
    src_kind = payload.source_content_type or kind
    src = _viewable_content(db, src_kind, payload.source_uid, user.id)
    if src_kind == "reel":
        remix_rules.require_reel_remixable(src, user.id)
        return {"original_reel": src}
    return {"original_video": src}


def _with_render(db: Session, kind: str, row, request: Request | None) -> dict:
    """Published uploads are re-rendered with the new sound right away
    (`render` in the response); lifecycle uploads get it on publish."""
    render = video_render_service.refresh_after_edit(db, row, request)
    db.refresh(row)
    out = cas.content_audio_out(db, kind, row)
    if render is not None:
        out["render"] = render
    return out


def _apply_audio(db: Session, kind: str, row, audio: models.Audio, start: float | None,
                 request: Request | None = None):
    row.audio_id = audio.id
    row.audio_start_seconds = cas.validate_start(audio, start)
    db.commit()
    db.refresh(row)
    return _with_render(db, kind, row, request)


def _register_content_audio(kind: str, base: str, uid_name: str):
    label = "reel" if kind == "reel" else "long video"

    @content_audio_router.get(f"{base}/{{{uid_name}}}/audio", name=f"get_{kind}_audio",
                              summary=f"Preview the {label}'s current audio")
    def get_content_audio(
        uid: str = Path(..., alias=uid_name, min_length=1, max_length=64),
        db: Session = Depends(get_db),
        current_user: models.User | None = Depends(get_current_user_optional),
    ):
        """Current sound (`audio_source`: none | library | original | voice),
        its attribution and the preview player data (URL, start offset,
        waveform). Anyone who can see the upload."""
        row = _viewable_content(db, kind, uid, current_user.id if current_user else None)
        return cas.content_audio_out(db, kind, row)

    @content_audio_router.put(f"{base}/{{{uid_name}}}/audio", name=f"set_{kind}_audio",
                              summary=f"Attach or replace the {label}'s audio")
    def set_content_audio(
        payload: ContentAudioIn,
        request: Request,
        uid: str = Path(..., alias=uid_name, min_length=1, max_length=64),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(get_current_user),
    ):
        """Owner only. `library`: audio_id of a sound. `voice`: audio_id of
        your voice recording (POST /api/audio/voice) — or use
        POST .../audio/voice to upload and attach in one call. `original`:
        the soundtrack of this upload (extracted with FFmpeg), or of another
        reel / video via source_content_type + source_uid. Replaces any
        sound already attached."""
        row = _owned_content(db, kind, uid, current_user)
        extra = _original_target(db, kind, row, payload, current_user) if payload.audio_source == "original" else {}
        if payload.audio_source == "original" and payload.audio_id is not None:
            raise HTTPException(status_code=400, detail="audio_id is not used with audio_source=original")
        audio = cas.resolve_audio(db, current_user, payload.audio_source, audio_id=payload.audio_id, **extra)
        return _apply_audio(db, kind, row, audio, payload.audio_start_seconds, request)

    @content_audio_router.post(f"{base}/{{{uid_name}}}/audio/voice", name=f"record_{kind}_voice_audio",
                               status_code=status.HTTP_201_CREATED,
                               summary=f"Upload a voice recording and attach it to the {label}")
    def record_content_voice_audio(
        request: Request,
        uid: str = Path(..., alias=uid_name, min_length=1, max_length=64),
        voice_file: UploadFile = File(..., description="mp3, m4a, aac, wav, webm or ogg (max 25 MB, 10 min)"),
        title: str | None = Form(default=None, max_length=150),
        audio_start_seconds: float | None = Form(default=None, ge=0),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(get_current_user),
    ):
        """Owner only. Upload / record a voice clip and make it this upload's
        sound (replacing any other). Same file rules as POST /api/audio/voice."""
        row = _owned_content(db, kind, uid, current_user)
        audio = cas.create_voice_audio(db, voice_file, current_user, title=title)
        try:
            start = cas.validate_start(audio, audio_start_seconds)
        except HTTPException:
            db.rollback()
            delete_media_file(audio.audio_url)
            raise
        return _apply_audio(db, kind, row, audio, start, request)

    @content_audio_router.delete(f"{base}/{{{uid_name}}}/audio", name=f"remove_{kind}_audio",
                                 summary=f"Remove the {label}'s audio")
    def remove_content_audio(
        request: Request,
        uid: str = Path(..., alias=uid_name, min_length=1, max_length=64),
        db: Session = Depends(get_db),
        current_user: models.User = Depends(get_current_user),
    ):
        """Owner only. Detaches the sound (the upload plays its own video
        audio again). The sound itself is kept; delete an unused voice
        recording with DELETE /api/audio/{audio_id}."""
        row = _owned_content(db, kind, uid, current_user)
        row.audio_id = None
        row.audio_start_seconds = None
        db.commit()
        db.refresh(row)
        return {**_with_render(db, kind, row, request), "message": "Audio removed"}


_register_content_audio("reel", "/api/reels/uid", "reel_uid")
_register_content_audio("video", "/api/videos/uid", "video_uid")

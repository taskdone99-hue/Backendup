"""
"Video" endpoints layered on top of the Reel model — this app has a single
video-content type (Reel: video_url + optional thumbnail), so /api/videos
manages the same `reels` rows that POST /api/reels creates, rather than
introducing a second, parallel entity.

Typical creation flow:

  1. POST /api/videos/upload            -> creates the reel, returns it
  2. POST /api/videos/{id}/thumbnail    -> attaches a thumbnail image
  3. PUT  /api/videos/{id}/metadata     -> sets title + description
  4. POST /api/videos/{id}/collaborators -> tags co-creators
  5. PUT  /api/videos/{id}/revenue-split -> splits ad revenue among creator + collaborators

Upload-page settings (each owner-only, each returns the saved value plus the
full updated video):

  PUT    /api/videos/{id}/language             -> spoken language
  PUT    /api/videos/{id}/ai-content           -> "AI-generated content" label
  PUT    /api/videos/{id}/engagement-settings  -> comments on/off, hide likes, hide comments
  PUT    /api/videos/{id}/audience             -> everyone | followers | close_friends
  PUT    /api/videos/{id}/age-restriction       -> 18_plus | below_18 (separate age category)
  PUT    /api/videos/{id}/visibility           -> public | private | members
  PUT    /api/videos/{id}/schedule             -> publish at a future UTC time
  DELETE /api/videos/{id}/schedule             -> cancel the schedule (goes live now)

How the settings are enforced is documented in
app/services/video_settings_service.py.

Storage: files are saved to local disk via app.services.media_service (see
that module's docstring for how to swap it for a real S3 `put_object` call
in production — nothing in the routes below needs to change either way).
"""

from datetime import datetime
from pathlib import Path
import re
import uuid
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile, status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.services.video_settings_service import normalize_age_restriction
from app import models, schemas
from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app.services.media_service import delete_media_file, generate_video_thumbnail, save_upload_file, STATIC_ROOT, _public_url
from app.services.location_service import find_or_create_location
from app.services import content_audio_service, editor_filters, editor_state_service, media_jobs, notification_events, video_render_service, video_settings_service as vss
from app.routers.media_job_routes import accepted_upload_response

router = APIRouter(prefix="/api/reel-tools", tags=["legacy reel upload settings"])
videos_router = APIRouter(
    prefix="/api/videos",
    tags=["Video Settings"]
)



def _get_owned_video_by_uid_or_404(
    db: Session, video_uid: str, current_user: models.User
) -> models.Reel:
    video = (
        db.query(models.Reel)
        .filter(models.Reel.video_uid == video_uid)
        .first()
    )
    if video is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Video not found",
        )
    if video.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only manage your own videos",
        )
    return video



def _get_owned_long_video_by_uid(
    db: Session, video_uid: str, current_user: models.User
) -> models.Video | None:
    """Long video (models.Video) with this UID, or None if there is none.
    Same 403 rule as the reel lookup for someone else's video."""
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if video is not None and video.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only manage your own videos",
        )
    return video


def _get_owned_video_or_404(
    db: Session, video_id: int, current_user: models.User
) -> models.Reel:
    """Numeric-id twin of _get_owned_video_by_uid_or_404 (404 / 403 rules identical)."""
    video = db.query(models.Reel).filter(models.Reel.id == video_id).first()
    if video is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Video not found",
        )
    if video.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only manage your own videos",
        )
    return video


from app.routers.content_routes import _to_reel_detail, _apply_reel_updates


@router.get("/audience-options")
def get_reel_audience_options(
    current_user: models.User = Depends(get_current_user),
):
    """Static choices used by the Share Reel audience picker."""
    return {
        "audiences": [
            {"value": "everyone", "label": "Everyone"},
            {"value": "followers", "label": "Followers"},
            {"value": "close_friends", "label": "Close Friends"},
        ],
        "age_restrictions": [
            {"value": "below_18", "label": "All ages"},
            {"value": "18_plus", "label": "18+"},
        ],
    }


@router.get("/collaborators/search")
def search_reel_collaborators(
    q: str = Query(..., min_length=1, max_length=50),
    limit: int = Query(10, ge=1, le=30),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Search active accounts that can be selected as reel collaborators."""
    term = f"%{q.strip()}%"
    users = (
        db.query(models.User)
        .filter(
            models.User.is_active.is_(True),
            models.User.id != current_user.id,
            (models.User.username.ilike(term) | models.User.full_name.ilike(term)),
        )
        .order_by(models.User.username.asc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "avatar_url": user.avatar_url,
        }
        for user in users
    ]


@videos_router.post("/upload", response_model=schemas.ReelDetailOut, status_code=status.HTTP_201_CREATED)
@router.post("/upload", response_model=schemas.ReelDetailOut, status_code=status.HTTP_201_CREATED)
def upload_video(
    file: UploadFile,
    title: str | None = Form(default=None, description="Required (max 150 characters)"),
    caption: str | None = Form(default=None),
    editor_state: str | None = Form(
        default=None, description=editor_state_service.EDITOR_STATE_FORM_DESCRIPTION
    ),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Header `Prefer: respond-async` answers 202 with an `upload_id`
    while the thumbnail is generated in the background (see POST /api/reels)."""
    from app.routers.content_routes import require_title
    title = require_title(title)   # mandatory, checked before the file is written
    parsed_editor_state = editor_state_service.parse_form_value(editor_state)  # before the file is written
    video_render_service.require_supported_filters(parsed_editor_state)
    process_async = request is not None and media_jobs.wants_async(request)
    url, kind = save_upload_file(file, "reels", allow_video=True)
    if kind != "video":
        delete_media_file(url)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File must be a video")

    thumbnail_url = None if process_async else generate_video_thumbnail(url)

    video = models.Reel(
        user_id=current_user.id, video_uid=str(uuid.uuid4()),
        upload_status="PROCESSING" if process_async else "PUBLISHED", upload_progress=100,
        title=title, caption=caption, video_url=url,
        thumbnail_url=thumbnail_url, editor_state=parsed_editor_state,
    )
    db.add(video)
    db.commit()
    db.refresh(video)
    if process_async:
        job = media_jobs.enqueue(db, user_id=current_user.id, target_type="reel", target_id=video.id,
                                 kind="reel_create", source_url=url)
        return accepted_upload_response(db, job, reel=_to_reel_detail(db, video, current_user.id))
    # Same as POST /api/reels: apply the edits, or convert what phones can't play.
    try:
        video_render_service.render_now(db, video, regenerate_thumbnail=True)
    except video_render_service.RenderError as exc:
        for leftover in {url, video.video_url, video.thumbnail_url} - {None}:
            delete_media_file(leftover)
        db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=video.id).delete()
        db.delete(video)
        db.commit()
        raise HTTPException(status_code=422, detail=f"Video could not be rendered: {exc}")
    notification_events.content_published(db, "reel", video.id)
    db.refresh(video)
    return _to_reel_detail(db, video, current_user.id)


def upload_thumbnail(
    video_id: int,
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_or_404(db, video_id, current_user)
    url, _kind = save_upload_file(file, "thumbnails", allow_video=False)
    video.thumbnail_url = url
    db.commit()
    return schemas.ThumbnailUploadResponse(message="Thumbnail updated", thumbnail_url=url)


def update_video_metadata(
    video_id: int,
    payload: schemas.VideoMetadataUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_or_404(db, video_id, current_user)
    updates = payload.model_dump(exclude_unset=True)
    if "title" in updates:
        video.title = updates["title"]
    if "description" in updates:
        video.caption = updates["description"]

    if "editor_state" in updates:
        video.editor_state = editor_state_service.check_object(updates["editor_state"])
        video_render_service.require_supported_filters(video.editor_state)  # 400 before the commit

    if "location" in updates:
        location = updates["location"]
        if location is None:
            video.location_name = None
            video.location_latitude = None
            video.location_longitude = None
            video.location_id = None
        else:
            loc_row = find_or_create_location(
                db,
                name=location["name"],
                latitude=location.get("latitude"),
                longitude=location.get("longitude"),
            )
            video.location_name = loc_row.name
            video.location_latitude = loc_row.latitude
            video.location_longitude = loc_row.longitude
            video.location_id = loc_row.id

    db.commit()
    if "editor_state" in updates:
        # Published reel: its file is re-rendered with the new edits.
        video_render_service.refresh_after_edit(db, video)
    db.refresh(video)
    return _to_reel_detail(db, video, current_user.id)


def add_collaborator(
    video_id: int,
    payload: schemas.CollaboratorAddRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_or_404(db, video_id, current_user)

    collaborator_user = db.query(models.User).filter(models.User.id == payload.user_id).first()
    if collaborator_user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if collaborator_user.id == video.user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The creator doesn't need to be added as a collaborator",
        )

    existing = (
        db.query(models.ReelCollaborator)
        .filter(
            models.ReelCollaborator.reel_id == video_id,
            models.ReelCollaborator.user_id == payload.user_id,
        )
        .first()
    )
    if existing is None:
        db.add(models.ReelCollaborator(reel_id=video_id, user_id=payload.user_id))
        db.commit()
        notification_events.collaborator_added(db, video_id, payload.user_id, current_user)

    collaborators = (
        db.query(models.ReelCollaborator)
        .filter(models.ReelCollaborator.reel_id == video_id)
        .all()
    )
    return schemas.CollaboratorsResponse(message="Collaborator added", collaborators=collaborators)



def update_revenue_split(
    video_id: int,
    payload: schemas.RevenueSplitUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Replace the video's entire revenue split using its numeric ID."""
    video = _get_owned_video_or_404(db, video_id, current_user)

    collaborator_ids = {
        row[0]
        for row in db.query(models.ReelCollaborator.user_id)
        .filter(models.ReelCollaborator.reel_id == video_id)
        .all()
    }
    allowed_ids = collaborator_ids | {video.user_id}

    for entry in payload.splits:
        if entry.user_id not in allowed_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"User {entry.user_id} must be the creator or a tagged "
                    "collaborator before getting a revenue share"
                ),
            )

    db.query(models.ReelRevenueShare).filter(
        models.ReelRevenueShare.reel_id == video_id
    ).delete(synchronize_session=False)

    for entry in payload.splits:
        db.add(
            models.ReelRevenueShare(
                reel_id=video_id,
                user_id=entry.user_id,
                percentage=entry.percentage,
            )
        )

    db.commit()

    splits = (
        db.query(models.ReelRevenueShare)
        .filter(models.ReelRevenueShare.reel_id == video_id)
        .all()
    )

    return schemas.RevenueSplitResponse(
        message="Revenue split updated",
        splits=[
            schemas.RevenueShareOut(
                user_id=s.user_id,
                percentage=s.percentage,
            )
            for s in splits
        ],
    )

@videos_router.put(
    "/uid/{video_uid}/revenue-split",
    response_model=schemas.RevenueSplitResponse,
)
def update_revenue_split_by_uid(
    video_uid: str,
    payload: schemas.RevenueSplitUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Replace the revenue split using the video's public UID. Works for a
    reel's video_uid and for a long video's video_uid (stored with the long
    video's settings; before this a long-video UID answered 404)."""
    if not db.query(models.Reel.id).filter(models.Reel.video_uid == video_uid).first():
        long_video = _get_owned_long_video_by_uid(db, video_uid, current_user)
        if long_video is not None:
            splits = vss.replace_long_video_revenue_split(db, long_video, payload.splits)
            return schemas.RevenueSplitResponse(
                message="Revenue split updated",
                splits=[schemas.RevenueShareOut(**s) for s in splits],
            )
    video = _get_owned_video_by_uid_or_404(db, video_uid, current_user)
    video_id = video.id

    collaborator_ids = {
        row[0]
        for row in db.query(models.ReelCollaborator.user_id)
        .filter(models.ReelCollaborator.reel_id == video_id)
        .all()
    }
    allowed_ids = collaborator_ids | {video.user_id}

    for entry in payload.splits:
        if entry.user_id not in allowed_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"User {entry.user_id} must be the creator or a tagged "
                    "collaborator before getting a revenue share"
                ),
            )

    db.query(models.ReelRevenueShare).filter(
        models.ReelRevenueShare.reel_id == video_id
    ).delete(synchronize_session=False)

    for entry in payload.splits:
        db.add(
            models.ReelRevenueShare(
                reel_id=video_id,
                user_id=entry.user_id,
                percentage=entry.percentage,
            )
        )

    db.commit()

    splits = (
        db.query(models.ReelRevenueShare)
        .filter(models.ReelRevenueShare.reel_id == video_id)
        .all()
    )

    return schemas.RevenueSplitResponse(
        message="Revenue split updated",
        splits=[
            schemas.RevenueShareOut(
                user_id=s.user_id,
                percentage=s.percentage,
            )
            for s in splits
        ],
    )



# ==========================================================================
# Upload-page settings
# ==========================================================================

def _detail(db: Session, video: models.Reel, current_user: models.User) -> schemas.ReelDetailOut:
    db.refresh(video)
    return _to_reel_detail(db, video, current_user.id)


def update_video_language(
    video_id: int,
    payload: schemas.VideoLanguageUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Saves the language chosen on the upload page. Accepts a language name
    (`English`, `Hindi`, `Telugu`...) or its ISO 639-1 code (`en`, `hi`, `te`),
    in any letter case, and stores/returns the canonical name. An empty or
    unsupported value is a 400. Owner only (403 otherwise); every other field
    of the video is left as it was.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    content_audio_service.set_original_language(db, "reel", video, payload.language)   # 409 when an audio track has it
    db.commit()
    content_audio_service.write_playlist(db, "reel", video)
    return schemas.VideoLanguageResponse(
        message="Language updated",
        reel_uid=video.video_uid,
        language=video.language,
        video=_detail(db, video, current_user),
    )

def update_video_ai_content(
    video_id: int,
    payload: schemas.VideoAIContentUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Stores the upload page's **AI-Generated Content** switch. Videos that
    predate this setting read as `ai_generated: false`. Owner only.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    video.ai_generated = payload.ai_generated
    db.commit()
    return schemas.VideoAIContentResponse(
        message="AI-generated content setting updated",
        reel_uid=video.video_uid,
        ai_generated=video.ai_generated,
        video=_detail(db, video, current_user),
    )


def update_video_engagement_settings(
    video_id: int,
    payload: schemas.VideoEngagementSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Saves the three engagement switches in one call (send all three, or only
    the ones you want to change). Owner only. Effects on the existing APIs:

    - `comments_enabled: false` — `POST /api/reels/{id}/comments` and
      `POST /api/comments/{id}/reply` return 403 for everyone, owner included.
      Existing comments are kept.
    - `hide_like_count: true` — everyone except the owner gets
      `likes_count: null` on the reel, `likes_count: null` from
      `POST /api/likes`, and 403 from `GET /api/reels/{id}/likes`.
    - `hide_comments: true` — everyone except the owner gets 403 from
      `GET /api/reels/{id}/comments` and `GET /api/comments/{id}/replies`.
      (`comments_count` is still returned.)
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    updates = payload.model_dump(exclude_unset=True)
    for field in ("comments_enabled", "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled"):
        if field in updates:
            setattr(video, field, updates[field])
    db.commit()
    return schemas.VideoEngagementSettingsResponse(
        message="Engagement settings updated",
        reel_uid=video.video_uid,
        comments_enabled=video.comments_enabled,
        hide_like_count=video.hide_like_count,
        hide_comments=video.hide_comments,
        remixing_enabled=video.remixing_enabled,
        downloads_enabled=video.downloads_enabled,
        video=_detail(db, video, current_user),
    )


def update_video_audience(
    video_id: int,
    payload: schemas.VideoAudienceUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Stores the viewer audience. Age category is separate in /age-restriction.
    Owner only. Visibility enforcement is handled by the content-access layer.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    video.audience = payload.audience.value
    db.commit()
    return schemas.VideoAudienceResponse(
        message="Audience updated",
        reel_uid=video.video_uid,
        audience=video.audience,
        video=_detail(db, video, current_user),
    )


def update_video_age_restriction(
    video_id: int,
    payload: schemas.VideoAgeRestrictionUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Update the age category independently from the viewer audience."""
    video = _get_owned_video_or_404(db, video_id, current_user)

    video.age_restriction = (
        payload.age_restriction.value
        if payload.age_restriction is not None
        else None
    )

    db.commit()
    db.refresh(video)

    return schemas.VideoAgeRestrictionResponse(
        message="Age restriction updated",
        reel_uid=video.video_uid,
        age_restriction=video.age_restriction,
        video=_detail(db, video, current_user),
    )

def update_video_visibility(
    video_id: int,
    payload: schemas.VideoVisibilityUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    - `public` — anyone who can see the owner's content (existing block /
      private-account rules still apply).
    - `private` — only the owner and credited collaborators. Everyone else
      gets 404 from the reel detail/comments/likes/share/save endpoints and
      the reel disappears from feeds, profile grids, audio/location/tag
      lists and the public `/r/{id}` page.
    - `members` — **stored, but no creator-membership system exists yet**
      (`/api/membership` is a platform subscription, not "member of creator
      X"). Until one is added, a members-only video behaves like `private`.

    Owner only.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    video.visibility = payload.visibility.value
    db.commit()
    return schemas.VideoVisibilityResponse(
        message="Visibility updated",
        reel_uid=video.video_uid,
        visibility=video.visibility,
        video=_detail(db, video, current_user),
    )


def update_video_schedule(
    video_id: int,
    payload: schemas.VideoScheduleUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    `schedule_enabled: true` needs `scheduled_at` (UTC; a value without a
    timezone offset is read as UTC) and it must be in the future (400
    otherwise). Until that moment the video is visible only to its owner and
    collaborators; at that moment it becomes visible according to its
    `visibility`. Nothing runs in a background task — the check happens on
    every read, so it survives server restarts.

    `schedule_enabled: false` clears the schedule. Changing a schedule that
    has already fired (the video went live on schedule) is a 409.
    Owner only.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    was_waiting = vss.is_schedule_pending(video)

    if not payload.schedule_enabled:
        video.schedule_enabled = False
        video.scheduled_at = None
    else:
        now = vss.utcnow()
        if vss.is_schedule_elapsed(video, now):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This video was already published on its schedule; the schedule can't be changed",
            )
        try:
            in_the_past = vss.as_utc(payload.scheduled_at) <= now
            stored = vss.to_storage_utc(payload.scheduled_at)
        except (OverflowError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="scheduled_at is out of range"
            )
        if in_the_past:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="scheduled_at must be in the future",
            )
        video.schedule_enabled = True
        video.scheduled_at = stored

    db.commit()
    if was_waiting or video.schedule_enabled:
        notification_events.content_published(db, "reel", video.id)     # now, or at the scheduled time
    return schemas.VideoScheduleResponse(
        message="Schedule updated" if video.schedule_enabled else "Schedule cleared",
        reel_uid=video.video_uid,
        schedule_enabled=video.schedule_enabled,
        scheduled_at=vss.as_utc(video.scheduled_at),
        video=_detail(db, video, current_user),
    )


def delete_video_schedule(
    video_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Removes the schedule. A video that was still waiting for its time goes
    live immediately (subject to `visibility`); one that already went live is
    unaffected. Idempotent. Owner only.
    """
    video = _get_owned_video_or_404(db, video_id, current_user)
    was_waiting = vss.is_schedule_pending(video)
    video.schedule_enabled = False
    video.scheduled_at = None
    db.commit()
    if was_waiting:
        notification_events.content_published(db, "reel", video.id)     # it just went live
    return schemas.VideoScheduleResponse(
        message="Schedule cleared",
        reel_uid=video.video_uid,
        schedule_enabled=False,
        scheduled_at=None,
        video=_detail(db, video, current_user),
    )


# ==========================================================================
# UID wrappers for published items (same behaviour as the numeric routes)
# language / audience / schedule / engagement-settings by UID are served by
# upload_uid_settings_routes (pre-publish), so they are not repeated here.
# ==========================================================================

@videos_router.put("/uid/{video_uid}/metadata", response_model=schemas.ReelDetailOut)
def update_video_metadata_by_uid(
    video_uid: str,
    payload: schemas.VideoMetadataUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_by_uid_or_404(db, video_uid, current_user)
    return update_video_metadata(video.id, payload, db, current_user)


@videos_router.put("/uid/{video_uid}/ai-content", response_model=schemas.VideoAIContentResponse)
def update_video_ai_content_by_uid(
    video_uid: str,
    payload: schemas.VideoAIContentUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_by_uid_or_404(db, video_uid, current_user)
    return update_video_ai_content(video.id, payload, db, current_user)


@videos_router.put("/uid/{video_uid}/age-restriction")
def update_video_age_restriction_by_uid(
    video_uid: str,
    payload: schemas.VideoAgeRestrictionUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Reel UID -> reel row; otherwise a long-form Video UID (pre- or post-publish)."""
    reel = db.query(models.Reel).filter(models.Reel.video_uid == video_uid).first()
    if reel is not None:
        video = _get_owned_video_by_uid_or_404(db, video_uid, current_user)
        return update_video_age_restriction(video.id, payload, db, current_user)

    long_video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if long_video is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    if long_video.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only manage your own videos",
        )
    long_video.age_restriction = (
        payload.age_restriction.value if payload.age_restriction is not None else None
    )
    db.commit()
    return {
        "message": "Age restriction updated",
        "video_uid": long_video.video_uid,
        "age_restriction": long_video.age_restriction,
    }


@videos_router.put("/uid/{video_uid}/visibility", response_model=schemas.VideoVisibilityResponse)
def update_video_visibility_by_uid(
    video_uid: str,
    payload: schemas.VideoVisibilityUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    video = _get_owned_video_by_uid_or_404(db, video_uid, current_user)
    return update_video_visibility(video.id, payload, db, current_user)


# ==========================================================================
# Additional Krizil upload-page workflows: captions, drafts, comment-to-DM
# ==========================================================================

def _get_owned_draft_or_404(db: Session, draft_id: int, current_user: models.User) -> models.ReelDraft:
    draft = db.query(models.ReelDraft).filter(models.ReelDraft.id == draft_id).first()
    if draft is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    if draft.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only manage your own drafts")
    return draft


def _apply_draft_share_fields(db: Session, draft: models.ReelDraft, current_user: models.User, values: dict) -> None:
    """Share Reel fields on a draft: hashtags, tagged people, location, scheduled_at.
    Only keys present in `values` change; None / [] clears. Same rules as
    POST /api/reels/initiate (tag permissions) and the reel schedule API."""
    if "hashtags" in values:
        draft.hashtags = values["hashtags"] or None
    if "tag_user_ids" in values:
        ids = list(dict.fromkeys(values["tag_user_ids"] or []))
        if ids:
            # 404 unknown users / 403 not allowed to tag them — before saving.
            from app.services import tag_service
            tag_service.assert_can_tag(db, current_user, "reel",
                                       SimpleNamespace(user=current_user, visibility="public"), ids)
        draft.tag_user_ids = ids or None
    if "location_id" in values and values["location_id"] is not None:
        loc = db.get(models.Location, values["location_id"])
        if loc is None:
            raise HTTPException(status_code=404, detail=f"Location {values['location_id']} not found")
        draft.location_id = loc.id
        draft.location_name = loc.name
    elif "location_id" in values or "location_name" in values:
        name = (values.get("location_name") or "").strip()
        draft.location_id = None
        draft.location_name = name or None
    if "scheduled_at" in values:
        when = values["scheduled_at"]
        if when is None:
            draft.scheduled_at = None
        else:
            try:
                in_the_past = vss.as_utc(when) <= vss.utcnow()
                stored = vss.to_storage_utc(when)
            except (OverflowError, ValueError):
                raise HTTPException(status_code=400, detail="scheduled_at is out of range")
            if in_the_past:
                raise HTTPException(status_code=400, detail="scheduled_at must be in the future")
            draft.scheduled_at = stored


def _draft_share_form_values(hashtags, tagged_people, location_name, location_id, scheduled_at) -> dict:
    """Multipart form -> values for _apply_draft_share_fields (lists accept a
    JSON array or comma-separated text, like POST /api/reels/initiate)."""
    from app.routers.upload_lifecycle_routes import _parse_form_list
    values: dict = {}
    try:
        if hashtags not in (None, ""):
            values["hashtags"] = schemas.ReelUpdate.normalize_hashtags(_parse_form_list(hashtags, "hashtags"))
        if tagged_people not in (None, ""):
            ids = _parse_form_list(tagged_people, "tagged_people", numeric=True)
            if len(ids) > 20:
                raise HTTPException(400, "A maximum of 20 tagged people is allowed")
            values["tag_user_ids"] = ids
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    if location_id is not None:
        values["location_id"] = location_id
    if location_name not in (None, ""):
        values["location_name"] = location_name
    if scheduled_at not in (None, ""):
        try:
            values["scheduled_at"] = TypeAdapter(datetime).validate_python(scheduled_at)
        except ValidationError:
            raise HTTPException(status_code=400,
                                detail="scheduled_at must be an ISO 8601 date-time, e.g. 2030-01-01T10:00:00Z")
    return values


_CAPTION_CUE_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}")


def _caption_track_for_language(db: Session, reel_id: int, canonical_language: str):
    """The reel's existing track for this language, including legacy rows
    stored before language normalization (e.g. "en" or "EN" for "English")."""
    for track in db.query(models.ReelCaptionTrack).filter(models.ReelCaptionTrack.reel_id == reel_id).all():
        try:
            if vss.normalize_language(track.language) == canonical_language:
                return track
        except ValueError:
            continue  # legacy free-text language that maps to nothing: leave it alone
    return None


def upload_reel_captions(
    video_id: int,
    file: UploadFile,
    language: str = Form(..., min_length=2, max_length=50),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Upload an SRT or VTT subtitle track. One track per language; re-upload replaces it."""
    video = _get_owned_video_or_404(db, video_id, current_user)
    filename = (file.filename or "").lower()
    extension = Path(filename).suffix
    if extension not in {".srt", ".vtt"}:
        raise HTTPException(status_code=400, detail="Caption file must use .srt or .vtt format")
    raw = file.file.read(5 * 1024 * 1024 + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="Caption file is empty")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Caption file exceeds 5 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Caption file must be UTF-8 text")
    if extension == ".vtt" and not text.lstrip().startswith("WEBVTT"):
        raise HTTPException(status_code=400, detail="VTT files must start with WEBVTT")
    if not _CAPTION_CUE_RE.search(text):
        raise HTTPException(
            status_code=400,
            detail="Caption file has no cue timing line (e.g. 00:00:01,000 --> 00:00:02,000)",
        )
    # One track per language: "en", "EN" and "English" are the same track
    # (previously each spelling created its own row), and unknown languages
    # are rejected — same rules as the reel's spoken-language setting.
    try:
        canonical_language = vss.normalize_language(language)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    track = _caption_track_for_language(db, video.id, canonical_language)
    folder = STATIC_ROOT / "captions"
    folder.mkdir(parents=True, exist_ok=True)
    filename_out = f"{uuid.uuid4().hex}{extension}"
    new_path = folder / filename_out
    new_path.write_bytes(raw)
    url = _public_url(f"captions/{filename_out}")
    old_url = None
    if track is None:
        track = models.ReelCaptionTrack(reel_id=video.id, language=canonical_language, format=extension[1:], file_url=url)
        db.add(track)
    else:
        old_url = track.file_url
        track.language = canonical_language  # upgrade a legacy "en"/"EN" row to the canonical name
        track.format = extension[1:]
        track.file_url = url
    try:
        db.commit()
    except Exception:
        db.rollback()
        new_path.unlink(missing_ok=True)  # don't leave an orphan file behind
        raise
    if old_url and "/static/" in old_url:
        try:
            (STATIC_ROOT / old_url.split("/static/", 1)[-1]).unlink(missing_ok=True)
        except OSError:
            pass
    db.refresh(track)
    return track


def list_reel_captions(
    video_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    _get_owned_video_or_404(db, video_id, current_user)
    items = db.query(models.ReelCaptionTrack).filter(models.ReelCaptionTrack.reel_id == video_id).order_by(models.ReelCaptionTrack.language.asc()).all()
    return schemas.ReelCaptionTracksResponse(items=items)


def delete_reel_captions(
    video_id: int, caption_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    _get_owned_video_or_404(db, video_id, current_user)
    track = db.query(models.ReelCaptionTrack).filter(models.ReelCaptionTrack.id == caption_id, models.ReelCaptionTrack.reel_id == video_id).first()
    if track is None:
        raise HTTPException(status_code=404, detail="Caption track not found")
    url = track.file_url
    db.delete(track)
    db.commit()
    try:
        if "/static/" in url:
            (STATIC_ROOT / url.split("/static/", 1)[-1]).unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _check_draft_audio(db: Session, user: models.User, audio_id: int | None, start: float | None) -> float | None:
    """Same rules as POST /api/reels: the sound must be usable by this user,
    and the start offset needs a sound and must fall inside it."""
    from app.services import content_audio_service

    if audio_id is None:
        if start is not None:
            raise HTTPException(status_code=400, detail="audio_start_seconds requires audio_id")
        return None
    audio = db.get(models.Audio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="Audio not found")
    content_audio_service.require_audio_usable(db, audio, user.id)
    return content_audio_service.validate_start(audio, start)


@videos_router.post("/drafts/upload", response_model=schemas.ReelDraftOut, status_code=status.HTTP_201_CREATED)
def create_reel_draft(
    file: UploadFile,
    title: str | None = Form(default=None, max_length=150),
    description: str | None = Form(default=None, max_length=2200),
    language: str | None = Form(default=None, max_length=50),
    ai_generated: bool = Form(default=False),
    audience: str = Form(default="everyone"),
    age_restriction: str | None = Form(default=None),
    visibility: str = Form(default="private"),
    comments_enabled: bool = Form(default=True),
    hide_like_count: bool = Form(default=False),
    hide_comments: bool = Form(default=False),
    remixing_enabled: bool = Form(default=True),
    downloads_enabled: bool = Form(default=True),
    editor_state: str | None = Form(default=None, description=editor_state_service.EDITOR_STATE_FORM_DESCRIPTION),
    hashtags: str | None = Form(default=None, description="JSON array or comma-separated, max 30"),
    tagged_people: str | None = Form(default=None, description="User ids: JSON array or comma-separated, max 20"),
    location_name: str | None = Form(default=None, max_length=150),
    location_id: int | None = Form(default=None, ge=1, description="A saved location; overrides location_name"),
    scheduled_at: str | None = Form(default=None, description="ISO 8601, future; no offset = UTC"),
    audio_id: int | None = Form(default=None, gt=0, description="Selected sound (library / original / your voice recording)"),
    audio_start_seconds: float | None = Form(default=None, ge=0, description="Offset into the sound, seconds"),
    filter_id: str | None = Form(default=None, max_length=100, description="Same as POST /api/reels (kept in editor_state)"),
    playback_speed: float | None = Form(default=None, description="1, 2 or 3 — same as POST /api/reels (kept in editor_state)"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    parsed_editor_state = editor_state_service.parse_form_value(editor_state)
    editor_filters.require_valid(filter_id)   # 400 on unknown ids; the submitted value is kept (as POST /api/reels)
    # Same camera fields as POST /api/reels, stored the same way, so the
    # draft publishes (and renders) exactly like a direct upload.
    if playback_speed is not None and playback_speed not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="playback_speed must be one of 1, 2, or 3")
    extra_state = {k: v for k, v in {"filter_id": filter_id,
                                     "playback_speed": int(playback_speed) if playback_speed is not None else None}.items()
                   if v is not None}
    if extra_state:
        parsed_editor_state = editor_state_service.check_object({**(parsed_editor_state or {}), **extra_state})
    video_render_service.require_supported_filters(parsed_editor_state)
    audio_start_seconds = _check_draft_audio(db, current_user, audio_id, audio_start_seconds)
    share_values = _draft_share_form_values(hashtags, tagged_people, location_name, location_id, scheduled_at)
    if audience not in {"everyone", "followers", "close_friends"}:
        raise HTTPException(status_code=400, detail="audience must be everyone, followers or close_friends")
    age_restriction = normalize_age_restriction(age_restriction)
    if age_restriction not in {None, "18_plus", "below_18"}:
        raise HTTPException(status_code=400, detail="age_restriction must be 18_plus (18+) or below_18 (All ages)")
    if visibility not in {"public", "private", "members"}:
        raise HTTPException(status_code=400, detail="visibility must be public, private or members")
    draft = models.ReelDraft(
        user_id=current_user.id,
        title=title, caption=description, language=language, ai_generated=ai_generated, audience=audience,
        age_restriction=age_restriction, visibility=visibility, comments_enabled=comments_enabled,
        hide_like_count=hide_like_count, hide_comments=hide_comments,
        remixing_enabled=remixing_enabled, downloads_enabled=downloads_enabled,
        editor_state=parsed_editor_state, audio_id=audio_id, audio_start_seconds=audio_start_seconds,
    )
    # Validate share fields before the file is stored (nothing saved on a 4xx).
    _apply_draft_share_fields(db, draft, current_user, share_values)
    video_url, kind = save_upload_file(file, "reels", allow_video=True)
    if kind != "video":
        raise HTTPException(status_code=400, detail="File must be a video")
    draft.video_url = video_url
    draft.thumbnail_url = generate_video_thumbnail(video_url)
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


@videos_router.post("/drafts/{draft_id}/thumbnail", response_model=schemas.ReelDraftOut)
def upload_reel_draft_thumbnail(
    draft_id: int,
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Replace the cover image on an unpublished reel draft."""
    draft = _get_owned_draft_or_404(db, draft_id, current_user)
    thumbnail_url, kind = save_upload_file(file, "thumbnails", allow_video=False)
    if kind != "image":
        raise HTTPException(status_code=400, detail="Thumbnail must be an image")
    draft.thumbnail_url = thumbnail_url
    db.commit()
    db.refresh(draft)
    return draft


@videos_router.get("/drafts", response_model=list[schemas.ReelDraftOut])
def list_reel_drafts(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return db.query(models.ReelDraft).filter(models.ReelDraft.user_id == current_user.id).order_by(models.ReelDraft.updated_at.desc(), models.ReelDraft.id.desc()).all()


@videos_router.put("/drafts/{draft_id}", response_model=schemas.ReelDraftOut)
def update_reel_draft(
    draft_id: int, payload: schemas.ReelDraftUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    draft = _get_owned_draft_or_404(db, draft_id, current_user)
    values = payload.model_dump(exclude_unset=True)
    if "audio_id" in values or "audio_start_seconds" in values:
        audio_id = values.pop("audio_id", draft.audio_id)
        start = values.pop("audio_start_seconds", draft.audio_start_seconds if audio_id == draft.audio_id else None)
        if audio_id is None:
            start = None  # removing the sound clears its offset
        draft.audio_start_seconds = _check_draft_audio(db, current_user, audio_id, start)
        draft.audio_id = audio_id
    share_keys = ("hashtags", "tag_user_ids", "location_name", "location_id", "scheduled_at")
    _apply_draft_share_fields(db, draft, current_user, {k: values.pop(k) for k in share_keys if k in values})
    for key, value in values.items():
        target = "caption" if key == "description" else key
        if target in {"audience", "age_restriction", "visibility"} and value is not None:
            value = getattr(value, "value", value)  # enum -> stored string (was converted twice for visibility)
        if target == "editor_state":
            value = editor_state_service.check_object(value)
            video_render_service.require_supported_filters(value)
        setattr(draft, target, value)
    db.commit()
    db.refresh(draft)
    return draft


@videos_router.delete("/drafts/{draft_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_reel_draft(draft_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    draft = _get_owned_draft_or_404(db, draft_id, current_user)
    db.delete(draft)
    db.commit()
    return None


@videos_router.post("/drafts/{draft_id}/publish", response_model=schemas.ReelDraftPublishResponse, status_code=status.HTTP_201_CREATED)
def publish_reel_draft(draft_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    draft = _get_owned_draft_or_404(db, draft_id, current_user)
    if not draft.video_url:
        raise HTTPException(status_code=400, detail="A video is required before publishing")
    if not (draft.title or "").strip():
        raise HTTPException(status_code=400, detail="Add a title before publishing")
    reel = models.Reel(
        user_id=current_user.id, video_uid=str(uuid.uuid4()), upload_status="PUBLISHED", upload_progress=100,
        video_url=draft.video_url, thumbnail_url=draft.thumbnail_url, title=draft.title, caption=draft.caption,
        language=draft.language, ai_generated=draft.ai_generated, audience=draft.audience,
        age_restriction=draft.age_restriction, visibility=draft.visibility,
        comments_enabled=draft.comments_enabled, hide_like_count=draft.hide_like_count,
        hide_comments=draft.hide_comments, remixing_enabled=draft.remixing_enabled,
        downloads_enabled=draft.downloads_enabled, editor_state=draft.editor_state,
        audio_id=draft.audio_id, audio_start_seconds=draft.audio_start_seconds,
    )
    if reel.audio_id is not None:  # the sound may have become unavailable since saving
        from app.services import content_audio_service

        audio = db.get(models.Audio, reel.audio_id)
        if audio is None:
            raise HTTPException(status_code=404, detail="Audio not found")
        content_audio_service.require_audio_usable(db, audio, current_user.id)
    db.add(reel)
    db.flush()
    # Render the draft's edits + sound into the published file. If FFmpeg
    # can't, nothing is published and the draft is kept.
    draft_video_url = draft.video_url
    try:
        render = video_render_service.apply_to_row(db, reel, source_url=draft_video_url)
    except video_render_service.RenderError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=f"Video could not be rendered: {exc}")
    # Share Reel fields go through the same code as the Edit Info screen
    # (PUT /api/reels/{id}): hashtag registration, tag permissions, locations.
    share_updates: dict = {}
    if draft.hashtags:
        share_updates["hashtags"] = list(draft.hashtags)
    if draft.tag_user_ids:
        share_updates["tag_user_ids"] = list(draft.tag_user_ids)
    if draft.location_id:
        share_updates["location_id"] = draft.location_id
    elif draft.location_name:
        share_updates["location"] = {"name": draft.location_name}
    new_tags = _apply_reel_updates(db, reel, share_updates, current_user) if share_updates else []
    # A schedule still in the future goes on the reel (hidden until then);
    # one that has already passed publishes now.
    if draft.scheduled_at is not None and vss.as_utc(draft.scheduled_at) > vss.utcnow():
        reel.schedule_enabled = True
        reel.scheduled_at = draft.scheduled_at
    draft_id_value = draft.id
    db.delete(draft)
    db.commit()
    if render is not None:
        video_render_service.record_job(db, reel, source_url=draft_video_url, status="completed", result=render)
        db.commit()
    db.refresh(reel)
    if new_tags:
        from app.services import tag_service
        tag_service.notify_new_tags_sync(db, "reel", reel.id, current_user, new_tags)
    notification_events.content_published(db, "reel", reel.id)
    return schemas.ReelDraftPublishResponse(message="Draft published", draft_id=draft_id_value, reel=_to_reel_detail(db, reel, current_user.id))


def _owned_automation_video(db: Session, video_id: int, current_user: models.User) -> models.Reel:
    return _get_owned_video_or_404(db, video_id, current_user)


def upsert_comment_dm_automation(
    video_id: int, payload: schemas.CommentDMAutomationUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    _owned_automation_video(db, video_id, current_user)
    automation = db.query(models.ReelCommentDMAutomation).filter(models.ReelCommentDMAutomation.reel_id == video_id).first()
    if automation is None:
        automation = models.ReelCommentDMAutomation(reel_id=video_id)
        db.add(automation)
    for key, value in payload.model_dump().items():
        setattr(automation, key, value)
    db.commit()
    db.refresh(automation)
    return automation


def get_comment_dm_automation(
    video_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    _owned_automation_video(db, video_id, current_user)
    return db.query(models.ReelCommentDMAutomation).filter(models.ReelCommentDMAutomation.reel_id == video_id).first()

# ==========================================================================
# Published reels — settings by reel UID (23 Dec).
#
# The numeric /api/reel-tools/{video_id}/... and /api/videos/{video_id}/...
# reel routes were removed: reels are addressed by video_uid only. These are
# their UID versions — same handlers, rules and response formats; owner only
# (404 unknown UID, 403 someone else's reel). The pre-publish UID settings
# (/api/reels/{reel_uid}/...) answer 409 for a published reel and point here.
# Metadata, ai-content, age-restriction, visibility and revenue-split already
# had reel UID routes: /api/videos/uid/{video_uid}/<setting>.
# ==========================================================================

def _reel_id_for_uid(db: Session, reel_uid: str, current_user: models.User) -> int:
    return _get_owned_video_by_uid_or_404(db, reel_uid, current_user).id


def _with_reel_uid(schema, row, reel_uid: str):
    out = schema.model_validate(row)
    out.reel_uid = reel_uid
    return out


@router.post("/uid/{reel_uid}/thumbnail", response_model=schemas.ThumbnailUploadResponse)
def upload_thumbnail_by_uid(
    reel_uid: str, file: UploadFile,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return upload_thumbnail(_reel_id_for_uid(db, reel_uid, current_user), file, db, current_user)


@router.post("/uid/{reel_uid}/collaborators", response_model=schemas.CollaboratorsResponse,
             status_code=status.HTTP_201_CREATED)
def add_collaborator_by_uid(
    reel_uid: str, payload: schemas.CollaboratorAddRequest,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return add_collaborator(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)


@router.put("/uid/{reel_uid}/language", response_model=schemas.VideoLanguageResponse)
def update_video_language_by_uid(
    reel_uid: str, payload: schemas.VideoLanguageUpdate,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return update_video_language(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)


@router.put("/uid/{reel_uid}/engagement-settings", response_model=schemas.VideoEngagementSettingsResponse)
def update_video_engagement_settings_by_uid(
    reel_uid: str, payload: schemas.VideoEngagementSettingsUpdate,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return update_video_engagement_settings(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)


@router.put("/uid/{reel_uid}/audience", response_model=schemas.VideoAudienceResponse)
def update_video_audience_by_uid(
    reel_uid: str, payload: schemas.VideoAudienceUpdate,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return update_video_audience(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)


@router.put("/uid/{reel_uid}/schedule", response_model=schemas.VideoScheduleResponse)
def update_video_schedule_by_uid(
    reel_uid: str, payload: schemas.VideoScheduleUpdate,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return update_video_schedule(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)


@router.delete("/uid/{reel_uid}/schedule", response_model=schemas.VideoScheduleResponse)
def delete_video_schedule_by_uid(
    reel_uid: str, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    return delete_video_schedule(_reel_id_for_uid(db, reel_uid, current_user), db, current_user)


@router.post("/uid/{reel_uid}/captions", response_model=schemas.ReelCaptionTrackOut,
             status_code=status.HTTP_201_CREATED)
def upload_reel_captions_by_uid(
    reel_uid: str, file: UploadFile, language: str = Form(..., min_length=2, max_length=50),
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    """Upload an SRT or VTT subtitle track. One track per language; re-upload replaces it."""
    track = upload_reel_captions(_reel_id_for_uid(db, reel_uid, current_user), file, language, db, current_user)
    return _with_reel_uid(schemas.ReelCaptionTrackOut, track, reel_uid)


@router.get("/uid/{reel_uid}/captions", response_model=schemas.ReelCaptionTracksResponse)
def list_reel_captions_by_uid(
    reel_uid: str, db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Subtitle tracks of a reel / remix, for the player. Anyone who can watch
    the reel can list them (it used to be owner-only, so viewers could never
    display captions); same rules as opening the reel: unknown UID 404,
    blocked 404, private account not followed 403, private / scheduled reel
    404. Adding, replacing and deleting tracks stay owner-only."""
    from app.routers.content_routes import _require_author_visible
    from app.services.video_settings_service import require_reel_viewable

    reel = db.query(models.Reel).filter(models.Reel.video_uid == reel_uid).first()
    if reel is None:
        raise HTTPException(status_code=404, detail="Video not found")
    viewer_id = current_user.id if current_user else None
    if viewer_id != reel.user_id:
        _require_author_visible(db, reel.user, viewer_id)
        require_reel_viewable(db, reel, viewer_id)
    items = (
        db.query(models.ReelCaptionTrack)
        .filter(models.ReelCaptionTrack.reel_id == reel.id)
        .order_by(models.ReelCaptionTrack.language.asc())
        .all()
    )
    return schemas.ReelCaptionTracksResponse(
        items=[_with_reel_uid(schemas.ReelCaptionTrackOut, t, reel_uid) for t in items])


@router.delete("/uid/{reel_uid}/captions/{caption_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_reel_captions_by_uid(
    reel_uid: str, caption_id: int, db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return delete_reel_captions(_reel_id_for_uid(db, reel_uid, current_user), caption_id, db, current_user)


@router.put("/uid/{reel_uid}/comment-dm-automation", response_model=schemas.CommentDMAutomationOut)
def upsert_comment_dm_automation_by_uid(
    reel_uid: str, payload: schemas.CommentDMAutomationUpdate,
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    row = upsert_comment_dm_automation(_reel_id_for_uid(db, reel_uid, current_user), payload, db, current_user)
    return _with_reel_uid(schemas.CommentDMAutomationOut, row, reel_uid)


@router.get("/uid/{reel_uid}/comment-dm-automation", response_model=schemas.CommentDMAutomationOut | None)
def get_comment_dm_automation_by_uid(
    reel_uid: str, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    row = get_comment_dm_automation(_reel_id_for_uid(db, reel_uid, current_user), db, current_user)
    return _with_reel_uid(schemas.CommentDMAutomationOut, row, reel_uid) if row is not None else None

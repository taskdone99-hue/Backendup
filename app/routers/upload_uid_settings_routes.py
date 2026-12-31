"""Pre-publish settings addressed by stable Reel/Video upload UIDs."""

import json

from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.services.video_settings_service import normalize_age_restriction
from app import models
from app.schemas import AudioTrackUpdate, UserSummaryOut
from app.auth import get_current_user
from app.services import video_settings_service as vss
from app.database import get_db
from app.services import clip_service, content_audio_service, engagement, long_video_visibility, notification_events, video_render_service
from app.services.media_service import delete_media_file, save_upload_file
from app.services.privacy_service import is_blocked


router = APIRouter(tags=["UID upload settings"])

ALLOWED = {
    "audience": {"everyone", "followers", "close_friends"},
    "visibility": {"public", "private", "members"},
}


def _record(db: Session, model, uid: str, user, *, allow_published: bool = False):
    """Fetch an upload by its stored UID and enforce ownership/pre-publish state.

    `allow_published` is used for long videos (models.Video): they have no
    separate published settings API (reels: /api/reel-tools/uid/{reel_uid}/...), so schedule / collaborators / cover /
    engagement settings keep working on these UID routes after publish."""
    row = db.query(model).filter(model.video_uid == uid).first()

    if row is None:
        raise HTTPException(status_code=404, detail="Upload UID not found")

    if row.user_id != user.id:
        raise HTTPException(
            status_code=403,
            detail="You can only manage your own uploads",
        )

    if row.upload_status == "PUBLISHED" and not allow_published:
        raise HTTPException(
            status_code=409,
            detail="Upload is already published; use the published-reel settings API (/api/reel-tools/uid/{reel_uid}/...)",
        )

    return row


def _get_settings(db: Session, kind: str, row):
    return (
        db.query(models.UploadUIDSettings)
        .filter_by(content_type=kind, content_id=row.id)
        .first()
    )


def _save(db: Session, kind: str, row, key: str, value):
    obj = _get_settings(db, kind, row)

    if obj is None:
        obj = models.UploadUIDSettings(
            content_type=kind,
            content_id=row.id,
            settings={},
        )
        db.add(obj)

    data = dict(obj.settings or {})
    data[key] = value
    obj.settings = data
    db.commit()
    db.refresh(obj)

    return data


def _settings_response(kind: str, uid: str, data: dict):
    uid_key = "reel_uid" if kind == "reel" else "video_uid"
    return {uid_key: uid, "settings": data}


def _uid_from_request(request: Request, uid_name: str) -> str:
    """Read the correctly named path parameter (reel_uid or video_uid)."""
    uid = request.path_params.get(uid_name)

    if not uid:
        raise HTTPException(status_code=422, detail=f"{uid_name} is required")

    return uid


def _register(kind: str, model, uid_name: str, base: str):
    def get_row(db: Session, uid: str, user, *, after_publish: bool = False):
        # after_publish only applies to long videos; reels keep the 409 and
        # use their published-ID APIs.
        return _record(db, model, uid, user, allow_published=after_publish and kind == "video")

    @router.get(f"{base}/{{{uid_name}}}/editor-state")
    def get_editor_state(
        request: Request,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)
        return {
            uid_name: uid,
            "editor_state": row.editor_state,
        }

    @router.put(f"{base}/{{{uid_name}}}/editor-state")
    def save_editor_state(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)
        if "editor_state" not in payload or not isinstance(payload["editor_state"], dict):
            raise HTTPException(
                status_code=422,
                detail="editor_state must be a JSON object",
            )
        try:
            encoded = json.dumps(payload["editor_state"], ensure_ascii=False)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="editor_state must contain valid JSON data")
        if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="editor_state cannot exceed 2 MB")
        video_render_service.require_supported_filters(payload["editor_state"])  # 400, nothing saved

        row.editor_state = clip_service.keep_clips(row.editor_state, payload["editor_state"])
        db.commit()
        db.refresh(row)
        out = {
            uid_name: uid,
            "message": "Editor state saved",
            "editor_state": row.editor_state,
        }
        # Published long videos are re-rendered with the new edits; pending
        # uploads are rendered on POST .../publish.
        render = video_render_service.refresh_after_edit(db, row, request)
        if render is not None:
            out["render"] = render
        return out

    @router.delete(f"{base}/{{{uid_name}}}/editor-state")
    def clear_editor_state(
        request: Request,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)
        row.editor_state = None
        db.commit()
        video_render_service.refresh_after_edit(db, row, request)  # back to the plain upload
        return {
            uid_name: uid,
            "message": "Editor state cleared",
            "editor_state": None,
        }

    @router.put(f"{base}/{{{uid_name}}}/audience")
    def set_audience(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)

        audience = payload.get("audience")
        if audience not in ALLOWED["audience"]:
            raise HTTPException(
                status_code=422,
                detail="audience must be everyone, followers, or close_friends",
            )

        data = _save(db, kind, row, "audience", audience)

        if kind == "reel":
            row.audience = audience
            db.commit()

        return _settings_response(kind, uid, data)

    if kind == "reel":
        # Long-form video UIDs are served by PUT /api/videos/uid/{uid}/age-restriction
        # in video_routes (registered earlier, so it takes precedence there).
        @router.put(f"{base}/{{{uid_name}}}/age-restriction")
        def set_age_restriction(
            request: Request,
            payload: dict,
            db: Session = Depends(get_db),
            user=Depends(get_current_user),
        ):
            uid = _uid_from_request(request, uid_name)
            row = get_row(db, uid, user)

            if "age_restriction" not in payload:
                raise HTTPException(status_code=422, detail="age_restriction is required")
            value = normalize_age_restriction(payload.get("age_restriction"))
            if value not in (None, "18_plus", "below_18"):
                raise HTTPException(
                    status_code=422,
                    detail="age_restriction must be 18_plus (18+), below_18 (All ages), or null",
                )

            data = _save(db, kind, row, "age_restriction", value)
            row.age_restriction = value
            db.commit()
            return _settings_response(kind, uid, data)

    @router.put(f"{base}/{{{uid_name}}}/schedule")
    def set_schedule(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user, after_publish=True)

        enabled = payload.get("schedule_enabled", True)
        scheduled_at = payload.get("scheduled_at")

        if not isinstance(enabled, bool):
            raise HTTPException(
                status_code=422,
                detail="schedule_enabled must be a boolean",
            )

        if enabled and not scheduled_at:
            raise HTTPException(
                status_code=422,
                detail="scheduled_at is required when schedule_enabled is true",
            )

        if (
            enabled
            and kind == "video"
            and row.upload_status == "PUBLISHED"
            and row.scheduled_at is not None
            and not long_video_visibility.is_schedule_pending(row)
        ):
            # Same rule as PUT /api/videos/{id}/schedule for reels: once a
            # video went live on its schedule, the schedule is history.
            raise HTTPException(
                status_code=409,
                detail="This video was already published on its schedule; the schedule can't be changed",
            )

        stored_at = None
        if enabled:
            # Parse instead of storing the raw string: a string in a DateTime
            # column crashed (SQLite) or depended on MySQL's lenient parsing.
            # Same rules as the published-ID schedule API: ISO 8601, a value
            # without an offset is UTC, and it must be in the future.
            try:
                when = TypeAdapter(datetime).validate_python(scheduled_at)
                in_the_past = vss.as_utc(when) <= vss.utcnow()
                stored_at = vss.to_storage_utc(when)
            except (ValidationError, OverflowError, ValueError):
                raise HTTPException(
                    status_code=422,
                    detail="scheduled_at must be an ISO 8601 date-time, e.g. 2030-01-01T10:00:00Z",
                )
            if in_the_past:
                raise HTTPException(status_code=422, detail="scheduled_at must be in the future")
            scheduled_at = vss.as_utc(when).isoformat().replace("+00:00", "Z")

        value = {
            "schedule_enabled": enabled,
            "scheduled_at": scheduled_at if enabled else None,
        }
        data = _save(db, kind, row, "schedule", value)

        if kind == "reel":
            row.schedule_enabled = enabled
            row.scheduled_at = stored_at
            db.commit()
        else:
            # Long video: the column is what hides it until the time comes
            # (long_video_visibility); before this, the schedule was only
            # stored in the settings JSON and the video went live on publish.
            row.scheduled_at = stored_at
            db.commit()
        if enabled:
            notification_events.content_published(db, kind, row.id)     # announced at that time

        return _settings_response(kind, uid, data)

    @router.delete(f"{base}/{{{uid_name}}}/schedule")
    def clear_schedule(
        request: Request,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user, after_publish=True)

        value = {"schedule_enabled": False, "scheduled_at": None}
        was_waiting = not notification_events.is_live(kind, row)
        data = _save(db, kind, row, "schedule", value)

        if kind == "reel":
            row.schedule_enabled = False
            row.scheduled_at = None
            db.commit()
        else:
            # A published video that was still waiting goes live now.
            row.scheduled_at = None
            db.commit()
        if was_waiting:
            notification_events.content_published(db, kind, row.id)

        return _settings_response(kind, uid, data)

    @router.put(f"{base}/{{{uid_name}}}/comment-dm-automation")
    def set_comment_dm(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)

        data = _save(db, kind, row, "comment_dm_automation", payload)
        return _settings_response(kind, uid, data)

    @router.get(f"{base}/{{{uid_name}}}/comment-dm-automation")
    def get_comment_dm(
        request: Request,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user)

        obj = _get_settings(db, kind, row)
        value = (
            (obj.settings or {}).get("comment_dm_automation", {})
            if obj
            else {}
        )

        return _settings_response(kind, uid, value)

    @router.post(f"{base}/{{{uid_name}}}/collaborators")
    def add_collaborator(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user, after_publish=True)

        collaborator_id = payload.get("user_id")
        if (
            not isinstance(collaborator_id, int)
            or isinstance(collaborator_id, bool)
            or collaborator_id <= 0
        ):
            raise HTTPException(
                status_code=422,
                detail="user_id must be a positive integer",
            )

        collaborator = (
            db.query(models.User)
            .filter(models.User.id == collaborator_id)
            .first()
        )
        if collaborator is None:
            raise HTTPException(
                status_code=404,
                detail="Collaborator user not found",
            )
        if collaborator_id == row.user_id:
            raise HTTPException(
                status_code=400,
                detail="You can't add yourself as a collaborator",
            )
        if is_blocked(db, row.user_id, collaborator_id):
            raise HTTPException(
                status_code=403,
                detail="You can't add this user as a collaborator",
            )

        obj = _get_settings(db, kind, row)
        current = (
            list((obj.settings or {}).get("collaborators", []))
            if obj
            else []
        )

        if collaborator_id not in current:
            current.append(collaborator_id)

        data = _save(db, kind, row, "collaborators", current)
        if kind == "reel":
            notification_events.collaborator_added(db, row.id, collaborator_id, user)     # a draft: told on publish
        return _settings_response(kind, uid, data)

    if kind == "video":
        def _video_and_collaborators(db: Session, uid: str, user):
            row = db.query(model).filter(model.video_uid == uid).first()
            if row is None:
                raise HTTPException(status_code=404, detail="Upload UID not found")
            ids = vss.long_video_collaborator_ids(db, row)
            return row, ids

        @router.get(f"{base}/{{{uid_name}}}/collaborators")
        def list_collaborators(
            request: Request,
            db: Session = Depends(get_db),
            user=Depends(get_current_user),
        ):
            """Owner and the video's collaborators can see who is credited."""
            uid = _uid_from_request(request, uid_name)
            row, ids = _video_and_collaborators(db, uid, user)
            if user.id != row.user_id and user.id not in ids:
                raise HTTPException(
                    status_code=403,
                    detail="Only the owner or a collaborator can view collaborators",
                )
            users = {
                u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()
            } if ids else {}
            return {
                uid_name: uid,
                "owner_id": row.user_id,
                "collaborators": [
                    UserSummaryOut.model_validate(users[i]).model_dump()
                    for i in ids if i in users
                ],
            }

        @router.delete(f"{base}/{{{uid_name}}}/collaborators/{{user_id}}")
        def remove_collaborator(
            request: Request,
            user_id: int,
            db: Session = Depends(get_db),
            user=Depends(get_current_user),
        ):
            """The owner removes a collaborator, or a collaborator leaves."""
            uid = _uid_from_request(request, uid_name)
            row, ids = _video_and_collaborators(db, uid, user)
            if user.id != row.user_id and user.id != user_id:
                raise HTTPException(
                    status_code=403,
                    detail="Only the owner can remove other collaborators",
                )
            if user_id not in ids:
                raise HTTPException(status_code=404, detail="Collaborator not found")
            if any(s["user_id"] == user_id for s in vss.long_video_revenue_split(db, row)):
                raise HTTPException(
                    status_code=409,
                    detail="This collaborator has a revenue share; update the revenue split first",
                )
            remaining = [i for i in ids if i != user_id]
            data = vss.save_long_video_setting(db, row, "collaborators", remaining)
            return _settings_response(kind, uid, data)

    @router.put(f"{base}/{{{uid_name}}}/engagement-settings")
    def set_engagement(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user, after_publish=True)

        allowed = {
            "comments_enabled",
            "hide_like_count",
            "hide_comments",
            "remixing_enabled",
            "downloads_enabled",
        }

        if (
            not payload
            or set(payload) - allowed
            or any(not isinstance(value, bool) for value in payload.values())
        ):
            raise HTTPException(
                status_code=422,
                detail="Provide boolean engagement settings using supported fields",
            )

        data = _save(db, kind, row, "engagement_settings", payload)

        if kind == "reel":
            for key, value in payload.items():
                setattr(row, key, value)
            db.commit()
        elif "comments_enabled" in payload:
            # Long video: models.Video.allow_comments is what the comment APIs
            # check. Before this it was only stored in the settings JSON, so
            # turning comments off had no effect.
            row.allow_comments = payload["comments_enabled"]
            db.commit()

        return _settings_response(kind, uid, data)

    @router.put(f"{base}/{{{uid_name}}}/language")
    def set_language(
        request: Request,
        payload: dict,
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        # long videos: also after publishing (reels have /api/reel-tools/uid/{reel_uid}/language)
        row = get_row(db, uid, user, after_publish=True)

        language = payload.get("language")
        if (
            not isinstance(language, str)
            or not language.strip()
            or len(language.strip()) > 50
        ):
            raise HTTPException(
                status_code=422,
                detail="language is required and must be at most 50 characters",
            )

        try:
            language = content_audio_service.set_original_language(db, kind, row, language)["language"]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        db.commit()
        data = _save(db, kind, row, "language", language)
        content_audio_service.write_playlist(db, kind, row)

        return _settings_response(kind, uid, data)

    @router.post(f"{base}/{{{uid_name}}}/thumbnail")
    def upload_cover(
        request: Request,
        file: UploadFile = File(...),
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        uid = _uid_from_request(request, uid_name)
        row = get_row(db, uid, user, after_publish=True)

        url, media_kind = save_upload_file(
            file,
            "video_thumbnails",
            allow_video=False,
        )

        if media_kind != "image":
            delete_media_file(url)  # don't keep the rejected upload on disk
            raise HTTPException(
                status_code=400,
                detail="Cover must be an image",
            )

        old_url = row.thumbnail_url
        row.thumbnail_url = url
        data = _save(db, kind, row, "thumbnail_url", url)
        db.commit()
        if kind == "video" and old_url and old_url != url:
            delete_media_file(old_url)  # replaced cover (same as PUT /api/videos/{id}/thumbnail)

        return {
            **_settings_response(kind, uid, data),
            "thumbnail_url": url,
        }


_register("reel", models.Reel, "reel_uid", "/api/reels")
_register("video", models.Video, "video_uid", "/api/videos/uid")


# ---------------------------------------------------------------------------
# Multi-audio: dubbed / translated soundtracks of a published or draft video.
# Same four endpoints for reels and long videos. (content_audio_service)
# ---------------------------------------------------------------------------

@router.get("/api/audio-tracks/languages", summary="Languages for the original-language and audio-track pickers")
def audio_track_languages(user=Depends(get_current_user)):
    return {"languages": vss.language_options()}


def _register_audio_tracks(kind: str, uid_name: str, base: str):
    path = f"{base}/{{{uid_name}}}/audio-tracks"

    def content(db: Session, request: Request):
        model = models.Reel if kind == "reel" else models.Video
        return db.get(model, engagement.resolve_public_id(db, kind, request.path_params[uid_name]))

    def owned(db: Session, request: Request, user):
        row = content(db, request)
        if row.user_id != user.id:
            raise HTTPException(status_code=403, detail="You can only manage audio tracks of your own videos")
        return row

    @router.get(path, summary="Original language, audio tracks and the playlist for playback")
    def list_audio_tracks(request: Request, db: Session = Depends(get_db), user=Depends(get_current_user)):
        """The owner sees every track with its status; viewers see the ready ones."""
        row = content(db, request)
        if row.user_id != user.id:
            _require_viewable(db, kind, row, user.id)
        return content_audio_service.language_tracks_out(db, kind, row, user.id)

    @router.post(path, status_code=202, summary="Add an audio track in another language",
                 responses={400: {"description": "Bad file or language, or DURATION_MISMATCH"}, 409: {"description": "Language already used"}})
    def add_audio_track(
        request: Request,
        language_code: str = Form(..., min_length=2, max_length=50),
        file: UploadFile = File(..., description="mp3, m4a, aac, wav, webm or ogg, max 25 MB, as long as the video"),
        db: Session = Depends(get_db),
        user=Depends(get_current_user),
    ):
        row = owned(db, request, user)
        try:
            track = content_audio_service.add_language_track(db, kind, row, user, language_code, file)
        except content_audio_service.AudioLengthMismatch as exc:
            return JSONResponse(status_code=400, content={
                "message": str(exc), "code": "DURATION_MISMATCH", "audio_duration": exc.audio_seconds, "video_duration": exc.video_seconds})
        return content_audio_service.track_out(track)

    @router.patch(path + "/{track_uid}", summary="Change the language of an audio track")
    def edit_audio_track(request: Request, track_uid: str, payload: AudioTrackUpdate, db: Session = Depends(get_db), user=Depends(get_current_user)):
        row = owned(db, request, user)
        track = content_audio_service.get_language_track(db, kind, row, track_uid)
        content_audio_service.change_track_language(db, kind, row, track, payload.language_code)
        db.refresh(track)
        return content_audio_service.track_out(track)

    @router.delete(path + "/{track_uid}", summary="Remove an audio track")
    def remove_audio_track(request: Request, track_uid: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
        row = owned(db, request, user)
        content_audio_service.delete_language_track(db, kind, row, content_audio_service.get_language_track(db, kind, row, track_uid))
        return {"message": "Audio track removed", "track_uid": track_uid}


def _require_viewable(db: Session, kind: str, row, viewer_id: int) -> None:
    """Same access rules as opening the reel / long video itself."""
    from app.routers.chat_routes import _video_visible_to
    from app.services.remix_rules import require_author_visible

    if kind == "video":
        if not _video_visible_to(db, row, viewer_id):
            raise HTTPException(status_code=404, detail="Video not found")
        return
    require_author_visible(db, row.user, viewer_id)
    vss.require_reel_viewable(db, row, viewer_id)


_register_audio_tracks("reel", "reel_uid", "/api/reels/uid")
_register_audio_tracks("video", "video_uid", "/api/videos/uid")

import json
import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.database import get_db, retry_on_conflict
from app import models, schemas
from app.auth import get_current_user
from app.services.media_service import (
    STATIC_ROOT,
    _local_path_from_url,
    delete_media_file,
    save_upload_file,
)
from app.services.location_service import resolve_location_from_form
from app.services import notification_events, notification_service, story_extras_service
from app.services.privacy_service import blocked_user_ids, muted_user_ids, is_blocked, is_close_friend


router = APIRouter(prefix="/api/stories", tags=["stories"])

STORY_LIFETIME_HOURS = int(os.getenv("STORY_LIFETIME_HOURS", "24"))


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

def _active_story_query(db: Session):
    now = datetime.now(timezone.utc)

    return (
        db.query(models.Story)
        .options(
            joinedload(models.Story.user),
            joinedload(models.Story.location),
            joinedload(models.Story.mentions).joinedload(models.StoryMention.user),
            joinedload(models.Story.poll).joinedload(models.StoryPoll.options).joinedload(
                models.StoryPollOption.votes
            ),
            joinedload(models.Story.question).joinedload(models.StoryQuestion.responses),
        )
        .filter(models.Story.expires_at > now)
    )


def _optional_int(value: str | None, field_name: str) -> int | None:
    """
    Swagger multipart/form-data sends empty fields as "".
    Convert "" -> None and validate actual integer values.
    """
    if value is None or not value.strip():
        return None

    try:
        return int(value.strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be a valid integer",
        )


def _optional_float(value: str | None, field_name: str) -> float | None:
    """
    Swagger multipart/form-data sends empty fields as "".
    Convert "" -> None and validate actual numeric values.
    """
    if value is None or not value.strip():
        return None

    try:
        return float(value.strip())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be a valid number",
        )


def _to_story_out(
    story: models.Story,
    viewer_id: int | None,
) -> schemas.StoryOut:

    out = schemas.StoryOut.model_validate(story)

    out.user = schemas.UserSummaryOut.model_validate(story.user)
    out.close_friends_only = story.visibility == models.StoryVisibility.close_friends
    out.source_story_id = story.source_story_id
    out.is_reshare = story.source_story_id is not None

    out.views_count = len(story.views)
    out.reactions_count = len(story.reactions)

    if story.location_id and story.location is not None:
        out.location = schemas.LocationOut.model_validate(story.location)

    out.mentions = [
        schemas.StoryMentionOut(
            id=m.id, user=schemas.UserSummaryOut.model_validate(m.user), created_at=m.created_at
        )
        for m in story.mentions
    ]
    approved_tags = [t for t in story.tag_rows if t.is_approved]
    out.tags_count = len(approved_tags)
    out.tags = [schemas.StoryTagOut.model_validate(t) for t in approved_tags]
    if story.poll is not None:
        out.poll = story_extras_service.to_poll_out(story.poll, viewer_id)
    if story.question is not None:
        out.question = story_extras_service.to_question_out(story.question)

    if viewer_id is not None:
        out.viewed_by_me = any(
            v.viewer_id == viewer_id
            for v in story.views
        )

        my_reaction = next(
            (
                r
                for r in story.reactions
                if r.user_id == viewer_id
            ),
            None,
        )

        out.my_reaction = (
            my_reaction.emoji
            if my_reaction
            else None
        )

    return out


def _viewer_can_see_story(db: Session, story: "models.Story", viewer_id: int) -> bool:
    """The owner always sees it. Nobody blocked (either way) does. A
    close_friends-only story needs the owner's Close Friends list, and a
    private account's story needs a follower, or someone it mentions or tags."""
    if story.user_id == viewer_id:
        return True
    if is_blocked(db, story.user_id, viewer_id):
        return False
    if story.visibility == models.StoryVisibility.close_friends:
        return is_close_friend(db, story.user_id, viewer_id)
    if not story.user.is_private:
        return True
    return any(
        db.query(row.id).filter_by(**match).first() is not None
        for row, match in (
            (models.Follow, {"follower_id": viewer_id, "following_id": story.user_id}),
            (models.StoryMention, {"story_id": story.id, "user_id": viewer_id}),
            (models.StoryTag, {"story_id": story.id, "user_id": viewer_id}),
        )
    )


def _get_active_story_or_404(
    db: Session,
    story_id: int,
    viewer_id: int | None = None,
) -> models.Story:

    story = (
        _active_story_query(db)
        .filter(models.Story.id == story_id)
        .first()
    )

    if story is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story not found",
        )

    # Same "pretend it doesn't exist" treatment as a blocked user's content
    # (see is_blocked usage elsewhere in this file) — a close_friends-only
    # story is invisible, not "forbidden", to someone outside the list.
    if viewer_id is not None and not _viewer_can_see_story(db, story, viewer_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story not found",
        )

    return story


def _require_own_story(
    story: models.Story,
    current_user: models.User,
) -> None:

    if story.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only do this on your own story",
        )


def _get_or_create_direct_conversation(
    db: Session,
    user_a_id: int,
    user_b_id: int,
) -> models.Conversation:

    """
    Same reuse-existing-1:1-thread logic as
    POST /api/chat/conversations.
    """
    # Use the chat module's finder first: it also reuses chats one person
    # deleted or that an older delete left with one participant, so a story
    # reply never starts a duplicate chat.
    from app.routers.chat_routes import _find_existing_direct_conversation

    existing = _find_existing_direct_conversation(db, user_a_id, user_b_id)
    if existing is not None:
        return existing

    my_conversation_ids = select(
        models.ConversationParticipant.conversation_id
    ).where(
        models.ConversationParticipant.user_id == user_a_id
    )

    candidates = (
        db.query(models.Conversation)
        .filter(
            models.Conversation.is_group.is_(False),
            models.Conversation.id.in_(my_conversation_ids),
        )
        .all()
    )

    for conv in candidates:
        participant_ids = {
            p.user_id
            for p in conv.participants
        }

        if participant_ids == {user_a_id, user_b_id}:
            return conv

    conversation = models.Conversation(
        is_group=False,
        title=None,
    )

    db.add(conversation)
    db.flush()

    # Same message-request gating as chat_routes.get_or_create_direct_conversation:
    # user_a starts the thread (accepted); user_b gets it as a pending request
    # unless user_b already follows user_a.
    b_follows_a = (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == user_b_id,
            models.Follow.following_id == user_a_id,
        )
        .first()
        is not None
    )
    for uid in {user_a_id, user_b_id}:
        db.add(
            models.ConversationParticipant(
                conversation_id=conversation.id,
                user_id=uid,
                status=(
                    models.ParticipantStatus.pending
                    if uid == user_b_id and not b_follows_a
                    else models.ParticipantStatus.accepted
                ),
            )
        )

    db.commit()
    db.refresh(conversation)

    return conversation


def _notify_story_owner(
    db: Session,
    *,
    owner_id: int,
    actor: models.User,
    notif_type: models.NotificationType,
    message: str,
    story_id: int,
    event: str,
    **push,
) -> None:
    """
    Best-effort notification (list, live socket and push) about a story.
    No-op if actor == owner. `push`: push_body / push_title / push_data.
    """
    data = {"story_id": story_id, **push.pop("push_data", {})}
    notification_service.notify_user_sync(
        db, user_id=owner_id, actor=actor, notif_type=notif_type, message=message[:500],
        target_type="story", target_id=story_id, push_type="story", push_data=data, event=event, **push,
    )


# -------------------------------------------------------------------
# Create Story
# -------------------------------------------------------------------

@router.post(
    "",
    response_model=schemas.StoryOut,
    status_code=status.HTTP_201_CREATED,
)
def create_story(
    file: UploadFile,
    caption: str | None = Form(default=None),

    # IMPORTANT:
    # Receive multipart values as strings because Swagger sends
    # empty optional fields as "".
    location_id: str | None = Form(
        default=None,
        description="Attach an already-saved location by id",
    ),

    location_name: str | None = Form(default=None),
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),

    location_latitude: str | None = Form(default=None),
    location_longitude: str | None = Form(default=None),

    location_place_id: str | None = Form(default=None),

    mention_user_ids: str | None = Form(
        default=None, description="Comma-separated user ids to tag, e.g. '12,15'"
    ),
    poll_question: str | None = Form(default=None),
    poll_option_1: str | None = Form(default=None),
    poll_option_2: str | None = Form(default=None),
    question_prompt: str | None = Form(
        default=None, description="Adds an 'Ask me anything'-style question sticker"
    ),
    close_friends_only: bool = Form(
        default=False, description="If true, only visible to users on your Close Friends list"
    ),
    # Camera-screen editing options
    editor_state: str | None = Form(
        default=None,
        description="JSON object containing filters, crop, rotation, text, stickers, and other editor settings",
    ),
    recording_duration_seconds: float | None = Form(
        default=None, ge=0, le=600,
    ),
    timer_duration_seconds: int | None = Form(
        default=None, ge=0, le=10,
    ),
    filter_id: str | None = Form(
        default=None, max_length=100,
    ),
    playback_speed: int | None = Form(
        default=None, description="Allowed values: 1, 2, or 3",
    ),
    audio_id: int | None = Form(
        default=None, gt=0,
    ),
    audio_start_seconds: int | None = Form(
        default=None, ge=0,
    ),

    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    # ---------------------------------------------------------------
    # Convert optional multipart values
    # ---------------------------------------------------------------

    parsed_location_id = _optional_int(
        location_id,
        "location_id",
    )

    parsed_location_latitude = _optional_float(
        location_latitude,
        "location_latitude",
    )

    parsed_location_longitude = _optional_float(
        location_longitude,
        "location_longitude",
    )

    # ---------------------------------------------------------------
    # Validate coordinates
    # ---------------------------------------------------------------

    if parsed_location_latitude is not None:

        if not (
            -90
            <= parsed_location_latitude
            <= 90
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "location_latitude must be "
                    "between -90 and 90"
                ),
            )

    if parsed_location_longitude is not None:

        if not (
            -180
            <= parsed_location_longitude
            <= 180
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "location_longitude must be "
                    "between -180 and 180"
                ),
            )

    # ---------------------------------------------------------------
    # Parse mentions / poll
    # ---------------------------------------------------------------

    parsed_mention_ids: list[int] = []
    if mention_user_ids and mention_user_ids.strip():
        try:
            parsed_mention_ids = [
                int(x.strip()) for x in mention_user_ids.split(",") if x.strip()
            ]
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="mention_user_ids must be comma-separated integers, e.g. '12,15'",
            )
        existing_count = (
            db.query(models.User.id).filter(models.User.id.in_(parsed_mention_ids)).count()
        )
        if existing_count != len(set(parsed_mention_ids)):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or more mentioned users not found")

    poll_options = [o.strip() for o in (poll_option_1, poll_option_2) if o and o.strip()]
    if poll_question and len(poll_options) != 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A poll needs poll_question plus exactly two options (poll_option_1, poll_option_2)",
        )

    # ---------------------------------------------------------------
    # Resolve / create location
    # ---------------------------------------------------------------

    try:

        location = resolve_location_from_form(
            db,
            location_id=parsed_location_id,
            location_name=location_name,
            location_address=location_address,
            location_city=location_city,
            location_state=location_state,
            location_country=location_country,
            location_latitude=parsed_location_latitude,
            location_longitude=parsed_location_longitude,
            location_place_id=location_place_id,
        )

    except ValueError as e:

        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        )

    # Validate editor settings before writing story media.
    parsed_editor_state = _parse_editor_state(editor_state)
    if playback_speed is not None and playback_speed not in (1, 2, 3):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="playback_speed must be 1, 2, or 3",
        )
    if audio_start_seconds is not None and audio_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="audio_start_seconds requires audio_id",
        )

    camera_settings = {
        "recording_duration_seconds": recording_duration_seconds,
        "timer_duration_seconds": timer_duration_seconds,
        "filter_id": filter_id,
        "playback_speed": playback_speed,
        "audio_id": audio_id,
        "audio_start_seconds": audio_start_seconds,
    }
    camera_settings = {k: v for k, v in camera_settings.items() if v is not None}
    if camera_settings:
        parsed_editor_state = {**(parsed_editor_state or {}), **camera_settings}
        try:
            encoded_state = json.dumps(
                parsed_editor_state, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="editor_state must contain valid JSON values",
            )
        if len(encoded_state) > MAX_EDITOR_STATE_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="editor_state is too large",
            )

    # ---------------------------------------------------------------
    # Save uploaded story media
    # ---------------------------------------------------------------

    url, kind = save_upload_file(
        file,
        "stories",
        allow_video=True,
        playable=True,
    )

    # ---------------------------------------------------------------
    # Create story
    # ---------------------------------------------------------------

    story = models.Story(
        user_id=current_user.id,
        editor_state=parsed_editor_state,
        media_url=url,
        media_type=(
            models.MediaType.video
            if kind == "video"
            else models.MediaType.image
        ),
        caption=caption,
        expires_at=(
            datetime.now(timezone.utc)
            + timedelta(hours=STORY_LIFETIME_HOURS)
        ),
        location_id=(
            location.id
            if location
            else None
        ),
        visibility=(
            models.StoryVisibility.close_friends
            if close_friends_only
            else models.StoryVisibility.public
        ),
    )

    db.add(story)
    db.flush()

    if parsed_mention_ids:
        story_extras_service.attach_mentions(db, story, parsed_mention_ids)
    if poll_question and len(poll_options) == 2:
        story_extras_service.attach_poll(db, story, poll_question, poll_options)
    if question_prompt and question_prompt.strip():
        story_extras_service.attach_question(db, story, question_prompt.strip())

    db.commit()
    db.refresh(story)

    # Only people who were really added: attach_mentions drops repeats and
    # users whose settings don't allow this author to mention them.
    for (mentioned_id,) in db.query(models.StoryMention.user_id).filter(
        models.StoryMention.story_id == story.id
    ).all():
        if _viewer_can_see_story(db, story, mentioned_id):
            _notify_story_owner(
                db,
                owner_id=mentioned_id,
                actor=current_user,
                notif_type=models.NotificationType.mention,
                message=f"{current_user.username} mentioned you in their story",
                story_id=story.id,
                event="story_mention",
                dedupe_key=f"story_mention:{story.id}",
            )
            # Also place a story card in the mentioned user's DM inbox.
            conversation = _get_or_create_direct_conversation(
                db, current_user.id, mentioned_id
            )
            db.add(models.Message(
                conversation_id=conversation.id,
                sender_id=current_user.id,
                content=f"mentioned you in their story",
                shared_story_id=story.id,
            ))
            db.commit()
    notification_service.queue_new_story(db, story)

    # Load relationships before serialization
    story = (
        _active_story_query(db)
        .filter(models.Story.id == story.id)
        .first()
    )

    return _to_story_out(
        story,
        current_user.id,
    )


# -------------------------------------------------------------------
# Story Feed
# -------------------------------------------------------------------

@router.get(
    "/feed",
    response_model=schemas.StoryFeedResponse,
)
def get_story_feed(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Active (non-expired) stories from users the current
    user follows — NOT their own.
    """

    following_ids = [
        row[0]
        for row in (
            db.query(models.Follow.following_id)
            .filter(
                models.Follow.follower_id
                == current_user.id
            )
            .all()
        )
    ]

    muted_ids = set(muted_user_ids(db, current_user.id, for_stories=True))
    following_ids = [uid for uid in following_ids if uid not in muted_ids]

    if not following_ids:
        return schemas.StoryFeedResponse(
            items=[]
        )

    stories = (
        _active_story_query(db)
        .filter(
            models.Story.user_id.in_(following_ids)
        )
        .order_by(
            models.Story.created_at.desc()
        )
        .all()
    )

    # A close_friends-only story only belongs in this feed if the viewer is
    # actually on that author's Close Friends list.
    stories = [s for s in stories if _viewer_can_see_story(db, s, current_user.id)]

    grouped: dict[
        int,
        list[models.Story]
    ] = {}

    for story in stories:
        grouped.setdefault(
            story.user_id,
            [],
        ).append(story)

    items = []

    for uid, user_stories in grouped.items():

        user = user_stories[0].user

        story_outs = [
            _to_story_out(
                s,
                current_user.id,
            )
            for s in user_stories
        ]

        has_unseen = any(
            not s.viewed_by_me
            for s in story_outs
        )

        user_summary = (
            schemas.UserSummaryOut
            .model_validate(user)
        )

        user_summary.is_following = True

        items.append(
            schemas.StoryUserFeedOut(
                user=user_summary,
                stories=story_outs,
                has_unseen=has_unseen,
            )
        )

    # Unseen stories first,
    # then most recently active.
    items.sort(
        key=lambda entry: (
            not entry.has_unseen,
            -entry.stories[0]
            .created_at
            .timestamp(),
        )
    )

    return schemas.StoryFeedResponse(
        items=items
    )


# -------------------------------------------------------------------
# My Stories
# -------------------------------------------------------------------

@router.get(
    "/mine",
    response_model=schemas.MyStoriesResponse,
)
def get_my_stories(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Logged-in user's own active stories,
    newest first.
    """

    stories = (
        _active_story_query(db)
        .filter(
            models.Story.user_id
            == current_user.id
        )
        .order_by(
            models.Story.created_at.desc()
        )
        .all()
    )

    return schemas.MyStoriesResponse(
        items=[
            _to_story_out(
                s,
                current_user.id,
            )
            for s in stories
        ]
    )


# -------------------------------------------------------------------
# Story Archive
# -------------------------------------------------------------------
#
# Every story the owner has ever posted stays queryable here after it
# expires out of the public feed/viewers/mine endpoints (see
# _active_story_query, which all of those use and which excludes anything
# past expires_at). cleanup_expired_stories.py no longer hard-deletes a
# story the moment it expires — see that file's ARCHIVE_RETENTION_DAYS —
# specifically so this endpoint has something to return.

@router.get(
    "/archive",
    response_model=schemas.PaginatedStoryResponse,
)
def get_story_archive(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Owner-only — the logged-in user's own expired stories, newest first."""
    now = datetime.now(timezone.utc)

    query = (
        db.query(models.Story)
        .options(
            joinedload(models.Story.user),
            joinedload(models.Story.location),
        )
        .filter(
            models.Story.user_id == current_user.id,
            models.Story.expires_at <= now,
        )
    )
    total = query.count()
    stories = query.order_by(models.Story.created_at.desc()).offset(offset).limit(limit).all()

    return schemas.PaginatedStoryResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[_to_story_out(s, current_user.id) for s in stories],
    )


# -------------------------------------------------------------------
# Story Drafts
# -------------------------------------------------------------------
#
# A draft is "finish this later" — saved media/caption/location, no
# expires_at, never shown in the feed/mine/archive/viewers endpoints.
# Publishing turns it into a real Story row (same expires_at logic as
# POST /api/stories) and deletes the draft.

# Ceiling on the serialized size of a draft's editor_state. The blob is
# stored verbatim and unvalidated, so without a cap one request could park an
# arbitrarily large document in the database. 2 MB is far above any real
# editor payload (text/sticker/filter parameters, not pixels); media itself
# goes through the `file` upload, never through editor_state.
MAX_EDITOR_STATE_BYTES = 2 * 1024 * 1024

EDITOR_STATE_FORM_DESCRIPTION = (
    "The story editor's full state as a JSON-encoded object (a string in this "
    "multipart form): background, media shape, text layers, positions, effects, "
    "stickers, filters, etc. Stored verbatim and returned as `editor_state` on "
    "every draft response; the server never interprets it. Omit it for a draft "
    "with no editor state (returned as null)."
)


def _reject_json_constant(name: str):
    # json.loads accepts NaN / Infinity / -Infinity by default, but they are
    # not valid JSON and MySQL's JSON column would reject them at commit time
    # (a 500). Refuse them up front instead.
    raise ValueError(f"{name} is not valid JSON")


def _parse_editor_state(raw: str | None) -> dict | None:
    """Turns the `editor_state` form field into the object to store.

    "" / missing / the JSON literal null -> None (stored as SQL NULL).
    Anything else must be a JSON *object*; the parsed value is returned
    untouched so every key the editor sent survives the round trip.
    """
    if raw is None or not raw.strip():
        return None

    if len(raw.encode("utf-8")) > MAX_EDITOR_STATE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"editor_state must be at most {MAX_EDITOR_STATE_BYTES} bytes",
        )

    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="editor_state must be valid JSON",
        )

    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="editor_state must be a JSON object",
        )
    return parsed


def _draft_location_fields(
    db: Session,
    *,
    location_id: str | None,
    location_name: str | None,
    location_address: str | None,
    location_city: str | None,
    location_state: str | None,
    location_country: str | None,
    location_latitude: str | None,
    location_longitude: str | None,
    location_place_id: str | None,
) -> dict:
    """Resolves the location_* form fields into the StoryDraft columns they
    populate. Shared by create and update so both behave identically."""
    parsed_location_id = _optional_int(location_id, "location_id")
    parsed_location_latitude = _optional_float(location_latitude, "location_latitude")
    parsed_location_longitude = _optional_float(location_longitude, "location_longitude")

    try:
        location = resolve_location_from_form(
            db,
            location_id=parsed_location_id,
            location_name=location_name,
            location_address=location_address,
            location_city=location_city,
            location_state=location_state,
            location_country=location_country,
            location_latitude=parsed_location_latitude,
            location_longitude=parsed_location_longitude,
            location_place_id=location_place_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    return {
        "location_name": location.name if location else location_name,
        "location_latitude": location.latitude if location else parsed_location_latitude,
        "location_longitude": location.longitude if location else parsed_location_longitude,
        "location_id": location.id if location else None,
    }


def _to_draft_out(draft: models.StoryDraft) -> schemas.StoryDraftOut:
    out = schemas.StoryDraftOut.model_validate(draft)
    if draft.location_id and draft.location is not None:
        out.location = schemas.LocationOut.model_validate(draft.location)
    elif draft.location_name:
        out.location = schemas.LocationOut(
            name=draft.location_name,
            latitude=draft.location_latitude,
            longitude=draft.location_longitude,
        )
    return out


def _get_own_draft_or_404(db: Session, draft_id: int, current_user: models.User) -> models.StoryDraft:
    draft = (
        db.query(models.StoryDraft)
        .filter(models.StoryDraft.id == draft_id, models.StoryDraft.user_id == current_user.id)
        .first()
    )
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Draft not found")
    return draft


@router.post("/drafts", response_model=schemas.StoryDraftOut, status_code=status.HTTP_201_CREATED)
def create_story_draft(
    file: UploadFile,
    caption: str | None = Form(default=None),
    location_id: str | None = Form(default=None),
    location_name: str | None = Form(default=None),
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),
    location_latitude: str | None = Form(default=None),
    location_longitude: str | None = Form(default=None),
    location_place_id: str | None = Form(default=None),
    close_friends_only: bool = Form(default=False),
    editor_state: str | None = Form(
        default=None,
        description=EDITOR_STATE_FORM_DESCRIPTION,
        examples=['{"version": 1, "texts": [{"text": "Hello", "x": 0.5, "y": 0.2}]}'],
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # Validate editor_state before the upload is written to disk, so a bad
    # value can't leave an orphaned file behind.
    parsed_editor_state = _parse_editor_state(editor_state)

    location_fields = _draft_location_fields(
        db,
        location_id=location_id,
        location_name=location_name,
        location_address=location_address,
        location_city=location_city,
        location_state=location_state,
        location_country=location_country,
        location_latitude=location_latitude,
        location_longitude=location_longitude,
        location_place_id=location_place_id,
    )

    url, kind = save_upload_file(file, "stories", allow_video=True, playable=True)

    draft = models.StoryDraft(
        user_id=current_user.id,
        media_url=url,
        media_type=models.MediaType.video if kind == "video" else models.MediaType.image,
        caption=caption,
        close_friends_only=close_friends_only,
        editor_state=parsed_editor_state,
        **location_fields,
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return _to_draft_out(draft)


@router.get("/drafts", response_model=schemas.PaginatedStoryDraftsResponse)
def get_story_drafts(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.StoryDraft).filter(models.StoryDraft.user_id == current_user.id)
    total = query.count()
    drafts = query.order_by(models.StoryDraft.updated_at.desc()).offset(offset).limit(limit).all()
    return schemas.PaginatedStoryDraftsResponse(
        total=total, limit=limit, offset=offset, items=[_to_draft_out(d) for d in drafts]
    )


@router.get("/drafts/{draft_id}", response_model=schemas.StoryDraftOut)
def get_story_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    draft = _get_own_draft_or_404(db, draft_id, current_user)
    return _to_draft_out(draft)


@router.patch("/drafts/{draft_id}", response_model=schemas.StoryDraftOut)
def update_story_draft(
    draft_id: int,
    file: UploadFile | None = File(
        default=None,
        description="Optional. Replaces the draft's media (e.g. the re-rendered image after an edit).",
    ),
    caption: str | None = Form(
        default=None,
        description="Omit to keep the current caption; send an empty value to clear it.",
    ),
    location_id: str | None = Form(default=None),
    location_name: str | None = Form(default=None),
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),
    location_latitude: str | None = Form(default=None),
    location_longitude: str | None = Form(default=None),
    location_place_id: str | None = Form(default=None),
    close_friends_only: bool | None = Form(default=None),
    editor_state: str | None = Form(
        default=None,
        description=(
            EDITOR_STATE_FORM_DESCRIPTION
            + " On update, the object REPLACES the stored one as a whole (it is "
            "not merged key by key). Omit or leave empty to keep the stored "
            "value; send the JSON literal `null` to clear it."
        ),
        examples=['{"version": 1, "texts": [{"text": "Hello", "x": 0.5, "y": 0.2}]}'],
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Partial update of one of your own drafts. Every field is optional and
    only the ones you send change. Location fields, when any is sent, replace
    the draft's location as a whole (same resolution rules as create)."""
    draft = _get_own_draft_or_404(db, draft_id, current_user)

    # Validate everything first so a bad field can't leave a half-applied
    # update or an orphaned upload behind.
    change_editor_state = editor_state is not None and bool(editor_state.strip())
    parsed_editor_state = _parse_editor_state(editor_state) if change_editor_state else None

    location_inputs = dict(
        location_id=location_id,
        location_name=location_name,
        location_address=location_address,
        location_city=location_city,
        location_state=location_state,
        location_country=location_country,
        location_latitude=location_latitude,
        location_longitude=location_longitude,
        location_place_id=location_place_id,
    )
    location_fields = None
    if any(v is not None and v.strip() for v in location_inputs.values()):
        location_fields = _draft_location_fields(db, **location_inputs)

    old_media_url = None
    new_media_url = None
    if file is not None and file.filename:
        new_media_url, kind = save_upload_file(file, "stories", allow_video=True, playable=True)
        old_media_url = draft.media_url
        draft.media_url = new_media_url
        draft.media_type = models.MediaType.video if kind == "video" else models.MediaType.image

    if caption is not None:
        draft.caption = caption or None
    if close_friends_only is not None:
        draft.close_friends_only = close_friends_only
    if change_editor_state:
        draft.editor_state = parsed_editor_state
    if location_fields is not None:
        for column, value in location_fields.items():
            setattr(draft, column, value)

    try:
        db.commit()
    except Exception:
        db.rollback()
        if new_media_url is not None:
            delete_media_file(new_media_url)
        raise

    # Only now that the new row is durable is it safe to drop the old file.
    if old_media_url is not None:
        delete_media_file(old_media_url)

    db.refresh(draft)
    return _to_draft_out(draft)


@router.delete("/drafts/{draft_id}", response_model=schemas.MessageResponse)
def delete_story_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    draft = _get_own_draft_or_404(db, draft_id, current_user)
    delete_media_file(draft.media_url)
    db.delete(draft)
    db.commit()
    return schemas.MessageResponse(message="Draft deleted")


@router.post("/drafts/{draft_id}/publish", response_model=schemas.StoryOut, status_code=status.HTTP_201_CREATED)
def publish_story_draft(
    draft_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Turns the draft into a live story (starts its 24h expiry clock now)
    and deletes the draft row — same one-way conversion as posting fresh,
    just skipping the re-upload."""
    draft = _get_own_draft_or_404(db, draft_id, current_user)

    story = models.Story(
        user_id=current_user.id,
        media_url=draft.media_url,
        media_type=draft.media_type,
        caption=draft.caption,
        editor_state=draft.editor_state,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=STORY_LIFETIME_HOURS),
        # Story only stores location_id (no flat name/lat/lng columns,
        # unlike StoryDraft/Reel/Post) — the draft's flat fields were just
        # a fallback for "resolve_location_from_form couldn't attach a
        # Location row", which has nothing to carry over here.
        location_id=draft.location_id,
        visibility=(
            models.StoryVisibility.close_friends
            if draft.close_friends_only
            else models.StoryVisibility.public
        ),
    )
    db.add(story)
    db.delete(draft)
    db.commit()
    db.refresh(story)
    notification_service.queue_new_story(db, story)

    story = _active_story_query(db).filter(models.Story.id == story.id).first()
    return _to_story_out(story, current_user.id)


# -------------------------------------------------------------------
# Add to your story (only users explicitly mentioned can reshare)
# -------------------------------------------------------------------

@router.post("/{story_id}/reshare", response_model=schemas.StoryOut,
             status_code=status.HTTP_201_CREATED)
def reshare_story(
    story_id: int,
    caption: str | None = Form(default=None, max_length=280),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Create a new story referencing the original, available for 24 hours.
    This is the 'Add to your story' action for users mentioned in the source.
    """
    source = _get_active_story_or_404(db, story_id, current_user.id)
    if source.user_id == current_user.id:
        raise HTTPException(status_code=400, detail="You cannot reshare your own story")
    mentioned = db.query(models.StoryMention).filter(
        models.StoryMention.story_id == source.id,
        models.StoryMention.user_id == current_user.id,
    ).first()
    tagged = db.query(models.StoryTag).filter(
        models.StoryTag.story_id == source.id,
        models.StoryTag.user_id == current_user.id,
    ).first()
    if mentioned is None and tagged is None:
        raise HTTPException(status_code=403, detail="You can only reshare a story that mentions or tags you")
    if is_blocked(db, current_user.id, source.user_id):
        raise HTTPException(status_code=404, detail="Story not found")

    story = models.Story(
        user_id=current_user.id,
        media_url=source.media_url,
        media_type=source.media_type,
        caption=caption,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=STORY_LIFETIME_HOURS),
        visibility=models.StoryVisibility.public,
        source_story_id=source.id,
    )
    db.add(story)
    db.commit()
    db.refresh(story)
    notification_service.queue_new_story(db, story)
    notification_events.story_reshared(db, source, story, current_user)
    story = _active_story_query(db).filter(models.Story.id == story.id).first()
    return _to_story_out(story, current_user.id)


# -------------------------------------------------------------------
# Get Single Story
# -------------------------------------------------------------------

@router.get(
    "/{story_id}",
    response_model=schemas.StoryOut,
)
def get_story(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    return _to_story_out(
        story,
        current_user.id,
    )


# -------------------------------------------------------------------
# Download Story Media
# -------------------------------------------------------------------

@router.get("/{story_id}/download", include_in_schema=True)
def download_story(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Download active story media after applying the normal story access checks."""
    story = _get_active_story_or_404(db, story_id, current_user.id)

    # Match the privacy behavior used by other story interactions.
    if is_blocked(db, current_user.id, story.user_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story not found",
        )

    media_path = _local_path_from_url(story.media_url)
    if media_path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story media file is not available for direct download",
        )

    # Only allow files stored in the stories upload directory; never serve an
    # arbitrary filesystem path from a URL stored in the database.
    stories_root = (STATIC_ROOT / "stories").resolve()
    resolved_path = media_path.resolve()
    try:
        resolved_path.relative_to(stories_root)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story media file not found",
        )

    if not resolved_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story media file not found",
        )

    import mimetypes

    media_type, _ = mimetypes.guess_type(resolved_path.name)
    if story.media_type == models.MediaType.video:
        media_type = media_type or "video/mp4"
    else:
        media_type = media_type or "image/jpeg"

    return FileResponse(
        path=resolved_path,
        media_type=media_type,
        filename=resolved_path.name,
        content_disposition_type="attachment",
    )


# -------------------------------------------------------------------
# Delete Story
# -------------------------------------------------------------------

@router.delete(
    "/{story_id}",
    response_model=schemas.MessageResponse,
)
def delete_story(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = (
        db.query(models.Story)
        .filter(
            models.Story.id == story_id
        )
        .first()
    )

    if story is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Story not found",
        )

    if story.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "You can only delete "
                "your own story"
            ),
        )

    media_url = story.media_url
    db.delete(story)
    db.commit()
    story_extras_service.delete_unused_story_media(db, [media_url])

    return schemas.MessageResponse(
        message="Story deleted"
    )


# -------------------------------------------------------------------
# Story View
# -------------------------------------------------------------------

@router.post(
    "/{story_id}/view",
    response_model=schemas.StoryViewResponse,
)
@retry_on_conflict
def view_story(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    existing = (
        db.query(models.StoryView)
        .filter(
            models.StoryView.story_id
            == story.id,
            models.StoryView.viewer_id
            == current_user.id,
        )
        .first()
    )

    if existing is None:

        db.add(
            models.StoryView(
                story_id=story.id,
                viewer_id=current_user.id,
            )
        )

        db.commit()

    views_count = (
        db.query(models.StoryView)
        .filter(
            models.StoryView.story_id
            == story.id
        )
        .count()
    )

    return schemas.StoryViewResponse(
        message="View recorded",
        views_count=views_count,
    )


# -------------------------------------------------------------------
# Story Viewers
# -------------------------------------------------------------------

@router.get(
    "/{story_id}/viewers",
    response_model=schemas.StoryViewersResponse,
)
def get_story_viewers(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    _require_own_story(
        story,
        current_user,
    )

    views = (
        db.query(models.StoryView)
        .options(
            joinedload(
                models.StoryView.viewer
            )
        )
        .filter(
            models.StoryView.story_id
            == story_id
        )
        .order_by(
            models.StoryView.viewed_at.desc()
        )
        .all()
    )

    items = [
        schemas.StoryViewerOut(
            id=v.viewer.id,
            user_id=v.viewer.id,
            username=v.viewer.username,
            full_name=v.viewer.full_name,
            avatar_url=v.viewer.avatar_url,
            viewed_at=v.viewed_at,
        )
        for v in views
    ]

    return schemas.StoryViewersResponse(
        views_count=len(items),
        items=items,
    )


# -------------------------------------------------------------------
# Story Reactions
# -------------------------------------------------------------------

@router.post(
    "/{story_id}/react",
    response_model=schemas.StoryOut,
)
@retry_on_conflict
def react_to_story(
    story_id: int,
    payload: schemas.StoryReactionCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    existing = (
        db.query(models.StoryReaction)
        .filter(
            models.StoryReaction.story_id
            == story_id,
            models.StoryReaction.user_id
            == current_user.id,
        )
        .first()
    )

    same_again = existing is not None and existing.emoji == payload.emoji

    if existing is not None:

        existing.emoji = payload.emoji

    else:

        db.add(
            models.StoryReaction(
                story_id=story_id,
                user_id=current_user.id,
                emoji=payload.emoji,
            )
        )

    db.commit()
    db.refresh(story)

    if not same_again:      # a repeated tap isn't news
        _notify_story_owner(
            db,
            owner_id=story.user_id,
            actor=current_user,
            notif_type=models.NotificationType.like,
            message=(
                f"{current_user.username} "
                f"reacted {payload.emoji} "
                f"to your story"
            ),
            story_id=story.id,
            event="story_reaction",
            # one row per emoji (hex: MySQL may compare emojis as equal)
            dedupe_key=f"story_reaction:{story.id}:{payload.emoji.encode().hex()[:60]}",
            group_message=lambda who: f"{who} reacted {payload.emoji} to your story",
        )

    return _to_story_out(
        story,
        current_user.id,
    )


# -------------------------------------------------------------------
# Remove Story Reaction
# -------------------------------------------------------------------

@router.delete(
    "/{story_id}/react",
    response_model=schemas.StoryOut,
)
def remove_story_reaction(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    existing = (
        db.query(models.StoryReaction)
        .filter(
            models.StoryReaction.story_id
            == story_id,
            models.StoryReaction.user_id
            == current_user.id,
        )
        .first()
    )

    if existing is not None:

        db.delete(existing)
        db.commit()
        db.refresh(story)

    return _to_story_out(
        story,
        current_user.id,
    )


# -------------------------------------------------------------------
# Story Reactions List
# -------------------------------------------------------------------

@router.get(
    "/{story_id}/reactions",
    response_model=schemas.StoryReactionsResponse,
)
def get_story_reactions(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    _require_own_story(
        story,
        current_user,
    )

    reactions = (
        db.query(models.StoryReaction)
        .filter(
            models.StoryReaction.story_id
            == story_id
        )
        .order_by(
            models.StoryReaction.created_at.desc()
        )
        .all()
    )

    items = [
        schemas.StoryReactorOut(
            id=r.user.id,
            username=r.user.username,
            avatar_url=r.user.avatar_url,
            emoji=r.emoji,
            created_at=r.created_at,
        )
        for r in reactions
    ]

    return schemas.StoryReactionsResponse(
        reactions_count=len(items),
        items=items,
    )


# -------------------------------------------------------------------
# Story Reply
# -------------------------------------------------------------------

@router.post(
    "/{story_id}/reply",
    response_model=schemas.MessageOut,
    status_code=status.HTTP_201_CREATED,
)
def reply_to_story(
    story_id: int,
    payload: schemas.StoryReplyCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Replying to a story sends a DM to its owner
    in their 1:1 conversation, tagged with the story.
    """

    story = _get_active_story_or_404(
        db,
        story_id,
        current_user.id,
    )

    if story.user_id == current_user.id:

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "You can't reply "
                "to your own story"
            ),
        )

    story_settings = db.query(models.UserCommentSettings).filter_by(user_id=story.user_id).first()
    story_audience = story_settings.allow_story_comments_from if story_settings else "people_you_follow"
    if story_audience == "off":
        raise HTTPException(status_code=403, detail="Story replies are turned off")
    if story_audience != "everyone":
        viewer_follows_owner = db.query(models.Follow).filter_by(
            follower_id=current_user.id, following_id=story.user_id
        ).first() is not None
        owner_follows_viewer = db.query(models.Follow).filter_by(
            follower_id=story.user_id, following_id=current_user.id
        ).first() is not None
        allowed = {
            "people_you_follow": viewer_follows_owner,
            "following": viewer_follows_owner,
            "your_followers": owner_follows_viewer,
            "followers": owner_follows_viewer,
            "people_you_follow_and_your_followers": viewer_follows_owner and owner_follows_viewer,
            "mutuals": viewer_follows_owner and owner_follows_viewer,
        }.get(story_audience, False)
        if not allowed:
            raise HTTPException(status_code=403, detail="You are not allowed to reply to this story")

    conversation = _get_or_create_direct_conversation(
        db,
        current_user.id,
        story.user_id,
    )

    message = models.Message(
        conversation_id=conversation.id,
        sender_id=current_user.id,
        content=payload.content,
        reply_to_story_id=story.id,
    )

    db.add(message)
    db.commit()
    db.refresh(message)

    preview = (
        payload.content
        if len(payload.content) <= 80
        else payload.content[:77] + "..."
    )

    # The reply is a chat message, so the owner's settings for this chat (mute,
    # restrict, hidden previews, chat lock) apply as for any other message.
    from app.routers.chat_routes import _notification_plan
    text = f"{current_user.username} replied to your story: {preview}"
    plan = _notification_plan(db, story.user_id, conversation.id, current_user, message, preview)
    if plan is not None:
        shows_preview = plan["push_body"] == preview
        _notify_story_owner(
            db,
            owner_id=story.user_id,
            actor=current_user,
            notif_type=models.NotificationType.message,
            message=text,
            story_id=story.id,
            push_title=plan.get("push_title"),
            push_body=text if shows_preview else plan["push_body"],
            push_data=plan["push_data"],
            event="story_reply",
        )

    return message


# -------------------------------------------------------------------
# Poll / Question stickers
# -------------------------------------------------------------------

@router.post("/{story_id}/poll/vote", response_model=schemas.StoryPollOut)
@retry_on_conflict
def vote_story_poll(
    story_id: int,
    payload: schemas.StoryPollVoteRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Casts (or changes) this viewer's vote. One vote per user per poll —
    voting again with a different option_id just moves it."""
    story = _get_active_story_or_404(db, story_id, current_user.id)
    if story.poll is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This story has no poll")

    option = next((o for o in story.poll.options if o.id == payload.option_id), None)
    if option is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Poll option not found")

    existing_vote = (
        db.query(models.StoryPollVote)
        .filter(
            models.StoryPollVote.poll_id == story.poll.id,
            models.StoryPollVote.user_id == current_user.id,
        )
        .first()
    )
    if existing_vote is not None:
        existing_vote.option_id = option.id
    else:
        db.add(models.StoryPollVote(poll_id=story.poll.id, option_id=option.id, user_id=current_user.id))
    db.commit()
    if existing_vote is None:
        notification_events.story_poll_voted(db, story, current_user)

    story = _get_active_story_or_404(db, story_id, current_user.id)
    return story_extras_service.to_poll_out(story.poll, current_user.id)


@router.post(
    "/{story_id}/question/respond",
    response_model=schemas.StoryQuestionResponseOut,
    status_code=status.HTTP_201_CREATED,
)
def respond_to_story_question(
    story_id: int,
    payload: schemas.StoryQuestionResponseIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    story = _get_active_story_or_404(db, story_id, current_user.id)
    if story.question is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This story has no question")
    if is_blocked(db, current_user.id, story.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Story not found")

    response = models.StoryQuestionResponse(
        question_id=story.question.id, user_id=current_user.id, response_text=payload.response_text
    )
    db.add(response)
    db.commit()
    db.refresh(response)

    _notify_story_owner(
        db,
        owner_id=story.user_id,
        actor=current_user,
        notif_type=models.NotificationType.other,
        message=f"{current_user.username} answered your question: {payload.response_text[:80]}",
        story_id=story.id,
        event="story_question_answer",
    )
    return schemas.StoryQuestionResponseOut(
        id=response.id,
        user=schemas.UserSummaryOut.model_validate(current_user),
        response_text=response.response_text,
        created_at=response.created_at,
    )


@router.get(
    "/{story_id}/question/responses",
    response_model=schemas.StoryQuestionResponsesResponse,
)
def get_story_question_responses(
    story_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Story-owner only — same as Instagram, where question-sticker
    answers are private to the poster, not shown publicly like poll votes."""
    story = _get_active_story_or_404(db, story_id, current_user.id)
    _require_own_story(story, current_user)
    if story.question is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This story has no question")

    return schemas.StoryQuestionResponsesResponse(
        prompt=story.question.prompt,
        items=[
            schemas.StoryQuestionResponseOut(
                id=r.id,
                user=schemas.UserSummaryOut.model_validate(r.user),
                response_text=r.response_text,
                created_at=r.created_at,
            )
            for r in sorted(story.question.responses, key=lambda r: r.created_at)
        ],
    )

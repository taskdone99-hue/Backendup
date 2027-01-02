import logging
from datetime import datetime, timezone

from fastapi import (
    APIRouter, Depends, Form, HTTPException, Query, UploadFile,
    WebSocket, WebSocketDisconnect, status
)
from typing import Literal

from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, joinedload, selectinload
from pydantic import BaseModel, Field

from app.database import get_db, SessionLocal, retry_on_conflict
from app import models, schemas
from app.services.long_video_visibility import can_view_video
from app.auth import get_current_user, get_user_from_raw_token
from app.ws_manager import manager, receive_object
from app.services.notification_service import deliver, notify_user
from app.services.privacy_service import is_blocked, is_conversation_muted, is_restricted, mute_active_clause
from app.services.media_service import save_upload_file
from app.routers.content_routes import _require_author_visible
from app.services.video_settings_service import require_reel_viewable, viewer_can_view
from app.services import chat_attachment_service, chat_option_service, engagement, notification_events
from app.services import chat_read_service, chat_streak_service, privacy_service

router = APIRouter(prefix="/api/chat", tags=["chat"])

logger = logging.getLogger(__name__)


DeleteScope = Literal["me", "everyone"]


class BulkMessageDeleteRequest(BaseModel):
    chat_id: int = Field(gt=0)
    message_ids: list[int] = Field(min_length=1, max_length=500)
    scope: DeleteScope | None = Field(None, description=(
        "me | everyone: each message is handled on its own and reported in `results`. "
        "Left out: for everyone, all or nothing."))


class BulkConversationDeleteRequest(BaseModel):
    conversation_ids: list[int] = Field(min_length=1, max_length=100)


def _message_expiry(db: Session, conversation_id: int):
    setting = db.query(models.ConversationDisappearingSetting).filter_by(
        conversation_id=conversation_id
    ).first()
    if not setting or not setting.duration_seconds:
        return None
    from datetime import timedelta
    return datetime.now(timezone.utc) + timedelta(seconds=setting.duration_seconds)


# ---- internal helpers ----

def _get_conversation_or_404(db: Session, conversation_id: int) -> models.Conversation:
    conversation = (
        db.query(models.Conversation)
        .filter(models.Conversation.id == conversation_id)
        .first()
    )
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return conversation


def _get_participant_or_403(db: Session, conversation_id: int, user_id: int) -> models.ConversationParticipant:
    participant = (
        db.query(models.ConversationParticipant)
        .filter(
            models.ConversationParticipant.conversation_id == conversation_id,
            models.ConversationParticipant.user_id == user_id,
        )
        .first()
    )
    if participant is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You're not a participant in this conversation",
        )
    return participant


def _require_participant(db: Session, conversation_id: int, user_id: int) -> None:
    _get_participant_or_403(db, conversation_id, user_id)


def _conversation_participant_ids(db: Session, conversation_id: int) -> list[int]:
    rows = (
        db.query(models.ConversationParticipant.user_id)
        .filter(models.ConversationParticipant.conversation_id == conversation_id)
        .all()
    )
    return [r[0] for r in rows]


def _reject_if_blocked_in_conversation(db: Session, conversation_id: int, sender_id: int) -> None:
    """1:1 chats: a block, in either direction, between the two people stops
    the message — same rule as content_routes.is_blocked, applied here rather
    than at conversation-creation time so it also covers a block that
    happens *after* the thread exists.

    Group chats: a block between two members does NOT stop either of them
    posting to the group (it used to: one block silenced both members for
    everyone, while admins - who can't add people blocked with them - were
    never affected). Being a participant is what allows sending; the block
    is still respected for notifications (see _create_and_dispatch_message)
    and everywhere else in the app."""
    conversation = db.get(models.Conversation, conversation_id)
    if conversation is not None and conversation.is_group:
        return
    other_ids = [uid for uid in _conversation_participant_ids(db, conversation_id) if uid != sender_id]
    for uid in other_ids:
        if is_blocked(db, sender_id, uid):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Can't send messages in this conversation"
            )


def _validate_reply_target(
    db: Session, conversation_id: int, reply_to_message_id: int | None
) -> int | None:
    if reply_to_message_id is None:
        return None
    original = (
        db.query(models.Message)
        .filter(
            models.Message.id == reply_to_message_id,
            models.Message.conversation_id == conversation_id,
        )
        .first()
    )
    if original is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="reply_to_message_id must refer to a message in this conversation",
        )
    return reply_to_message_id


def _reel_visible_to(db: Session, reel: models.Reel, viewer_id: int | None) -> bool:
    """Same visibility rule as GET /api/reels/{id} (block either way, or a
    private account the viewer doesn't follow), as a yes/no."""
    try:
        _require_author_visible(db, reel.user, viewer_id)
    except HTTPException:
        return False
    # Private / members-only / not-yet-published reels follow the owner's
    # upload-page settings (video_settings_service).
    return viewer_can_view(db, reel, viewer_id)


def _build_shared_reel_out(
    db: Session, reel_id: int, viewer_id: int | None
) -> schemas.SharedReelOut:
    """Preview for a reel shared in chat, resolved for one viewer. A deleted
    or not-visible-to-this-viewer reel comes back as is_available=False with
    no details, so a share can't expose a private account's reel to someone
    who couldn't open it directly. viewer_id=None is treated as a logged-out
    viewer (public accounts only)."""
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None or not _reel_visible_to(db, reel, viewer_id):
        # Deleted -> no reference at all; hidden -> the UID only, no details.
        return schemas.SharedReelOut(reel_uid=reel.video_uid if reel else None, is_available=False)
    return schemas.SharedReelOut(
        reel_uid=reel.video_uid,
        is_available=True,
        video_url=reel.video_url,
        thumbnail_url=reel.thumbnail_url,
        caption=reel.caption,
        duration_seconds=reel.duration_seconds,
        user=schemas.UserSummaryOut.model_validate(reel.user),
    )


def _get_shareable_reel_or_404(db: Session, reel_id: int, sender_id: int) -> models.Reel:
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reel not found")
    # You can only share what you could open yourself (404 if blocked, 403
    # if private and not followed) — same responses as GET /api/reels/{id}.
    _require_author_visible(db, reel.user, sender_id)
    require_reel_viewable(db, reel, sender_id)
    return reel


def _post_visible_to(db: Session, post: models.Post, viewer_id: int | None) -> bool:
    """Same visibility rule as GET /api/posts/{id} (block either way, or a
    private account the viewer doesn't follow), as a yes/no — mirrors
    _reel_visible_to above."""
    try:
        _require_author_visible(db, post.user, viewer_id)
    except HTTPException:
        return False
    return True


def _build_shared_post_out(
    db: Session, post_id: int, viewer_id: int | None
) -> schemas.SharedPostOut:
    """Preview for a post shared in chat, resolved for one viewer — same
    is_available fallback as _build_shared_reel_out, for the same reasons."""
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None or not _post_visible_to(db, post, viewer_id):
        return schemas.SharedPostOut(post_id=post_id, is_available=False)
    return schemas.SharedPostOut(
        post_id=post.id,
        is_available=True,
        media_url=post.media_url,
        media_type=post.media_type,
        caption=post.caption,
        user=schemas.UserSummaryOut.model_validate(post.user),
    )


def _get_shareable_post_or_404(db: Session, post_id: int, sender_id: int) -> models.Post:
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    # Same visibility rule as reels above — you can only share what you
    # could open yourself.
    _require_author_visible(db, post.user, sender_id)
    return post


def _video_visible_to(db: Session, video: models.Video, viewer_id: int | None) -> bool:
    """Same rule as GET /api/videos/uid/{uid} and the video comment APIs:
    only PUBLISHED videos; a non-public video only for its owner; plus the
    account-level block / private-account rule used for posts and reels."""
    if viewer_id is not None and viewer_id == video.user_id:
        return True
    if not can_view_video(video, viewer_id):  # draft / private / scheduled
        return False
    try:
        _require_author_visible(db, video.user, viewer_id)
    except HTTPException:
        return False
    return True


def _build_shared_video_out(
    db: Session, video_id: int, viewer_id: int | None
) -> schemas.SharedVideoOut:
    """Preview for a long video shared in chat, resolved for one viewer —
    same is_available fallback as _build_shared_reel_out."""
    video = db.query(models.Video).filter(models.Video.id == video_id).first()
    if video is None or not _video_visible_to(db, video, viewer_id):
        # Deleted -> no reference at all; hidden -> the UID only, no details.
        return schemas.SharedVideoOut(video_uid=video.video_uid if video else None, is_available=False)
    return schemas.SharedVideoOut(
        video_uid=video.video_uid,
        is_available=True,
        title=video.title,
        description=video.description,
        video_url=video.video_url,
        thumbnail_url=video.thumbnail_url,
        duration_seconds=video.duration_seconds,
        width=video.width,
        height=video.height,
        orientation=video.orientation,
        user=schemas.UserSummaryOut.model_validate(video.user),
    )


_NOT_PREFETCHED = object()


def _to_message_out(
    db: Session,
    message: models.Message,
    viewer_id: int | None = None,
    *,
    prefetched_statuses: list | None = None,
    prefetched_reply_original=_NOT_PREFETCHED,
    extras: dict | None = None,
) -> schemas.MessageOut:
    """`viewer_id` only matters for shared-reel messages, whose preview depends
    on who's looking (see _build_shared_reel_out).

    `prefetched_statuses` / `prefetched_reply_original` let list endpoints pass
    rows they already loaded in bulk (see _to_message_outs) instead of this
    function querying per message. Output is identical either way."""
    out = schemas.MessageOut.model_validate(message)
    if message.sticker_id is not None and not message.is_deleted:
        sticker = db.query(models.Sticker).filter(models.Sticker.id == message.sticker_id).first()
        if sticker is not None:
            favorite = False
            if viewer_id is not None:
                favorite = db.query(models.StickerFavorite.id).filter_by(
                    user_id=viewer_id, sticker_id=sticker.id
                ).first() is not None
            out.sticker = {
                "id": sticker.id, "owner_id": sticker.owner_id, "name": sticker.name,
                "sticker_url": f"/api/stickers/{sticker.id}/file",
                "thumbnail_url": f"/api/stickers/{sticker.id}/file?thumbnail=true",
                "mime_type": sticker.mime_type, "visibility": sticker.visibility,
                "approval_status": sticker.approval_status,
                "created_at": sticker.created_at, "is_favorite": favorite,
            }
    expiry_at = message.expires_at
    if expiry_at is not None and expiry_at.tzinfo is None:
        expiry_at = expiry_at.replace(tzinfo=timezone.utc)
    expired = expiry_at is not None and expiry_at <= datetime.now(timezone.utc)
    if message.is_deleted or expired:
        out.content = "This message has expired" if expired and not message.is_deleted else "This message was deleted"
        out.media_url = None
        out.sticker = None
        out.shared_story = None
        out.shared_story_id = None
        out.shared_reel = None
        out.shared_reel_uid = None
        out.shared_post = None
        out.shared_post_id = None
        out.shared_video = None
        out.shared_video_uid = None
        out.options = []
        out.attachment = None
        out.poll = None
    elif message.shared_reel_id is not None:
        out.shared_reel = _build_shared_reel_out(db, message.shared_reel_id, viewer_id)
        out.shared_reel_uid = out.shared_reel.reel_uid
    elif message.shared_post_id is not None:
        out.shared_post = _build_shared_post_out(db, message.shared_post_id, viewer_id)
    elif getattr(message, "shared_video_id", None) is not None:
        out.shared_video = _build_shared_video_out(db, message.shared_video_id, viewer_id)
        out.shared_video_uid = out.shared_video.video_uid
    if message.message_type == "poll" and not (message.is_deleted or expired):
        out.poll = chat_attachment_service.poll_out_for_message(db, message.id, viewer_id)
    if message.shared_story_id is not None:
        story = db.query(models.Story).filter(models.Story.id == message.shared_story_id).first()
        if story is not None:
            out.shared_story = schemas.StoryPreviewOut(
                id=story.id, user_id=story.user_id, media_url=story.media_url,
                media_type=story.media_type, caption=story.caption,
                expires_at=story.expires_at, source_story_id=story.source_story_id,
            )

    if extras is None:
        extras = _message_extras(db, [message], viewer_id)
    if message.reply_to_message_id is not None:
        if prefetched_reply_original is not _NOT_PREFETCHED:
            original = prefetched_reply_original
        else:
            original = (
                db.query(models.Message)
                .filter(models.Message.id == message.reply_to_message_id)
                .first()
            )
        if original is not None:
            # A deleted original should not leave a "message deleted" stub
            # in the reply preview. Keep the reply itself, but omit its preview.
            # Same for an original this viewer deleted for themselves.
            if not original.is_deleted and original.id not in extras["deleted_replies"]:
                out.reply_to = schemas.MessageRepliedToOut(
                    id=original.id,
                    sender_id=original.sender_id,
                    content=original.content,
                    media_type=original.media_type,
                    is_deleted=False,
                    is_reel_share=original.shared_reel_id is not None,
                    is_post_share=original.shared_post_id is not None,
                    is_video_share=original.shared_video_id is not None,
                )

    out.reactions = [
        schemas.MessageReactionOut(user_id=r.user_id, emoji=r.emoji) for r in message.reactions
    ]
    out.options = [
        schemas.ChatOptionOut.model_validate(o)
        for o in chat_option_service.visible_options(message, viewer_id)
    ]

    # status: "sent" (default) until every recipient's row clears each bar.
    if prefetched_statuses is not None:
        recipient_statuses = prefetched_statuses
    else:
        recipient_statuses = (
            db.query(models.MessageStatus).filter(models.MessageStatus.message_id == message.id).all()
        )
    # Restrict: people who restricted the sender never show them "read".
    no_read = extras["restricters"] if message.sender_id == viewer_id else set()
    if recipient_statuses:
        if all(s.read_at is not None and s.user_id not in no_read for s in recipient_statuses):
            out.status = "read"
        elif all(s.delivered_at is not None for s in recipient_statuses):
            out.status = "delivered"
    out.is_starred = message.id in extras["starred"]
    out.is_shot = _is_shot(message)
    if out.is_shot and viewer_id is not None:
        replays = extras["replays"].get(message.id, {})
        if message.sender_id == viewer_id:
            out.is_replayed = bool(replays) and extras["alerts"].get(message.conversation_id, True)
        else:
            used = replays.get(viewer_id, 0)
            out.replays_used = used
            allowed = extras["allowances"].get(message.conversation_id, 1)
            out.replays_left = max(0, allowed - used)
    return out


def _is_shot(message: models.Message) -> bool:
    """A Shot is a photo or video message (same as the streak rule)."""
    kind = getattr(message.media_type, "value", message.media_type)
    return bool(message.media_url) and kind in ("image", "video") and not message.is_deleted


def _message_extras(db: Session, messages: list[models.Message], viewer_id: int | None,
                    restricters: set[int] | None = None) -> dict:
    """Viewer-specific bits for a batch of messages, a fixed number of queries:
    stars, Shot replays, Shot Replays settings, and who restricted the viewer."""
    from app.routers.chat_conversation_settings_routes import shot_replay_allowance, shot_replay_alerts
    extras = {"starred": set(), "replays": {}, "allowances": {}, "alerts": {}, "restricters": set(),
              "deleted_replies": set()}
    if viewer_id is None or not messages:
        return extras
    ids = [m.id for m in messages]
    conv_ids = {m.conversation_id for m in messages}
    extras["starred"] = {r[0] for r in db.query(models.MessageFavorite.message_id).filter(
        models.MessageFavorite.user_id == viewer_id, models.MessageFavorite.message_id.in_(ids)).all()}
    extras["deleted_replies"] = chat_read_service.deleted_for_me_ids(
        db, viewer_id, [m.reply_to_message_id for m in messages if m.reply_to_message_id is not None])
    shot_ids = [m.id for m in messages if _is_shot(m)]
    if shot_ids:
        for r in db.query(models.MessageReplay).filter(models.MessageReplay.message_id.in_(shot_ids),
                                                       models.MessageReplay.replay_count > 0).all():
            extras["replays"].setdefault(r.message_id, {})[r.user_id] = r.replay_count
        settings = {r.conversation_id: r for r in db.query(models.ConversationDisappearingSetting).filter(
            models.ConversationDisappearingSetting.conversation_id.in_(conv_ids)).all()}
        prefs = {r.conversation_id: r for r in db.query(models.ConversationThemePreference).filter(
            models.ConversationThemePreference.user_id == viewer_id,
            models.ConversationThemePreference.conversation_id.in_(conv_ids)).all()}
        extras["allowances"] = {cid: shot_replay_allowance(settings.get(cid)) for cid in conv_ids}
        extras["alerts"] = {cid: shot_replay_alerts(prefs.get(cid)) for cid in conv_ids}
    if restricters is not None:
        extras["restricters"] = set(restricters)  # already loaded by the caller
    elif any(m.sender_id == viewer_id for m in messages):
        extras["restricters"] = {r[0] for r in db.query(models.UserRestrict.restricter_id).filter(
            models.UserRestrict.restricted_id == viewer_id).all()}
    return extras


def _to_message_outs(
    db: Session, messages: list[models.Message], viewer_id: int | None,
    restricters: set[int] | None = None,
) -> dict[int, schemas.MessageOut]:
    """Bulk version of _to_message_out: delivery statuses and reply previews
    for every message come from two queries total instead of two per
    message. (Shared reel/post/video/sticker cards still resolve their own
    visibility per message — those depend on the viewer and are rare in a
    list preview.) Load `messages` with selectinload(reactions, options)."""
    if not messages:
        return {}
    ids = [m.id for m in messages]
    statuses: dict[int, list] = {mid: [] for mid in ids}
    for row in db.query(models.MessageStatus).filter(models.MessageStatus.message_id.in_(ids)).all():
        statuses[row.message_id].append(row)
    reply_ids = {m.reply_to_message_id for m in messages if m.reply_to_message_id is not None}
    originals = (
        {o.id: o for o in db.query(models.Message).filter(models.Message.id.in_(reply_ids)).all()}
        if reply_ids else {}
    )
    extras = _message_extras(db, messages, viewer_id, restricters)
    return {
        m.id: _to_message_out(
            db, m, viewer_id,
            prefetched_statuses=statuses[m.id],
            prefetched_reply_original=originals.get(m.reply_to_message_id),
            extras=extras,
        )
        for m in messages
    }


def _build_conversation_outs(
    db: Session,
    conversations: list[models.Conversation],
    viewer_id: int | None,
    *,
    last_messages: dict[int, models.Message] | None = None,
    unread_counts: dict[int, int] | None = None,
) -> list[schemas.ConversationOut]:
    """Turn already-loaded conversations (participants + users eager-loaded)
    into ConversationOut rows with a fixed number of queries for the whole
    batch: last messages, unread counts, mutes, privacy settings, stories and
    streaks are each fetched once for all conversations.

    `last_messages` / `unread_counts` may be supplied by a caller that already
    computed them in SQL (GET /conversations); otherwise they're fetched here
    with one grouped query each."""
    if not conversations:
        return []
    conv_ids = [c.id for c in conversations]
    my_rows = {
        c.id: next((p for p in c.participants if p.user_id == viewer_id), None)
        for c in conversations
    }

    if last_messages is None:
        last_ids = [
            r[0] for r in db.query(func.max(models.Message.id))
            .filter(models.Message.conversation_id.in_(conv_ids))
            .group_by(models.Message.conversation_id).all()
        ]
        last_messages = _load_messages_by_conversation(db, last_ids, viewer_id)

    if unread_counts is None:
        unread_counts = {}
        if viewer_id is not None:
            me = aliased(models.ConversationParticipant)
            rows = (
                db.query(models.Message.conversation_id, func.count(models.Message.id))
                .join(me, and_(
                    me.conversation_id == models.Message.conversation_id, me.user_id == viewer_id
                ))
                .filter(
                    models.Message.conversation_id.in_(conv_ids),
                    models.Message.sender_id != viewer_id,
                    models.Message.id > func.coalesce(me.last_read_message_id, 0),
                    models.Message.id > func.coalesce(me.cleared_before_message_id, 0),
                    chat_read_service.not_deleted_for(viewer_id),
                )
                .group_by(models.Message.conversation_id)
                .all()
            )
            unread_counts = {cid: n for cid, n in rows}

    # 1:1 chats where the other person's row is gone (older "delete chat"):
    # show who it was instead of an empty chat.
    missing_partner: dict[int, int] = {}
    missing_users: dict[int, models.User] = {}
    if viewer_id is not None:
        missing_partner = chat_read_service.missing_direct_partner_ids(db, conversations, viewer_id)
        if missing_partner:
            missing_users = {
                u.id: u for u in db.query(models.User).filter(models.User.id.in_(set(missing_partner.values()))).all()
            }

    muted_ids: set[int] = set()
    restricters: set[int] = set()
    streak_rows: dict[int, models.ChatStreak] = {}
    visible: dict[int, bool] = {}
    story_ids: set[int] = set()
    user_ids = {p.user_id for c in conversations for p in c.participants} | set(missing_users)
    if viewer_id is not None:
        muted_ids = {
            r[0] for r in db.query(models.ConversationMute.conversation_id).filter(
                models.ConversationMute.user_id == viewer_id,
                models.ConversationMute.conversation_id.in_(conv_ids),
                models.ConversationMute.mute_messages.is_(True),
                mute_active_clause(),
            ).all()
        }
        # Who restricted the viewer: loaded once, used for presence and for
        # the last messages' read receipts below.
        restricters = {r[0] for r in db.query(models.UserRestrict.restricter_id).filter(
            models.UserRestrict.restricted_id == viewer_id).all()}
        visible = chat_read_service.activity_status_visible_map(db, user_ids, viewer_id, restricters=restricters)
        story_ids = chat_read_service.users_with_visible_active_story(db, viewer_id, user_ids)
        direct_ids = [c.id for c in conversations if not c.is_group]
        streak_rows = chat_streak_service.streaks_by_conversation(db, direct_ids)

    message_outs = _to_message_outs(db, list(last_messages.values()), viewer_id,
                                     restricters if viewer_id is not None else None)
    today = chat_streak_service.streak_day()

    items: list[schemas.ConversationOut] = []
    locked_ids: set[int] = set()
    if viewer_id is not None and conversations:
        locked_ids = {
            r[0] for r in db.query(models.ConversationThemePreference.conversation_id).filter(
                models.ConversationThemePreference.user_id == viewer_id,
                models.ConversationThemePreference.is_locked.is_(True),
                models.ConversationThemePreference.conversation_id.in_([c.id for c in conversations]),
            ).all()
        }
    for conversation in conversations:
        admin_ids = (
            chat_read_service.effective_admin_ids(conversation.participants)
            if conversation.is_group else set()
        )
        participants = [
            schemas.ChatParticipantOut(
                id=p.user.id,
                username=p.user.username,
                full_name=p.user.full_name,
                avatar_url=p.user.avatar_url,
                is_online=(
                    chat_read_service.online_for(p.user.id, viewer_id, visible)
                    if viewer_id is not None else manager.is_online(p.user.id)
                ),
                has_active_story=p.user.id in story_ids,
                role=chat_read_service.role_of(p.user.id, admin_ids) if conversation.is_group else None,
            )
            for p in conversation.participants
        ]
        my_participant = my_rows.get(conversation.id)
        my_status = my_participant.status.value if my_participant is not None else "accepted"
        last_message = last_messages.get(conversation.id)
        if last_message is not None and my_participant is not None \
                and last_message.id <= chat_read_service.hidden_before(my_participant):
            last_message = None  # this viewer deleted the chat after that message
        last_out = message_outs.get(last_message.id) if last_message is not None else None

        other = None
        other_status = None
        other_left = False
        if not conversation.is_group:
            other = next((p for p in participants if p.id != viewer_id), None)
            other_row = next((p for p in conversation.participants if p.user_id != viewer_id), None)
            if other_row is not None:
                other_status = other_row.status.value
            elif conversation.id in missing_partner and missing_partner[conversation.id] in missing_users:
                u = missing_users[missing_partner[conversation.id]]
                other = schemas.ChatParticipantOut(
                    id=u.id, username=u.username, full_name=u.full_name, avatar_url=u.avatar_url,
                    is_online=chat_read_service.online_for(u.id, viewer_id, visible),
                    has_active_story=u.id in story_ids,
                )
                other_left = True
        if conversation.is_group:
            display_name = conversation.title or ", ".join(
                p.username for p in participants if p.id != viewer_id
            )[:100] or None
            avatar = conversation.avatar_url
        else:
            display_name = (other.full_name or other.username) if other else None
            avatar = other.avatar_url if other else None

        streak_out = None
        streak_row = streak_rows.get(conversation.id)
        if streak_row is not None and viewer_id is not None:
            st = chat_streak_service.state_for(streak_row, viewer_id, today)
            if st.is_active or st.longest_days:
                streak_out = schemas.ConversationStreakOut(
                    days=st.days, is_active=st.is_active, completed_today=st.completed_today,
                    sent_today_by_me=st.sent_today_by_me, sent_today_by_them=st.sent_today_by_them,
                    expires_at=st.expires_at, longest_days=st.longest_days,
                )

        request = request_state(conversation.is_group, my_status, other_status)
        items.append(schemas.ConversationOut(
            id=conversation.id,
            is_group=conversation.is_group,
            title=conversation.title,
            created_at=conversation.created_at,
            participants=participants,
            last_message=last_out,
            unread_count=int(unread_counts.get(conversation.id, 0)) if my_participant is not None else 0,
            status=request["status"],
            my_participant_status=my_status,
            request_direction=request["direction"],
            is_muted=conversation.id in muted_ids,
            conversation_type="group" if conversation.is_group else "direct",
            display_name=display_name,
            avatar_url=avatar,
            description=conversation.description if conversation.is_group else None,
            member_count=len(participants),
            my_role=(
                chat_read_service.role_of(viewer_id, admin_ids)
                if conversation.is_group and my_participant is not None else None
            ),
            other_participant=other,
            is_request=request["direction"] == "incoming",
            is_locked=conversation.id in locked_ids,
            last_message_at=last_message.created_at if last_message is not None else None,
            streak=streak_out,
            other_participant_status=other_status,
            awaiting_acceptance=request["direction"] == "outgoing",
            other_participant_left=other_left,
        ))
    return items


def _load_messages_by_conversation(db: Session, message_ids, viewer_id: int | None) -> dict[int, models.Message]:
    """The newest message per chat, from the id of each chat's newest one. If
    the viewer deleted that one "for me", the newest they still have."""
    ids = [i for i in message_ids if i is not None]
    if not ids:
        return {}
    visible = [chat_read_service.not_deleted_for(viewer_id)] if viewer_id is not None else []
    query = (
        db.query(models.Message)
        .filter(*visible)
        .options(selectinload(models.Message.reactions), selectinload(models.Message.options))
    )
    rows = query.filter(models.Message.id.in_(ids)).all()
    deleted = set(ids) - {m.id for m in rows}
    if deleted:
        chats = select(models.Message.conversation_id).where(models.Message.id.in_(deleted))
        newest = [r[0] for r in db.query(func.max(models.Message.id))
                  .filter(models.Message.conversation_id.in_(chats), *visible)
                  .group_by(models.Message.conversation_id).all()]
        rows += query.filter(models.Message.id.in_(newest)).all()
    return {m.conversation_id: m for m in rows}


def _to_conversation_out(
    db: Session, conversation: models.Conversation, viewer_id: int | None = None
) -> schemas.ConversationOut:
    return _build_conversation_outs(db, [conversation], viewer_id)[0]


def _build_intro_message(other_user: models.User) -> str:
    """The one-time auto-DM sent (as if from `other_user`) the first time
    someone starts a 1:1 conversation with them."""
    if other_user.account_type == models.AccountType.business:
        name = other_user.business_name or other_user.full_name or other_user.username
        text = f"Hi! \U0001F44B Welcome to {name}."
        if other_user.business_description:
            text += f" {other_user.business_description}"
        text += " Check out our profile to learn more."
        return text

    display_name = other_user.full_name or other_user.username
    return (
        f"Hi! \U0001F44B You're messaging {display_name}. "
        "Check out my profile to know more about me."
    )


# ==========================================================================
# Conversations
# ==========================================================================

def _find_existing_direct_conversation(
    db: Session, user_id: int, other_id: int
) -> models.Conversation | None:
    """A 1:1 (non-group) conversation already containing exactly these two
    people, if one exists."""
    my_conversation_ids = select(models.ConversationParticipant.conversation_id).where(
        models.ConversationParticipant.user_id == user_id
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
        participant_ids = {p.user_id for p in conv.participants}
        if participant_ids == {user_id, other_id}:
            return conv
    # Older "delete chat" removed one person's row. Reuse that chat (and put
    # the missing person back) instead of starting a duplicate. Either of the
    # two may be the one left in it.
    for viewer, partner in ((user_id, other_id), (other_id, user_id)):
        their_ids = select(models.ConversationParticipant.conversation_id).where(
            models.ConversationParticipant.user_id == viewer
        )
        lonely = (
            db.query(models.Conversation)
            .filter(models.Conversation.is_group.is_(False), models.Conversation.id.in_(their_ids))
            .all()
        )
        lonely = [c for c in lonely if len(c.participants) == 1]
        found = chat_read_service.missing_direct_partner_ids(db, lonely, viewer)
        for conv in lonely:
            if found.get(conv.id) == partner:
                _restore_direct_partner(db, conv, partner, initiator_id=user_id)
                return conv
    return None


def _restore_direct_partner(
    db: Session, conversation: models.Conversation, user_id: int, *, initiator_id: int
) -> None:
    """Put back the participant row an older "delete chat" removed, for a
    chat that `initiator_id` is starting / writing in right now.

    The request is worked out fresh from the initiator's point of view (the
    old statuses belong to an earlier, abandoned request):
      * initiator: accepted (they are the one reaching out);
      * the other person: accepted if they follow the initiator, otherwise
        pending (an incoming request) - and visible, so they see it.
    Whoever was re-added had deleted the chat, so the old history stays
    hidden from them (cleared_before_message_id)."""
    last_id = db.query(func.max(models.Message.id)).filter(
        models.Message.conversation_id == conversation.id
    ).scalar() or 0
    other_id = user_id if user_id != initiator_id else next(
        (p.user_id for p in conversation.participants if p.user_id != initiator_id), None
    )
    other_follows = other_id is not None and db.query(models.Follow.id).filter(
        models.Follow.follower_id == other_id, models.Follow.following_id == initiator_id
    ).first() is not None
    if user_id == initiator_id:
        status_value = models.ParticipantStatus.accepted
    else:
        status_value = models.ParticipantStatus.accepted if other_follows else models.ParticipantStatus.pending
    db.add(models.ConversationParticipant(
        conversation_id=conversation.id, user_id=user_id, status=status_value,
        deleted_at=None, cleared_before_message_id=last_id, media_cleared_before_message_id=None,
        last_read_message_id=last_id,
    ))
    for p in conversation.participants:  # the person who stayed in the chat
        if p.user_id == initiator_id and p.status == models.ParticipantStatus.pending:
            p.status = models.ParticipantStatus.accepted  # stale incoming state from the old request
        elif p.user_id != initiator_id and p.status == models.ParticipantStatus.pending and other_follows:
            p.status = models.ParticipantStatus.accepted
    db.commit()
    db.refresh(conversation)


def get_or_create_direct_conversation(
    db: Session, current_user: models.User, other_user: models.User
) -> tuple[models.Conversation, bool]:
    """Reuses an existing 1:1 thread with `other_user`, or starts one
    (message-request gating + the other person's auto-intro DM, exactly
    like POST /conversations below) — factored out so callers that need a
    conversation to send into, without going through that endpoint, get the
    same behavior. Used by create_conversation itself for the 1:1 case, and
    by share_routes.share_internal when sharing a post/reel to someone
    there's no existing thread with yet. Returns (conversation, is_new)."""
    if is_blocked(db, current_user.id, other_user.id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Can't message this user"
        )

    existing = _find_existing_direct_conversation(db, current_user.id, other_user.id)
    if existing is not None:
        mine = next((p for p in existing.participants if p.user_id == current_user.id), None)
        if mine is not None and mine.deleted_at is not None:
            mine.deleted_at = None  # you opened it again: show it (old history stays hidden)
            db.commit()
        return existing, False

    conversation = models.Conversation(is_group=False, title=None)
    db.add(conversation)
    db.flush()

    # Message requests: for a brand-new 1:1 thread, if the recipient
    # doesn't already follow the sender, the thread lands in the
    # recipient's Message Requests (GET /api/chat/requests) instead of
    # their main inbox until they accept/decline — same as Instagram.
    recipient_follows_sender = (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == other_user.id,
            models.Follow.following_id == current_user.id,
        )
        .first()
        is not None
    )
    recipient_status = (
        models.ParticipantStatus.accepted if recipient_follows_sender
        else models.ParticipantStatus.pending
    )
    db.add(models.ConversationParticipant(
        conversation_id=conversation.id, user_id=current_user.id,
        status=models.ParticipantStatus.accepted,
    ))
    db.add(models.ConversationParticipant(
        conversation_id=conversation.id, user_id=other_user.id, status=recipient_status,
    ))

    # Brand-new 1:1 thread — send the other person's auto-intro DM, as if
    # it came from them, before either side has typed anything. If the other
    # account has an enabled Business/Premium default menu, attach its saved
    # greeting and options here so the customer sees the buttons immediately
    # when opening the conversation (rather than an empty-options intro).
    menu = chat_option_service.active_default_menu(db, other_user)
    intro_text = (
        chat_option_service.effective_greeting(menu)
        if menu is not None else _build_intro_message(other_user)
    )
    intro = models.Message(
        conversation_id=conversation.id,
        sender_id=other_user.id,
        content=intro_text,
        is_auto_message=True,
    )
    if menu is not None:
        for position, option in enumerate(menu.options):
            intro.options.append(models.ChatMessageOption(
                title=option["title"], action=option["action"], display_order=position
            ))
    db.add(intro)

    db.commit()
    db.refresh(conversation)
    return conversation, True


@router.post(
    "/conversations", response_model=schemas.ConversationOut, status_code=status.HTTP_201_CREATED
)
def create_conversation(
    payload: schemas.ConversationCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    other_ids = [uid for uid in payload.participant_ids if uid != current_user.id]
    if not other_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A conversation needs at least one other participant",
        )

    others = db.query(models.User).filter(models.User.id.in_(other_ids)).all()
    found_ids = {u.id for u in others}
    missing = [uid for uid in other_ids if uid not in found_ids]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User(s) not found: {', '.join(str(m) for m in missing)}",
        )

    is_group = len(other_ids) > 1

    if not is_group:
        conversation, is_new = get_or_create_direct_conversation(db, current_user, others[0])
        out = _to_conversation_out(db, conversation, viewer_id=current_user.id)
        out.is_new_conversation = is_new
        out.profile_message = (
            schemas.ProfileMessageOut(
                message=_build_intro_message(others[0]),
                profile_id=others[0].id,
                account_type=others[0].account_type,
            )
            if is_new else None
        )
        return out

    for uid in other_ids:
        if is_blocked(db, current_user.id, uid):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Can't message this user"
            )

    conversation = models.Conversation(
        is_group=True, title=payload.title, description=payload.description,
        created_by_id=current_user.id,
    )
    db.add(conversation)
    db.flush()

    # Creator first, so the earliest participant row is the creator too.
    for uid in [current_user.id, *other_ids]:
        db.add(models.ConversationParticipant(
            conversation_id=conversation.id, user_id=uid, status=models.ParticipantStatus.accepted,
            role=(
                chat_read_service.ROLE_ADMIN if uid == current_user.id
                else chat_read_service.ROLE_MEMBER
            ),
        ))

    db.commit()
    notification_events.added_to_group(db, conversation.id, current_user, other_ids)
    db.refresh(conversation)

    out = _to_conversation_out(db, conversation, viewer_id=current_user.id)
    out.is_new_conversation = True
    out.profile_message = None
    return out


ConversationFilter = Literal["all", "unread", "requests", "direct", "groups", "locked"]
RequestDirection = Literal["incoming", "outgoing", "all"]
_DIRECTION_HELP = (
    "Only with requests: incoming = requests sent to you (default, the Requests tab); "
    "outgoing = requests you sent that aren't accepted yet; all = both"
)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _chat_list_query(viewer_id: int, filter: str = "all", direction: str = "incoming", q: str | None = None):
    """The ONE query behind every chat list and badge: GET /conversations
    (all filters), GET /requests, requests_count, outgoing_requests_count and
    unread_conversations_count. Returns (select of cid/unread/last_id/
    activity_at, activity_at column)."""
    Msg = models.Message
    me = aliased(models.ConversationParticipant)

    my_conv_ids = select(models.ConversationParticipant.conversation_id).where(
        models.ConversationParticipant.user_id == viewer_id
    )
    last_sq = (
        select(Msg.conversation_id.label("cid"), func.max(Msg.id).label("last_id"))
        .where(Msg.conversation_id.in_(my_conv_ids))
        .group_by(Msg.conversation_id)
        .subquery("last_msg")
    )
    me2 = aliased(models.ConversationParticipant)
    unread_sq = (
        select(Msg.conversation_id.label("cid"), func.count(Msg.id).label("n"))
        .join(me2, and_(me2.conversation_id == Msg.conversation_id, me2.user_id == viewer_id))
        .where(
            Msg.sender_id != viewer_id,
            Msg.id > func.coalesce(me2.last_read_message_id, 0),
            Msg.id > func.coalesce(me2.cleared_before_message_id, 0),
            chat_read_service.not_deleted_for(viewer_id),
        )
        .group_by(Msg.conversation_id)
        .subquery("unread")
    )
    last_row = aliased(Msg)
    unread_n = func.coalesce(unread_sq.c.n, 0)
    activity_at = func.coalesce(last_row.created_at, models.Conversation.created_at)

    base = (
        select(models.Conversation.id.label("cid"), unread_n.label("unread"),
               last_sq.c.last_id.label("last_id"), activity_at.label("activity_at"))
        .join(me, and_(me.conversation_id == models.Conversation.id, me.user_id == viewer_id))
        .outerjoin(last_sq, last_sq.c.cid == models.Conversation.id)
        .outerjoin(last_row, last_row.id == last_sq.c.last_id)
        .outerjoin(unread_sq, unread_sq.c.cid == models.Conversation.id)
    )
    accepted = me.status == models.ParticipantStatus.accepted
    pending = me.status == models.ParticipantStatus.pending
    # A 1:1 chat I deleted stays hidden until someone sends a newer message.
    base = base.where(or_(
        me.deleted_at.is_(None),
        func.coalesce(last_sq.c.last_id, 0) > func.coalesce(me.cleared_before_message_id, 0),
    ))
    term = (q or "").strip()
    # The same for a group I deleted. I am still a member, so a search finds it.
    if not term:
        base = base.where(or_(
            me.list_hidden_until_message_id.is_(None),
            func.coalesce(last_sq.c.last_id, 0) > me.list_hidden_until_message_id,
        ))
    # A 1:1 chat with only me in it and no record of who the other person
    # was can't show anyone: leave it out (rows are kept).
    base = base.where(not_(chat_read_service.unknown_partner_clause(models.Conversation.id, viewer_id)))
    # ...and an old broken chat whose person you already have a working chat
    # with (conversation 12 next to 13) is a stale duplicate: leave it out.
    base = base.where(not_(chat_read_service.superseded_lonely_clause(models.Conversation.id, viewer_id)))
    # Chat Lock: filter=locked lists every chat you locked (the "Locked
    # chats" folder). Other lists leave out locked chats with "Hide from chat
    # list" on (locks saved before that option existed count as on).
    pref = aliased(models.ConversationThemePreference)
    locked = (
        select(pref.id)
        .where(pref.conversation_id == models.Conversation.id, pref.user_id == viewer_id, pref.is_locked.is_(True))
        .exists()
    )
    hidden_locked = (
        select(pref.id)
        .where(pref.conversation_id == models.Conversation.id, pref.user_id == viewer_id, pref.is_locked.is_(True),
               or_(pref.lock_hide_from_list.is_(None), pref.lock_hide_from_list.is_(True)))
        .exists()
    )
    if filter == "locked":
        base = base.where(locked)
    else:
        base = base.where(not_(hidden_locked))
    if filter == "locked":
        pass
    elif filter == "requests":
        outgoing = _outgoing_request_clause(me)
        base = base.where({"incoming": pending, "outgoing": outgoing, "all": or_(pending, outgoing)}[direction])
    else:
        base = base.where(accepted)
        if filter == "unread":
            base = base.where(unread_n > 0)
        elif filter == "direct":
            base = base.where(models.Conversation.is_group.is_(False))
        elif filter == "groups":
            base = base.where(models.Conversation.is_group.is_(True))

    if term:
        like = f"%{_escape_like(term.lower())}%"
        other_cp = aliased(models.ConversationParticipant)
        other_user = aliased(models.User)
        participant_match = exists(
            select(other_cp.id)
            .join(other_user, other_user.id == other_cp.user_id)
            .where(
                other_cp.conversation_id == models.Conversation.id,
                other_cp.user_id != viewer_id,
                or_(
                    func.lower(other_user.username).like(like, escape="\\"),
                    func.lower(func.coalesce(other_user.full_name, "")).like(like, escape="\\"),
                ),
            )
        )
        base = base.where(or_(
            func.lower(func.coalesce(models.Conversation.title, "")).like(like, escape="\\"),
            participant_match,
        ))

    return base, activity_at


def _chat_list_count(db: Session, viewer_id: int, filter: str, direction: str = "incoming") -> int:
    base, _ = _chat_list_query(viewer_id, filter, direction)
    return db.execute(select(func.count()).select_from(base.subquery())).scalar_one()


def _badge_counts(db: Session, viewer_id: int) -> dict:
    """The three tab badges in ONE query (three scalar sub-selects) instead of
    one query each; each uses the same query as its list."""
    specs = {
        "unread_conversations_count": ("unread", "incoming"),
        "requests_count": ("requests", "incoming"),
        "outgoing_requests_count": ("requests", "outgoing"),
    }
    columns = []
    for name, (list_filter, direction) in specs.items():
        base, _ = _chat_list_query(viewer_id, list_filter, direction)
        columns.append(select(func.count()).select_from(base.subquery()).scalar_subquery().label(name))
    row = db.execute(select(*columns)).one()
    return {name: int(getattr(row, name) or 0) for name in specs}


@router.get("/conversations", response_model=schemas.ConversationsResponse)
def get_conversations(
    filter: ConversationFilter = Query(
        "all",
        description=(
            "all = inbox (accepted direct + group chats); unread = inbox chats with unread "
            "messages; requests = pending message requests; direct = 1:1 only; groups = groups only"
        ),
    ),
    q: str | None = Query(
        None, max_length=100,
        description="Search group title or other participants' username / full name. "
                    "Also finds groups you deleted from your list",
    ),
    direction: RequestDirection = Query("incoming", description=_DIRECTION_HELP),
    page: int | None = Query(None, ge=1, description="1-based page. Omit page AND limit for the full list."),
    limit: int | None = Query(None, ge=1, le=100, description="Page size (default 20 when page is given)"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Unified Chats / Groups screen list, most recently active first.

    Filtering, search, ordering, unread counts and pagination all run in
    SQL; rows for the page are then built in a fixed number of batched
    queries (see _build_conversation_outs). Called with no query
    parameters it behaves exactly as before: every accepted conversation,
    no pagination."""
    viewer_id = current_user.id
    base, activity_at = _chat_list_query(viewer_id, filter, direction, q)
    paginate = page is not None or limit is not None
    page_no = page or 1
    page_size = limit or 20
    ordered = base.order_by(
        activity_at.desc(), func.coalesce(base.selected_columns.last_id, 0).desc(), models.Conversation.id.desc()
    )
    total = None
    if paginate:
        total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
        ordered = ordered.offset((page_no - 1) * page_size).limit(page_size)
    rows = db.execute(ordered).all()
    if total is None:
        total = len(rows)

    conv_ids = [r.cid for r in rows]
    conversations = {
        c.id: c for c in (
            db.query(models.Conversation)
            .filter(models.Conversation.id.in_(conv_ids))
            .options(selectinload(models.Conversation.participants).joinedload(
                models.ConversationParticipant.user
            ))
            .all()
        )
    } if conv_ids else {}
    last_messages = _load_messages_by_conversation(db, [r.last_id for r in rows], viewer_id)
    items = _build_conversation_outs(
        db,
        [conversations[cid] for cid in conv_ids if cid in conversations],
        viewer_id,
        last_messages=last_messages,
        unread_counts={r.cid: r.unread for r in rows},
    )

    # Tab badges: counted with the same query as the lists themselves.
    return schemas.ConversationsResponse(
        items=items,
        total=total,
        page=page_no if paginate else None,
        limit=page_size if paginate else None,
        has_more=paginate and page_no * page_size < total,
        **_badge_counts(db, viewer_id),
    )


@router.get("/requests", response_model=schemas.ConversationsResponse)
def get_message_requests(
    direction: RequestDirection = Query("incoming", description=_DIRECTION_HELP),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """1:1 threads started by someone this user doesn't yet follow —
    sitting here, unnotified-as-a-normal-DM, until accepted or declined
    (direction=incoming, the default). direction=outgoing lists the
    requests this user sent that the other person hasn't accepted yet.
    (Also available as GET /api/chat/conversations?filter=requests.)"""
    return get_conversations(filter="requests", q=None, direction=direction, page=None, limit=None,
                             db=db, current_user=current_user)


def request_state(is_group: bool, my_status: str | None, other_status: str | None) -> dict:
    """Message-request view of a chat for one viewer.

    1:1 chats: while either person's row is pending the request isn't
    accepted yet, so status is "pending" for both; direction tells them
    apart ("incoming" = the viewer's row is pending, they can accept /
    decline; "outgoing" = the viewer sent it and the other row is pending).
    Groups have no requests."""
    pending = models.ParticipantStatus.pending.value
    if is_group:
        return {"status": my_status or "accepted", "direction": None}
    if my_status == pending:
        return {"status": pending, "direction": "incoming"}
    if other_status == pending:
        return {"status": pending, "direction": "outgoing"}
    return {"status": models.ParticipantStatus.accepted.value, "direction": None}


def _outgoing_request_clause(cp):
    """For a query on the caller's ConversationParticipant row `cp`: 1:1
    chats the caller sent that the other person hasn't accepted yet."""
    other = aliased(models.ConversationParticipant)
    conv = aliased(models.Conversation)
    return and_(
        cp.status == models.ParticipantStatus.accepted,
        select(conv.id).where(conv.id == cp.conversation_id, conv.is_group.is_(False)).exists(),
        select(other.id).where(
            other.conversation_id == cp.conversation_id,
            other.user_id != cp.user_id,
            other.status == models.ParticipantStatus.pending,
        ).exists(),
    )


def _outgoing_requests_count(db: Session, viewer_id: int) -> int:
    cp = models.ConversationParticipant
    return db.query(func.count(cp.id)).filter(
        cp.user_id == viewer_id, _outgoing_request_clause(cp), _not_hidden_for_me_clause(),
    ).scalar()


def _not_hidden_for_me_clause():
    """For a query joined to the caller's ConversationParticipant row: hide a
    1:1 chat the caller deleted, until a message newer than the deletion."""
    cp = models.ConversationParticipant
    newer = (
        select(models.Message.id)
        .where(
            models.Message.conversation_id == cp.conversation_id,
            models.Message.id > func.coalesce(cp.cleared_before_message_id, 0),
        )
        .exists()
    )
    return and_(
        or_(cp.deleted_at.is_(None), newer),
        not_(chat_read_service.unknown_partner_clause(cp.conversation_id, cp.user_id)),
    )


def _requests_count(db: Session, viewer_id: int) -> int:
    return db.query(func.count(models.ConversationParticipant.id)).filter(
        models.ConversationParticipant.user_id == viewer_id,
        models.ConversationParticipant.status == models.ParticipantStatus.pending,
        _not_hidden_for_me_clause(),
    ).scalar()


def _unread_conversations_count(db: Session, viewer_id: int) -> int:
    """Accepted chats with at least one unread message from someone else
    (ignoring history hidden by delete-for-me)."""
    cp = models.ConversationParticipant
    unread = (
        select(models.Message.id)
        .where(
            models.Message.conversation_id == cp.conversation_id,
            models.Message.sender_id != viewer_id,
            models.Message.id > func.coalesce(cp.last_read_message_id, 0),
            models.Message.id > func.coalesce(cp.cleared_before_message_id, 0),
        )
        .exists()
    )
    return db.query(func.count(cp.id)).filter(
        cp.user_id == viewer_id,
        cp.status == models.ParticipantStatus.accepted,
        unread,
        not_(chat_read_service.unknown_partner_clause(cp.conversation_id, viewer_id)),
    ).scalar()


@router.post(
    "/conversations/{conversation_id}/accept",
    response_model=schemas.ConversationRequestActionResponse,
)
def accept_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    participant = _get_participant_or_403(db, conversation_id, current_user.id)
    if participant.status != models.ParticipantStatus.pending:
        other_pending = db.query(models.ConversationParticipant.id).filter(
            models.ConversationParticipant.conversation_id == conversation_id,
            models.ConversationParticipant.user_id != current_user.id,
            models.ConversationParticipant.status == models.ParticipantStatus.pending,
        ).first() is not None
        if other_pending:  # the sender can't accept their own request for the other person
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You sent this request; only the other person can accept it",
            )
    was_pending = participant.status == models.ParticipantStatus.pending
    participant.status = models.ParticipantStatus.accepted  # already accepted: no-op (idempotent)
    db.commit()
    if was_pending:
        notification_events.message_request_accepted(db, conversation_id, current_user)
    return schemas.ConversationRequestActionResponse(
        message="Message request accepted", conversation_id=conversation_id
    )


@router.post(
    "/conversations/{conversation_id}/decline",
    response_model=schemas.ConversationRequestActionResponse,
)
def decline_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Declining a request deletes the conversation outright (same as
    Instagram deleting a declined DM request) — only meaningful for the
    1:1, still-pending case, since that's the only kind a participant can
    be 'pending' in."""
    participant = _get_participant_or_403(db, conversation_id, current_user.id)
    if participant.status != models.ParticipantStatus.pending:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="This conversation isn't a pending request"
        )
    conversation = _get_conversation_or_404(db, conversation_id)
    db.delete(conversation)
    db.commit()
    return schemas.ConversationRequestActionResponse(
        message="Message request declined", conversation_id=conversation_id
    )


@router.get(
    "/conversations/{conversation_id}/notification-settings",
    response_model=schemas.ConversationNotificationSettingsOut,
)
def get_conversation_notification_settings(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_participant_or_403(db, conversation_id, current_user.id)
    row = (
        db.query(models.ConversationMute)
        .filter(
            models.ConversationMute.user_id == current_user.id,
            models.ConversationMute.conversation_id == conversation_id,
        )
        .first()
    )
    return _notification_settings_out(conversation_id, row)


@router.put(
    "/conversations/{conversation_id}/notification-settings",
    response_model=schemas.ConversationNotificationSettingsOut,
)
@retry_on_conflict
def update_conversation_notification_settings(
    conversation_id: int,
    payload: schemas.ConversationNotificationSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_participant_or_403(db, conversation_id, current_user.id)
    row = (
        db.query(models.ConversationMute)
        .filter(
            models.ConversationMute.user_id == current_user.id,
            models.ConversationMute.conversation_id == conversation_id,
        )
        .first()
    )

    from app.routers.chat_conversation_settings_routes import NOTIFICATION_SOUNDS
    updates = payload.model_dump(exclude_unset=True)
    sound = updates.get("sound")
    if sound is not None:
        sound = sound.strip().lower()
        if sound not in NOTIFICATION_SOUNDS:
            raise HTTPException(status_code=400, detail="sound must be one of: " + ", ".join(NOTIFICATION_SOUNDS))
        updates["sound"] = sound
    if row is None:
        row = models.ConversationMute(
            user_id=current_user.id,
            conversation_id=conversation_id,
            mute_messages=False,
            mute_calls=False,
            hide_message_previews=False,
        )
        db.add(row)
        db.flush()

    # Notifications screen fields -> columns (None = default)
    columns = {"show_notifications": "show_notifications", "show_on_lock_screen": "show_on_lock_screen",
               "sound": "notification_sound", "vibrate": "vibrate"}
    for field, value in updates.items():
        if value is None:
            continue
        if field == "preview":
            row.preview_mode = value
            row.hide_message_previews = value == "nothing"
        elif field == "hide_message_previews":
            # older field: keeps its original push text ("You received a new message")
            row.hide_message_previews = value
            row.preview_mode = None
        elif field in columns:
            setattr(row, columns[field], value)
        else:
            setattr(row, field, value)

    result = _notification_settings_out(conversation_id, row)
    if _mute_row_is_default(row):
        db.delete(row)

    db.commit()
    return result


def _notification_settings_out(conversation_id: int, row) -> schemas.ConversationNotificationSettingsOut:
    from app.routers.chat_conversation_settings_routes import NOTIFICATION_SOUNDS, PREVIEW_MODES
    preview = (row.preview_mode if row is not None else None) or (
        "nothing" if row is not None and row.hide_message_previews else "name_and_message")
    sound = (row.notification_sound if row is not None else None) or "default"
    return schemas.ConversationNotificationSettingsOut(
        conversation_id=conversation_id,
        mute_messages=bool(row.mute_messages) if row else False,
        mute_calls=bool(row.mute_calls) if row else False,
        hide_message_previews=bool(row.hide_message_previews) if row else False,
        show_notifications=row.show_notifications is not False if row else True,
        show_on_lock_screen=row.show_on_lock_screen is not False if row else True,
        preview=preview, preview_label=PREVIEW_MODES[preview][0],
        sound=sound, sound_label=NOTIFICATION_SOUNDS.get(sound, sound.title()),
        vibrate=row.vibrate is not False if row else True,
    )


def _mute_row_is_default(row) -> bool:
    """Nothing set: the row can go (same as before for the older fields)."""
    return not (row.mute_messages or row.mute_calls or row.hide_message_previews or row.mute_shot_sounds) and all(
        getattr(row, name) in (None, default) for name, default in (
            ("show_notifications", True), ("show_on_lock_screen", True), ("preview_mode", "name_and_message"),
            ("notification_sound", "default"), ("vibrate", True)))


def _mute_row(db: Session, conversation_id: int, user_id: int):
    return db.query(models.ConversationMute).filter(
        models.ConversationMute.user_id == user_id,
        models.ConversationMute.conversation_id == conversation_id,
    ).first()


def _mute_out(conversation_id: int, row, message: str) -> schemas.ConversationMuteOut:
    from app.routers.chat_conversation_settings_routes import MUTE_DURATIONS
    until = row.muted_until if row is not None else None
    if until is not None and until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    shots = None
    if row is not None:
        shots = row.mute_messages if row.mute_shot_sounds is None else row.mute_shot_sounds
    active = row is not None and (bool(row.mute_messages) or bool(shots)) and (
        until is None or until > datetime.now(timezone.utc))
    duration = ((row.mute_duration or ("always" if until is None else "1h")) if active else "off")
    return schemas.ConversationMuteOut(
        message=message, conversation_id=conversation_id, muted=active, duration=duration,
        duration_label=MUTE_DURATIONS[duration][0], muted_until=until if active else None,
        # the toggles show what would be silenced (both on by default)
        messages=bool(row.mute_messages) if active else True,
        shot_sounds=bool(shots) if active else True,
    )


@router.get("/conversations/{conversation_id}/mute", response_model=schemas.ConversationMuteOut)
def get_conversation_mute(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Mute notifications screen: current duration and what's silenced. A
    timed mute shows as off once it runs out."""
    _get_participant_or_403(db, conversation_id, current_user.id)
    row = _mute_row(db, conversation_id, current_user.id)
    return _mute_out(conversation_id, row, "Mute settings")


@router.post("/conversations/{conversation_id}/mute", response_model=schemas.ConversationMuteOut)
def mute_conversation(
    conversation_id: int,
    payload: schemas.ConversationMuteUpdate | None = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Save the Mute notifications screen: duration (off | 1h | 8h | 1w |
    always) and what to silence (messages, Shot sounds). No body = mute
    messages and Shots until you turn it back on."""
    from app.routers.chat_conversation_settings_routes import MUTE_DURATIONS
    payload = payload or schemas.ConversationMuteUpdate()
    _get_participant_or_403(db, conversation_id, current_user.id)
    if payload.duration == "off":
        return unmute_conversation(conversation_id, db, current_user)
    if not (payload.messages or payload.shot_sounds):
        raise HTTPException(status_code=400, detail="Choose what to silence: messages and/or shot_sounds")
    existing = _mute_row(db, conversation_id, current_user.id)
    if existing is None:
        existing = models.ConversationMute(
            user_id=current_user.id,
            conversation_id=conversation_id,
            mute_messages=True,
            mute_calls=False,
            hide_message_previews=False,
        )
        db.add(existing)
    span = MUTE_DURATIONS[payload.duration][1]
    existing.mute_messages = payload.messages
    existing.mute_shot_sounds = payload.shot_sounds
    existing.mute_duration = payload.duration
    existing.muted_until = datetime.now(timezone.utc) + span if span else None
    db.commit()
    return _mute_out(conversation_id, existing, "Conversation muted")


@router.delete("/conversations/{conversation_id}/mute", response_model=schemas.ConversationMuteOut)
def unmute_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Don't mute."""
    _get_participant_or_403(db, conversation_id, current_user.id)  # same check as mute
    row = _mute_row(db, conversation_id, current_user.id)
    if row is not None:
        row.mute_messages = False
        row.mute_shot_sounds = None
        row.mute_duration = None
        row.muted_until = None
        if _mute_row_is_default(row):
            db.delete(row)
        db.commit()
        row = None
    return _mute_out(conversation_id, row, "Conversation unmuted")


def _not_cleared_clause(me: models.ConversationParticipant):
    """Messages this participant did not hide with "delete chat" / Clear Chat."""
    hidden = chat_read_service.hidden_before(me)
    clause = models.Message.id > hidden
    if hidden and me.deleted_at is None:
        # Clear Chat keeps starred messages unless asked to clear them
        starred = select(models.MessageFavorite.message_id).where(models.MessageFavorite.user_id == me.user_id)
        clause = or_(clause, models.Message.id.in_(starred))
    return clause


def _visible_message_or_404(db: Session, message_id: int, user_id: int) -> models.Message:
    message = db.get(models.Message, message_id)
    if message is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    me = _get_participant_or_403(db, message.conversation_id, user_id)
    starred = db.query(models.MessageFavorite.id).filter_by(user_id=user_id, message_id=message_id).first()
    if (message.id <= chat_read_service.hidden_before(me) and starred is None) \
            or chat_read_service.deleted_for_me_ids(db, user_id, [message_id]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    return message


# ---------------------------------------------------------------- Shot replays

@router.post("/messages/{message_id}/replay", response_model=schemas.ShotReplayResponse)
async def replay_shot(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Replay a Shot you received. Limited by the chat's Shot Replays setting
    (No replays / 1 / 2). The sender sees "Replayed" (and gets a
    `shot_replayed` event) if their "Tell me when they replay" is on."""
    from app.routers.chat_conversation_settings_routes import shot_replay_alerts, shot_replay_allowance
    message = _visible_message_or_404(db, message_id, current_user.id)
    if not _is_shot(message):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only photo and video Shots can be replayed")
    if message.sender_id == current_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can't replay your own Shot")
    expires = message.expires_at
    if expires is not None and (expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="This Shot has expired")
    setting = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=message.conversation_id).first()
    allowed = shot_replay_allowance(setting)
    row = db.query(models.MessageReplay).filter_by(message_id=message_id, user_id=current_user.id).first()
    used = row.replay_count if row is not None else 0
    if used >= allowed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This Shot can only be viewed once" if allowed == 0 else "No replays left for this Shot")
    if row is None:
        row = models.MessageReplay(message_id=message_id, user_id=current_user.id, replay_count=0)
        db.add(row)
    row.replay_count = used + 1
    row.last_replayed_at = datetime.now(timezone.utc)
    db.commit()
    sender_pref = db.query(models.ConversationThemePreference).filter_by(
        conversation_id=message.conversation_id, user_id=message.sender_id).first()
    if shot_replay_alerts(sender_pref):
        await manager.send_to_users([message.sender_id], {
            "type": "shot_replayed", "conversation_id": message.conversation_id, "message_id": message_id,
            "user_id": current_user.id, "replay_count": row.replay_count,
        })
    return schemas.ShotReplayResponse(
        message="Shot replayed", message_id=message_id, conversation_id=message.conversation_id,
        replays_used=row.replay_count, replays_allowed=allowed, replays_left=max(0, allowed - row.replay_count))


def _hand_off_admin_if_last(conversation: models.Conversation, leaving_user_id: int) -> None:
    """Leaving a group: if the leaver is the last admin, hand admin to the
    earliest-joined remaining member so the group stays manageable."""
    admin_ids = chat_read_service.effective_admin_ids(conversation.participants)
    remaining = [p for p in conversation.participants if p.user_id != leaving_user_id]
    if remaining and admin_ids == {leaving_user_id}:
        successor = min(remaining, key=lambda p: p.id)
        successor.role = chat_read_service.ROLE_ADMIN


def _lock_conversation(db: Session, conversation_id: int) -> None:
    """One at a time per chat: deletes, clears, and new messages (their foreign
    key needs this row), wait here. Rolled back first so that what is read
    after the wait is current, not a snapshot from before it."""
    db.rollback()
    db.query(models.Conversation.id).filter(
        models.Conversation.id == conversation_id
    ).with_for_update().first()


def _delete_conversation_for(db: Session, conversation_id: int, user_id: int) -> None:
    """
    Removes the conversation from the caller's own chat list until a newer
    message arrives; the other participant(s) notice nothing.
      * group: only hidden from the list. The caller stays a member and keeps
        the history; the group is never deleted. Leaving is POST .../leave.
      * 1:1: the history up to now is hidden from the caller too. Once both
        people deleted it, the chat and its messages are deleted outright.
    """
    _lock_conversation(db, conversation_id)
    conversation = _get_conversation_or_404(db, conversation_id)
    my_participant = _get_participant_or_403(db, conversation_id, user_id)

    others = [p for p in conversation.participants if p.user_id != user_id]
    last_id = db.query(func.max(models.Message.id)).filter(
        models.Message.conversation_id == conversation_id
    ).scalar() or 0
    if conversation.is_group:
        # not through the object: a /leave in the same instant may remove the row
        db.query(models.ConversationParticipant).filter_by(id=my_participant.id).update(
            {"list_hidden_until_message_id": last_id})
        nobody_left = False
    elif others:
        # 1:1 "delete for me": keep the row (so the other person still sees
        # who they're chatting with, and the same chat is reused later) and
        # hide everything up to now from the caller. A newer message brings
        # the chat back for them, with only the new messages.
        my_participant.deleted_at = datetime.now(timezone.utc)
        my_participant.cleared_before_message_id = last_id
        my_participant.media_cleared_before_message_id = None
        my_participant.last_read_message_id = max(my_participant.last_read_message_id or 0, last_id)
        nobody_left = all(p.deleted_at is not None and chat_read_service.hidden_before(p) >= last_id
                          for p in conversation.participants)
    else:
        db.delete(my_participant)
        nobody_left = True

    if nobody_left:
        db.delete(conversation)  # cascades messages, reactions, statuses
    db.commit()


@router.delete("/conversations/{conversation_id}", response_model=schemas.MessageResponse)
def delete_conversation(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Removes the chat from your own chat list only; a new message brings it back.
    Group: you stay a member (to leave: POST /conversations/{id}/leave).
    1:1: the history up to now is hidden from you too."""
    _delete_conversation_for(db, conversation_id, current_user.id)
    return schemas.MessageResponse(message="Conversation deleted")


@router.post("/conversations/bulk-delete")
def bulk_delete_conversations(
    payload: BulkConversationDeleteRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Delete up to 100 chats for the caller only. Each one is exactly
    `DELETE /conversations/{id}` (so a group is only hidden, not left); one
    that fails doesn't stop the rest."""
    user_id = current_user.id
    results = []
    for conversation_id in dict.fromkeys(payload.conversation_ids):
        try:
            _delete_conversation_for(db, conversation_id, user_id)
            results.append(_delete_result("conversation_id", conversation_id, "deleted", "Conversation deleted"))
        except HTTPException as exc:
            db.rollback()  # release the lock on this chat
            results.append(_delete_result(
                "conversation_id", conversation_id,
                "not_found" if exc.status_code == status.HTTP_404_NOT_FOUND else "forbidden", exc.detail))
    deleted_ids = [r["conversation_id"] for r in results if r["success"]]
    failed = len(results) - len(deleted_ids)
    return {
        "success": failed == 0,
        "message": "Some conversations could not be deleted" if failed else "Conversations deleted successfully",
        "deleted_count": len(deleted_ids),
        "deleted_conversation_ids": deleted_ids,
        "failed_count": failed,
        "results": results,
    }


def _delete_result(key: str, item_id: int, status_: str, message: str) -> dict:
    return {key: item_id, "success": status_ in ("deleted", "already_deleted"), "status": status_, "message": message}


@router.get("/users/{user_id}/online", response_model=schemas.OnlineStatusOut)
def get_online_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Whether a user currently has an open chat WebSocket connection."""
    exists = db.query(models.User.id).filter(models.User.id == user_id).first()
    if exists is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return schemas.OnlineStatusOut(user_id=user_id, is_online=manager.is_online(user_id))


# ==========================================================================
# Messages
# ==========================================================================

@router.get(
    "/conversations/{conversation_id}/messages", response_model=schemas.PaginatedMessagesResponse
)
def get_messages(
    conversation_id: int,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    filter: Literal["links"] | None = Query(
        None, description="links = only (non-deleted) messages whose text contains a web link"
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_conversation_or_404(db, conversation_id)
    me = _get_participant_or_403(db, conversation_id, current_user.id)

    query = db.query(models.Message).filter(
        models.Message.conversation_id == conversation_id,
        # history hidden by this user's "delete chat" / clear stays hidden
        _not_cleared_clause(me),
        chat_read_service.not_deleted_for(current_user.id),
    )
    if filter == "links":
        query = query.filter(
            models.Message.is_deleted.is_(False), chat_read_service.link_filter()
        )
    total = query.count()
    # Most recent first, same convention as every other paginated feed here.
    messages = (
        query.order_by(models.Message.created_at.desc()).offset(offset).limit(limit).all()
    )

    # Fetching your messages counts as your device having received them —
    # covers the case where you were offline when they were sent (send_message
    # only marks delivered_at immediately for recipients who were online).
    message_ids = [m.id for m in messages if m.sender_id != current_user.id]
    if message_ids:
        undelivered = (
            db.query(models.MessageStatus)
            .filter(
                models.MessageStatus.message_id.in_(message_ids),
                models.MessageStatus.user_id == current_user.id,
                models.MessageStatus.delivered_at.is_(None),
            )
            .all()
        )
        if undelivered:
            now = datetime.now(timezone.utc)
            for s in undelivered:
                s.delivered_at = now
            db.commit()

    items = [_to_message_out(db, m, current_user.id) for m in messages]
    return schemas.PaginatedMessagesResponse(total=total, limit=limit, offset=offset, items=items)


@router.get(
    "/conversations/{conversation_id}/media", response_model=schemas.PaginatedMessagesResponse
)
def get_conversation_media(
    conversation_id: int,
    media_type: models.MediaType | None = Query(
        default=None, description="Filter to just image, video, or audio (voice notes)"
    ),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """The conversation's media gallery — every image/video/voice-note
    message, newest first, optionally narrowed to one media_type. Same
    shape as GET .../messages (still individual messages, just filtered to
    ones with an attachment) so a client can reuse its message-rendering
    code for grid/gallery view."""
    _get_conversation_or_404(db, conversation_id)
    me = _get_participant_or_403(db, conversation_id, current_user.id)

    query = db.query(models.Message).filter(
        models.Message.conversation_id == conversation_id,
        models.Message.is_deleted.is_(False),
        models.Message.media_url.isnot(None),
        # "Saved messages only" clears keep photos and videos here
        models.Message.id > chat_read_service.media_hidden_before(me),
        chat_read_service.not_deleted_for(current_user.id),
        # documents and GIFs have a media_url too, but aren't gallery media
        # (see GET .../attachments?type=document|gif)
        models.Message.message_type.notin_(chat_attachment_service.NON_GALLERY_MESSAGE_TYPES),
    )
    if media_type is not None:
        query = query.filter(models.Message.media_type == media_type)

    total = query.count()
    messages = query.order_by(models.Message.created_at.desc()).offset(offset).limit(limit).all()
    items = [_to_message_out(db, m, current_user.id) for m in messages]
    return schemas.PaginatedMessagesResponse(total=total, limit=limit, offset=offset, items=items)


async def _push_message_event(
    db: Session,
    recipient_ids: list[int],
    message: models.Message,
    event_type: str,
    default_out: schemas.MessageOut,
) -> None:
    """Send a "message" / "message_edited" socket event. Normally every
    recipient gets the same payload; a shared reel/post's preview depends on
    who's looking, so those are built and sent per recipient."""
    base = {"type": event_type, "conversation_id": message.conversation_id}
    reply_deleted_by_someone = False
    if event_type == "message_edited" or message.reply_to_message_id is not None:
        # "Delete for me": don't send the message back to someone who deleted
        # it, or quote an original they deleted.
        MD = models.MessageDeletion
        rows = db.query(MD.message_id, MD.user_id).filter(
            MD.message_id.in_([i for i in (message.id, message.reply_to_message_id) if i is not None])).all()
        deleted_by = {uid for mid, uid in rows if mid == message.id}
        recipient_ids = [uid for uid in recipient_ids if uid not in deleted_by]
        reply_deleted_by_someone = any(mid == message.reply_to_message_id for mid, _ in rows)
    if (
        message.shared_reel_id is None
        and message.shared_post_id is None
        and message.shared_video_id is None
        and message.sticker_id is None
        and message.message_type != "poll"  # my_option_ids differ per viewer
        and not reply_deleted_by_someone
    ):
        await manager.send_to_users(
            recipient_ids, {**base, "message": default_out.model_dump(mode="json")}
        )
        return
    for uid in recipient_ids:
        out = _to_message_out(db, message, viewer_id=uid)
        await manager.send_to_users([uid], {**base, "message": out.model_dump(mode="json")})


async def _maybe_send_default_menu(
    db: Session,
    conversation_id: int,
    customer: models.User,
    customer_message: models.Message,
) -> schemas.MessageOut | None:
    """Automatic default menu. Called right after `customer` sent
    `customer_message`; if the other person in this 1:1 conversation is a
    Business / Premium account with an enabled default menu and the
    conversation has been inactive, sends that account's greeting — from
    them, flagged `is_auto_message` — with the menu attached as ordinary
    message options (so selection and analytics work as usual).

    Returns the greeting as the *customer* sees it (for the `auto_reply`
    field of their send response), or None. It never fails the customer's
    send: the customer's message is already saved, so any error here is
    logged and swallowed.
    """
    try:
        conversation = db.get(models.Conversation, conversation_id)
        if conversation is None or conversation.is_group:
            return None
        participant_ids = _conversation_participant_ids(db, conversation_id)
        if len(participant_ids) != 2 or customer.id not in participant_ids:
            return None
        business = db.get(models.User, next(uid for uid in participant_ids if uid != customer.id))
        if business is None:
            return None

        menu = chat_option_service.active_default_menu(db, business)
        if menu is None:
            return None

        # If the conversation was just created with the menu-bearing intro,
        # return that already-persisted message rather than sending a duplicate
        # greeting after the customer's first message. On later inactive
        # conversations, the normal 24-hour re-send behavior still applies.
        prior_human_message = (
            db.query(models.Message)
            .filter(
                models.Message.conversation_id == conversation_id,
                models.Message.id < customer_message.id,
                models.Message.is_deleted.is_(False),
                models.Message.is_auto_message.is_(False),
            )
            .order_by(models.Message.id.desc())
            .first()
        )
        if prior_human_message is None:
            intro = (
                db.query(models.Message)
                .filter(
                    models.Message.conversation_id == conversation_id,
                    models.Message.sender_id == business.id,
                    models.Message.is_auto_message.is_(True),
                    models.Message.is_deleted.is_(False),
                )
                .order_by(models.Message.id.desc())
                .first()
            )
            if intro is not None and intro.options:
                return _to_message_out(db, intro, customer.id)

        if not chat_option_service.conversation_is_inactive(db, conversation_id, customer_message.id):
            return None

        greeting = models.Message(
            conversation_id=conversation_id,
            sender_id=business.id,
            content=chat_option_service.effective_greeting(menu),
            is_auto_message=True,
        )
        business_view = await _create_and_dispatch_message(
            db,
            conversation_id,
            greeting,
            business,
            greeting.content[:80],
            options=[schemas.ChatOptionIn(title=o["title"], action=o["action"]) for o in menu.options],
            mark_sender_read=False,  # the customer's message is still unread for the business
            accept_pending=False,  # an automatic greeting is not the business accepting the request
        )
        # The business's own open chat screen should show it too.
        await _push_message_event(db, [business.id], greeting, "message", business_view)
        return _to_message_out(db, greeting, customer.id)
    except Exception:  # noqa: BLE001 - must never break the customer's send
        logger.exception("default menu auto-send failed for conversation %s", conversation_id)
        db.rollback()
        return None


async def _create_and_dispatch_message(
    db: Session,
    conversation_id: int,
    message: models.Message,
    current_user: models.User,
    preview: str,
    options: list[schemas.ChatOptionIn] | None = None,
    mark_sender_read: bool = True,
    accept_pending: bool = True,
    notify: bool = True,
) -> schemas.MessageOut:
    """Shared by send_message (text) and send_media_message (image/video/
    voice): persist the message, mark it read for the sender, create
    per-recipient delivery-status rows, push it live over the chat socket,
    and notify anyone who isn't currently connected. `preview` is the
    short text used in that notification (e.g. the caption, or "Sent a
    photo" for a caption-less media message)."""
    conversation = db.get(models.Conversation, conversation_id)
    if conversation is not None and not conversation.is_group and len(conversation.participants) == 1:
        partner = chat_read_service.missing_direct_partner_ids(db, [conversation], current_user.id).get(conversation_id)
        if partner is not None:
            _restore_direct_partner(db, conversation, partner, initiator_id=current_user.id)  # so the message reaches them
    db.add(message)
    if message.message_type == "sticker" and message.sticker_id is not None:
        db.add(models.StickerUsage(user_id=current_user.id, sticker_id=message.sticker_id))
    for position, option in enumerate(options or []):
        message.options.append(models.ChatMessageOption(
            title=option.title, action=option.action, display_order=position,
            url=getattr(option, "url", None),
        ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        _get_conversation_or_404(db, conversation_id)  # everyone deleted the chat meanwhile
        raise
    db.refresh(message)

    my_participant = _get_participant_or_403(db, conversation_id, current_user.id)
    # Replying inside a message request accepts it: without this, a user whose
    # row is still `pending` (e.g. the other side messaged first and this user
    # answered through the existing thread) stays stuck in /requests and never
    # reaches /conversations even after they have sent a message.
    # accept_pending=False is for system-generated messages sent *as* the
    # recipient (the default-menu auto-greeting): the recipient never chose to
    # reply, so it must not move their request into /conversations.
    if accept_pending and my_participant.status == models.ParticipantStatus.pending:
        my_participant.status = models.ParticipantStatus.accepted
        db.commit()
    if mark_sender_read:
        my_participant.last_read_message_id = message.id
        db.commit()

    participant_ids = _conversation_participant_ids(db, conversation_id)
    recipient_ids = [uid for uid in participant_ids if uid != current_user.id]

    # Restrict: "Their new messages go to Message requests" (1:1 chats). The
    # restricter's row goes back to pending, so the chat shows as an incoming
    # request until they accept or reply.
    if conversation is not None and not conversation.is_group:
        for uid in recipient_ids:
            if is_restricted(db, uid, current_user.id):
                row = db.query(models.ConversationParticipant).filter_by(
                    conversation_id=conversation_id, user_id=uid).first()
                if row is not None and row.status == models.ParticipantStatus.accepted:
                    row.status = models.ParticipantStatus.pending
        db.commit()

    now = datetime.now(timezone.utc)
    for uid in recipient_ids:
        db.add(models.MessageStatus(
            message_id=message.id,
            user_id=uid,
            delivered_at=now if manager.is_online(uid) else None,
        ))
    db.commit()

    message_out = _to_message_out(db, message, current_user.id)

    await _push_message_event(db, recipient_ids, message, "message", message_out)

    # notify=False: one item of a multi-message send (gallery album); the
    # caller lets only the last item notify, so an album is one notification.
    offline_ids = [uid for uid in recipient_ids if not manager.is_online(uid)] if notify else []
    # Muted-conversation participants still get delivery/WS updates above
    # (the thread itself is unaffected) — muting only suppresses the
    # Notification row + push below, same as Instagram's "mute
    # notifications for this chat".
    deliveries: list[int] = []      # sent together below: a big group must not wait one by one
    events = notification_events.message_events(db, conversation, message, current_user, offline_ids)
    for uid in offline_ids:
        # group chats: no message notification between two members who have
        # blocked each other (the message itself still reaches the group)
        if is_blocked(db, current_user.id, uid):
            continue
        plan = _notification_plan(db, uid, conversation_id, current_user, message, preview)
        if plan is None:
            continue
        await notify_user(
            db,
            user_id=uid,
            actor=current_user,
            target_type="conversation",
            target_id=conversation_id,
            deliveries=deliveries,
            **_as_event(plan, events.get(uid, {}), preview),
        )
    await deliver(db, deliveries)
    if notify:      # a post / reel / story sent in a chat: its owner is told
        await notification_events.in_thread(notification_events.shared, db, message, current_user)

    return message_out


def _as_event(plan: dict, event: dict, preview: str) -> dict:
    """notify_user options for one recipient: their settings for this chat
    (`plan`) plus what the message is to them (a mention, a request ...).
    What the settings hide stays hidden."""
    out = {**plan, "notif_type": event.get("notif_type", models.NotificationType.message),
           "event": event.get("event"), "dedupe_key": event.get("dedupe_key")}
    out["push_data"] = {**plan["push_data"], **event.get("data", {})}
    if plan["push_data"]["preview"] == "nothing" or "message" not in event:
        return out
    out["message"] = event["message"]
    if event.get("label") and plan["push_body"].endswith(preview):     # "asha mentioned you: see you at 5"
        out["push_body"] = event["label"] + (f": {preview}" if preview else "")
    return out


def _notification_plan(db: Session, uid: int, conversation_id: int, sender: models.User,
                       message: models.Message | None, preview: str) -> dict | None:
    """What (if anything) `uid` is notified about a new message, from their
    Mute notifications, Notifications and Chat Lock settings for this chat.
    None = no Notification row and no push. `message` is None for other news
    from the chat (added to the group, request accepted ...)."""
    from app.routers.chat_conversation_settings_routes import lock_flags
    row = db.query(models.ConversationMute).filter(
        models.ConversationMute.user_id == uid, models.ConversationMute.conversation_id == conversation_id).first()
    if row is not None:
        until = row.muted_until
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        mute_active = until is None or until > datetime.now(timezone.utc)
        if mute_active:
            if message is not None and _is_shot(message):
                # older mutes (no shot setting) silenced Shots too
                shots_muted = row.mute_messages if row.mute_shot_sounds is None else row.mute_shot_sounds
                if shots_muted:
                    return None
            elif row.mute_messages:
                return None
        if row.show_notifications is False:
            return None
    # Restrict: their messages are requests now - no notification.
    if is_restricted(db, uid, sender.id):
        return None
    pref = db.query(models.ConversationThemePreference).filter_by(conversation_id=conversation_id, user_id=uid).first()
    _, _, hide_content = lock_flags(pref)
    mode = (row.preview_mode if row is not None else None) or (
        "legacy_hidden" if row is not None and row.hide_message_previews else "name_and_message")
    text = f"{sender.username} sent you a message"
    conversation = db.get(models.Conversation, conversation_id)
    is_group = conversation is not None and conversation.is_group
    data = {
        "conversation_id": conversation_id,
        **({"message_id": message.id} if message is not None else {}),
        "is_group": "true" if is_group else "false",
        "show_on_lock_screen": "false" if row is not None and row.show_on_lock_screen is False else "true",
        "sound": (row.notification_sound if row is not None else None) or "default",
        "vibrate": "false" if row is not None and row.vibrate is False else "true",
        "preview": "nothing" if hide_content else ("nothing" if mode == "legacy_hidden" else mode),
    }
    if hide_content:  # Chat Lock "Hide notification content"
        return {"message": "New message", "push_title": "New message", "push_body": "", "push_data": data}
    if mode == "nothing":
        return {"message": text, "push_title": "New message", "push_body": "", "push_data": data}
    if is_group and conversation.title:     # "Trip to Goa" / "asha: see you at 5"
        body = {"name_only": "New message", "legacy_hidden": "sent a message"}.get(mode, preview)
        return {"message": text, "push_title": conversation.title, "push_body": f"{sender.username}: {body}", "push_data": data}
    if mode == "name_only":
        return {"message": text, "push_body": "New message", "push_data": data}
    if mode == "legacy_hidden":
        return {"message": text, "push_body": "You received a new message", "push_data": data}
    return {"message": text, "push_body": preview, "push_data": data}


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=schemas.MessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def send_message(
    conversation_id: int,
    payload: schemas.MessageCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_conversation_or_404(db, conversation_id)
    _get_participant_or_403(db, conversation_id, current_user.id)
    _reject_if_blocked_in_conversation(db, conversation_id, current_user.id)

    reply_to_id = _validate_reply_target(db, conversation_id, payload.reply_to_message_id)

    if payload.options:
        # Backend-enforced: only Business / active-Premium accounts may attach buttons.
        chat_option_service.require_eligible_sender(db, current_user)

    sticker_row = None
    if payload.message_type == "sticker":
        sticker_row = db.query(models.Sticker).filter(models.Sticker.id == payload.sticker_id).first()
        if sticker_row is None:
            raise HTTPException(status_code=404, detail="Sticker not found")
        can_use = (
            (sticker_row.owner_id == current_user.id and sticker_row.visibility == "private")
            or (sticker_row.visibility == "public" and sticker_row.approval_status == "approved")
            or db.query(models.Message.id).filter(
                models.Message.conversation_id == conversation_id,
                models.Message.sticker_id == sticker_row.id,
            ).first() is not None
        )
        if not can_use:
            raise HTTPException(status_code=404, detail="Sticker not found")
    shared_id = None
    if payload.target_type is not None:
        # Share a post / reel / long video as a card (optionally with a note
        # in `content`).
        shared_id = engagement.resolve_public_id(db, payload.target_type, payload.target_id)
        if payload.target_type == "reel":
            _get_shareable_reel_or_404(db, shared_id, current_user.id)
        elif payload.target_type == "post":
            _get_shareable_post_or_404(db, shared_id, current_user.id)
        else:
            from app.routers.share_routes import _require_video_shareable
            video = db.get(models.Video, shared_id)
            _require_author_visible(db, video.user, current_user.id)
            _require_video_shareable(db, video, current_user.id)

    message = models.Message(
        conversation_id=conversation_id,
        sender_id=current_user.id,
        content=payload.content,
        message_type=payload.message_type,
        sticker_id=payload.sticker_id if payload.message_type == "sticker" else None,
        reply_to_message_id=reply_to_id,
        shared_reel_id=shared_id if payload.target_type == "reel" else None,
        shared_post_id=shared_id if payload.target_type == "post" else None,
        shared_video_id=shared_id if payload.target_type == "video" else None,
        expires_at=_message_expiry(db, conversation_id),
    )
    default_preview = f"Sent a {payload.target_type}" if payload.target_type is not None else ""
    text = payload.content or ("Sent a sticker" if payload.message_type == "sticker" else default_preview)
    preview = text if len(text) <= 80 else text[:77] + "..."
    message_out = await _create_and_dispatch_message(
        db, conversation_id, message, current_user, preview, options=payload.options
    )
    message_out.auto_reply = await _maybe_send_default_menu(db, conversation_id, current_user, message)
    return message_out


@router.post(
    "/conversations/{conversation_id}/media",
    response_model=schemas.MediaMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def send_media_message(
    conversation_id: int,
    file: UploadFile,
    caption: str | None = Form(default=None),
    reply_to_message_id: int | None = Form(default=None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Send an image, video, or voice note. `file`'s content-type decides
    which: images and videos go through the same validation as posts/reels
    (see save_upload_file); anything under `audio/*` is treated as a voice
    note. `caption` is optional text alongside the media."""
    _get_conversation_or_404(db, conversation_id)
    _get_participant_or_403(db, conversation_id, current_user.id)
    _reject_if_blocked_in_conversation(db, conversation_id, current_user.id)

    reply_to_id = _validate_reply_target(db, conversation_id, reply_to_message_id)

    content_type = (file.content_type or "").lower()
    if content_type.startswith("audio/"):
        url, kind = save_upload_file(file, "chat_voice", allow_audio=True)
    else:
        url, kind = save_upload_file(file, "chat_media", allow_video=True, playable=True)

    media_type = {
        "image": models.MediaType.image,
        "video": models.MediaType.video,
        "audio": models.MediaType.audio,
    }[kind]

    message = models.Message(
        conversation_id=conversation_id,
        sender_id=current_user.id,
        content=caption,
        media_url=url,
        media_type=media_type,
        reply_to_message_id=reply_to_id,
        expires_at=_message_expiry(db, conversation_id),
    )
    preview = caption or {"image": "Sent a photo", "video": "Sent a video", "audio": "Sent a voice message"}[kind]
    message_out = await _create_and_dispatch_message(db, conversation_id, message, current_user, preview)
    # The message row is committed at this point, so this is a successfully
    # sent shot. Photo/video only; never fails the send.
    chat_streak_service.record_shot_safely(db, message)
    auto_reply = await _maybe_send_default_menu(db, conversation_id, current_user, message)
    return schemas.MediaMessageResponse(
        auto_reply=auto_reply,
        id=message_out.id,
        conversation_id=message_out.conversation_id,
        sender_id=message_out.sender_id,
        content=message_out.content,
        media_url=message_out.media_url,
        media_type=message_out.media_type,
        reply_to_message_id=message_out.reply_to_message_id,
        created_at=message_out.created_at,
        is_starred=message_out.is_starred,
        is_shot=message_out.is_shot,
        replays_used=message_out.replays_used,
        replays_left=message_out.replays_left,
        is_replayed=message_out.is_replayed,
    )


@router.post("/conversations/{conversation_id}/read", response_model=schemas.MarkReadResponse)
async def mark_conversation_read(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Marks everything currently in the conversation as read by the caller,
    and lets other participants know via a 'read' WebSocket event."""
    _get_conversation_or_404(db, conversation_id)
    participant = _get_participant_or_403(db, conversation_id, current_user.id)

    latest = (
        db.query(models.Message)
        .filter(models.Message.conversation_id == conversation_id)
        .order_by(models.Message.id.desc())
        .first()
    )
    if latest is not None:
        participant.last_read_message_id = latest.id
        db.commit()

        now = datetime.now(timezone.utc)
        statuses = (
            db.query(models.MessageStatus)
            .join(models.Message, models.Message.id == models.MessageStatus.message_id)
            .filter(
                models.Message.conversation_id == conversation_id,
                models.MessageStatus.user_id == current_user.id,
                models.MessageStatus.read_at.is_(None),
            )
            .all()
        )
        for s in statuses:
            s.read_at = now
            if s.delivered_at is None:
                s.delivered_at = now  # reading implies it was delivered
        if statuses:
            db.commit()

    # Restrict: people you restricted don't see when you've read their messages.
    restricted = set(privacy_service.restricted_user_ids(db, current_user.id))
    other_ids = [uid for uid in _conversation_participant_ids(db, conversation_id)
                 if uid != current_user.id and uid not in restricted]
    await manager.send_to_users(
        other_ids,
        {
            "type": "read",
            "conversation_id": conversation_id,
            "user_id": current_user.id,
            "last_read_message_id": latest.id if latest else None,
        },
    )

    return schemas.MarkReadResponse(
        message="Marked as read", last_read_message_id=latest.id if latest else None
    )


def _get_message_or_404(db: Session, message_id: int, viewer_id: int | None = None) -> models.Message:
    """With viewer_id, a message that user deleted for themselves is a 404 too."""
    message = db.query(models.Message).filter(models.Message.id == message_id).first()
    if message is None or (
        viewer_id is not None and chat_read_service.deleted_for_me_ids(db, viewer_id, [message_id])
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    return message


@router.put("/messages/{message_id}", response_model=schemas.MessageOut)
async def edit_message(
    message_id: int,
    payload: schemas.MessageEditRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = _get_message_or_404(db, message_id, current_user.id)
    if message.sender_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only edit your own messages"
        )
    if message.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Can't edit a deleted message"
        )

    message.content = payload.content
    message.edited_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(message)

    message_out = _to_message_out(db, message, current_user.id)
    other_ids = [
        uid for uid in _conversation_participant_ids(db, message.conversation_id)
        if uid != current_user.id
    ]
    await _push_message_event(db, other_ids, message, "message_edited", message_out)
    return message_out


@retry_on_conflict  # a double tap inserts the same row twice
def _delete_messages_for_me(*, db: Session, user_id: int, message_ids: list[int]) -> set[int]:
    """Hide messages from one user and drop their star on them. Returns the
    ids that were not hidden before."""
    new_ids = set(message_ids) - chat_read_service.deleted_for_me_ids(db, user_id, message_ids)
    db.add_all(models.MessageDeletion(message_id=mid, user_id=user_id) for mid in sorted(new_ids))
    if new_ids:
        db.query(models.MessageFavorite).filter(
            models.MessageFavorite.user_id == user_id, models.MessageFavorite.message_id.in_(new_ids),
        ).delete(synchronize_session=False)
    db.commit()
    return new_ids


def _delete_messages_for_everyone(db: Session, messages: list[models.Message]) -> None:
    """Soft delete: the rows stay, _to_message_out never shows the content again."""
    now = datetime.now(timezone.utc)
    for message in messages:
        message.is_deleted = True
        message.deleted_at = now
    db.query(models.MessageReaction).filter(
        models.MessageReaction.message_id.in_([m.id for m in messages])
    ).delete(synchronize_session=False)
    db.commit()


async def _push_deleted_for_me(user_id: int, conversation_id: int, message_ids: list[int]) -> None:
    """Only to the user's own devices; nobody else is told."""
    await manager.send_to_user(user_id, {
        "type": "messages_deleted_for_me", "conversation_id": conversation_id, "message_ids": message_ids})


async def _push_bulk_deleted(db: Session, conversation_id: int, message_ids: list[int]) -> None:
    await manager.send_to_users(
        _conversation_participant_ids(db, conversation_id),
        {"type": "messages_bulk_deleted", "conversation_id": conversation_id, "message_ids": message_ids})


@router.post("/messages/bulk-delete")
async def bulk_delete_messages(
    payload: BulkMessageDeleteRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Delete up to 500 messages of one conversation.

    - no `scope`: your own messages, for everyone, all or nothing (one bad id
      fails the whole request).
    - `scope=me`: any message, hidden from you only.
    - `scope=everyone`: your own messages, for everyone. With somebody else's
      message in the selection: 403, and nothing is deleted (use `scope=me`).
    With a scope every id gets its own entry in `results`."""
    _require_participant(db, payload.chat_id, current_user.id)
    ids = list(dict.fromkeys(payload.message_ids))
    messages = (
        db.query(models.Message)
        .filter(
            models.Message.conversation_id == payload.chat_id,
            models.Message.id.in_(ids),
        )
        .all()
    )
    if payload.scope == "everyone" and any(m.sender_id != current_user.id for m in messages):
        raise HTTPException(status_code=403, detail=(
            "This selection has other people's messages. You can only delete it for yourself"))
    if payload.scope is not None:
        return await _bulk_delete_with_results(db, payload, ids, messages, current_user.id)
    found_ids = {message.id for message in messages}
    if found_ids != set(ids):
        raise HTTPException(status_code=404, detail="One or more messages were not found in this chat")
    if any(message.sender_id != current_user.id for message in messages):
        raise HTTPException(status_code=403, detail="You can only delete your own messages")

    active_messages = [message for message in messages if not message.is_deleted]
    if active_messages:
        _delete_messages_for_everyone(db, active_messages)

    deleted_ids = [message.id for message in active_messages]
    if deleted_ids:
        await _push_bulk_deleted(db, payload.chat_id, deleted_ids)
    return {
        "success": True,
        "message": "Messages deleted successfully",
        "chat_id": payload.chat_id,
        "deleted_count": len(deleted_ids),
        "deleted_message_ids": deleted_ids,
    }


async def _bulk_delete_with_results(
    db: Session, payload: BulkMessageDeleteRequest, ids: list[int], messages: list[models.Message], user_id: int,
) -> dict:
    """Bulk delete with a scope; `messages` are the ones found in this chat."""
    for_me = payload.scope == "me"
    by_id = {m.id: m for m in messages}
    if for_me:
        new_ids = _delete_messages_for_me(db=db, user_id=user_id, message_ids=list(by_id))
    else:
        active = [m for m in messages if not m.is_deleted]
        new_ids = {m.id for m in active}
        if active:
            _delete_messages_for_everyone(db, active)
    results = []
    for mid in ids:
        if mid not in by_id:
            outcome = ("not_found", "Message not found in this chat")
        elif mid in new_ids:
            outcome = ("deleted", "Message deleted")
        else:
            outcome = ("already_deleted", "Message was already deleted")
        results.append(_delete_result("message_id", mid, *outcome))
    deleted_ids = [mid for mid in ids if mid in new_ids]
    if deleted_ids and for_me:
        await _push_deleted_for_me(user_id, payload.chat_id, deleted_ids)
    elif deleted_ids:
        await _push_bulk_deleted(db, payload.chat_id, deleted_ids)
    failed = sum(not r["success"] for r in results)
    return {
        "success": failed == 0,
        "message": "Some messages could not be deleted" if failed else "Messages deleted successfully",
        "chat_id": payload.chat_id,
        "scope": payload.scope,
        "deleted_count": len(deleted_ids),
        "deleted_message_ids": deleted_ids,
        "failed_count": failed,
        "results": results,
    }


@router.post("/conversations/{conversation_id}/leave")
async def leave_chat_screen(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """1:1 chats — call when the chat screen is closed. In disappearing mode
    (every participant's preference ON), clear the messages sent since the
    chat became disappearing, for everyone. Messages sent while the chat was
    regular are never deleted. In regular mode, preserve history.

    Group chats — leaves the group: removes ONLY the caller's membership
    (last admin hands admin to the earliest-joined member). Group messages
    are never deleted, even when the last member leaves, and the remaining
    members keep the full history. Mode is always 'regular'."""
    from app.routers.chat_conversation_settings_routes import effective_chat_mode
    conversation = _get_conversation_or_404(db, conversation_id)
    if conversation.is_group:
        from app.routers.chat_group_routes import _notify_group_updated
        me = _get_participant_or_403(db, conversation_id, current_user.id)
        _hand_off_admin_if_last(conversation, current_user.id)
        db.delete(me)
        db.commit()
        remaining = db.query(models.ConversationParticipant).filter(
            models.ConversationParticipant.conversation_id == conversation_id).count()
        await _notify_group_updated(db, conversation_id, current_user.id, "member_left", user_id=current_user.id)
        return {
            "success": True,
            "conversation_id": conversation_id,
            "mode": "regular",
            "deleted_count": 0,
            "messages_cleared": False,
            "left_group": True,
            "remaining_members": remaining,
        }
    _require_participant(db, conversation_id, current_user.id)
    setting = db.query(models.ConversationDisappearingSetting).filter_by(
        conversation_id=conversation_id
    ).first()
    mode = effective_chat_mode(db, conversation_id)
    deleted_count = 0
    if mode == "disappearing":
        query = db.query(models.Message).filter(
            models.Message.conversation_id == conversation_id
        )
        if setting is not None and setting.disappearing_since_message_id is not None:
            query = query.filter(models.Message.id > setting.disappearing_since_message_id)
        messages = query.all()
        deleted_count = len(messages)
        for message in messages:
            db.delete(message)
        db.commit()
        participant_ids = [
            uid for uid in _conversation_participant_ids(db, conversation_id)
            if uid != current_user.id
        ]
        await manager.send_to_users(
            participant_ids,
            {
                "type": "conversation_messages_cleared",
                "conversation_id": conversation_id,
                "reason": "disappearing_chat_left",
            },
        )
    return {
        "success": True,
        "conversation_id": conversation_id,
        "mode": mode,
        "deleted_count": deleted_count,
        "messages_cleared": mode == "disappearing",
    }


@router.delete("/messages/{message_id}", response_model=schemas.MessageResponse)
async def delete_message(
    message_id: int,
    scope: DeleteScope = Query("everyone", description=(
        "everyone = your own message, for all participants (default); me = any message, hidden from you only")),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Soft delete — the row and its history stay (for moderation/audit),
    but content is never returned again once deleted; see _to_message_out.
    This deletes for everyone in the conversation, not just the caller;
    `scope=me` hides the message from the caller only."""
    message = _get_message_or_404(db, message_id)
    if scope == "me":
        _require_participant(db, message.conversation_id, current_user.id)
        conversation_id, user_id = message.conversation_id, current_user.id
        if _delete_messages_for_me(db=db, user_id=user_id, message_ids=[message_id]):
            await _push_deleted_for_me(user_id, conversation_id, [message_id])
        return schemas.MessageResponse(message="Message deleted for you")
    if message.sender_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own messages"
        )
    _require_participant(db, message.conversation_id, current_user.id)
    if message.is_deleted:
        # already deleted: keep the original deleted_at, don't re-broadcast
        return schemas.MessageResponse(message="Message deleted")

    _delete_messages_for_everyone(db, [message])
    await manager.send_to_users(
        _conversation_participant_ids(db, message.conversation_id),  # the sender's other devices too
        {
            "type": "message_deleted",
            "conversation_id": message.conversation_id,
            "message_id": message_id,
        },
    )
    return schemas.MessageResponse(message="Message deleted")


@router.post("/messages/{message_id}/react", response_model=schemas.MessageOut)
async def react_to_message(
    message_id: int,
    payload: schemas.MessageReactionCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = _get_message_or_404(db, message_id, current_user.id)
    _require_participant(db, message.conversation_id, current_user.id)
    if message.is_deleted:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Can't react to a deleted message"
        )

    existing = (
        db.query(models.MessageReaction)
        .filter(
            models.MessageReaction.message_id == message_id,
            models.MessageReaction.user_id == current_user.id,
        )
        .first()
    )
    if existing is not None:
        existing.emoji = payload.emoji
    else:
        db.add(models.MessageReaction(
            message_id=message_id, user_id=current_user.id, emoji=payload.emoji
        ))
    db.commit()
    db.refresh(message)

    message_out = _to_message_out(db, message, current_user.id)
    other_ids = [
        uid for uid in _conversation_participant_ids(db, message.conversation_id)
        if uid != current_user.id
    ]
    await manager.send_to_users(
        other_ids,
        {
            "type": "message_reaction",
            "conversation_id": message.conversation_id,
            "message_id": message_id,
            "user_id": current_user.id,
            "emoji": payload.emoji,
        },
    )
    if existing is None:
        await notification_events.in_thread(
            notification_events.message_reacted, db, message, current_user, payload.emoji)
    return message_out


@router.delete("/messages/{message_id}/react", response_model=schemas.MessageOut)
async def remove_message_reaction(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = _get_message_or_404(db, message_id)
    _require_participant(db, message.conversation_id, current_user.id)

    existing = (
        db.query(models.MessageReaction)
        .filter(
            models.MessageReaction.message_id == message_id,
            models.MessageReaction.user_id == current_user.id,
        )
        .first()
    )
    if existing is not None:
        db.delete(existing)
        db.commit()
        db.refresh(message)

        other_ids = [
            uid for uid in _conversation_participant_ids(db, message.conversation_id)
            if uid != current_user.id
        ]
        await manager.send_to_users(
            other_ids,
            {
                "type": "message_reaction_removed",
                "conversation_id": message.conversation_id,
                "message_id": message_id,
                "user_id": current_user.id,
            },
        )

    return _to_message_out(db, message, current_user.id)


# ==========================================================================
# Chat settings
# ==========================================================================

@router.get("/settings/font", response_model=schemas.ChatFontResponse)
def get_chat_font(
    current_user: models.User = Depends(get_current_user),
):
    """Return the current user's chat display-font preference."""
    return schemas.ChatFontResponse(message="Chat font retrieved", font=current_user.chat_font or "default")


@router.put("/settings/font", response_model=schemas.ChatFontResponse)
def update_chat_font(
    payload: schemas.ChatFontUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    current_user.chat_font = payload.font
    db.commit()
    return schemas.ChatFontResponse(message="Chat font updated", font=payload.font)


# ==========================================================================
# WebSocket — real-time delivery, typing indicators, presence
# ==========================================================================
#
# Connect with:  ws(s)://<host>/api/chat/ws?token=<access_token>
#
# The browser WebSocket API can't set an Authorization header, so the access
# token travels as a query parameter here instead (same token you already
# use for REST calls).
#
# Client -> server messages (JSON):
#   {"type": "typing", "conversation_id": 1}
#   {"type": "ping"}
#
# Server -> client messages (JSON):
#   {"type": "message", "conversation_id": 1, "message": {...MessageOut}}
#   {"type": "typing", "conversation_id": 1, "user_id": 4}
#   {"type": "read", "conversation_id": 1, "user_id": 4, "last_read_message_id": 12}
#   {"type": "presence", "user_id": 4, "status": "online" | "offline"}
#   {"type": "pong"}
#   {"type": "error", "detail": "..."}

def _user_conversation_partner_ids(db: Session, user_id: int) -> set[int]:
    """Every other user who shares a conversation with this user — the
    audience for that user's presence changes."""
    conv_ids = select(models.ConversationParticipant.conversation_id).where(
        models.ConversationParticipant.user_id == user_id
    )
    rows = (
        db.query(models.ConversationParticipant.user_id)
        .filter(
            models.ConversationParticipant.conversation_id.in_(conv_ids),
            models.ConversationParticipant.user_id != user_id,
        )
        .distinct()
        .all()
    )
    return {r[0] for r in rows}


@router.websocket("/ws")
async def chat_websocket(websocket: WebSocket, token: str = Query(...)):
    db = SessionLocal()
    try:
        user = get_user_from_raw_token(token, db)
        if user is None:
            await websocket.close(code=4401)
            return

        user_id = user.id
        partner_ids = _user_conversation_partner_ids(db, user_id)
        just_came_online = await manager.connect(user_id, websocket)
        chat_read_service.touch_last_seen(db, user_id)
        db.close()  # give the connection back: a socket can stay open for hours

        if just_came_online and partner_ids:
            await manager.send_to_users(
                partner_ids, {"type": "presence", "user_id": user_id, "status": "online"}
            )

        try:
            while True:
                data = await receive_object(websocket)
                if data is None:
                    await websocket.send_json({"type": "error", "detail": "Messages must be JSON objects"})
                    continue
                event_type = data.get("type")

                if event_type == "ping":
                    await websocket.send_json({"type": "pong"})

                elif event_type == "typing":
                    conversation_id = data.get("conversation_id")
                    if not isinstance(conversation_id, int):
                        await websocket.send_json({"type": "error", "detail": "conversation_id is required"})
                        continue
                    is_participant = (
                        db.query(models.ConversationParticipant.id)
                        .filter(
                            models.ConversationParticipant.conversation_id == conversation_id,
                            models.ConversationParticipant.user_id == user_id,
                        )
                        .first()
                        is not None
                    )
                    others = [
                        uid for uid in _conversation_participant_ids(db, conversation_id) if uid != user_id
                    ]
                    db.close()
                    if not is_participant:
                        await websocket.send_json({"type": "error", "detail": "Not a participant in that conversation"})
                        continue
                    await manager.send_to_users(
                        others,
                        {"type": "typing", "conversation_id": conversation_id, "user_id": user_id},
                    )

                else:
                    await websocket.send_json({"type": "error", "detail": f"Unknown event type '{event_type}'"})

        except WebSocketDisconnect:
            pass
        finally:
            just_went_offline = await manager.disconnect(user_id, websocket)
            if just_went_offline:
                chat_read_service.touch_last_seen(db, user_id)
            if just_went_offline and partner_ids:
                await manager.send_to_users(
                    partner_ids, {"type": "presence", "user_id": user_id, "status": "offline"}
                )
    finally:
        db.close()

# ---------------------------------------------------------------------------
# Message actions: forward, favourites, message info, and pinning
# --------------------------------------------------------------------------------------

class ForwardMessageRequest(BaseModel):
    target_chat_ids: list[int] = Field(..., min_length=1, max_length=20)
    caption: str | None = Field(default=None, max_length=2200)


def _forwardable_attachment(attachment):
    """A forwarded gallery item is a single item, not part of the old album."""
    if not isinstance(attachment, dict):
        return attachment
    return {k: v for k, v in attachment.items() if k not in ("album_id", "album_index", "album_count")}


@router.post("/messages/{message_id}/forward", status_code=status.HTTP_201_CREATED)
async def forward_message(
    message_id: int,
    payload: ForwardMessageRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    original = db.query(models.Message).filter(
        models.Message.id == message_id, models.Message.is_deleted.is_(False),
        chat_read_service.not_deleted_for(current_user.id),
    ).first()
    if original is None:
        raise HTTPException(status_code=404, detail="Message not found")
    _get_participant_or_403(db, original.conversation_id, current_user.id)
    if original.expires_at is not None:
        expiry = original.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if expiry <= datetime.now(timezone.utc):
            raise HTTPException(status_code=410, detail="Expired messages cannot be forwarded")

    if len(set(payload.target_chat_ids)) != len(payload.target_chat_ids):
        raise HTTPException(status_code=400, detail="Duplicate target_chat_ids are not allowed")
    if original.message_type == "poll":
        # votes belong to the original chat; create a new poll instead
        raise HTTPException(status_code=400, detail="Polls cannot be forwarded")

    # Every chat is checked before the first message is sent.
    for target_id in payload.target_chat_ids:
        _get_conversation_or_404(db, target_id)
        _get_participant_or_403(db, target_id, current_user.id)
        _reject_if_blocked_in_conversation(db, target_id, current_user.id)
        if target_id == original.conversation_id:
            raise HTTPException(status_code=400, detail="Cannot forward a message to its same conversation")

    forwarded = []
    for target_id in payload.target_chat_ids:
        clone = models.Message(
            conversation_id=target_id,
            sender_id=current_user.id,
            content=payload.caption if payload.caption is not None else original.content,
            media_url=original.media_url,
            media_type=original.media_type,
            message_type=original.message_type,
            sticker_id=original.sticker_id,
            shared_reel_id=original.shared_reel_id,
            shared_post_id=original.shared_post_id,
            shared_video_id=original.shared_video_id,
            shared_story_id=original.shared_story_id,
            attachment=_forwardable_attachment(original.attachment),
            forwarded_from_message_id=original.id,
            expires_at=_message_expiry(db, target_id),
        )
        preview = clone.content or (
            "Forwarded a photo" if clone.media_type == models.MediaType.image else
            "Forwarded a video" if clone.media_type == models.MediaType.video else
            "Forwarded a message"
        )
        forwarded_out = await _create_and_dispatch_message(
            db, target_id, clone, current_user, preview[:80]
        )
        forwarded.append(forwarded_out)
    return {"message": "Message forwarded successfully", "items": forwarded}


@router.post("/messages/{message_id}/favorite")
def add_message_favorite(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = db.query(models.Message).filter(
        models.Message.id == message_id, models.Message.is_deleted.is_(False),
        chat_read_service.not_deleted_for(current_user.id),
    ).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    _get_participant_or_403(db, message.conversation_id, current_user.id)
    existing = db.query(models.MessageFavorite).filter_by(
        message_id=message_id, user_id=current_user.id
    ).first()
    if existing is None:
        existing = models.MessageFavorite(message_id=message_id, user_id=current_user.id)
        db.add(existing)
        db.commit()
        db.refresh(existing)
    return {"message": "Message added to favourites", "message_id": message_id,
            "is_favorite": True, "created_at": existing.created_at}


@router.delete("/messages/{message_id}/favorite")
def remove_message_favorite(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = db.query(models.Message).filter(models.Message.id == message_id).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    _get_participant_or_403(db, message.conversation_id, current_user.id)
    db.query(models.MessageFavorite).filter_by(
        message_id=message_id, user_id=current_user.id
    ).delete(synchronize_session=False)
    db.commit()
    return {"message": "Message removed from favourites", "message_id": message_id,
            "is_favorite": False}


@router.get("/favorites")
def get_favorite_messages(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    conversation_id: int | None = Query(default=None, description="Only this chat's starred messages"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Starred (favourite) messages, newest first."""
    base = (db.query(models.MessageFavorite)
            .join(models.Message, models.Message.id == models.MessageFavorite.message_id)
            .filter(models.MessageFavorite.user_id == current_user.id,
                    models.Message.is_deleted.is_(False)))
    if conversation_id is not None:
        _get_participant_or_403(db, conversation_id, current_user.id)
        base = base.filter(models.Message.conversation_id == conversation_id)
    rows = (base.order_by(models.MessageFavorite.created_at.desc())
            .offset(offset).limit(limit).all())
    items = []
    for row in rows:
        message = db.query(models.Message).filter_by(id=row.message_id).first()
        if message is not None:
            items.append({"favorite_id": row.id, "saved_at": row.created_at,
                          "message": _to_message_out(db, message, current_user.id)})
    total = base.count() if conversation_id is not None else \
        db.query(models.MessageFavorite).filter_by(user_id=current_user.id).count()
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@router.get("/messages/{message_id}/info")
def get_message_info(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    message = db.query(models.Message).filter(
        models.Message.id == message_id, chat_read_service.not_deleted_for(current_user.id)).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    _get_participant_or_403(db, message.conversation_id, current_user.id)
    statuses = db.query(models.MessageStatus).filter_by(message_id=message_id).all()
    recipient_ids = [uid for uid in _conversation_participant_ids(db, message.conversation_id)
                     if uid != message.sender_id]
    status_by_user = {s.user_id: s for s in statuses}
    recipients = []
    for uid in recipient_ids:
        user = db.query(models.User).filter_by(id=uid).first()
        row = status_by_user.get(uid)
        recipients.append({
            "user_id": uid,
            "username": user.username if user else None,
            "delivered_at": row.delivered_at if row else None,
            "read_at": row.read_at if row else None,
            "status": "read" if row and row.read_at else
                      "delivered" if row and row.delivered_at else "sent",
        })
    aggregate = "read" if recipients and all(r["status"] == "read" for r in recipients) else (
        "delivered" if recipients and all(r["status"] in ("delivered", "read") for r in recipients)
        else "sent"
    )
    return {"message_id": message.id, "conversation_id": message.conversation_id,
            "sender_id": message.sender_id, "sent_at": message.created_at,
            "status": aggregate, "recipients": recipients}


@router.post("/conversations/{conversation_id}/messages/{message_id}/pin")
def pin_message(
    conversation_id: int,
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_participant_or_403(db, conversation_id, current_user.id)
    message = db.query(models.Message).filter_by(
        id=message_id, conversation_id=conversation_id
    ).filter(chat_read_service.not_deleted_for(current_user.id)).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found in this conversation")
    if message.is_deleted:
        raise HTTPException(status_code=400, detail="Deleted messages cannot be pinned")
    row = db.query(models.PinnedMessage).filter_by(
        conversation_id=conversation_id, message_id=message_id
    ).first()
    if row is None:
        row = models.PinnedMessage(conversation_id=conversation_id,
                                   message_id=message_id, pinned_by=current_user.id)
        db.add(row)
        db.commit()
        db.refresh(row)
    return {"message": "Message pinned successfully", "conversation_id": conversation_id,
            "message_id": message_id, "pinned_by": row.pinned_by, "pinned_at": row.created_at}


@router.delete("/conversations/{conversation_id}/messages/{message_id}/pin")
def unpin_message(
    conversation_id: int,
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _get_participant_or_403(db, conversation_id, current_user.id)
    row = db.query(models.PinnedMessage).filter_by(
        conversation_id=conversation_id, message_id=message_id
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Pinned message not found")
    db.delete(row)
    db.commit()
    return {"message": "Message unpinned successfully", "conversation_id": conversation_id,
            "message_id": message_id, "is_pinned": False}


@router.get("/conversations/{conversation_id}/pinned-messages")
def get_pinned_messages(
    conversation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    me = _get_participant_or_403(db, conversation_id, current_user.id)
    rows = (db.query(models.PinnedMessage)
            .join(models.Message, models.Message.id == models.PinnedMessage.message_id)
            .filter(models.PinnedMessage.conversation_id == conversation_id,
                    _not_cleared_clause(me),
                    chat_read_service.not_deleted_for(current_user.id))
            .order_by(models.PinnedMessage.created_at.desc()).all())
    items = []
    for row in rows:
        message = db.query(models.Message).filter_by(id=row.message_id).first()
        if message is not None and not message.is_deleted:
            items.append({"pinned_by": row.pinned_by, "pinned_at": row.created_at,
                          "message": _to_message_out(db, message, current_user.id)})
    return {"conversation_id": conversation_id, "total": len(items), "items": items}
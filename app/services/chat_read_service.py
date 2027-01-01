"""Batched, privacy-aware read helpers for the chat screens.

Every function here takes a *set* of ids and answers with one query, so the
conversation list, group details and participant details endpoints stay at a
constant number of queries no matter how many rows they render (no N+1).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.orm import Session, aliased

from app import models
from app.ws_manager import manager

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

# Same defaults as account_privacy_routes.DEFAULTS (a missing row = defaults).
_DEFAULT_SHOW_ACTIVITY_STATUS = True

# Matches messages whose text contains a web link. Deliberately simple and
# index-friendly enough for a per-conversation count.
LINK_PATTERNS = ("%http://%", "%https://%", "%www.%")


def link_filter():
    return or_(*[models.Message.content.ilike(p) for p in LINK_PATTERNS])


# ---------------------------------------------------------------------------
# Presence (online / last seen) — gated by "Show activity status"
# ---------------------------------------------------------------------------

def activity_status_visible_map(db: Session, user_ids: Iterable[int], viewer_id: int | None = None,
                                *, restricters: set[int] | None = None) -> dict[int, bool]:
    """user_id -> whether that user lets others see their activity status.
    With viewer_id: people who restricted the viewer show as hidden to them
    (Restrict: "They can't see when you're online"). `restricters` = everyone
    who restricted the viewer, when the caller already loaded it."""
    ids = {int(u) for u in user_ids}
    if not ids:
        return {}
    hidden_from_viewer: set[int] = set()
    if viewer_id is not None and restricters is not None:
        hidden_from_viewer = set(restricters) & ids
    elif viewer_id is not None:
        hidden_from_viewer = {
            r[0] for r in db.query(models.UserRestrict.restricter_id).filter(
                models.UserRestrict.restricted_id == viewer_id, models.UserRestrict.restricter_id.in_(ids)).all()
        }
    rows = db.execute(
        select(
            models.UserPrivacySettings.user_id,
            models.UserPrivacySettings.show_activity_status,
        ).where(models.UserPrivacySettings.user_id.in_(ids))
    ).all()
    result = {uid: _DEFAULT_SHOW_ACTIVITY_STATUS for uid in ids}
    for uid, show in rows:
        result[uid] = bool(show)
    for uid in hidden_from_viewer:
        result[uid] = False
    return result


def online_for(user_id: int, viewer_id: int, visible: dict[int, bool]) -> bool:
    """Your own status is always visible to you; everyone else's only when
    they allow it."""
    if user_id != viewer_id and not visible.get(user_id, _DEFAULT_SHOW_ACTIVITY_STATUS):
        return False
    return manager.is_online(user_id)


def touch_last_seen(db: Session, user_id: int) -> None:
    """Record presence; never let a failure here break the socket."""
    try:
        db.query(models.User).filter(models.User.id == user_id).update(
            {models.User.last_seen_at: datetime.now(timezone.utc)}, synchronize_session=False
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


# ---------------------------------------------------------------------------
# Stories
# ---------------------------------------------------------------------------

def users_with_visible_active_story(db: Session, viewer_id: int, user_ids: Iterable[int]) -> set[int]:
    """Which of `user_ids` currently have an unexpired story that `viewer_id`
    may open: own stories, or public-visibility stories from a public account
    or one the viewer follows, or close-friends stories where the owner put
    the viewer on Close Friends. Blocked pairs never show a ring."""
    ids = {int(u) for u in user_ids}
    if not ids:
        return set()
    now = datetime.now(timezone.utc)
    follows_owner = (
        select(models.Follow.id)
        .where(
            models.Follow.follower_id == viewer_id,
            models.Follow.following_id == models.Story.user_id,
        )
        .exists()
    )
    close_friend = (
        select(models.CloseFriend.id)
        .where(
            models.CloseFriend.owner_id == models.Story.user_id,
            models.CloseFriend.friend_id == viewer_id,
        )
        .exists()
    )
    blocked = (
        select(models.UserBlock.id)
        .where(
            or_(
                and_(models.UserBlock.blocker_id == viewer_id,
                     models.UserBlock.blocked_id == models.Story.user_id),
                and_(models.UserBlock.blocker_id == models.Story.user_id,
                     models.UserBlock.blocked_id == viewer_id),
            )
        )
        .exists()
    )
    rows = db.execute(
        select(models.Story.user_id)
        .join(models.User, models.User.id == models.Story.user_id)
        .where(
            models.Story.user_id.in_(ids),
            models.Story.expires_at > now,
            or_(
                models.Story.user_id == viewer_id,
                and_(
                    ~blocked,
                    or_(models.User.is_private.is_(False), follows_owner),
                    or_(
                        models.Story.visibility != models.StoryVisibility.close_friends,
                        close_friend,
                    ),
                ),
            ),
        )
        .distinct()
    ).all()
    return {r[0] for r in rows}


# ---------------------------------------------------------------------------
# Group roles
# ---------------------------------------------------------------------------

def effective_admin_ids(participants: list[models.ConversationParticipant]) -> set[int]:
    """Admins of a group. Groups created before roles existed have no admin
    row at all; for those the earliest participant row is treated as admin,
    so every group always has someone who can manage it. Computed, not
    written, so reading never changes data."""
    admins = {p.user_id for p in participants if (p.role or ROLE_MEMBER) == ROLE_ADMIN}
    if admins or not participants:
        return admins
    first = min(participants, key=lambda p: p.id)
    return {first.user_id}


def role_of(user_id: int, admin_ids: set[int]) -> str:
    return ROLE_ADMIN if user_id in admin_ids else ROLE_MEMBER


# ---------------------------------------------------------------------------
# Shared media / links counts (one grouped query for many conversations)
# ---------------------------------------------------------------------------

def shared_counts(
    db: Session, conversation_id: int, sender_id: int | None = None, after_id: int = 0,
    media_after_id: int | None = None, viewer_id: int | None = None,
) -> tuple[int, int]:
    """(media_count, links_count) for one conversation, optionally only what
    `sender_id` sent, and only messages newer than `after_id` (history the
    viewer deleted is not counted, nor single messages `viewer_id` deleted
    for themselves). Two COUNT queries, no rows loaded."""
    base = [
        models.Message.conversation_id == conversation_id,
        models.Message.is_deleted.is_(False),
        models.Message.id > after_id,
    ]
    if sender_id is not None:
        base.append(models.Message.sender_id == sender_id)
    if viewer_id is not None:
        base.append(not_deleted_for(viewer_id))
    media_base = base if media_after_id is None else [*base[:2], models.Message.id > media_after_id, *base[3:]]
    media = db.execute(
        select(func.count(models.Message.id)).where(*media_base, models.Message.media_url.isnot(None))
    ).scalar_one()
    links = db.execute(
        select(func.count(models.Message.id)).where(*base, link_filter())
    ).scalar_one()
    return int(media), int(links)


# ---------------------------------------------------------------------------
# 1:1 chats: delete-for-me + repairing chats where one person's row is gone
# ---------------------------------------------------------------------------

def not_deleted_for(user_id: int):
    """Filter for a query on Message: leave out the messages this user deleted
    with "delete for me". Every query that shows messages to a user needs it."""
    MD = models.MessageDeletion
    return ~(select(MD.id).where(MD.message_id == models.Message.id, MD.user_id == user_id)
             .correlate(models.Message).exists())


def deleted_for_me_ids(db: Session, user_id: int, message_ids: Iterable[int]) -> set[int]:
    """Which of these messages the user deleted for themselves."""
    ids = set(message_ids)
    if not ids:
        return set()
    return {r[0] for r in db.query(models.MessageDeletion.message_id).filter(
        models.MessageDeletion.user_id == user_id, models.MessageDeletion.message_id.in_(ids)).all()}


def hidden_before(participant) -> int:
    """Messages with id <= this are hidden for that participant (they
    deleted the chat). 0 = nothing hidden."""
    return int(getattr(participant, "cleared_before_message_id", None) or 0)


def media_hidden_before(participant) -> int:
    """Same for the Media tab / shared-media counts: Clear Saved Chat History
    with "Saved messages only" keeps older photos and videos there."""
    value = getattr(participant, "media_cleared_before_message_id", None)
    return int(value) if value is not None else hidden_before(participant)


def missing_direct_partner_ids(db, conversations, viewer_id) -> dict[int, int]:
    """1:1 chats where only the viewer is left (an older "delete chat"
    removed the other person's row): work out who the other person was.

    Messages may be gone too (disappearing chats delete them when the chat
    screen closes), so several records are checked, in this order:
    messages they sent, message notifications between the two, the streak
    row, and their own mute / theme settings for the chat. At most five small
    queries, and only when such chats exist."""
    ids = [c.id for c in conversations if not c.is_group and len(c.participants) < 2]
    if not ids:
        return {}
    found: dict[int, int] = {}

    def _take(rows):
        for cid, uid in rows:
            if cid not in found and uid is not None and uid != viewer_id:
                found[cid] = uid

    def _left():
        return [i for i in ids if i not in found]

    _take(db.execute(
        select(models.Message.conversation_id, func.min(models.Message.sender_id))
        .where(models.Message.conversation_id.in_(ids), models.Message.sender_id != viewer_id)
        .group_by(models.Message.conversation_id)
    ).all())
    if _left():
        N = models.Notification
        for target_id, user_id, actor_id in db.execute(
            select(N.target_id, N.user_id, N.actor_id).where(
                N.target_type == "conversation", N.target_id.in_(_left()),
                or_(N.user_id == viewer_id, N.actor_id == viewer_id),
            ).order_by(N.id)
        ).all():
            _take([(target_id, actor_id if user_id == viewer_id else user_id)])
    if _left():
        S = models.ChatStreak
        for cid, low, high in db.execute(
            select(S.conversation_id, S.user_low_id, S.user_high_id).where(S.conversation_id.in_(_left()))
        ).all():
            _take([(cid, high if low == viewer_id else low)])
    for M in (models.ConversationMute, models.ConversationThemePreference):
        if not _left():
            break
        _take(db.execute(
            select(M.conversation_id, func.min(M.user_id))
            .where(M.conversation_id.in_(_left()), M.user_id != viewer_id)
            .group_by(M.conversation_id)
        ).all())
    return found


def unknown_partner_clause(conversation_id_col, viewer_id):
    """True for a 1:1 chat that has only one participant AND no record of
    who the other person was. Such a chat can't show anyone, so lists and
    counts leave it out (the rows themselves are kept)."""
    CP, Msg, N, S = models.ConversationParticipant, models.Message, models.Notification, models.ChatStreak
    alone = (
        select(func.count(CP.id)).where(CP.conversation_id == conversation_id_col).scalar_subquery() < 2
    )
    evidence = or_(
        select(Msg.id).where(Msg.conversation_id == conversation_id_col, Msg.sender_id != viewer_id).exists(),
        select(N.id).where(
            N.target_type == "conversation", N.target_id == conversation_id_col,
            or_(and_(N.user_id == viewer_id, N.actor_id.isnot(None), N.actor_id != viewer_id),
                and_(N.actor_id == viewer_id, N.user_id != viewer_id)),
        ).exists(),
        select(S.id).where(S.conversation_id == conversation_id_col).exists(),
        select(models.ConversationMute.id).where(
            models.ConversationMute.conversation_id == conversation_id_col,
            models.ConversationMute.user_id != viewer_id).exists(),
        select(models.ConversationThemePreference.conversation_id).where(
            models.ConversationThemePreference.conversation_id == conversation_id_col,
            models.ConversationThemePreference.user_id != viewer_id).exists(),
    )
    conv = aliased(models.Conversation)  # own alias: works whether or not the outer query has Conversation
    is_direct = select(conv.id).where(conv.id == conversation_id_col, conv.is_group.is_(False)).exists()
    return and_(is_direct, alone, not_(evidence))


def superseded_lonely_clause(conversation_id_col, viewer_id):
    """True for an old broken 1:1 chat (only the viewer left in it) when the
    viewer already has a working 1:1 chat with the person it belonged to -
    e.g. conversation 12 (only User A left) next to conversation 13 (A and B).
    Such a chat is invalid: lists and counts leave it out (rows are kept)."""
    CP, Msg, N, S = models.ConversationParticipant, models.Message, models.Notification, models.ChatStreak
    conv = aliased(models.Conversation)
    alone = select(func.count(CP.id)).where(CP.conversation_id == conversation_id_col).scalar_subquery() < 2
    is_direct = select(conv.id).where(conv.id == conversation_id_col, conv.is_group.is_(False)).exists()
    # who the broken chat was with (same records missing_direct_partner_ids reads)
    partner_ids = [
        select(Msg.sender_id).where(Msg.conversation_id == conversation_id_col, Msg.sender_id != viewer_id),
        select(N.user_id).where(N.target_type == "conversation", N.target_id == conversation_id_col,
                                N.actor_id == viewer_id, N.user_id != viewer_id),
        select(N.actor_id).where(N.target_type == "conversation", N.target_id == conversation_id_col,
                                 N.user_id == viewer_id, N.actor_id.isnot(None), N.actor_id != viewer_id),
        select(S.user_low_id).where(S.conversation_id == conversation_id_col, S.user_low_id != viewer_id),
        select(S.user_high_id).where(S.conversation_id == conversation_id_col, S.user_high_id != viewer_id),
    ]
    me2, other2 = aliased(CP), aliased(CP)
    conv2 = aliased(models.Conversation)
    working_chat_with_partner = (
        select(other2.id)
        .join(me2, and_(me2.conversation_id == other2.conversation_id, me2.user_id == viewer_id))
        .join(conv2, and_(conv2.id == other2.conversation_id, conv2.is_group.is_(False)))
        .where(
            other2.conversation_id != conversation_id_col,
            other2.user_id != viewer_id,
            or_(*[other2.user_id.in_(q) for q in partner_ids]),
        )
        .exists()
    )
    return and_(is_direct, alone, working_chat_with_partner)

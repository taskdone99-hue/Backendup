"""Batched, privacy-aware read helpers for the chat screens.

Every function here takes a *set* of ids and answers with one query, so the
conversation list, group details and participant details endpoints stay at a
constant number of queries no matter how many rows they render (no N+1).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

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

def activity_status_visible_map(db: Session, user_ids: Iterable[int]) -> dict[int, bool]:
    """user_id -> whether that user lets others see their activity status."""
    ids = {int(u) for u in user_ids}
    if not ids:
        return {}
    rows = db.execute(
        select(
            models.UserPrivacySettings.user_id,
            models.UserPrivacySettings.show_activity_status,
        ).where(models.UserPrivacySettings.user_id.in_(ids))
    ).all()
    result = {uid: _DEFAULT_SHOW_ACTIVITY_STATUS for uid in ids}
    for uid, show in rows:
        result[uid] = bool(show)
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
    db: Session, conversation_id: int, sender_id: int | None = None, after_id: int = 0
) -> tuple[int, int]:
    """(media_count, links_count) for one conversation, optionally only what
    `sender_id` sent, and only messages newer than `after_id` (history the
    viewer deleted is not counted). Two COUNT queries, no rows loaded."""
    base = [
        models.Message.conversation_id == conversation_id,
        models.Message.is_deleted.is_(False),
        models.Message.id > after_id,
    ]
    if sender_id is not None:
        base.append(models.Message.sender_id == sender_id)
    media = db.execute(
        select(func.count(models.Message.id)).where(*base, models.Message.media_url.isnot(None))
    ).scalar_one()
    links = db.execute(
        select(func.count(models.Message.id)).where(*base, link_filter())
    ).scalar_one()
    return int(media), int(links)


# ---------------------------------------------------------------------------
# 1:1 chats: delete-for-me + repairing chats where one person's row is gone
# ---------------------------------------------------------------------------

def hidden_before(participant) -> int:
    """Messages with id <= this are hidden for that participant (they
    deleted the chat). 0 = nothing hidden."""
    return int(getattr(participant, "cleared_before_message_id", None) or 0)


def missing_direct_partner_ids(db: Session, conversations, viewer_id: int) -> dict[int, int]:
    """conversation_id -> the other person's user id, for 1:1 chats where
    the viewer is the only participant left (the other person removed their
    row with the old "delete chat"). Worked out from message senders — every
    1:1 starts with the other person's auto-intro message — in one query."""
    ids = [c.id for c in conversations if not c.is_group and len(c.participants) < 2]
    if not ids:
        return {}
    rows = db.execute(
        select(models.Message.conversation_id, func.min(models.Message.sender_id))
        .where(models.Message.conversation_id.in_(ids), models.Message.sender_id != viewer_id)
        .group_by(models.Message.conversation_id)
    ).all()
    return {cid: uid for cid, uid in rows if uid is not None}

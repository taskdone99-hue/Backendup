"""Daily shot streaks for 1:1 chats (see models.ChatStreak).

Rules
-----
* A *shot* is a photo or video message that was successfully saved by
  POST /api/chat/conversations/{id}/media. Text, voice notes, stickers,
  shared posts/reels, forwards and automatic messages never count. A failed
  upload raises before any message row exists, so it can't count either.
* Streak days are calendar days in the STREAK_TIMEZONE env var (an IANA
  name such as "Asia/Kolkata"; default "UTC"). One server-wide zone keeps
  both people on the same day boundary.
* A day counts once BOTH people sent at least one shot that day. Extra shots
  the same day change nothing.
* If the last counted day is today or yesterday the streak is active; once a
  whole day passes without a mutual exchange it is broken and shows 0. The
  next mutual day restarts it at 1.

Concurrency
-----------
record_shot only uses conditional UPDATEs ("... WHERE my_last_day < today",
"... WHERE last_streak_day < today AND both sent today"). Each is atomic in
the database, so two simultaneous shots — from the same person or from both
people — can never double-count a day, without any application lock.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, case, func, literal, or_, select, union_all, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models

logger = logging.getLogger(__name__)

QUALIFYING_MEDIA_TYPES = {models.MediaType.image, models.MediaType.video}


def streak_timezone_name() -> str:
    return os.getenv("STREAK_TIMEZONE", "UTC") or "UTC"


def _tz():
    try:
        return ZoneInfo(streak_timezone_name())
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Unknown STREAK_TIMEZONE %r, using UTC", streak_timezone_name())
        return timezone.utc


def streak_day(at: datetime | None = None) -> date:
    at = at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(_tz()).date()


def end_of_day(day: date) -> datetime:
    """The instant `day` ends in the streak timezone, as UTC."""
    tz = _tz()
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)


def is_qualifying_shot(message: models.Message) -> bool:
    return (
        message is not None
        and message.id is not None
        and bool(message.media_url)
        and message.media_type in QUALIFYING_MEDIA_TYPES
        and not message.is_auto_message
        and not message.is_deleted
    )


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def _get_or_create_row(db: Session, conversation_id: int, low: int, high: int) -> models.ChatStreak:
    row = db.query(models.ChatStreak).filter_by(conversation_id=conversation_id).first()
    if row is not None:
        return row
    try:
        with db.begin_nested():
            row = models.ChatStreak(
                conversation_id=conversation_id, user_low_id=low, user_high_id=high,
                current_count=0, longest_count=0,
            )
            db.add(row)
        return row
    except IntegrityError:
        # Another request created it first — use that one.
        return db.query(models.ChatStreak).filter_by(conversation_id=conversation_id).one()


def record_shot(
    db: Session, conversation_id: int, sender_id: int, at: datetime | None = None
) -> bool:
    """Apply one qualifying shot. Returns True if it changed the sender's
    state for the day (False for a duplicate same-day shot or a chat that
    can't have a streak). Commits."""
    conversation = db.get(models.Conversation, conversation_id)
    if conversation is None or conversation.is_group:
        return False
    participant_ids = [
        r[0] for r in db.query(models.ConversationParticipant.user_id)
        .filter(models.ConversationParticipant.conversation_id == conversation_id).all()
    ]
    if len(participant_ids) != 2 or sender_id not in participant_ids:
        return False
    low, high = sorted(participant_ids)
    today = streak_day(at)
    yesterday = today - timedelta(days=1)

    row = _get_or_create_row(db, conversation_id, low, high)
    db.flush()
    T = models.ChatStreak
    mine = T.user_low_last_shot_day if sender_id == low else T.user_high_last_shot_day

    # 1) Mark the sender's day — only if not already marked (dedupe).
    marked = db.execute(
        update(T)
        .where(T.id == row.id, or_(mine.is_(None), mine < today))
        .values({mine: today})
        .execution_options(synchronize_session=False)
    ).rowcount
    if not marked:
        db.commit()
        return False

    # 2) If both sent today and today isn't counted yet, count it. Exactly one
    #    of two racing requests can satisfy `last_streak_day < today`.
    #    started_on/current_count are assigned before last_streak_day because
    #    MySQL evaluates SET left-to-right with already-updated values.
    db.execute(
        update(T)
        .where(
            T.id == row.id,
            T.user_low_last_shot_day == today,
            T.user_high_last_shot_day == today,
            or_(T.last_streak_day.is_(None), T.last_streak_day < today),
        )
        .ordered_values(
            (T.started_on, case((T.last_streak_day == yesterday, T.started_on), else_=today)),
            (T.current_count, case((T.last_streak_day == yesterday, T.current_count + 1), else_=1)),
            (T.last_streak_day, today),
        )
        .execution_options(synchronize_session=False)
    )
    # 3) Keep the personal best.
    db.execute(
        update(T)
        .where(T.id == row.id, T.current_count > T.longest_count)
        .values({T.longest_count: T.current_count})
        .execution_options(synchronize_session=False)
    )
    db.commit()
    db.expire(row)
    return True


def record_shot_safely(db: Session, message: models.Message) -> None:
    """Hook for the send path: never fails the user's send."""
    if not is_qualifying_shot(message):
        return
    try:
        record_shot(db, message.conversation_id, message.sender_id)
    except Exception:  # noqa: BLE001
        logger.exception("streak update failed for message %s", message.id)
        db.rollback()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

@dataclass
class StreakState:
    days: int
    longest_days: int
    is_active: bool
    completed_today: bool
    sent_today_by_me: bool
    sent_today_by_them: bool
    expires_at: datetime | None
    last_activity_day: date | None
    started_on: date | None


def state_for(row: models.ChatStreak, viewer_id: int, today: date | None = None) -> StreakState:
    today = today or streak_day()
    yesterday = today - timedelta(days=1)
    active = bool(row.current_count) and row.last_streak_day in (today, yesterday)
    completed = active and row.last_streak_day == today
    if viewer_id == row.user_low_id:
        my_day, their_day = row.user_low_last_shot_day, row.user_high_last_shot_day
    else:
        my_day, their_day = row.user_high_last_shot_day, row.user_low_last_shot_day
    last_activity = max([d for d in (my_day, their_day) if d is not None], default=None)
    return StreakState(
        days=row.current_count if active else 0,
        longest_days=row.longest_count or 0,
        is_active=active,
        completed_today=completed,
        sent_today_by_me=my_day == today,
        sent_today_by_them=their_day == today,
        expires_at=end_of_day(today) if active and not completed else None,
        last_activity_day=last_activity,
        started_on=row.started_on if active else None,
    )


def streaks_by_conversation(db: Session, conversation_ids) -> dict[int, models.ChatStreak]:
    ids = list({int(c) for c in conversation_ids})
    if not ids:
        return {}
    rows = db.query(models.ChatStreak).filter(models.ChatStreak.conversation_id.in_(ids)).all()
    return {r.conversation_id: r for r in rows}


def active_clause(today: date):
    T = models.ChatStreak
    return and_(T.current_count > 0, T.last_streak_day >= today - timedelta(days=1))


def leaderboard_subquery(today: date):
    """One row per user with at least one active streak:
    (user_id, best_streak_days, active_streaks)."""
    T = models.ChatStreak
    sides = union_all(
        select(T.user_low_id.label("user_id"), T.current_count.label("days")).where(active_clause(today)),
        select(T.user_high_id.label("user_id"), T.current_count.label("days")).where(active_clause(today)),
    ).subquery("streak_sides")
    return (
        select(
            sides.c.user_id,
            func.max(sides.c.days).label("best"),
            func.count(literal(1)).label("active"),
        )
        .group_by(sides.c.user_id)
        .subquery("streak_board")
    )

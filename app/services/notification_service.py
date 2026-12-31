"""
Central fan-out for a single notification, used by every place in the app
that notifies a user (follow, follow request, follow-request accepted,
story reaction/reply, etc.):

  1. Persists the `Notification` row — this is what GET /api/notifications
     reads from, unchanged from before.
  2. Pushes it instantly over the notifications WebSocket
     (app/routers/notification_routes.py) if the user has one open — this
     is the "appears without an app reload" path.
  3. Sends an FCM push to every device token registered to the user — this
     is what fires when the app is backgrounded or fully closed, so the
     WebSocket alone wouldn't reach it. Each device gets a PushDelivery row
     with the result (see push_service).

Steps 2 and 3 are both best-effort: a failure there is logged and swallowed
rather than raised, since the DB write in step 1 is the one thing that must
succeed (it's the source of truth GET /api/notifications relies on).
"""

import asyncio
import functools
import logging
from datetime import datetime, timedelta, timezone

import anyio.from_thread
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import models, schemas
from app.services import engagement, privacy_service, push_service
from app.services.push_service import send_push
from app.ws_manager import notification_manager

logger = logging.getLogger(__name__)

# Which preference field gates a given notification type — see
# models.NotificationPreference / GET+PUT /api/notifications/preferences.
# Types with no entry here (share, brand_collaboration_*, moderation_warning,
# other) always go through: there's no matching toggle for them, and a few
# of those (moderation_warning) shouldn't be opt-out-able at all.
_PREFERENCE_FIELD_BY_TYPE = {
    models.NotificationType.like: "likes_enabled",
    models.NotificationType.comment: "comments_enabled",
    models.NotificationType.follow: "follows_enabled",
    models.NotificationType.follow_request: "follows_enabled",
    models.NotificationType.mention: "mentions_enabled",
    # Being tagged is treated like being mentioned for opt-out purposes.
    models.NotificationType.tag: "mentions_enabled",
    models.NotificationType.tag_request: "mentions_enabled",
    models.NotificationType.message: "messages_enabled",
    models.NotificationType.collaboration_request: "collaboration_requests_enabled",
    models.NotificationType.collaboration_accepted: "collaboration_requests_enabled",
    models.NotificationType.collaboration_rejected: "collaboration_requests_enabled",
    models.NotificationType.collaboration_cancelled: "collaboration_requests_enabled",
    # brand (paid-partnership) collaborations are collaboration notifications too
    models.NotificationType.brand_collaboration_offer: "collaboration_requests_enabled",
    models.NotificationType.brand_collaboration_accepted: "collaboration_requests_enabled",
    models.NotificationType.brand_collaboration_rejected: "collaboration_requests_enabled",
}
# Anything about a story (likes, replies, mentions, tags, question answers)
# also needs the Stories toggle on.
_STORY_PREFERENCE_FIELD = "stories_enabled"


def get_preferences(db: Session, user_id: int) -> models.NotificationPreference | None:
    return (
        db.query(models.NotificationPreference)
        .filter(models.NotificationPreference.user_id == user_id)
        .first()
    )


def notification_allowed(prefs: models.NotificationPreference | None,
                         notif_type: models.NotificationType, target_type: str | None) -> bool:
    """False when the recipient switched off this kind of notification. No
    preferences row yet = defaults = everything enabled."""
    if prefs is None:
        return True
    pref_field = _PREFERENCE_FIELD_BY_TYPE.get(notif_type)
    if pref_field is not None and not getattr(prefs, pref_field):
        return False
    if target_type == "story" and getattr(prefs, _STORY_PREFERENCE_FIELD) is False:
        return False
    return True



def notification_outs(db, rows) -> list:
    """NotificationOut for each row; reel and long-video targets carry their
    UID (looked up in bulk), never the numeric id."""
    refs = engagement.public_ids(db, [(n.target_type, n.target_id) for n in rows])
    outs = []
    for n in rows:
        out = schemas.NotificationOut.model_validate(n)
        if n.target_type in engagement.UID_MODELS:
            out.target_uid = refs.get((n.target_type, n.target_id))
        outs.append(out)
    return outs


def notification_out(db, notification):
    return notification_outs(db, [notification])[0]

async def notify_user(
    db: Session,
    *,
    user_id: int,
    actor: models.User,
    notif_type: models.NotificationType,
    message: str,
    target_type: str,
    target_id: int,
    push_body: str | None = None,
    push_title: str | None = None,
    push_data: dict | None = None,
    push_type: str | None = None,
    deliveries: list[int] | None = None,
    to_self: bool = False,
) -> models.Notification | None:
    """Create a notification for `user_id` and fan it out. No-op if the
    actor is notifying themselves (e.g. can't follow-request yourself).

    `message` is used for the DB row and the WS payload. `push_body`, if
    given, is used for the FCM push body instead (e.g. a message preview) —
    defaults to `message` when omitted. `push_title` replaces the default
    title (the actor's username) and `push_data` adds string keys to the FCM
    data payload (e.g. per-chat sound / vibrate / lock-screen settings).
    `push_type` replaces the "type" key of the push data. With `deliveries`
    (a list) the pushes are only prepared and their ids added to it: the
    caller sends many recipients at once with deliver().
    `to_self` is for news about the user's own upload (ready / failed)."""
    if actor.id == user_id and not to_self:
        return None

    prefs = get_preferences(db, user_id)
    # No row yet = defaults = everything enabled (see
    # notification_routes._get_or_create_preferences, which only
    # materializes the row on first read/write of the endpoint).
    if not to_self and not notification_allowed(prefs, notif_type, target_type):
        return None

    notification = models.Notification(
        user_id=user_id,
        actor_id=actor.id,
        type=notif_type,
        message=message,
        target_type=target_type,
        target_id=target_id,
    )
    db.add(notification)
    db.commit()
    db.refresh(notification)

    # Same shape as a GET /api/notifications item (schemas.NotificationOut),
    # just wrapped with a "type" envelope so the client can dispatch on it
    # alongside whatever else might arrive on this socket.
    payload = {
        "type": "notification",
        "notification": notification_out(db, notification).model_dump(mode="json"),
    }
    try:
        await notification_manager.send_to_user(user_id, payload)
    except Exception:
        logger.exception("Failed to push notification %s over WebSocket", notification.id)

    if not recipient_can_get_push(db, user_id):
        return notification
    # Push data names the content like the API does: a reel's / video's UID
    # (also as `target_uid`), a numeric id for anything else.
    ref = engagement.public_id(db, target_type, target_id)
    try:
        ids = push_service.prepare(
            db, notification,
            title=push_title if push_title is not None else actor.username,
            body=push_body if push_body is not None else message,
            data=_push_data(notification, ref, push_data, push_type),
            push_enabled=prefs is None or prefs.push_enabled,
        )
        db.commit()
        if deliveries is not None:
            deliveries.extend(ids)      # the caller sends them all together
        elif ids:
            await deliver(db, ids)
    except Exception:
        db.rollback()
        logger.exception("Failed to send FCM push for notification %s", notification.id)

    return notification


async def deliver(db: Session, delivery_ids: list[int]) -> None:
    """Sends prepared pushes without blocking the event loop. Never raises:
    whatever isn't finished is picked up by the background worker."""
    if not delivery_ids:
        return
    try:
        await run_in_threadpool(push_service.deliver, db, delivery_ids)
    except Exception:
        db.rollback()
        logger.exception("push delivery failed; the worker will retry")


def _push_data(notification: models.Notification, ref, extra: dict | None, push_type: str | None) -> dict:
    target_type = notification.target_type
    return {
        **{str(k): str(v) for k, v in (extra or {}).items()},
        "type": push_type or notification.type.value,
        "notification_id": str(notification.id),
        "target_type": target_type or "",
        "target_id": str(ref) if ref is not None else "",
        **({"target_uid": str(ref or "")} if target_type in engagement.UID_MODELS else {}),
    }


def recipient_can_get_push(db: Session, user_id: int) -> bool:
    row = db.query(models.User.is_active, models.User.is_suspended).filter(models.User.id == user_id).first()
    return row is not None and bool(row[0]) and not row[1]


def notify_user_sync(db: Session, **kwargs) -> models.Notification | None:
    """notify_user for sync (threadpool) route handlers and worker threads."""
    call = functools.partial(notify_user, db, **kwargs)
    try:
        anyio.from_thread.run_sync(int)
    except RuntimeError:          # not inside a request's worker thread
        return asyncio.run(call())
    return anyio.from_thread.run(call)


# ---------------------------------------------------------------------------
# "X added a new story": to all followers, from the background worker
# ---------------------------------------------------------------------------

STORY_QUIET = timedelta(hours=3)    # at most one per creator and follower in this time
STORY_BATCH = 200


def queue_new_story(db: Session, story: models.Story) -> None:
    """Call once a story is live. Never breaks publishing."""
    from app.services import media_jobs
    try:
        media_jobs.enqueue(db, user_id=story.user_id, target_type="story", target_id=story.id,
                           kind=media_jobs.PUSH_JOB, source_url="")
        db.commit()
        media_jobs.notify_push()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not queue the notifications of story %s", story.id)


def notify_new_story(db: Session, story_id: int) -> int:
    """Returns how many followers were notified. Safe to run again after a
    crash: whoever already has the notification is left out."""
    N, F = models.Notification, models.Follow
    story = db.get(models.Story, story_id)
    if story is None:
        return 0
    expires = story.expires_at if story.expires_at.tzinfo else story.expires_at.replace(tzinfo=timezone.utc)
    left = int((expires - datetime.now(timezone.utc)).total_seconds())
    author = db.get(models.User, story.user_id)
    if left <= 0 or author is None or not author.is_active or author.is_suspended:
        return 0
    author_id, username, message = author.id, author.username, f"{author.username} added a new story"

    skip = set(privacy_service.blocked_user_ids(db, author_id)) | {author_id}
    skip |= {u for (u,) in db.query(models.UserMute.muter_id).filter(
        models.UserMute.muted_id == author_id, models.UserMute.mute_stories.is_(True))}
    # they get "mentioned you" / "tagged you" for the same story
    for Named in (models.StoryMention, models.StoryTag):
        skip |= {u for (u,) in db.query(Named.user_id).filter(Named.story_id == story_id)}
    now = db.query(func.now()).scalar()     # created_at is the database's clock
    skip |= {u for (u,) in db.query(N.user_id).filter(
        N.actor_id == author_id, N.target_type == "story", N.message == message,
        or_(N.target_id == story_id, N.created_at > now - STORY_QUIET))}

    query = db.query(F.follower_id).join(models.User, models.User.id == F.follower_id).filter(
        F.following_id == author_id, models.User.is_active.is_(True), models.User.is_suspended.is_(False))
    if story.visibility == models.StoryVisibility.close_friends:
        query = query.join(models.CloseFriend, (models.CloseFriend.friend_id == F.follower_id)
                           & (models.CloseFriend.owner_id == author_id))
    followers = [u for (u,) in query.order_by(F.follower_id) if u not in skip]

    done = 0
    for start in range(0, len(followers), STORY_BATCH):
        if db.query(models.Story.id).filter(models.Story.id == story_id).first() is None:
            break       # deleted meanwhile
        batch = followers[start:start + STORY_BATCH]
        prefs = {p.user_id: p for p in db.query(models.NotificationPreference).filter(
            models.NotificationPreference.user_id.in_(batch))}
        rows = [
            N(user_id=uid, actor_id=author_id, type=models.NotificationType.other, message=message,
              target_type="story", target_id=story_id)
            for uid in batch if notification_allowed(prefs.get(uid), models.NotificationType.other, "story")
        ]
        db.add_all(rows)
        db.flush()
        ids: list[int] = []
        for row in rows:
            p = prefs.get(row.user_id)
            ids += push_service.prepare(
                db, row, title=username, body=message,
                data=_push_data(row, story_id, {"story_id": story_id, "event": "new_story", "ttl_seconds": left}, "story"),
                push_enabled=p is None or p.push_enabled)
        outs = {row.user_id: notification_out(db, row).model_dump(mode="json") for row in rows}
        db.commit()
        asyncio.run(_to_sockets(outs))
        push_service.deliver(db, ids)
        done += len(rows)
    return done


async def _to_sockets(items: dict[int, dict]) -> None:
    for user_id, item in items.items():
        try:
            await notification_manager.send_to_user(user_id, {"type": "notification", "notification": item})
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send a notification over WebSocket")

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
     WebSocket alone wouldn't reach it.

Steps 2 and 3 are both best-effort: a failure there is logged and swallowed
rather than raised, since the DB write in step 1 is the one thing that must
succeed (it's the source of truth GET /api/notifications relies on).
"""

import logging

from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import models, schemas
from app.services import engagement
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
    to_self: bool = False,
) -> models.Notification | None:
    """Create a notification for `user_id` and fan it out. No-op if the
    actor is notifying themselves (e.g. can't follow-request yourself).

    `message` is used for the DB row and the WS payload. `push_body`, if
    given, is used for the FCM push body instead (e.g. a message preview) —
    defaults to `message` when omitted. `push_title` replaces the default
    title (the actor's username) and `push_data` adds string keys to the FCM
    data payload (e.g. per-chat sound / vibrate / lock-screen settings).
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

    tokens = [
        row[0]
        for row in db.query(models.DeviceToken.token)
        .filter(models.DeviceToken.user_id == user_id)
        .all()
    ] if (prefs is None or prefs.push_enabled) else []
    if tokens:
        # Push data names the content like the API does: a reel's / video's UID
        # (also as `target_uid`), a numeric id for anything else.
        ref = engagement.public_id(db, target_type, target_id)
        try:
            await run_in_threadpool(
                send_push,
                tokens,
                title=push_title if push_title is not None else actor.username,
                body=push_body if push_body is not None else message,
                data={
                    **{str(k): str(v) for k, v in (push_data or {}).items()},
                    "type": notification.type.value,
                    "notification_id": str(notification.id),
                    "target_type": target_type or "",
                    "target_id": str(ref) if ref is not None else "",
                    **({"target_uid": str(ref or "")} if target_type in engagement.UID_MODELS else {}),
                },
            )
        except Exception:
            logger.exception("Failed to send FCM push for notification %s", notification.id)

    return notification

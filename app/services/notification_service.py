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
import logging
from datetime import datetime, timedelta, timezone

import anyio.from_thread
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import models, schemas
from app.services import engagement, privacy_service, push_service
from app.services.push_service import send_push
from app.ws_manager import notification_manager

logger = logging.getLogger(__name__)

# Which preference field gates a given notification type — see
# models.NotificationPreference / GET+PUT /api/notifications/preferences.
# Types with no entry here and no event below (moderation_warning, news about
# your own upload) always go through.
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

# Events whose toggle isn't the one of their `type`. All of them must be on.
_PREFERENCE_FIELDS_BY_EVENT = {
    "new_post": ("posts_enabled",),
    "new_reel": ("posts_enabled",),
    "post_share": ("shares_enabled",),
    "reel_share": ("shares_enabled",),
    "video_share": ("shares_enabled",),
    "story_share": ("shares_enabled",),
    "story_reshare": ("shares_enabled",),
    "group_message": ("groups_enabled",),
    "group_mention": ("groups_enabled", "mentions_enabled"),
    "group_invite": ("groups_enabled",),
    "group_activity": ("groups_enabled",),
    "poll_vote": ("polls_enabled",),
    "poll_reply": ("polls_enabled",),
    "reel_remix": ("remixes_enabled",),
    "audio_used": ("remixes_enabled",),
    "post_save": ("engagement_enabled",),
    "reel_save": ("engagement_enabled",),
    "video_save": ("engagement_enabled",),
    "message_reaction": ("messages_enabled",),
    "reel_collaborator": ("collaboration_requests_enabled",),
    "brand_collaboration_cancelled": ("collaboration_requests_enabled",),
}

# The app screen a notification opens, by target_type (or by event).
_SCREEN_BY_TARGET = {
    "user": "profile", "follow_request": "follow_requests", "post": "post_detail", "reel": "reel_detail",
    "video": "video_detail", "story": "story_viewer", "comment": "comments", "conversation": "chat",
    "collab_request": "collaboration_request", "brand_collab_offer": "brand_collaboration_offer",
    "upload": "upload_status",
}
_SCREEN_BY_EVENT = {
    "message_request": "message_requests",
    "post_comment": "comments", "reel_comment": "comments", "video_comment": "comments",
    "comment_reply": "comments", "comment_like": "comments", "video_comment_reply": "comments",
}

# Keys of the push data that are also saved with the notification, so the
# list can open the same screen as the push.
_SAVED_DATA_KEYS = (
    "content_type", "content_id", "content_uid", "comment_id", "parent_comment_id", "conversation_id", "message_id",
    "is_group", "story_id", "source_story_id", "original_content_type", "original_content_uid", "audio_id", "poll_id",
    "preview",
)


def screen_for(event: str | None, target_type: str | None) -> str:
    return _SCREEN_BY_EVENT.get(event) or _SCREEN_BY_TARGET.get(target_type, "notifications")


def get_preferences(db: Session, user_id: int) -> models.NotificationPreference | None:
    return (
        db.query(models.NotificationPreference)
        .filter(models.NotificationPreference.user_id == user_id)
        .first()
    )


def notification_allowed(prefs: models.NotificationPreference | None,
                         notif_type: models.NotificationType, target_type: str | None,
                         event: str | None = None) -> bool:
    """False when the recipient switched off this kind of notification. No
    preferences row yet = defaults = everything enabled."""
    if prefs is None:
        return True
    fields = _PREFERENCE_FIELDS_BY_EVENT.get(event)
    if fields is None:
        by_type = _PREFERENCE_FIELD_BY_TYPE.get(notif_type)
        fields = (by_type,) if by_type else ()
    if target_type == "story":
        fields += (_STORY_PREFERENCE_FIELD,)
    return all(getattr(prefs, field) is not False for field in fields)


def notification_outs(db, rows) -> list:
    """NotificationOut for each row; reel and long-video targets carry their
    UID and every row its actor's name and picture (both looked up in bulk)."""
    refs = engagement.public_ids(db, [(n.target_type, n.target_id) for n in rows])
    actor_ids = {n.actor_id for n in rows if n.actor_id is not None}
    actors = {u.id: u for u in db.query(models.User.id, models.User.username, models.User.avatar_url).filter(
        models.User.id.in_(actor_ids))} if actor_ids else {}
    outs = []
    for n in rows:
        out = schemas.NotificationOut.model_validate(n)
        if n.target_type in engagement.UID_MODELS:
            out.target_uid = refs.get((n.target_type, n.target_id))
        out.screen = screen_for(n.event, n.target_type)
        actor = actors.get(n.actor_id)
        # a chat with hidden previews doesn't say who wrote, nor a warning which moderator
        if (actor is not None and (n.data or {}).get("preview") != "nothing"
                and n.type != models.NotificationType.moderation_warning):
            out.actor_username, out.actor_avatar_url = actor.username, actor.avatar_url
        outs.append(out)
    return outs


def notification_out(db, notification):
    return notification_outs(db, [notification])[0]


# ---------------------------------------------------------------------------
# Saving: one row per event, repeats grouped
# ---------------------------------------------------------------------------

PUSH_AGAIN_AFTER = timedelta(minutes=10)    # for a grouped notification, after its first 3 people
MAX_ACTOR_IDS = 200
SAVE_TRIES = 12      # many likes at the same moment


def grouped_name(username: str, count: int) -> str:
    """asha | asha and 1 other | asha and 4 others"""
    return username if count <= 1 else f"{username} and {count - 1} other{'s' if count > 2 else ''}"


def _save(db: Session, values: dict, actor: models.User, *, dedupe_key: str | None, group_message, quiet: timedelta | None
          ) -> tuple[models.Notification, bool] | None:
    """Commits the notification and returns (row, whether to push it), or
    None when this event was already notified. The unique index on
    (user_id, dedupe_key) decides between two requests at the same moment."""
    N, user_id = models.Notification, values["user_id"]
    if dedupe_key is None:
        row = N(**values)
        db.add(row)
        db.commit()
        return row, True
    actor_id, username = actor.id, actor.username
    for attempt in range(SAVE_TRIES):
        try:
            if group_message is None and quiet is None:
                if db.query(N.id).filter(N.user_id == user_id, N.dedupe_key == dedupe_key).first():
                    return None
                key = dedupe_key
            else:       # repeats of the same thing: <key>:1, <key>:2 ...
                rows = db.query(N).filter(N.user_id == user_id, N.dedupe_key.startswith(f"{dedupe_key}:", autoescape=True)
                                          ).order_by(N.id.desc()).limit(20).all()
                last = rows[0] if rows else None
                if quiet is not None:
                    now = db.query(func.now()).scalar()     # created_at is the database's clock
                    if last is not None and last.created_at.replace(tzinfo=None) > now.replace(tzinfo=None) - quiet:
                        # e.g. a follow request cancelled and sent again: point to the new one
                        last.target_id, last.data = values["target_id"], values.get("data")
                        db.commit()
                        return None
                else:
                    if any(actor_id in (r.actor_ids or [r.actor_id]) for r in rows):
                        return None
                    if last is not None and not last.is_read:
                        # Changed only if nobody else changed it since: no lock, no lost names.
                        count = last.actor_count or 1
                        changed = db.query(N).filter(N.id == last.id, N.is_read.is_(False), N.actor_count == count).update({
                            "actor_count": count + 1, "actor_id": actor_id, "created_at": func.now(),
                            "actor_ids": [*(last.actor_ids or []), actor_id][-MAX_ACTOR_IDS:],
                            "message": group_message(grouped_name(username, count + 1))[:500],
                            "target_id": values["target_id"], "data": values.get("data"),
                        }, synchronize_session=False)
                        db.commit()
                        if not changed:
                            continue
                        db.refresh(last)
                        push = last.actor_count <= 3 or not push_service.pushed_since(
                            db, last.id, datetime.now(timezone.utc) - PUSH_AGAIN_AFTER)
                        return last, push
                key = f"{dedupe_key}:{int(last.dedupe_key.rsplit(':', 1)[1]) + 1 if last is not None else 1}"
            row = N(**values, dedupe_key=key, actor_ids=[actor_id] if group_message else None)
            db.add(row)
            db.commit()
            return row, True
        except (IntegrityError, OperationalError):      # someone else saved it first / a deadlock
            db.rollback()
            if attempt == SAVE_TRIES - 1:
                raise
    raise RuntimeError(f"notification {dedupe_key} kept changing")


def _create(db: Session, *, user_id: int, actor: models.User, notif_type: models.NotificationType, message: str,
            target_type: str, target_id: int, push_body: str | None = None, push_title: str | None = None,
            push_data: dict | None = None, push_type: str | None = None, to_self: bool = False,
            event: str | None = None, dedupe_key: str | None = None, group_message=None,
            quiet: timedelta | None = None) -> tuple[models.Notification, dict, list[int]] | None:
    """The database part of notify_user: saves the notification and its push
    rows. Returns (notification, WebSocket item, push ids to send now)."""
    if actor.id == user_id and not to_self:
        return None
    if event is None and notif_type != models.NotificationType.other:
        event = (push_data or {}).get("event") or notif_type.value     # collaboration_request, moderation_warning, ...
    prefs = get_preferences(db, user_id)
    # No row yet = defaults = everything enabled (see
    # notification_routes._get_or_create_preferences, which only
    # materializes the row on first read/write of the endpoint).
    if not to_self and not notification_allowed(prefs, notif_type, target_type, event):
        return None

    # Navigation ids name the content like the API does: a reel's / video's
    # UID, a numeric id for anything else (posts carry both).
    ref = engagement.public_id(db, target_type, target_id)
    extra = {**content_refs(db, target_type, target_id), **{str(k): str(v) for k, v in (push_data or {}).items()}}
    if event:
        extra["event"] = event
    saved = _save(
        db, {"user_id": user_id, "actor_id": actor.id, "type": notif_type, "message": message[:500],
             "target_type": target_type, "target_id": target_id, "event": extra.get("event"),
             "data": {k: extra[k] for k in _SAVED_DATA_KEYS if k in extra} or None},
        actor, dedupe_key=dedupe_key, group_message=group_message, quiet=quiet)
    if saved is None:
        return None
    notification, push = saved
    item = notification_out(db, notification).model_dump(mode="json")
    if not push or not recipient_can_get_push(db, user_id):
        return notification, item, []

    from app.services import media_jobs
    # The push worker of this process sends it, so the request doesn't wait
    # for Firebase. Without that worker it is sent right here.
    background = media_jobs.push_worker_running()
    grouped = (notification.actor_count or 1) > 1
    body = notification.message if grouped or push_body is None else push_body
    ids: list[int] = []
    for last_try in (False, False, True):
        try:
            ids = push_service.prepare(
                db, notification,
                title=push_title if push_title is not None else actor.username, body=body,
                data=_push_data(notification, ref, extra, push_type, actor, body),
                push_enabled=prefs is None or prefs.push_enabled, background=background,
            )
            db.commit()
            if background:
                media_jobs.notify_push()
            break
        except (IntegrityError, OperationalError):
            # the same grouped notification is being pushed for someone else: update those rows
            db.rollback()
            if last_try:
                logger.exception("Failed to prepare the push of notification %s", item["id"])
        except Exception:  # noqa: BLE001 - the notification itself is saved
            db.rollback()
            logger.exception("Failed to prepare the push of notification %s", item["id"])
            break
    return notification, item, ids


async def notify_user(
    db: Session,
    *,
    user_id: int,
    actor: models.User,
    notif_type: models.NotificationType,
    message: str,
    target_type: str,
    target_id: int,
    deliveries: list[int] | None = None,
    **options,
) -> models.Notification | None:
    """Create a notification for `user_id` and fan it out. No-op if the
    actor is notifying themselves (e.g. can't follow-request yourself).
    Never raises: the action it is about is already done.

    `message` is used for the DB row and the WS payload. Options:
    `push_body` is used for the FCM push body instead (e.g. a message preview)
    and `push_title` instead of the actor's username; `push_data` adds string
    keys to the FCM data payload (e.g. per-chat sound / vibrate / lock-screen
    settings); `push_type` replaces its "type" key. `to_self` is for news
    about the user's own upload (ready / failed).
    `event` says exactly what happened. `dedupe_key` makes it happen once per
    recipient; with `quiet` once in that time; with `group_message` (a
    function of the names) different people are collected in one unread row.
    With `deliveries` (a list) the pushes are only prepared and their ids
    added to it: the caller sends many recipients at once with deliver()."""
    try:
        done = _create(db, user_id=user_id, actor=actor, notif_type=notif_type, message=message,
                       target_type=target_type, target_id=target_id, **options)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not save a %s notification", options.get("event") or notif_type.value)
        return None
    if done is None:
        return None
    notification, item, ids = done
    # Same shape as a GET /api/notifications item, with a "type" envelope.
    await _to_sockets({user_id: item})
    if deliveries is not None:
        deliveries.extend(ids)      # the caller sends them all together
    else:
        await deliver(db, ids)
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


def content_refs(db: Session, target_type: str | None, target_id: int | None) -> dict[str, str]:
    """content_type + content_uid (and a post's numeric content_id)."""
    if target_type == "post":
        row = db.query(models.Post.post_uid).filter(models.Post.id == target_id).first()
        return {"content_type": "post", "content_id": str(target_id), "content_uid": str((row and row[0]) or "")}
    if target_type in engagement.UID_MODELS:
        return {"content_type": target_type, "content_uid": str(engagement.public_id(db, target_type, target_id) or "")}
    return {}


def _push_data(notification: models.Notification, ref, extra: dict | None, push_type: str | None,
               actor: models.User, body: str) -> dict:
    target_type, extra = notification.target_type, {str(k): str(v) for k, v in (extra or {}).items()}
    private = extra.get("preview") == "nothing"     # the chat must not show who wrote
    return {
        **extra,
        **({} if private else {
            "actor_id": str(actor.id), "actor_username": actor.username, "actor_avatar": actor.avatar_url or ""}),
        "message": (body or "New message") if private else notification.message,
        "screen": screen_for(notification.event, target_type),
        "type": push_type or notification.type.value,
        "notification_id": str(notification.id),
        "target_type": target_type or "",
        "target_id": str(ref) if ref is not None else "",
        **({"target_uid": str(ref or "")} if target_type in engagement.UID_MODELS else {}),
    }


def recipient_can_get_push(db: Session, user_id: int) -> bool:
    row = db.query(models.User.is_active, models.User.is_suspended).filter(models.User.id == user_id).first()
    return row is not None and bool(row[0]) and not row[1]


def in_request_thread() -> bool:
    try:
        anyio.from_thread.run_sync(int)
        return True
    except RuntimeError:
        return False


def _run(coroutine_function, *args):
    """Runs it from a sync route handler (on the server's loop) or from a
    background thread (on its own)."""
    if in_request_thread():
        return anyio.from_thread.run(coroutine_function, *args)
    return asyncio.run(coroutine_function(*args))


def notify_user_sync(db: Session, **kwargs) -> models.Notification | None:
    """notify_user for sync (threadpool) route handlers and worker threads.
    The database and Firebase work stays in this thread."""
    try:
        done = _create(db, **kwargs)
        if done is None:
            return None
        notification, item, ids = done
        _run(_to_sockets, {kwargs["user_id"]: item})
        if ids:
            push_service.deliver(db, ids)
        return notification
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not send a %s notification", kwargs.get("event") or "")
        return None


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
        media_jobs.notify_fan_out()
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

    return _fan_out(
        db, author, followers, event="new_story", message=message, target_type="story", target_id=story_id,
        data={"story_id": story_id, "ttl_seconds": left}, push_type="story",
        still_there=lambda: db.query(models.Story.id).filter(models.Story.id == story_id).first() is not None)


def _fan_out(db: Session, author: models.User, followers: list[int], *, event: str, message: str, target_type: str,
             target_id: int, data: dict, push_type: str | None, still_there) -> int:
    """The same notification to many people, in batches with a fixed number of
    queries each. Whoever has it already is left out, so it can run again."""
    N, other, key = models.Notification, models.NotificationType.other, f"{event}:{target_id}"
    author_id, username, done = author.id, author.username, 0
    ref = engagement.public_id(db, target_type, target_id)
    data = {**content_refs(db, target_type, target_id), **data, "event": event}
    saved = {k: str(data[k]) for k in _SAVED_DATA_KEYS if k in data} or None
    for start in range(0, len(followers), STORY_BATCH):
        batch = followers[start:start + STORY_BATCH]
        for attempt in (1, 2, 3):
            if not still_there():
                return done         # deleted or hidden meanwhile
            has_it = {u for (u,) in db.query(N.user_id).filter(N.user_id.in_(batch), N.dedupe_key == key)}
            prefs = {p.user_id: p for p in db.query(models.NotificationPreference).filter(
                models.NotificationPreference.user_id.in_(batch))}
            rows = [
                N(user_id=uid, actor_id=author_id, type=other, message=message, event=event, data=saved,
                  target_type=target_type, target_id=target_id, dedupe_key=key)
                for uid in batch if uid not in has_it and notification_allowed(prefs.get(uid), other, target_type, event)
            ]
            try:
                db.add_all(rows)
                db.flush()
                ids = push_service.prepare_many(db, [
                    (row, username, message, _push_data(row, ref, data, push_type, author, message),
                     row.user_id not in prefs or prefs[row.user_id].push_enabled) for row in rows])
                outs = {n.user_id: o.model_dump(mode="json") for n, o in zip(rows, notification_outs(db, rows))}
                db.commit()
                break
            except IntegrityError:      # another worker did part of this batch
                db.rollback()
                if attempt == 3:
                    raise
        _run(_to_sockets, outs)
        push_service.deliver(db, ids)
        done += len(rows)
    return done


def notify_followers(db: Session, kind: str, content_id: int, still_there) -> int:
    """"X shared a new post / reel" to the followers who may open it (called
    by the push worker, see notification_events.run_content_job)."""
    F, model = models.Follow, {"post": models.Post, "reel": models.Reel}[kind]
    row = db.get(model, content_id)
    author = row and db.get(models.User, row.user_id)
    if not author or not author.is_active or author.is_suspended or not still_there():
        return 0
    skip = set(privacy_service.blocked_user_ids(db, author.id)) | {author.id}
    skip |= {u for (u,) in db.query(models.UserMute.muter_id).filter(
        models.UserMute.muted_id == author.id, models.UserMute.mute_posts.is_(True))}
    # they get "mentioned you" / "tagged you" / "added you" for the same content
    skip |= {u for (u,) in db.query(models.Mention.user_id).filter(
        models.Mention.target_type == models.MentionTargetType(kind), models.Mention.target_id == content_id)}
    Tag, tagged = (models.PostTag, models.PostTag.post_id) if kind == "post" else (models.ReelTag, models.ReelTag.reel_id)
    skip |= {u for (u,) in db.query(Tag.user_id).filter(tagged == content_id)}
    if kind == "reel":
        skip |= {u for (u,) in db.query(models.ReelCollaborator.user_id).filter(models.ReelCollaborator.reel_id == content_id)}

    query = db.query(F.follower_id).join(models.User, models.User.id == F.follower_id).filter(
        F.following_id == author.id, models.User.is_active.is_(True), models.User.is_suspended.is_(False))
    if kind == "reel" and row.audience == models.ReelAudience.close_friends.value:
        query = query.join(models.CloseFriend, (models.CloseFriend.friend_id == F.follower_id)
                           & (models.CloseFriend.owner_id == author.id))
    followers = [u for (u,) in query.order_by(F.follower_id) if u not in skip]
    return _fan_out(db, author, followers, event=f"new_{kind}", message=f"{author.username} shared a new {kind}",
                    target_type=kind, target_id=content_id, data={}, push_type=None, still_there=still_there)


async def _to_sockets(items: dict[int, dict]) -> None:
    for user_id, item in items.items():
        try:
            await notification_manager.send_to_user(user_id, {"type": "notification", "notification": item})
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send a notification over WebSocket")

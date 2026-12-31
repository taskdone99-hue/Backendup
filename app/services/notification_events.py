"""
Who is told about what: one function per thing that can happen (a like, a
comment, a published reel ...). The routes call these after their own commit;
saving, preferences, grouping and FCM are in notification_service.

Rules every function follows:
  - it never raises: the like / comment / message is already done;
  - nobody is told about their own actions, by someone they blocked (or who
    blocked them) or restricted, or about content they can't open;
  - it is safe to call twice for the same thing (dedupe keys).

All functions are sync. Async routes use in_thread(), which also keeps this
work off the server's event loop.
"""
import functools
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import models
from app.services import long_video_visibility, media_jobs, notification_service, tag_service, video_settings_service
from app.services.mention_service import extract_mentions, sync_mentions
from app.services.notification_service import notification_allowed, notify_user_sync
from app.services.privacy_service import can_mention, filter_visible_comments, is_blocked, is_restricted

logger = logging.getLogger(__name__)

T = models.NotificationType
CONTENT = {"post": models.Post, "reel": models.Reel, "video": models.Video}
FOLLOWER_KINDS = ("post", "reel")       # followers are told about these
FOLLOW_QUIET = timedelta(hours=24)      # follow / unfollow / follow again
GROUP_QUIET = timedelta(hours=1)        # "asha updated Trip": once an hour per kind of change


def _never_fails(fn):
    @functools.wraps(fn)
    def wrapper(db: Session, *args, **kwargs):
        try:
            return fn(db, *args, **kwargs)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("notification for %s failed", fn.__name__)
            return None
    return wrapper


async def in_thread(fn, db: Session, *args, **kwargs):
    return await run_in_threadpool(fn, db, *args, **kwargs)


# ---------------------------------------------------------------------------
# Shared checks
# ---------------------------------------------------------------------------

def is_live(kind: str, row) -> bool:
    """Published, and not waiting for its scheduled time."""
    if kind == "post":
        return True
    if (row.upload_status or "PUBLISHED").upper() != "PUBLISHED":
        return False
    return not _schedule_pending(kind, row)


def _schedule_pending(kind: str, row) -> bool:
    if kind == "reel":
        return video_settings_service.is_schedule_pending(row)
    return kind == "video" and long_video_visibility.is_schedule_pending(row)


def can_open(db: Session, kind: str, row, user_id: int) -> bool:
    """Same answer as the endpoint that opens this content."""
    if not tag_service.can_view_content(db, kind, row, user_id):
        return False
    if kind == "reel":
        return video_settings_service.viewer_can_view(db, row, user_id)
    if kind == "video":
        return long_video_visibility.can_view_video(row, user_id)
    return True


def _unwanted(db: Session, user_id: int, actor_id: int) -> bool:
    return user_id == actor_id or is_blocked(db, user_id, actor_id) or is_restricted(db, user_id, actor_id)


def _preview(text: str | None, limit: int = 80) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _content_event(db: Session, kind: str, row, actor: models.User, *, action: str, verb: str, notif_type, **data) -> None:
    """A grouped "X <verb> your post / reel / video" to its owner."""
    if row is None or _unwanted(db, row.user_id, actor.id) or not is_live(kind, row):
        return
    notify_user_sync(
        db, user_id=row.user_id, actor=actor, notif_type=notif_type, event=f"{kind}_{action}",
        message=f"{actor.username} {verb} your {kind}", group_message=lambda who: f"{who} {verb} your {kind}",
        target_type=kind, target_id=row.id, dedupe_key=f"{kind}_{action}:{row.id}", push_data=data)


# ---------------------------------------------------------------------------
# Likes, saves, shares
# ---------------------------------------------------------------------------

@_never_fails
def liked(db: Session, kind: str, content_id: int, actor: models.User) -> None:
    """kind: post | reel | video | comment (of a post or reel)."""
    if kind != "comment":
        return _content_event(db, kind, db.get(CONTENT[kind], content_id), actor, action="like", verb="liked", notif_type=T.like)
    comment = db.get(models.Comment, content_id)
    if comment is None or _unwanted(db, comment.user_id, actor.id):
        return
    kind, row = _comment_content(db, comment)
    if row is None or not can_open(db, kind, row, comment.user_id):
        return
    notify_user_sync(
        db, user_id=comment.user_id, actor=actor, notif_type=T.like, event="comment_like",
        message=f"{actor.username} liked your comment", group_message=lambda who: f"{who} liked your comment",
        target_type="comment", target_id=comment.id, dedupe_key=f"comment_like:{comment.id}",
        push_data={"comment_id": comment.id, **notification_service.content_refs(db, kind, row.id)})


@_never_fails
def saved(db: Session, kind: str, content_id: int, actor: models.User) -> None:
    if kind in CONTENT:
        _content_event(db, kind, db.get(CONTENT[kind], content_id), actor, action="save", verb="saved", notif_type=T.other)


@_never_fails
def shared(db: Session, message: models.Message, actor: models.User) -> None:
    """A post, reel, video or story was sent in a chat. Its owner is told,
    unless they are in that chat and got the message itself."""
    refs = (("post", message.shared_post_id), ("reel", message.shared_reel_id), ("video", message.shared_video_id),
            ("story", message.shared_story_id))
    kind, content_id = next(((k, i) for k, i in refs if i is not None), (None, None))
    if kind is None:
        return
    row = db.get(models.Story if kind == "story" else CONTENT[kind], content_id)
    if row is None or db.query(models.ConversationParticipant.id).filter_by(
            conversation_id=message.conversation_id, user_id=row.user_id).first() is not None:
        return
    if kind != "story":
        return _content_event(db, kind, row, actor, action="share", verb="shared", notif_type=T.share)
    if _unwanted(db, row.user_id, actor.id) or _expired(row):
        return
    notify_user_sync(
        db, user_id=row.user_id, actor=actor, notif_type=T.share, event="story_share",
        message=f"{actor.username} shared your story", group_message=lambda who: f"{who} shared your story",
        target_type="story", target_id=row.id, dedupe_key=f"story_share:{row.id}", push_type="story",
        push_data={"story_id": row.id})


# ---------------------------------------------------------------------------
# Comments and replies
# ---------------------------------------------------------------------------

def _comment_content(db: Session, comment: models.Comment):
    if comment.post_id is not None:
        return "post", db.get(models.Post, comment.post_id)
    return "reel", db.get(models.Reel, comment.reel_id)


def _tell_first_allowed(db: Session, user_id: int, choices: list[dict], **common) -> None:
    """One person, one notification: the first of `choices` they haven't
    switched off."""
    prefs = notification_service.get_preferences(db, user_id)
    for choice in choices:
        if notification_allowed(prefs, choice["notif_type"], choice["target_type"], choice["event"]):
            notify_user_sync(db, user_id=user_id, **common, **choice)
            return


@_never_fails
def comment_created(db: Session, comment, actor: models.User, mentioned_ids=(), *, edited: bool = False) -> None:
    """A new comment or reply on a post, reel or long video (`comment` is a
    Comment or a VideoComment). The author of the parent comment hears about
    the reply, the owner about a new comment, everyone else @mentioned about
    the mention. After an edit only newly mentioned people are told."""
    on_video = isinstance(comment, models.VideoComment)
    kind, row = ("video", db.get(models.Video, comment.video_id)) if on_video else _comment_content(db, comment)
    if row is None or not is_live(kind, row):
        return
    Model, name = type(comment), actor.username
    text = f": {_preview(comment.content)}" if (comment.content or "").strip() else ""
    data = {**notification_service.content_refs(db, kind, row.id), "comment_id": comment.id}
    if comment.parent_id is not None:
        data["parent_comment_id"] = comment.parent_id

    choices: dict[int, list[dict]] = {}
    if not edited:
        parent = db.get(Model, comment.parent_id) if comment.parent_id is not None else None
        if parent is not None:
            choices[parent.user_id] = [dict(
                notif_type=T.comment, event="video_comment_reply" if on_video else "comment_reply",
                message=f"{name} replied to your comment{text}", target_type=kind, target_id=row.id)]
        else:
            choices[row.user_id] = [dict(
                notif_type=T.comment, event=f"{kind}_comment", message=f"{name} commented on your {kind}{text}",
                target_type=kind, target_id=row.id)]
    for user_id in mentioned_ids:
        choices.setdefault(user_id, []).append(dict(
            notif_type=T.mention, event="comment_mention", message=f"{name} mentioned you in a comment",
            target_type="comment", target_id=comment.id))

    for user_id, options in choices.items():
        if _unwanted(db, user_id, actor.id) or not can_open(db, kind, row, user_id):
            continue
        # Hidden Words: a comment the recipient can't see isn't announced either
        if filter_visible_comments(db, db.query(Model.id).filter(Model.id == comment.id), row.user_id, user_id,
                                   Model.content, Model.user_id).first() is None:
            continue
        _tell_first_allowed(db, user_id, options, actor=actor, push_data=data,
                            dedupe_key=f"{'video_comment' if on_video else 'comment'}:{comment.id}")


# ---------------------------------------------------------------------------
# Publishing: mentions, collaborators, remix / audio owners, followers
# ---------------------------------------------------------------------------

@_never_fails
def content_published(db: Session, kind: str, content_id: int) -> None:
    """Call whenever a post, reel or long video may have gone live. Does
    nothing for one that isn't; a scheduled one is announced at its time."""
    row = db.get(CONTENT[kind], content_id)
    if row is None:
        return
    if _schedule_pending(kind, row):
        _queue(db, kind, row, not_before=row.scheduled_at + timedelta(seconds=2))   # not a moment too early
    elif is_live(kind, row):
        _tell_named_people(db, kind, row)
        if kind in FOLLOWER_KINDS:
            _queue(db, kind, row)


def _queue(db: Session, kind: str, row, not_before: datetime | None = None) -> None:
    media_jobs.enqueue(db, user_id=row.user_id, target_type=kind, target_id=row.id, kind=media_jobs.CONTENT_JOB,
                       source_url="", not_before=not_before)
    media_jobs.notify_fan_out()


def run_content_job(db: Session, kind: str, content_id: int) -> int:
    """The queued part (push worker): everyone named in the content (already
    done unless it was scheduled), then the followers."""
    def live() -> bool:
        row = db.get(CONTENT[kind], content_id, populate_existing=True)
        return row is not None and is_live(kind, row) and (
            kind == "post" or row.visibility == models.ReelVisibility.public.value)

    row = db.get(CONTENT[kind], content_id)
    if row is None or not is_live(kind, row):
        return 0        # deleted, hidden again or scheduled for later (that has its own job)
    _tell_named_people(db, kind, row)
    return notification_service.notify_followers(db, kind, content_id, live) if kind in FOLLOWER_KINDS else 0


def _tell_named_people(db: Session, kind: str, row) -> None:
    author = db.get(models.User, row.user_id)
    if author is None or not author.is_active or author.is_suspended:
        return
    if kind in ("post", "reel"):
        target = models.MentionTargetType(kind)
        sync_mentions(db, target, row.id, row.caption, author.id)   # drafts and lifecycle uploads record them here
        db.commit()
        mentioned(db, kind, row.id, author, [u for (u,) in db.query(models.Mention.user_id).filter_by(
            target_type=target, target_id=row.id)])
    tag_service.notify_all_tags(db, kind, row, author)
    if kind == "reel":
        collaborators_added(db, row.id, author)
    remixed(db, kind, row, author)


@_never_fails
def mentioned(db: Session, kind: str, content_id: int, actor: models.User, user_ids) -> None:
    """@mentions in the caption of a published post or reel."""
    row = db.get(CONTENT[kind], content_id)
    if row is None or not is_live(kind, row):
        return      # told when it is published
    for user_id in user_ids:
        if not _unwanted(db, user_id, actor.id) and can_open(db, kind, row, user_id):
            notify_user_sync(
                db, user_id=user_id, actor=actor, notif_type=T.mention, event=f"{kind}_mention",
                message=f"{actor.username} mentioned you in a {kind}", target_type=kind, target_id=row.id,
                dedupe_key=f"{kind}_mention:{row.id}")


@_never_fails
def collaborators_added(db: Session, reel_id: int, actor: models.User) -> None:
    """Everyone credited on a reel, on the reel itself or in its upload
    settings (nobody twice)."""
    ids = [u for (u,) in db.query(models.ReelCollaborator.user_id).filter_by(reel_id=reel_id)]
    settings = db.query(models.UploadUIDSettings).filter_by(content_type="reel", content_id=reel_id).first()
    ids += [i for i in ((settings and settings.settings) or {}).get("collaborators") or [] if type(i) is int]
    for user_id in dict.fromkeys(ids):
        collaborator_added(db, reel_id, user_id, actor)


@_never_fails
def collaborator_added(db: Session, reel_id: int, user_id: int, actor: models.User) -> None:
    reel = db.get(models.Reel, reel_id)
    if (reel is None or not is_live("reel", reel) or _unwanted(db, user_id, actor.id)
            or not can_open(db, "reel", reel, user_id)):
        return
    if db.query(models.CreatorCollaborationRequest.id).filter_by(
            reel_id=reel_id, partner_id=user_id, status=models.CollaborationStatus.accepted).first() is not None:
        return      # they accepted a collaboration request: no news to them
    notify_user_sync(
        db, user_id=user_id, actor=actor, notif_type=T.other, event="reel_collaborator",
        message=f"{actor.username} added you as a collaborator on a reel", target_type="reel", target_id=reel.id,
        dedupe_key=f"reel_collaborator:{reel.id}")


@_never_fails
def remixed(db: Session, kind: str, row, actor: models.User) -> None:
    """A reel made from another reel ("remixed your reel"), or a reel / video
    that uses the original sound of someone's upload."""
    original = db.get(models.Reel, row.remixed_from_id) if kind == "reel" and row.remixed_from_id else None
    told = None
    if original is not None and not _unwanted(db, original.user_id, actor.id) and can_open(db, kind, row, original.user_id):
        told = original.user_id
        notify_user_sync(
            db, user_id=told, actor=actor, notif_type=T.other, event="reel_remix",
            message=f"{actor.username} remixed your reel", target_type="reel", target_id=row.id,
            dedupe_key=f"reel_remix:{row.id}",
            push_data={"original_content_type": "reel", "original_content_uid": original.video_uid})
    audio_used(db, kind, row, getattr(row, "audio_id", None), actor, skip=told)


@_never_fails
def audio_used(db: Session, kind: str, row, audio_id: int | None, actor: models.User, *, skip: int | None = None) -> None:
    """`row` (published) now plays the original sound of another upload."""
    audio = db.get(models.Audio, audio_id) if audio_id else None
    if audio is None or audio.audio_source != "original" or not is_live(kind, row):
        return
    source_kind, source_id = ("reel", audio.source_reel_id) if audio.source_reel_id else (
        ("video", audio.source_video_id) if audio.source_video_id else ("post", audio.source_post_id))
    source = db.get(CONTENT[source_kind], source_id) if source_id else None
    if source is None or source.id == row.id and source_kind == kind or source.user_id == skip:
        return
    if _unwanted(db, source.user_id, actor.id) or not can_open(db, kind, row, source.user_id):
        return
    notify_user_sync(
        db, user_id=source.user_id, actor=actor, notif_type=T.other, event="audio_used",
        message=f"{actor.username} used your original audio", group_message=lambda who: f"{who} used your original audio",
        target_type=kind, target_id=row.id, dedupe_key=f"audio_used:{audio.id}",
        push_data={"audio_id": audio.id, "original_content_type": source_kind,
                   **({"original_content_uid": source.video_uid} if source_kind != "post" else
                      {"original_content_uid": source.post_uid})})


# ---------------------------------------------------------------------------
# Chats: which event a message is, requests, groups, reactions, polls
# ---------------------------------------------------------------------------

def message_events(db: Session, conversation: models.Conversation, message: models.Message, sender: models.User,
                   recipient_ids: list[int]) -> dict[int, dict]:
    """{recipient: event details} for a new message. Never fails: without an
    entry the message is notified the way it always was."""
    try:
        return _message_events(db, conversation, message, sender, recipient_ids)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("could not work out the notifications of message %s", message.id)
        return {}


def _message_events(db, conversation, message, sender, recipient_ids) -> dict[int, dict]:
    if conversation is None or not recipient_ids:
        return {}
    name = sender.username
    if not conversation.is_group:
        P = models.ConversationParticipant
        pending = {u for (u,) in db.query(P.user_id).filter(
            P.conversation_id == conversation.id, P.user_id.in_(recipient_ids),
            P.status == models.ParticipantStatus.pending)}
        events = {uid: {"event": "direct_message"} for uid in recipient_ids}
        for uid in pending:     # one per request, not one per message in it
            events[uid] = {"event": "message_request", "message": f"{name} sent you a message request",
                           "dedupe_key": f"message_request:{conversation.id}"}
    else:
        title = conversation.title or "your group"
        events = {uid: {"event": "group_message", "message": f"{name} sent a message in {title}"} for uid in recipient_ids}
        names = extract_mentions(message.content)
        if names:
            members = db.query(models.User).filter(models.User.id.in_(recipient_ids), models.User.username.in_(names)).all()
            prefs = {p.user_id: p for p in db.query(models.NotificationPreference).filter(
                models.NotificationPreference.user_id.in_([u.id for u in members]))}
            for user in members:
                # Mentions switched off: it stays an ordinary group message.
                if can_mention(db, sender.id, user) and notification_allowed(
                        prefs.get(user.id), T.mention, "conversation", "group_mention"):
                    events[user.id] = {"event": "group_mention", "notif_type": T.mention,
                                       "message": f"{name} mentioned you in {title}", "label": f"{name} mentioned you"}
    if message.reply_to_message_id is not None:
        poll = db.query(models.ChatPoll).filter_by(message_id=message.reply_to_message_id).first()
        if poll is not None and poll.creator_id in events and events[poll.creator_id]["event"] != "message_request":
            if notification_allowed(notification_service.get_preferences(db, poll.creator_id), T.message,
                                    "conversation", "poll_reply"):
                events[poll.creator_id] = {"event": "poll_reply", "message": f"{name} replied to your poll",
                                           "label": f"{name} replied to your poll", "data": {"poll_id": poll.id}}
    return events


def _chat_event(db: Session, user_id: int, conversation: models.Conversation, actor: models.User, text: str,
                message: models.Message | None = None, *, push_text: str | None = None, **options) -> None:
    """A notification that belongs to a chat: the recipient's Mute, Restrict,
    Notifications and Chat Lock settings for it apply like for a message."""
    from app.routers.chat_routes import _notification_plan
    if _unwanted(db, user_id, actor.id):
        return
    plan = _notification_plan(db, user_id, conversation.id, actor, message, push_text or text)
    if plan is None:
        return
    if plan["push_data"]["preview"] != "nothing":
        plan["message"], plan["push_body"] = text, push_text or text
    elif options.get("group_message"):
        options["group_message"] = lambda who: plan["message"]
    plan["push_data"].update(options.pop("push_data", {}))
    notify_user_sync(db, user_id=user_id, actor=actor, target_type="conversation", target_id=conversation.id,
                     **plan, **options)


def _member(db: Session, conversation_id: int, user_id: int) -> bool:
    return db.query(models.ConversationParticipant.id).filter_by(
        conversation_id=conversation_id, user_id=user_id).first() is not None


@_never_fails
def message_request_accepted(db: Session, conversation_id: int, actor: models.User) -> None:
    conversation = db.get(models.Conversation, conversation_id)
    if conversation is None or conversation.is_group:
        return
    for p in list(conversation.participants):
        if p.user_id != actor.id:
            _chat_event(db, p.user_id, conversation, actor, f"{actor.username} accepted your message request",
                        notif_type=T.message, event="message_request_accepted",
                        dedupe_key=f"message_request_accepted:{conversation.id}", quiet=FOLLOW_QUIET)


@_never_fails
def added_to_group(db: Session, conversation_id: int, actor: models.User, user_ids) -> None:
    """People are added directly (there is no invitation to accept)."""
    conversation = db.get(models.Conversation, conversation_id)
    title = conversation.title or "a group"
    for user_id in user_ids:
        _chat_event(db, user_id, conversation, actor, f"{actor.username} added you to {title}",
                    push_text="Added you to the group" if conversation.title else None,
                    notif_type=T.other, event="group_invite", dedupe_key=f"group_invite:{conversation.id}", quiet=FOLLOW_QUIET)


@_never_fails
def group_changed(db: Session, conversation_id: int, actor: models.User, change: str, added=()) -> None:
    """New members, a new name / description or picture, for the other members."""
    conversation = db.get(models.Conversation, conversation_id)
    title = conversation.title or "your group"
    text = {
        "info": f"{actor.username} updated {title}", "avatar": f"{actor.username} changed the picture of {title}",
        "members_added": f"{actor.username} added {len(added)} new member{'' if len(added) == 1 else 's'} to {title}",
    }[change]
    for p in list(conversation.participants):
        if p.user_id != actor.id and p.user_id not in added:
            _chat_event(db, p.user_id, conversation, actor, text, notif_type=T.other, event="group_activity",
                        dedupe_key=f"group_activity:{conversation.id}:{change}", quiet=GROUP_QUIET)


@_never_fails
def message_reacted(db: Session, message: models.Message, actor: models.User, emoji: str) -> None:
    if message.sender_id is None or not _member(db, message.conversation_id, message.sender_id):
        return
    _chat_event(db, message.sender_id, db.get(models.Conversation, message.conversation_id), actor,
                f"{actor.username} reacted {emoji} to your message", message, notif_type=T.like, event="message_reaction",
                group_message=lambda who: f"{who} reacted to your message", dedupe_key=f"message_reaction:{message.id}")


@_never_fails
def chat_poll_voted(db: Session, message: models.Message, poll: models.ChatPoll, actor: models.User) -> None:
    if not _member(db, message.conversation_id, poll.creator_id):
        return      # they left the chat
    _chat_event(db, poll.creator_id, db.get(models.Conversation, message.conversation_id), actor,
                f"{actor.username} voted in your poll", message, notif_type=T.other, event="poll_vote",
                group_message=lambda who: f"{who} voted in your poll", dedupe_key=f"poll_vote:chat:{poll.id}",
                push_data={"poll_id": poll.id})


# ---------------------------------------------------------------------------
# Stories
# ---------------------------------------------------------------------------

def _expired(story: models.Story) -> bool:
    expires = story.expires_at if story.expires_at.tzinfo else story.expires_at.replace(tzinfo=timezone.utc)
    return expires <= datetime.now(timezone.utc)


@_never_fails
def story_poll_voted(db: Session, story: models.Story, actor: models.User) -> None:
    if _unwanted(db, story.user_id, actor.id):
        return
    notify_user_sync(
        db, user_id=story.user_id, actor=actor, notif_type=T.other, event="poll_vote",
        message=f"{actor.username} voted in your poll", group_message=lambda who: f"{who} voted in your poll",
        target_type="story", target_id=story.id, dedupe_key=f"poll_vote:story:{story.id}", push_type="story",
        push_data={"story_id": story.id, "poll_id": story.poll.id})


@_never_fails
def story_reshared(db: Session, source: models.Story, story: models.Story, actor: models.User) -> None:
    """Opens the new story; `source_story_id` is the recipient's own."""
    if _unwanted(db, source.user_id, actor.id) or not tag_service.can_view_content(db, "story", story, source.user_id):
        return
    notify_user_sync(
        db, user_id=source.user_id, actor=actor, notif_type=T.share, event="story_reshare",
        message=f"{actor.username} added your story to their story",
        group_message=lambda who: f"{who} added your story to their story",
        target_type="story", target_id=story.id, dedupe_key=f"story_reshare:{source.id}", push_type="story",
        push_data={"story_id": story.id, "source_story_id": source.id})

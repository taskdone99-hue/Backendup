"""Comment-to-DM automation engine (the Reply -> Keyword -> Hook flow).

Runs entirely inside this app, on top of existing building blocks:

  * Trigger: every new top-level comment on a post / reel (comment_routes,
    via _notify_comment_mentions) or long video (video_engagement_routes)
    calls `on_comment_created` / `on_video_comment_created`.
  * Public reply: a normal reply comment from the content owner.
  * DMs: chat_routes.get_or_create_direct_conversation +
    _create_and_dispatch_message — the same delivery path as any chat
    message (message-request gating, blocks, live socket push, offline
    notification).
  * Reaction / CTA buttons: chat quick-reply buttons (ChatMessageOption).
    The reaction button carries action "cdm:<automation>:<execution>";
    tapping it (POST /api/chat/messages/{id}/option) calls
    `on_option_selected`, which sends the hook DM whose CTA buttons are
    link buttons (ChatMessageOption.url).

Duplicate prevention: one execution row per (automation, comment) enforced
by a unique `event_key`; with once_per_user, a commenter who already got
(or is just being sent) the DM is skipped, decided under a row lock so two
comments at the same moment can't both send; the hook DM is claimed with one
conditional UPDATE, so a double tap sends it once.

The DMs are sent for the creator, not by them: they never accept a pending
message request or mark the commenter's own messages as read.
Failures are logged on the execution row and never break the comment
request that triggered them.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, schemas
from app.services import engagement

logger = logging.getLogger("comment_automation")

ACTION_PREFIX = "cdm:"
CONTENT_MODELS = {"post": models.Post, "reel": models.Reel, "video": models.Video}

REPLY_SUGGESTIONS = ["Check your DMs!", "Sent it to your inbox ✈️", "Link is in your DMs! 👇"]
REACTION_SUGGESTIONS = ["Send link", "Yes, send it! 🙌", "Get access"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Matching / validation
# ---------------------------------------------------------------------------

def match_keyword(keywords: list[str], text: str | None) -> str | None:
    """First keyword that appears in `text` as a whole word/phrase,
    case-insensitively ("link" matches "send the LINK please", not
    "linkedin")."""
    if not text:
        return None
    haystack = text.casefold()
    for keyword in keywords:
        pattern = r"(?<!\w)" + re.escape(keyword.casefold()) + r"(?!\w)"
        if re.search(pattern, haystack):
            return keyword
    return None


def missing_fields(a: models.CommentDMAutomation) -> list[str]:
    missing = []
    if a.reply_enabled and not a.reply_message:
        missing.append("reply_message")
    if not a.keywords:
        missing.append("keywords")
    if not a.dm_message:
        missing.append("dm_message")
    if not a.reaction_label:
        missing.append("reaction_label")
    if not a.hook_message:
        missing.append("hook_message")
    if not a.buttons:
        missing.append("buttons")
    return missing


def require_owned_content(db: Session, owner: models.User, content_type: str | None, content_id: int | None):
    if content_type is None:
        return None
    model = CONTENT_MODELS[content_type]
    obj = db.query(model).filter(model.id == content_id).first()
    if obj is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{content_type.capitalize()} not found")
    if obj.user_id != owner.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"You can only automate your own {content_type}s")
    return obj


def require_no_keyword_conflict(db: Session, a: models.CommentDMAutomation) -> None:
    """Two live automations on the same scope may not share a keyword —
    otherwise which one fires would be arbitrary."""
    mine = {k.keyword for k in a.keywords}
    others = (
        db.query(models.CommentDMAutomation)
        .filter(
            models.CommentDMAutomation.user_id == a.user_id,
            models.CommentDMAutomation.status == "active",
            models.CommentDMAutomation.id != a.id,
            models.CommentDMAutomation.content_type.is_(a.content_type) if a.content_type is None
            else models.CommentDMAutomation.content_type == a.content_type,
            models.CommentDMAutomation.content_id.is_(a.content_id) if a.content_id is None
            else models.CommentDMAutomation.content_id == a.content_id,
        )
        .all()
    )
    for other in others:
        clash = sorted(mine & {k.keyword for k in other.keywords})
        if clash:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Keyword(s) {', '.join(clash)} already used by live automation {other.id} on the same content",
            )


def activate(db: Session, a: models.CommentDMAutomation) -> None:
    missing = missing_fields(a)
    if missing:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Complete these before going live: {', '.join(missing)}"
        )
    if a.content_type is not None:
        require_owned_content(db, a.user, a.content_type, a.content_id)
    require_no_keyword_conflict(db, a)
    a.status = "active"
    a.activated_at = _now()


# ---------------------------------------------------------------------------
# Serialization / preview
# ---------------------------------------------------------------------------

def stats(db: Session, automation_id: int) -> dict:
    q = db.query(models.CommentDMAutomationExecution).filter(
        models.CommentDMAutomationExecution.automation_id == automation_id,
        models.CommentDMAutomationExecution.is_test.is_(False),
    )
    return {
        "dms_sent": q.filter(models.CommentDMAutomationExecution.status == "completed").count(),
        "reaction_taps": q.filter(models.CommentDMAutomationExecution.hook_sent_at.isnot(None)).count(),
        "skipped": q.filter(models.CommentDMAutomationExecution.status == "skipped").count(),
        "failed": q.filter(models.CommentDMAutomationExecution.status == "failed").count(),
    }


def _split_ref(content_type: str | None, public_id) -> dict:
    """content_uid for a reel / video, content_id for a post."""
    is_uid = content_type in engagement.UID_MODELS
    return {"content_id": None if is_uid else public_id, "content_uid": public_id if is_uid else None}


def outs(db: Session, rows) -> list[schemas.CommentDMFlowAutomationOut]:
    refs = engagement.public_ids(db, [(a.content_type, a.content_id) for a in rows])
    return [to_out(db, a, refs) for a in rows]


def execution_outs(db: Session, rows) -> list[schemas.CommentDMFlowExecutionOut]:
    refs = engagement.public_ids(db, [(r.content_type, r.content_id) for r in rows])
    items = []
    for row in rows:
        out = schemas.CommentDMFlowExecutionOut.model_validate(row)
        ref = _split_ref(row.content_type, refs.get((row.content_type, row.content_id)))
        out.content_id, out.content_uid = ref["content_id"], ref["content_uid"]
        items.append(out)
    return items


def to_out(db: Session, a: models.CommentDMAutomation, refs: dict | None = None) -> schemas.CommentDMFlowAutomationOut:
    if refs is None:
        refs = engagement.public_ids(db, [(a.content_type, a.content_id)])
    return schemas.CommentDMFlowAutomationOut(
        id=a.id, user_id=a.user_id, name=a.name, status=a.status, is_live=a.status == "active",
        content_type=a.content_type,
        **_split_ref(a.content_type, refs.get((a.content_type, a.content_id))),
        reply_enabled=a.reply_enabled, reply_message=a.reply_message,
        keywords=[k.keyword for k in a.keywords], dm_message=a.dm_message,
        reaction_label=a.reaction_label, hook_message=a.hook_message,
        buttons=[schemas.CommentDMFlowButtonOut.model_validate(b) for b in a.buttons],
        once_per_user=a.once_per_user, missing_fields=missing_fields(a), stats=stats(db, a.id),
        activated_at=a.activated_at, created_at=a.created_at, updated_at=a.updated_at,
    )


def build_preview(a: models.CommentDMAutomation, comment_text: str | None = None) -> dict:
    keywords = [k.keyword for k in a.keywords]
    sample = comment_text or (
        f"Can you send me the {keywords[0]} please? 🔥" if keywords else "Can you send me the link please?"
    )
    matched = match_keyword(keywords, sample)
    owner = a.user.username if a.user else None
    thread = [{"step": "comment", "from": "commenter", "text": sample, "matched_keyword": matched}]
    if a.reply_enabled and a.reply_message:
        thread.append({"step": "public_reply", "from": owner, "text": a.reply_message})
    thread.append({
        "step": "dm", "from": owner, "text": a.dm_message,
        "buttons": [{"type": "reply", "title": a.reaction_label}] if a.reaction_label else [],
    })
    thread.append({"step": "reaction", "from": "commenter", "text": a.reaction_label})
    thread.append({
        "step": "hook", "from": owner, "text": a.hook_message,
        "buttons": [{"type": "url", "title": b.label, "url": b.url} for b in a.buttons],
    })
    missing = missing_fields(a)
    return {
        "automation_id": a.id,
        "status": a.status,
        "ready": not missing,
        "missing_fields": missing,
        "summary": {
            "auto_reply": a.reply_message if a.reply_enabled else None,
            "keywords": keywords,
            "reaction_button": a.reaction_label,
            "hook_links": [{"label": b.label, "url": b.url} for b in a.buttons],
        },
        "would_trigger": matched is not None,
        "thread": thread,
    }


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def _candidates(db: Session, owner_id: int, content_type: str, content_id: int):
    rows = (
        db.query(models.CommentDMAutomation)
        .filter(
            models.CommentDMAutomation.user_id == owner_id,
            models.CommentDMAutomation.status == "active",
        )
        .order_by(models.CommentDMAutomation.id)
        .all()
    )
    specific = [a for a in rows if a.content_type == content_type and a.content_id == content_id]
    general = [a for a in rows if a.content_type is None]
    return specific + general  # the specific automation wins


async def on_comment_created(db: Session, comment: models.Comment) -> None:
    if comment.parent_id is not None:
        return  # only top-level comments trigger
    if comment.reel_id is not None:
        content_type, content_id = "reel", comment.reel_id
    elif comment.post_id is not None:
        content_type, content_id = "post", comment.post_id
    else:
        return
    await _run(db, content_type, content_id, comment.id, comment.user_id, comment.content)


async def on_video_comment_created(db: Session, row: models.VideoComment) -> None:
    await _run(db, "video", row.video_id, row.id, row.user_id, row.content)


async def _run(db: Session, content_type: str, content_id: int, comment_id: int,
               commenter_id: int, text: str | None) -> None:
    """Never raises: a broken automation must not fail the comment."""
    try:
        model = CONTENT_MODELS[content_type]
        content = db.query(model).filter(model.id == content_id).first()
        if content is None or content.user_id == commenter_id:
            return  # owner's own comments (incl. our auto-replies) never trigger
        for automation in _candidates(db, content.user_id, content_type, content_id):
            keyword = match_keyword([k.keyword for k in automation.keywords], text)
            if keyword is None:
                continue
            await _execute(db, automation, content_type, content_id, comment_id,
                           commenter_id, text, keyword)
            return  # one automation per comment
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("comment automation failed for %s comment %s", content_type, comment_id)


# A "processing" row older than this was left by a crash; it blocks nobody.
_PROCESSING_TIMEOUT = timedelta(minutes=5)


def _already_sent(db: Session, log: models.CommentDMAutomationExecution) -> bool:
    row = models.CommentDMAutomationExecution
    now = db.query(func.now()).scalar()  # created_at is the database's clock
    return (
        db.query(row.id)
        .filter(
            row.automation_id == log.automation_id,
            row.commenter_id == log.commenter_id,
            row.is_test.is_(False),
            row.id != log.id,
            or_(
                row.status == "completed",
                and_(row.status == "processing", row.created_at > now - _PROCESSING_TIMEOUT),
            ),
        )
        .first()
        is not None
    )


def _owner_is_up_to_date(db: Session, conversation_id: int, owner_id: int) -> bool:
    """True when the creator has no unread message from the commenter here."""
    me = db.query(models.ConversationParticipant).filter_by(
        conversation_id=conversation_id, user_id=owner_id
    ).first()
    return (
        db.query(models.Message.id)
        .filter(
            models.Message.conversation_id == conversation_id,
            models.Message.sender_id != owner_id,
            models.Message.is_auto_message.is_(False),
            models.Message.is_deleted.is_(False),
            models.Message.id > ((me.last_read_message_id if me else None) or 0),
        )
        .first()
        is None
    )


async def _execute(db, automation, content_type, content_id, comment_id, commenter_id, text, keyword):
    from app.routers import chat_routes  # late import: avoid router import cycle

    # One comment at a time per automation. The commit starts a new transaction,
    # so what the previous one saved is visible here (MySQL REPEATABLE READ).
    automation_id = automation.id
    db.commit()
    automation = (
        db.query(models.CommentDMAutomation)
        .filter(models.CommentDMAutomation.id == automation_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if automation is None or automation.status != "active":
        db.rollback()
        return  # deleted or paused meanwhile
    log = models.CommentDMAutomationExecution(
        automation_id=automation.id,
        event_key=f"{automation.id}:{content_type}:{comment_id}",
        commenter_id=commenter_id, content_type=content_type, content_id=content_id,
        comment_id=comment_id, comment_text=(text or "")[:2200], matched_keyword=keyword,
        status="processing",
    )
    db.add(log)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        logger.info("duplicate comment event for automation %s ignored", automation_id)
        return
    if automation.once_per_user and _already_sent(db, log):
        log.status, log.skip_reason = "skipped", "already_sent_to_user"
        db.commit()
        return
    db.commit()  # saved as "processing": releases the lock

    owner = db.query(models.User).filter(models.User.id == automation.user_id).first()
    commenter = db.query(models.User).filter(models.User.id == commenter_id).first()
    if owner is None or commenter is None or not commenter.is_active:
        log.status, log.skip_reason = "skipped", "user_unavailable"
        db.commit()
        return

    try:
        # Two DMs to the same person at once must share one chat thread.
        db.commit()
        db.query(models.User.id).filter(models.User.id == commenter_id).with_for_update().first()
        conversation, _ = chat_routes.get_or_create_direct_conversation(db, owner, commenter)
        if automation.reply_enabled and automation.reply_message:
            log.reply_comment_id = _post_public_reply(
                db, automation, content_type, content_id, comment_id, commenter
            )
        message = models.Message(
            conversation_id=conversation.id, sender_id=owner.id, content=automation.dm_message,
            expires_at=chat_routes._message_expiry(db, conversation.id),
        )
        out = await chat_routes._create_and_dispatch_message(
            db, conversation.id, message, owner, _preview(automation.dm_message),
            options=[schemas.ChatOptionIn(
                title=automation.reaction_label,
                action=f"{ACTION_PREFIX}{automation.id}:{log.id}",
            )],
            mark_sender_read=_owner_is_up_to_date(db, conversation.id, owner.id),
            accept_pending=False,  # an automatic DM is not the creator accepting a request
        )
        if log.reply_comment_id:
            from app.services import notification_events
            reply = db.get(models.VideoComment if content_type == "video" else models.Comment, log.reply_comment_id)
            await notification_events.in_thread(notification_events.comment_created, db, reply, owner)
        log.conversation_id, log.dm_message_id = conversation.id, out.id
        log.status = "completed"
    except HTTPException as exc:  # blocked, can't message, ...
        db.rollback()
        log = db.merge(log)
        log.status, log.skip_reason, log.error = "failed", "cannot_message_user", str(exc.detail)[:500]
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log = db.merge(log)
        log.status, log.error = "failed", str(exc)[:500]
        logger.exception("comment automation %s failed", automation.id)
    db.commit()


def _post_public_reply(db, automation, content_type, content_id, comment_id, commenter) -> int:
    if content_type == "video":
        row = models.VideoComment(
            video_id=content_id, user_id=automation.user_id, parent_id=comment_id,
            content=f"@{commenter.username} {automation.reply_message}",
        )
    else:
        row = models.Comment(
            post_id=content_id if content_type == "post" else None,
            reel_id=content_id if content_type == "reel" else None,
            user_id=automation.user_id, parent_id=comment_id, content=automation.reply_message,
        )
    db.add(row)
    db.flush()
    return row.id


def _preview(text: str | None) -> str:
    text = text or "Sent you a message"
    return text if len(text) <= 80 else text[:77] + "..."


async def on_option_selected(db: Session, message: models.Message, option: models.ChatMessageOption,
                             user: models.User) -> int | None:
    """Reaction-button tap. Sends the hook DM once; returns its message id."""
    from app.routers import chat_routes

    if not option.action.startswith(ACTION_PREFIX):
        return None
    try:
        automation_id, execution_id = (int(x) for x in option.action[len(ACTION_PREFIX):].split(":"))
    except ValueError:
        return None
    log = db.query(models.CommentDMAutomationExecution).filter_by(
        id=execution_id, automation_id=automation_id
    ).first()
    if log is None or log.commenter_id != user.id or log.dm_message_id != message.id:
        return None
    if log.hook_sent_at is not None:
        return log.hook_message_id  # idempotent: never send the hook twice
    automation = db.query(models.CommentDMAutomation).filter_by(id=automation_id).first()
    log.reaction_tapped_at = _now()
    if automation is None or not automation.hook_message:
        db.commit()
        return None
    owner = db.query(models.User).filter(models.User.id == automation.user_id).first()
    # Claim before sending: of two taps at the same moment only one updates the row.
    claimed = (
        db.query(models.CommentDMAutomationExecution)
        .filter(
            models.CommentDMAutomationExecution.id == execution_id,
            models.CommentDMAutomationExecution.hook_sent_at.is_(None),
        )
        .update({"hook_sent_at": _now()}, synchronize_session=False)
    )
    db.commit()
    if not claimed:
        return log.hook_message_id
    try:
        hook = models.Message(
            conversation_id=message.conversation_id, sender_id=owner.id,
            content=automation.hook_message,
            expires_at=chat_routes._message_expiry(db, message.conversation_id),
        )
        out = await chat_routes._create_and_dispatch_message(
            db, message.conversation_id, hook, owner, _preview(automation.hook_message),
            options=[
                schemas.ChatLinkOptionIn(title=b.label, action=f"cdm-link:{b.id}", url=b.url)
                for b in automation.buttons
            ],
            mark_sender_read=_owner_is_up_to_date(db, message.conversation_id, owner.id),
            accept_pending=False,
        )
        log.hook_message_id = out.id
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log = db.merge(log)
        log.hook_sent_at = None
        log.error = f"hook: {exc}"[:500]
        logger.exception("hook DM for automation %s failed", automation_id)
    db.commit()
    return log.hook_message_id


def dry_run(db: Session, a: models.CommentDMAutomation, owner: models.User, comment_text: str) -> dict:
    """The "Done & Test" button: evaluate a sample comment against the
    automation exactly as a real one would be, without messaging anyone,
    and record it in the log as a test run."""
    preview = build_preview(a, comment_text)
    log = models.CommentDMAutomationExecution(
        # uuid4, not timestamp + id(): CPython reuses id() of freed objects and
        # the clock can repeat (≈15 ms resolution on Windows), which collided
        # on uq_cdm_execution_event and turned a dry run into a 500.
        automation_id=a.id, event_key=f"test:{a.id}:{uuid.uuid4().hex}",
        is_test=True, commenter_id=owner.id, comment_text=comment_text[:2200],
        matched_keyword=preview["thread"][0]["matched_keyword"], status="dry_run",
        skip_reason=None if preview["would_trigger"] else "no_keyword_match",
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return {**preview, "test_execution_id": log.id,
            "is_live": a.status == "active",
            "note": "Dry run: nothing was posted or sent. Comment on the content from another account to run it for real."}

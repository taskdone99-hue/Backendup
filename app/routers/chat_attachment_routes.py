"""Chat attachments: gallery, location, contact, document, poll and GIF.

Every send goes through the same pipeline as the existing chat sends
(chat_routes._create_and_dispatch_message): participant check, 1:1 block
check, reply target, disappearing-message expiry, delivery rows, live socket
push and notifications. The resulting messages are ordinary MessageOut items
— `message_type` says which attachment it is and `attachment` holds its data
(`poll` carries live results for the viewer).

  message_type   attachment
  ------------   ----------------------------------------------------------
  text (*)       {"kind": "gallery", album_id, album_index, album_count}
                 (*) gallery items are normal image/video messages, so
                     existing clients keep rendering them unchanged
  location       {"kind": "location", latitude, longitude, address, name}
  contact        {"kind": "contact", name, phone, email}
  document       {"kind": "document", file_name, file_size, mime_type, extension}
                 (+ media_url = the file)
  poll           {"kind": "poll", poll_id}   (+ `poll` = results)
  gif            {"kind": "gif", provider, gif_id, preview_url, mp4_url,
                  width, height, title}      (+ media_url = the GIF)
"""
from __future__ import annotations

import logging
import math
import re
import uuid
from datetime import datetime, timezone
from typing import Literal

import phonenumbers
from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.routers.chat_routes import (
    _create_and_dispatch_message, _get_conversation_or_404, _get_participant_or_403,
    _conversation_participant_ids, _message_expiry, _reject_if_blocked_in_conversation,
    _to_message_out, _validate_reply_target,
)
from app.services import chat_attachment_service as cat
from app.services import chat_read_service, chat_streak_service, notification_events
from app.services.media_service import delete_media_file, save_upload_file
from app.ws_manager import manager

router = APIRouter(prefix="/api/chat", tags=["chat attachments"])
logger = logging.getLogger("chat_attachments")

MAX_GALLERY_ITEMS = 10
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
_PHONE_CHARS = re.compile(r"^\+?[0-9 ()\-.]{4,32}$")


# ---------------------------------------------------------------- helpers

def _can_send(db: Session, conversation_id: int, user: models.User) -> None:
    _get_conversation_or_404(db, conversation_id)
    _get_participant_or_403(db, conversation_id, user.id)
    _reject_if_blocked_in_conversation(db, conversation_id, user.id)


def _new_message(db: Session, conversation_id: int, user: models.User, **fields) -> models.Message:
    return models.Message(
        conversation_id=conversation_id,
        sender_id=user.id,
        expires_at=_message_expiry(db, conversation_id),
        **fields,
    )


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _preview(text: str) -> str:
    return text if len(text) <= 80 else text[:77] + "..."


# ---------------------------------------------------------------- gallery

@router.post("/conversations/{conversation_id}/attachments/gallery", status_code=status.HTTP_201_CREATED)
async def send_gallery(
    conversation_id: int,
    files: list[UploadFile] = File(..., description="1-10 photos / videos (jpeg, png, webp, gif, mp4, mov, webm)"),
    caption: str | None = Form(default=None, max_length=2200, description="Shown on the first item"),
    reply_to_message_id: int | None = Form(default=None, gt=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Send photos / videos from the gallery as one album: one image/video
    message per file (same as POST .../media, so they show in the Media tab
    and count as Shots), linked by `attachment.album_id`. All files are
    validated before anything is sent; recipients get one notification."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, reply_to_message_id)
    files = [f for f in files if f is not None and getattr(f, "filename", None)]
    if not files:
        raise HTTPException(status_code=400, detail="Add at least one photo or video")
    if len(files) > MAX_GALLERY_ITEMS:
        raise HTTPException(status_code=400, detail=f"You can send at most {MAX_GALLERY_ITEMS} items at once")

    saved: list[tuple[str, str]] = []
    try:
        for f in files:
            saved.append(await run_in_threadpool(
                lambda f=f: save_upload_file(f, "chat_media", allow_video=True, verify_image_content=True, playable=True)))
    except HTTPException:
        for url, _ in saved:
            delete_media_file(url)
        raise

    caption = _clean(caption)
    album_id = uuid.uuid4().hex
    count = len(saved)
    photos = sum(1 for _, kind in saved if kind == "image")
    videos = count - photos
    summary = caption or (
        ("Sent a photo" if photos else "Sent a video") if count == 1
        else f"Sent {count} photos" if not videos else f"Sent {count} videos" if not photos
        else f"Sent {count} photos and videos"
    )
    items = []
    for index, (url, kind) in enumerate(saved):
        message = _new_message(
            db, conversation_id, current_user,
            content=caption if index == 0 else None,
            media_url=url,
            media_type=models.MediaType.image if kind == "image" else models.MediaType.video,
            reply_to_message_id=reply_to_id if index == 0 else None,
            attachment={"kind": "gallery", "album_id": album_id, "album_index": index, "album_count": count},
        )
        out = await _create_and_dispatch_message(
            db, conversation_id, message, current_user, _preview(summary), notify=index == count - 1)
        chat_streak_service.record_shot_safely(db, message)
        items.append(out)
    return {"album_id": album_id, "count": count, "items": items}


# ---------------------------------------------------------------- location

class LocationIn(BaseModel):
    latitude: float = Field(..., ge=-90, le=90)
    longitude: float = Field(..., ge=-180, le=180)
    address: str | None = Field(default=None, max_length=500)
    name: str | None = Field(default=None, max_length=150, description="Place name, e.g. 'Cafe Coffee Day'")
    reply_to_message_id: int | None = Field(default=None, gt=0)

    @field_validator("latitude", "longitude")
    @classmethod
    def finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("must be a finite number")
        return value


@router.post("/conversations/{conversation_id}/attachments/location",
             response_model=schemas.MessageOut, status_code=status.HTTP_201_CREATED)
async def send_location(
    conversation_id: int,
    payload: LocationIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Share a location pin (latitude / longitude, optional address and place name)."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, payload.reply_to_message_id)
    attachment = {"kind": "location", "latitude": round(payload.latitude, 7),
                  "longitude": round(payload.longitude, 7),
                  "address": _clean(payload.address), "name": _clean(payload.name)}
    message = _new_message(db, conversation_id, current_user, message_type="location",
                           reply_to_message_id=reply_to_id, attachment=attachment)
    label = attachment["name"] or attachment["address"]
    return await _create_and_dispatch_message(
        db, conversation_id, message, current_user,
        _preview(f"Shared a location: {label}" if label else "Shared a location"))


# ---------------------------------------------------------------- contact

class ContactIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    reply_to_message_id: int | None = Field(default=None, gt=0)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name can't be blank")
        return value

    @field_validator("phone")
    @classmethod
    def clean_phone(cls, value: str | None) -> str | None:
        value = _clean(value)
        if value is None:
            return None
        if not _PHONE_CHARS.match(value) or sum(c.isdigit() for c in value) < 4:
            raise ValueError("phone is not a valid phone number")
        if value.startswith("+"):
            try:
                parsed = phonenumbers.parse(value, None)
            except phonenumbers.NumberParseException:
                raise ValueError("phone is not a valid phone number")
            if not phonenumbers.is_possible_number(parsed):
                raise ValueError("phone is not a valid phone number")
            return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
        return value

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str | None) -> str | None:
        value = _clean(value)
        if value is None:
            return None
        if not _EMAIL.match(value):
            raise ValueError("email is not a valid email address")
        return value.lower()

    @model_validator(mode="after")
    def phone_or_email(self):
        if self.phone is None and self.email is None:
            raise ValueError("A contact needs a phone number or an email")
        return self


@router.post("/conversations/{conversation_id}/attachments/contact",
             response_model=schemas.MessageOut, status_code=status.HTTP_201_CREATED)
async def send_contact(
    conversation_id: int,
    payload: ContactIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Share a contact card (name + phone and/or email)."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, payload.reply_to_message_id)
    message = _new_message(db, conversation_id, current_user, message_type="contact",
                           reply_to_message_id=reply_to_id,
                           attachment={"kind": "contact", "name": payload.name,
                                       "phone": payload.phone, "email": payload.email})
    return await _create_and_dispatch_message(
        db, conversation_id, message, current_user, _preview(f"Shared a contact: {payload.name}"))


# ---------------------------------------------------------------- document

@router.post("/conversations/{conversation_id}/attachments/document",
             response_model=schemas.MessageOut, status_code=status.HTTP_201_CREATED)
async def send_document(
    conversation_id: int,
    file: UploadFile = File(..., description="pdf, doc, docx, xls, xlsx, ppt, pptx, txt, csv, rtf, zip (max 50 MB)"),
    caption: str | None = Form(default=None, max_length=2200),
    reply_to_message_id: int | None = Form(default=None, gt=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Send a document. The extension, declared type and the file's own
    signature must agree (a renamed .exe is rejected); max 50 MB."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, reply_to_message_id)
    doc = await run_in_threadpool(cat.save_document, file)
    caption = _clean(caption)
    message = _new_message(
        db, conversation_id, current_user, message_type="document", content=caption,
        media_url=doc.pop("url"), reply_to_message_id=reply_to_id, attachment={"kind": "document", **doc})
    return await _create_and_dispatch_message(
        db, conversation_id, message, current_user, _preview(caption or f"Sent a document: {doc['file_name']}"))


# ---------------------------------------------------------------- poll

class PollIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=300)
    options: list[str] = Field(..., min_length=2, max_length=cat.MAX_POLL_OPTIONS)
    allow_multiple_answers: bool = False
    reply_to_message_id: int | None = Field(default=None, gt=0)

    @field_validator("question")
    @classmethod
    def clean_question(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("question can't be blank")
        return value

    @field_validator("options")
    @classmethod
    def clean_options(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values]
        if any(not v for v in cleaned):
            raise ValueError("options can't be blank")
        if any(len(v) > 100 for v in cleaned):
            raise ValueError("each option can be at most 100 characters")
        if len({v.lower() for v in cleaned}) != len(cleaned):
            raise ValueError("options must be different from each other")
        return cleaned


class PollVoteIn(BaseModel):
    option_ids: list[int] = Field(..., min_length=1, max_length=cat.MAX_POLL_OPTIONS)


@router.post("/conversations/{conversation_id}/attachments/poll",
             response_model=schemas.MessageOut, status_code=status.HTTP_201_CREATED)
async def create_poll(
    conversation_id: int,
    payload: PollIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Create a poll (2-12 options, single or multiple answers). Every
    participant can vote; results come back in the message's `poll`."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, payload.reply_to_message_id)
    message = _new_message(db, conversation_id, current_user, message_type="poll",
                           content=payload.question, reply_to_message_id=reply_to_id,
                           attachment={"kind": "poll"})
    db.add(message)
    db.flush()
    poll = models.ChatPoll(message_id=message.id, conversation_id=conversation_id, creator_id=current_user.id,
                           question=payload.question, allow_multiple_answers=payload.allow_multiple_answers)
    poll.options = [models.ChatPollOption(text=text, position=i) for i, text in enumerate(payload.options)]
    db.add(poll)
    db.flush()
    message.attachment = {"kind": "poll", "poll_id": poll.id}
    return await _create_and_dispatch_message(
        db, conversation_id, message, current_user, _preview(f"Created a poll: {payload.question}"))


def _poll_for_message(db: Session, message_id: int, user: models.User) -> tuple[models.Message, models.ChatPoll]:
    """The poll on a chat message the user can see. 404 unknown / deleted
    message, 403 not a participant, 400 message isn't a poll, 410 expired."""
    message = db.get(models.Message, message_id)
    if message is None:
        raise HTTPException(status_code=404, detail="Message not found")
    me = _get_participant_or_403(db, message.conversation_id, user.id)
    if message.is_deleted or message.id <= chat_read_service.hidden_before(me) \
            or chat_read_service.deleted_for_me_ids(db, user.id, [message_id]):
        raise HTTPException(status_code=404, detail="Message not found")
    poll = db.query(models.ChatPoll).filter(models.ChatPoll.message_id == message_id).first()
    if poll is None:
        raise HTTPException(status_code=400, detail="This message is not a poll")
    if message.expires_at is not None:
        expiry = message.expires_at if message.expires_at.tzinfo else message.expires_at.replace(tzinfo=timezone.utc)
        if expiry <= datetime.now(timezone.utc):
            raise HTTPException(status_code=410, detail="This poll has expired")
    return message, poll


async def _broadcast_poll(db: Session, message: models.Message, poll: models.ChatPoll) -> None:
    for uid in _conversation_participant_ids(db, message.conversation_id):
        await manager.send_to_users([uid], {
            "type": "poll_updated", "conversation_id": message.conversation_id,
            "message_id": message.id, "poll": jsonable_encoder(cat.poll_out(db, poll, uid)),
        })


@router.get("/messages/{message_id}/poll")
def get_poll(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Poll results (votes per option, who voted, your votes). Participants only."""
    _, poll = _poll_for_message(db, message_id, current_user)
    return cat.poll_out(db, poll, current_user.id)


@router.post("/messages/{message_id}/poll/vote")
async def vote_poll(
    message_id: int,
    payload: PollVoteIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Vote (replaces your previous vote). Single-answer polls take exactly
    one option. 409 once the poll is closed."""
    message, poll = _poll_for_message(db, message_id, current_user)
    _reject_if_blocked_in_conversation(db, message.conversation_id, current_user.id)
    first_vote = db.query(models.ChatPollVote.id).filter_by(poll_id=poll.id, user_id=current_user.id).first() is None
    cat.replace_votes(db, poll, current_user.id, payload.option_ids)
    await _broadcast_poll(db, message, poll)
    if first_vote:
        await notification_events.in_thread(notification_events.chat_poll_voted, db, message, poll, current_user)
    return cat.poll_out(db, poll, current_user.id)


@router.delete("/messages/{message_id}/poll/vote")
async def retract_poll_vote(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Take back your vote."""
    message, poll = _poll_for_message(db, message_id, current_user)
    if poll.is_closed:
        raise HTTPException(status_code=409, detail="This poll is closed")
    db.query(models.ChatPollVote).filter(
        models.ChatPollVote.poll_id == poll.id, models.ChatPollVote.user_id == current_user.id
    ).delete(synchronize_session=False)
    db.commit()
    await _broadcast_poll(db, message, poll)
    return cat.poll_out(db, poll, current_user.id)


@router.post("/messages/{message_id}/poll/close")
async def close_poll(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Stop accepting votes. Only the poll's creator — the user stored on the
    poll when it was created (and who sent the poll message); nothing in the
    request can change who that is. 403 for anyone else, 409 if already closed."""
    message, poll = _poll_for_message(db, message_id, current_user)
    if poll.creator_id != current_user.id or message.sender_id != current_user.id:
        logger.warning("poll close refused: message=%s poll=%s creator=%s sender=%s caller=%s",
                       message.id, poll.id, poll.creator_id, message.sender_id, current_user.id)
        raise HTTPException(status_code=403, detail="Only the poll's creator can close it")
    if poll.is_closed:
        raise HTTPException(status_code=409, detail="This poll is already closed")
    poll.is_closed = True
    poll.closed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(poll)
    logger.info("poll closed: message=%s poll=%s by creator=%s", message.id, poll.id, current_user.id)
    await _broadcast_poll(db, message, poll)
    return cat.poll_out(db, poll, current_user.id)


# ---------------------------------------------------------------- GIFs

class GifRef(BaseModel):
    provider: Literal["giphy", "tenor"] | None = Field(default=None, description="default: the configured provider")
    gif_id: str = Field(..., min_length=1, max_length=100)


class GifSendIn(GifRef):
    reply_to_message_id: int | None = Field(default=None, gt=0)


@router.get("/gifs/search")
def search_gifs(
    q: str = Query(..., min_length=1, max_length=100),
    provider: Literal["giphy", "tenor"] | None = Query(default=None),
    limit: int = Query(24, ge=1, le=50),
    pos: str | None = Query(default=None, max_length=200, description="`next` from the previous page"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Search GIPHY / Tenor. Items: provider, gif_id, title, url, preview_url,
    mp4_url, width, height, is_favorite. 503 when no provider key is set."""
    name = cat.resolve_provider(provider)
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="q can't be blank")
    page = cat.list_gifs(name, query=query, limit=limit, pos=pos)
    page["items"] = cat.mark_favorites(db, current_user.id, page["items"])
    return page


@router.get("/gifs/trending")
def trending_gifs(
    provider: Literal["giphy", "tenor"] | None = Query(default=None),
    limit: int = Query(24, ge=1, le=50),
    pos: str | None = Query(default=None, max_length=200),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Trending GIFs (GIPHY trending / Tenor featured)."""
    name = cat.resolve_provider(provider)
    page = cat.list_gifs(name, query=None, limit=limit, pos=pos)
    page["items"] = cat.mark_favorites(db, current_user.id, page["items"])
    return page


@router.get("/gifs/favorites")
def list_gif_favorites(
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Your favourite GIFs, newest first. Works without a provider key."""
    q = db.query(models.GifFavorite).filter(models.GifFavorite.user_id == current_user.id)
    total = q.count()
    rows = q.order_by(models.GifFavorite.created_at.desc(), models.GifFavorite.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [cat.favorite_out(r) for r in rows]}


@router.post("/gifs/favorites", status_code=status.HTTP_201_CREATED)
def add_gif_favorite(
    payload: GifRef,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Star a GIF. Its URLs are fetched from the provider by id (never taken
    from the client). Starring it again is a no-op."""
    gif_id = cat.validate_gif_id(payload.gif_id)
    name = cat.resolve_provider(payload.provider)
    existing = db.query(models.GifFavorite).filter_by(user_id=current_user.id, provider=name, gif_id=gif_id).first()
    if existing is not None:
        return {**cat.favorite_out(existing), "message": "Already in favorites"}
    gif = cat.fetch_gif(name, gif_id)
    if gif is None:
        raise HTTPException(status_code=404, detail="GIF not found")
    row = models.GifFavorite(user_id=current_user.id, provider=name, gif_id=gif_id, url=gif["url"],
                             preview_url=gif.get("preview_url"), width=gif.get("width"),
                             height=gif.get("height"), title=gif.get("title") or None)
    db.add(row)
    db.commit()
    db.refresh(row)
    return {**cat.favorite_out(row), "message": "Added to favorites"}


@router.delete("/gifs/favorites/{provider}/{gif_id}")
def remove_gif_favorite(
    provider: Literal["giphy", "tenor"],
    gif_id: str = Path(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    row = db.query(models.GifFavorite).filter_by(user_id=current_user.id, provider=provider, gif_id=gif_id).first()
    if row is not None:
        db.delete(row)
        db.commit()
    return {"message": "Removed from favorites", "provider": provider, "gif_id": gif_id, "is_favorite": False}


@router.post("/conversations/{conversation_id}/attachments/gif",
             response_model=schemas.MessageOut, status_code=status.HTTP_201_CREATED)
async def send_gif(
    conversation_id: int,
    payload: GifSendIn,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Send a GIF by provider + gif_id (from search / trending / favourites).
    The GIF is resolved from the provider; if the provider is unreachable,
    your saved favourite of that GIF is used."""
    _can_send(db, conversation_id, current_user)
    reply_to_id = _validate_reply_target(db, conversation_id, payload.reply_to_message_id)
    gif = await run_in_threadpool(cat.resolve_gif, db, current_user.id, payload.provider, payload.gif_id)
    attachment = {"kind": "gif", **{k: gif.get(k) for k in (
        "provider", "gif_id", "title", "preview_url", "mp4_url", "width", "height")}}
    message = _new_message(db, conversation_id, current_user, message_type="gif", media_url=gif["url"],
                           reply_to_message_id=reply_to_id, attachment=attachment)
    return await _create_and_dispatch_message(db, conversation_id, message, current_user, "Sent a GIF")


# ---------------------------------------------------------------- listing

@router.get("/conversations/{conversation_id}/attachments", response_model=schemas.PaginatedMessagesResponse)
def list_attachments(
    conversation_id: int,
    type: Literal["location", "contact", "document", "poll", "gif"] | None = Query(
        default=None, description="Only this kind (default: all five)"),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Docs / locations / contacts / polls / GIFs shared in this chat, newest
    first (photos & videos: GET .../media). Respects clear-chat history."""
    _get_conversation_or_404(db, conversation_id)
    me = _get_participant_or_403(db, conversation_id, current_user.id)
    kinds = [type] if type else list(cat.ATTACHMENT_MESSAGE_TYPES)
    q = db.query(models.Message).filter(
        models.Message.conversation_id == conversation_id,
        models.Message.is_deleted.is_(False),
        models.Message.message_type.in_(kinds),
        models.Message.id > chat_read_service.hidden_before(me),
        chat_read_service.not_deleted_for(current_user.id),
    )
    total = q.count()
    rows = q.order_by(models.Message.created_at.desc(), models.Message.id.desc()).offset(offset).limit(limit).all()
    return schemas.PaginatedMessagesResponse(
        total=total, limit=limit, offset=offset, items=[_to_message_out(db, m, current_user.id) for m in rows])

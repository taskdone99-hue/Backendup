"""Per-conversation disappearing-message and per-user chat theme settings."""
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app import models
from app.auth import get_current_user
from app.database import get_db

router = APIRouter(prefix="/api/chat/conversations", tags=["Chat Settings"])
DURATIONS = {"off": 0, "24h": 86400, "7d": 604800, "90d": 7776000}
THEMES = {"default", "love", "ocean", "sunset", "lavender", "forest", "dark"}

def _participant(db: Session, conversation_id: int, user_id: int):
    row = db.query(models.ConversationParticipant).filter_by(
        conversation_id=conversation_id, user_id=user_id
    ).first()
    if row is None:
        raise HTTPException(403, "You are not a participant in this conversation")
    return row

class ExpiryUpdate(BaseModel):
    expiry: Literal["off", "24h", "7d", "90d"]

class ThemeUpdate(BaseModel):
    theme: str

class ModeUpdate(BaseModel):
    mode: Literal["regular", "disappearing"]

DEFAULT_CHAT_MODE = "disappearing"

@router.get("/{conversation_id}/expiry")
def get_expiry(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    seconds = row.duration_seconds if row else 0
    name = next((k for k, v in DURATIONS.items() if v == seconds), "off")
    return {"conversation_id": conversation_id, "expiry": name, "duration_seconds": seconds}

@router.put("/{conversation_id}/expiry")
def set_expiry(conversation_id: int, payload: ExpiryUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    if row is None:
        row = models.ConversationDisappearingSetting(conversation_id=conversation_id, duration_seconds=DURATIONS[payload.expiry], updated_by=user.id)
        db.add(row)
    else:
        row.duration_seconds = DURATIONS[payload.expiry]
        row.updated_by = user.id
        row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"message": "Disappearing-message setting updated", "conversation_id": conversation_id, "expiry": payload.expiry, "duration_seconds": DURATIONS[payload.expiry]}

@router.get("/{conversation_id}/mode")
def get_chat_mode(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Current chat mode. Conversations with no saved setting are 'disappearing'
    (messages are cleared for everyone via POST .../leave); 'regular' keeps history."""
    _participant(db, conversation_id, user.id)
    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    return {"conversation_id": conversation_id, "mode": row.chat_mode if row else DEFAULT_CHAT_MODE}

@router.put("/{conversation_id}/mode")
def set_chat_mode(conversation_id: int, payload: ModeUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Switch between 'regular' and 'disappearing'. Leaves the timed-expiry
    setting (/expiry) untouched."""

    if payload.mode not in {"regular", "disappearing"}:
        raise HTTPException(
            status_code=422,
            detail="mode must be either 'regular' or 'disappearing'",
        )

    _participant(db, conversation_id, user.id)

    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    if row is None:
        row = models.ConversationDisappearingSetting(
            conversation_id=conversation_id, duration_seconds=0, chat_mode=payload.mode, updated_by=user.id
        )
        db.add(row)
    else:
        row.chat_mode = payload.mode
        row.updated_by = user.id
        row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"message": "Chat mode updated", "conversation_id": conversation_id, "mode": payload.mode}

@router.get("/{conversation_id}/theme")
def get_theme(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    row = db.query(models.ConversationThemePreference).filter_by(conversation_id=conversation_id, user_id=user.id).first()
    return {"conversation_id": conversation_id, "theme": row.theme if row else "default", "scope": "user"}

@router.put("/{conversation_id}/theme")
def set_theme(conversation_id: int, payload: ThemeUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    theme = payload.theme.strip().lower()
    if theme not in THEMES:
        raise HTTPException(400, "theme must be one of: " + ", ".join(sorted(THEMES)))
    row = db.query(models.ConversationThemePreference).filter_by(conversation_id=conversation_id, user_id=user.id).first()
    if row is None:
        row = models.ConversationThemePreference(conversation_id=conversation_id, user_id=user.id, theme=theme)
        db.add(row)
    else:
        row.theme = theme
        row.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"message": "Conversation theme updated", "conversation_id": conversation_id, "theme": theme, "scope": "user"}


# ==========================================================================
# Shot Replay Allowance, Chat Wallpaper, Media Visibility, Chat Lock,
# Encryption Verify, Export Chat, Clear Chat History.
#
# Shared per-chat settings live on ConversationDisappearingSetting (like
# expiry / mode: any participant can change them); per-user preferences live
# on ConversationThemePreference (like theme: each person has their own).
# ==========================================================================
import base64
import binascii
import hashlib
import json
import os
import uuid
import zipfile
from datetime import timedelta
from pathlib import Path

from fastapi import File, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import Field
from sqlalchemy import func

from app.services import chat_read_service, media_service
from app.ws_manager import manager

extra_router = APIRouter(prefix="/api/chat", tags=["Chat Settings"])

DEFAULT_SHOT_REPLAYS = 1
MAX_SHOT_REPLAYS = 5
WALLPAPER_PRESETS = {
    "midnight": "Midnight", "ocean": "Ocean", "sunset": "Sunset", "forest": "Forest",
    "doodle": "Doodle", "minimal_light": "Minimal Light", "minimal_dark": "Minimal Dark",
}
MEDIA_VISIBILITY = ("default", "on", "off")
APP_DEFAULT_MEDIA_VISIBILITY = "on"  # no global setting exists: "default" means save to gallery
CHAT_EXPORT_DIR = Path(os.getenv("CHAT_EXPORT_DIR") or Path(__file__).resolve().parent.parent / "chat_exports")
CHAT_EXPORT_TTL = timedelta(hours=24)
SAFETY_NUMBER_ITERATIONS = 5200


def _now():
    return datetime.now(timezone.utc)


def _iso(value):
    return value.isoformat() if value else None


def _settings_row(db: Session, conversation_id: int, user_id: int, create: bool = False):
    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    if row is None and create:
        row = models.ConversationDisappearingSetting(conversation_id=conversation_id, duration_seconds=0,
                                                     chat_mode=DEFAULT_CHAT_MODE, updated_by=user_id)
        db.add(row)
    return row


def _pref(db: Session, conversation_id: int, user_id: int, create: bool = False):
    row = db.query(models.ConversationThemePreference).filter_by(
        conversation_id=conversation_id, user_id=user_id).first()
    if row is None and create:
        row = models.ConversationThemePreference(conversation_id=conversation_id, user_id=user_id, theme="default")
        db.add(row)
    return row


# ---------------------------------------------------------------- Shot Replay Allowance

class ShotReplayUpdate(BaseModel):
    replay_allowance: int = Field(..., ge=0, le=MAX_SHOT_REPLAYS,
                                  description=f"Replays allowed per shot, 0-{MAX_SHOT_REPLAYS} (0 = view once)")


def _shot_replay_out(conversation_id: int, row):
    value = row.shot_replay_allowance if row is not None else None
    return {"conversation_id": conversation_id,
            "replay_allowance": DEFAULT_SHOT_REPLAYS if value is None else value,
            "is_default": value is None, "max_allowed": MAX_SHOT_REPLAYS,
            "updated_by": row.updated_by if row is not None and value is not None else None,
            "updated_at": _iso(row.updated_at) if row is not None and value is not None else None}


@router.get("/{conversation_id}/shot-replay")
def get_shot_replay(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """How many times a photo / video shot sent in this chat can be replayed."""
    _participant(db, conversation_id, user.id)
    return _shot_replay_out(conversation_id, _settings_row(db, conversation_id, user.id))


@router.put("/{conversation_id}/shot-replay")
def set_shot_replay(conversation_id: int, payload: ShotReplayUpdate, db: Session = Depends(get_db),
                    user: models.User = Depends(get_current_user)):
    """Change the replay allowance for this chat (shared by everyone in it)."""
    _participant(db, conversation_id, user.id)
    row = _settings_row(db, conversation_id, user.id, create=True)
    row.shot_replay_allowance = payload.replay_allowance
    row.updated_by = user.id
    row.updated_at = _now()
    db.commit()
    db.refresh(row)
    return {"message": "Shot replay allowance updated", **_shot_replay_out(conversation_id, row)}


# ---------------------------------------------------------------- Chat Wallpaper

class WallpaperSelect(BaseModel):
    preset: str | None = Field(None, description="A key from GET /api/chat/wallpapers, or null to remove the wallpaper")


def _wallpaper_out(conversation_id: int, pref):
    preset = pref.wallpaper_preset if pref is not None else None
    url = pref.wallpaper_url if pref is not None else None
    kind = "custom" if url else ("preset" if preset else "none")
    return {"conversation_id": conversation_id, "type": kind, "preset": preset,
            "preset_name": WALLPAPER_PRESETS.get(preset) if preset else None, "url": url,
            "updated_at": _iso(pref.updated_at) if pref is not None and kind != "none" else None, "scope": "user"}


@extra_router.get("/wallpapers")
def list_wallpaper_presets(user: models.User = Depends(get_current_user)):
    """Preset wallpapers the app can select (the images ship with the app)."""
    return {"items": [{"key": k, "name": v} for k, v in WALLPAPER_PRESETS.items()]}


@router.get("/{conversation_id}/wallpaper")
def get_wallpaper(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    return _wallpaper_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/wallpaper")
def select_wallpaper(conversation_id: int, payload: WallpaperSelect, db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Select a preset wallpaper, or send {"preset": null} to remove it (only for you)."""
    _participant(db, conversation_id, user.id)
    preset = payload.preset.strip().lower() if payload.preset else None
    if preset is not None and preset not in WALLPAPER_PRESETS:
        raise HTTPException(400, "preset must be one of: " + ", ".join(WALLPAPER_PRESETS))
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.wallpaper_preset = preset
    pref.wallpaper_url = None
    pref.updated_at = _now()
    db.commit()
    db.refresh(pref)
    return {"message": "Wallpaper updated" if preset else "Wallpaper removed", **_wallpaper_out(conversation_id, pref)}


@router.post("/{conversation_id}/wallpaper")
def upload_wallpaper(conversation_id: int, file: UploadFile = File(...), db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Upload your own wallpaper image for this chat (multipart field `file`, image only)."""
    _participant(db, conversation_id, user.id)
    url, kind = media_service.save_upload_file(file, "chat_wallpapers", allow_video=False)
    if kind != "image":
        media_service.delete_media_file(url)  # the file just sent in this request
        raise HTTPException(400, "Wallpaper must be an image file")
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.wallpaper_url = url
    pref.wallpaper_preset = None
    pref.updated_at = _now()
    db.commit()
    db.refresh(pref)
    return {"message": "Wallpaper updated", **_wallpaper_out(conversation_id, pref)}


# ---------------------------------------------------------------- Media Visibility

class MediaVisibilityUpdate(BaseModel):
    setting: Literal["default", "on", "off"]


def _media_out(conversation_id: int, pref):
    setting = (pref.media_visibility if pref is not None else None) or "default"
    effective = APP_DEFAULT_MEDIA_VISIBILITY if setting == "default" else setting
    return {"conversation_id": conversation_id, "setting": setting, "save_to_gallery": effective == "on",
            "app_default": APP_DEFAULT_MEDIA_VISIBILITY, "scope": "user"}


@router.get("/{conversation_id}/media-visibility")
def get_media_visibility(conversation_id: int, db: Session = Depends(get_db),
                         user: models.User = Depends(get_current_user)):
    """Whether media received in this chat is saved to your phone's gallery."""
    _participant(db, conversation_id, user.id)
    return _media_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/media-visibility")
def set_media_visibility(conversation_id: int, payload: MediaVisibilityUpdate, db: Session = Depends(get_db),
                         user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.media_visibility = payload.setting
    pref.updated_at = _now()
    db.commit()
    return {"message": "Media visibility updated", **_media_out(conversation_id, pref)}


# ---------------------------------------------------------------- Chat Lock

class ChatLockUpdate(BaseModel):
    locked: bool


def _lock_out(conversation_id: int, pref):
    return {"conversation_id": conversation_id, "locked": bool(pref.is_locked) if pref is not None else False,
            "updated_at": _iso(pref.lock_updated_at) if pref is not None else None}


@router.get("/{conversation_id}/lock")
def get_chat_lock(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Is this chat locked for you? The lock is stored on the server so it is
    the same on all your devices (the PIN / biometric check runs on the device).
    Locked chats are listed with GET /api/chat/conversations?filter=locked."""
    _participant(db, conversation_id, user.id)
    return _lock_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/lock")
async def set_chat_lock(conversation_id: int, payload: ChatLockUpdate, db: Session = Depends(get_db),
                        user: models.User = Depends(get_current_user)):
    """Lock / unlock this chat for you; your other signed-in devices get a
    `chat_lock_updated` event right away."""
    _participant(db, conversation_id, user.id)
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.is_locked = payload.locked
    pref.lock_updated_at = _now()
    db.commit()
    db.refresh(pref)
    out = _lock_out(conversation_id, pref)
    await manager.send_to_users([user.id], {"type": "chat_lock_updated", **out})
    return {"message": "Chat locked" if payload.locked else "Chat unlocked", **out}


# ---------------------------------------------------------------- Encryption Verify

class IdentityKeyIn(BaseModel):
    public_key: str = Field(..., min_length=40, max_length=1400,
                            description="Your public identity key, base64 (32-1024 bytes)")


class SafetyNumberIn(BaseModel):
    safety_number: str = Field(..., min_length=60, max_length=80, description="60 digits; spaces are ignored")


def _decode_key(value: str) -> bytes:
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "public_key must be valid base64")
    if not 32 <= len(raw) <= 1024:
        raise HTTPException(400, "public_key must decode to 32-1024 bytes")
    return raw


def _group(text: str, size: int) -> str:
    return " ".join(text[i:i + size] for i in range(0, len(text), size))


def _half_safety_number(key: bytes, user_id: int) -> str:
    """30 digits for one person: SHA-512 iterated over their key and id
    (the same construction Signal uses for safety numbers)."""
    digest = hashlib.sha512(b"\x00\x00" + key + str(user_id).encode()).digest()
    for _ in range(SAFETY_NUMBER_ITERATIONS):
        digest = hashlib.sha512(digest + key).digest()
    return "".join(f"{int.from_bytes(digest[i:i + 5], 'big') % 100000:05d}" for i in range(0, 30, 5))


def _key_out(row: models.UserIdentityKey):
    return {"user_id": row.user_id, "fingerprint": _group(row.fingerprint, 4), "updated_at": _iso(row.updated_at)}


@extra_router.put("/encryption/identity-key")
def set_identity_key(payload: IdentityKeyIn, db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Register (or rotate) your public identity key. Changing it makes other
    people's earlier verification of you show as not verified."""
    raw = _decode_key(payload.public_key)
    row = db.get(models.UserIdentityKey, user.id)
    if row is None:
        row = models.UserIdentityKey(user_id=user.id, public_key="", fingerprint="")
        db.add(row)
    row.public_key = base64.b64encode(raw).decode()
    row.fingerprint = hashlib.sha256(raw).hexdigest()
    row.updated_at = _now()
    db.commit()
    db.refresh(row)
    return {"message": "Identity key saved", **_key_out(row)}


@extra_router.get("/encryption/identity-key")
def get_identity_key(db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    row = db.get(models.UserIdentityKey, user.id)
    if row is None:
        raise HTTPException(404, "You haven't registered an identity key")
    return _key_out(row)


def _encryption_state(db: Session, conversation_id: int, user: models.User):
    _participant(db, conversation_id, user.id)
    conversation = db.get(models.Conversation, conversation_id)
    if conversation.is_group:
        raise HTTPException(400, "Safety numbers are only available in 1:1 chats")
    other = next((p for p in conversation.participants if p.user_id != user.id), None)
    if other is None:
        raise HTTPException(400, "The other person is no longer in this chat")
    keys = {r.user_id: r for r in db.query(models.UserIdentityKey).filter(
        models.UserIdentityKey.user_id.in_([user.id, other.user_id])).all()}
    return conversation, other.user_id, keys


@router.get("/{conversation_id}/encryption")
def get_encryption_info(conversation_id: int, db: Session = Depends(get_db),
                        user: models.User = Depends(get_current_user)):
    """Safety number and key fingerprints for this 1:1 chat. Both people see
    the same 60-digit number; compare it in person or scan it to verify."""
    _, other_id, keys = _encryption_state(db, conversation_id, user)
    missing = [uid for uid in (user.id, other_id) if uid not in keys]
    pref = _pref(db, conversation_id, user.id)
    base = {"conversation_id": conversation_id, "keys_ready": not missing, "missing_key_user_ids": missing,
            "my_fingerprint": _group(keys[user.id].fingerprint, 4) if user.id in keys else None,
            "their_fingerprint": _group(keys[other_id].fingerprint, 4) if other_id in keys else None}
    if missing:
        return {**base, "safety_number": None, "verified": False, "key_changed": False}
    halves = sorted([(uid, _half_safety_number(base64.b64decode(keys[uid].public_key), uid)) for uid in (user.id, other_id)])
    number = "".join(h for _, h in halves)
    verified_value = pref.verified_safety_number if pref is not None else None
    return {**base, "safety_number": _group(number, 5), "verified": verified_value == number,
            "verified_at": _iso(pref.verified_at) if pref is not None and verified_value == number else None,
            "key_changed": bool(verified_value) and verified_value != number}


@router.post("/{conversation_id}/encryption/verify")
def verify_safety_number(conversation_id: int, payload: SafetyNumberIn, db: Session = Depends(get_db),
                         user: models.User = Depends(get_current_user)):
    """Mark the chat as verified after comparing safety numbers."""
    info = get_encryption_info(conversation_id, db, user)
    if not info["keys_ready"]:
        raise HTTPException(409, "Both people need an identity key before verifying")
    sent = "".join(ch for ch in payload.safety_number if not ch.isspace())
    current = info["safety_number"].replace(" ", "")
    if not sent.isdigit() or sent != current:
        raise HTTPException(400, "Safety number doesn't match")
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.verified_safety_number = current
    pref.verified_at = _now()
    db.commit()
    return {"message": "Safety number verified", **get_encryption_info(conversation_id, db, user)}


@router.delete("/{conversation_id}/encryption/verify")
def clear_verification(conversation_id: int, db: Session = Depends(get_db),
                       user: models.User = Depends(get_current_user)):
    _encryption_state(db, conversation_id, user)
    pref = _pref(db, conversation_id, user.id)
    if pref is not None:
        pref.verified_safety_number = None
        pref.verified_at = None
        db.commit()
    return {"message": "Verification cleared", **get_encryption_info(conversation_id, db, user)}


# ---------------------------------------------------------------- Export Chat

class ChatExportIn(BaseModel):
    include_media: bool = True


@router.post("/{conversation_id}/export", status_code=status.HTTP_201_CREATED)
def export_chat(conversation_id: int, payload: ChatExportIn | None = None, db: Session = Depends(get_db),
                user: models.User = Depends(get_current_user)):
    """Build a ZIP of this chat as you see it (history you cleared or deleted
    is left out): chat.txt, messages.json and, with include_media, the media
    files. Returns a download link that works for you only, for 24 hours."""
    me = _participant(db, conversation_id, user.id)
    include_media = payload.include_media if payload is not None else True
    conversation = db.get(models.Conversation, conversation_id)
    rows = (
        db.query(models.Message, models.User.username)
        .outerjoin(models.User, models.User.id == models.Message.sender_id)
        .filter(models.Message.conversation_id == conversation_id,
                models.Message.is_deleted.is_(False),
                models.Message.id > chat_read_service.hidden_before(me))
        .order_by(models.Message.id.asc())
        .all()
    )
    CHAT_EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    export_uid = str(uuid.uuid4())
    file_name = f"chat_{conversation_id}_{_now():%Y%m%d_%H%M%S}.zip"
    path = CHAT_EXPORT_DIR / f"{export_uid}.zip"
    lines, items, media_count, missing = [], [], 0, 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for message, username in rows:
            media_name = None
            if message.media_url:
                local = media_service._local_path_from_url(message.media_url)
                if include_media and local is not None and local.exists():
                    media_name = f"media/{message.id}_{local.name}"
                    zf.write(local, media_name)
                    media_count += 1
                elif include_media:
                    missing += 1
            when = message.created_at.strftime("%Y-%m-%d %H:%M") if message.created_at else ""
            text = message.content or ""
            if message.media_url:
                text = (text + " " if text else "") + (f"<attached: {media_name}>" if media_name else "<media omitted>")
            lines.append(f"[{when}] {username or 'unknown'}: {text}")
            items.append({"id": message.id, "sender_id": message.sender_id, "sender": username,
                          "content": message.content, "message_type": getattr(message.message_type, "value", message.message_type),
                          "media_type": getattr(message.media_type, "value", message.media_type),
                          "media_file": media_name, "reply_to_message_id": message.reply_to_message_id,
                          "edited_at": _iso(getattr(message, "edited_at", None)), "created_at": _iso(message.created_at)})
        title = conversation.title or ("Group chat" if conversation.is_group else "Chat")
        zf.writestr("chat.txt", f"{title} - exported {_now():%Y-%m-%d %H:%M} UTC\n\n" + "\n".join(lines) + "\n")
        zf.writestr("messages.json", json.dumps({"conversation_id": conversation_id, "title": conversation.title,
                                                 "is_group": conversation.is_group, "messages": items},
                                                ensure_ascii=False, indent=1))
    row = models.ChatExport(export_uid=export_uid, user_id=user.id, conversation_id=conversation_id,
                            file_name=file_name, size_bytes=path.stat().st_size, message_count=len(items),
                            media_count=media_count, include_media=include_media, expires_at=_now() + CHAT_EXPORT_TTL)
    db.add(row)
    db.commit()
    return {"export_id": export_uid, "conversation_id": conversation_id, "file_name": file_name,
            "download_url": f"/api/chat/exports/{export_uid}/download", "expires_at": _iso(row.expires_at),
            "message_count": len(items), "media_count": media_count, "missing_media_count": missing,
            "include_media": include_media, "size_bytes": row.size_bytes}


@extra_router.get("/exports/{export_id}/download")
def download_chat_export(export_id: str, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    row = db.query(models.ChatExport).filter_by(export_uid=export_id).first()
    if row is None or row.user_id != user.id:
        raise HTTPException(404, "Export not found")
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    path = CHAT_EXPORT_DIR / f"{row.export_uid}.zip"
    if expires < _now() or not path.exists():
        raise HTTPException(410, "This export has expired; create a new one")
    return FileResponse(path, media_type="application/zip", filename=row.file_name)


# ---------------------------------------------------------------- Clear Chat History

@router.post("/{conversation_id}/clear")
async def clear_chat_history(conversation_id: int, db: Session = Depends(get_db),
                             user: models.User = Depends(get_current_user)):
    """Clear the messages in this chat for you and keep the chat (it stays in
    your list, empty). The other people still see their history; nothing is
    deleted from the server. Works for 1:1 and group chats."""
    me = _participant(db, conversation_id, user.id)
    hidden = chat_read_service.hidden_before(me)
    last_id = db.query(func.max(models.Message.id)).filter(models.Message.conversation_id == conversation_id).scalar() or 0
    cleared = db.query(func.count(models.Message.id)).filter(
        models.Message.conversation_id == conversation_id, models.Message.id > hidden,
        models.Message.is_deleted.is_(False)).scalar() or 0
    me.cleared_before_message_id = max(hidden, last_id)
    me.last_read_message_id = max(me.last_read_message_id or 0, last_id)
    db.commit()
    await manager.send_to_users([user.id], {"type": "conversation_history_cleared", "conversation_id": conversation_id})
    return {"message": "Chat history cleared", "conversation_id": conversation_id, "cleared_count": cleared,
            "cleared_before_message_id": me.cleared_before_message_id, "conversation_kept": True}

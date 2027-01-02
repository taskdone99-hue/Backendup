"""Per-conversation disappearing-message and per-user chat theme settings."""
from datetime import datetime, timezone
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app import models
from app.auth import get_current_user
from app.database import get_db, retry_on_conflict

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

def _active_participant(db: Session, conversation_id: int, user_id: int):
    """Like _participant, but a user who deleted the chat can no longer change its settings."""
    row = _participant(db, conversation_id, user_id)
    if row.deleted_at is not None:
        raise HTTPException(403, "You are not a participant in this conversation")
    return row


class ExpiryUpdate(BaseModel):
    expiry: Literal["off", "24h", "7d", "90d"]

class ModeUpdate(BaseModel):
    mode: Literal["regular", "disappearing"]

DEFAULT_CHAT_MODE = "disappearing"

@router.get("/{conversation_id}/expiry")
def get_expiry(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    seconds = row.duration_seconds if row else 0
    name = next((k for k, v in DURATIONS.items() if v == seconds), "off")
    return {"conversation_id": conversation_id, "expiry": name, "duration_seconds": seconds, **_expiry_extra(name, row)}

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
    return {"message": "Disappearing-message setting updated", "conversation_id": conversation_id, "expiry": payload.expiry,
            "duration_seconds": DURATIONS[payload.expiry], **_expiry_extra(payload.expiry, row)}


def _expiry_extra(name: str, row) -> dict:
    """Disappearing Messages screen: label, options and the note under them.
    Reset = PUT {"expiry": "off"}."""
    return {"label": EXPIRY_LABELS[name], "is_default": name == "off",
            "note": EXPIRY_OFF_NOTE if name == "off" else EXPIRY_NOTE,
            "options": [{"value": k, "label": v} for k, v in EXPIRY_LABELS.items()],
            "updated_by": row.updated_by if row is not None else None}

def _mode_name(enabled: bool) -> str:
    return "disappearing" if enabled else "regular"


def participant_disappearing_preferences(db: Session, conversation_id: int) -> dict[int, bool]:
    """{user_id: ON/OFF} for every participant. An unset preference (NULL)
    reads as ON, the product default."""
    rows = db.query(models.ConversationParticipant.user_id,
                    models.ConversationParticipant.disappearing_enabled).filter(
        models.ConversationParticipant.conversation_id == conversation_id).all()
    return {uid: (enabled is None or bool(enabled)) for uid, enabled in rows}


def _is_group(db: Session, conversation_id: int) -> bool:
    return bool(db.query(models.Conversation.is_group).filter(
        models.Conversation.id == conversation_id).scalar())


def effective_chat_mode(db: Session, conversation_id: int) -> str:
    """Disappearing only when every participant's preference is ON
    (1:1: user_a_enabled AND user_b_enabled); any OFF -> regular.
    Group chats are always regular."""
    if _is_group(db, conversation_id):
        return "regular"
    prefs = participant_disappearing_preferences(db, conversation_id)
    return _mode_name(all(prefs.values()))


def _group_mode_out(db: Session, conversation_id: int) -> dict:
    """Group chats have no Disappearing Messages: always regular, and every
    member reads as OFF (stored 1:1 preferences are ignored)."""
    member_ids = sorted(participant_disappearing_preferences(db, conversation_id))
    return {
        "conversation_id": conversation_id,
        "mode": "regular",
        "my_preference": "regular",
        "disappearing_enabled": False,
        "participants": [{"user_id": uid, "disappearing_enabled": False} for uid in member_ids],
        "is_group": True,
    }


def _mode_out(conversation_id: int, prefs: dict[int, bool], viewer_id: int) -> dict:
    return {
        "conversation_id": conversation_id,
        "mode": _mode_name(all(prefs.values())),
        # Additive: the caller's own toggle and everyone's preference, so the
        # app can show "Waiting for <name> to turn on disappearing messages".
        "my_preference": _mode_name(prefs.get(viewer_id, True)),
        "disappearing_enabled": prefs.get(viewer_id, True),
        "participants": [{"user_id": uid, "disappearing_enabled": on} for uid, on in sorted(prefs.items())],
        "is_group": False,
    }


@router.get("/{conversation_id}/mode")
def get_chat_mode(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Effective chat mode plus each participant's own preference.
    `mode` = 'disappearing' only when every participant has it ON.
    Group chats always return mode 'regular'."""
    _participant(db, conversation_id, user.id)
    if _is_group(db, conversation_id):
        return _group_mode_out(db, conversation_id)
    return _mode_out(conversation_id, participant_disappearing_preferences(db, conversation_id), user.id)

@router.put("/{conversation_id}/mode")
async def set_chat_mode(conversation_id: int, payload: ModeUpdate, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Set the CALLER'S OWN Disappearing Messages preference
    ('disappearing' = ON, 'regular' = OFF). The chat's effective `mode` is
    the AND of every participant's preference. Never deletes messages: when
    the chat becomes disappearing, only messages sent after that point are
    cleared by .../leave. Leaves the timed-expiry setting (/expiry)
    untouched. Every participant gets a `chat_mode_updated` WebSocket event
    with their own `my_preference`. Group chats: always 'regular', the
    request is accepted but changes nothing."""

    if payload.mode not in {"regular", "disappearing"}:
        raise HTTPException(
            status_code=422,
            detail="mode must be either 'regular' or 'disappearing'",
        )

    me = _participant(db, conversation_id, user.id)
    if _is_group(db, conversation_id):
        # Groups are always regular: nothing is stored and nothing changes,
        # so no WebSocket event is sent.
        return {"message": "Group chats always use regular mode", **_group_mode_out(db, conversation_id)}
    before = effective_chat_mode(db, conversation_id)
    me.disappearing_enabled = payload.mode == "disappearing"
    db.flush()
    prefs = participant_disappearing_preferences(db, conversation_id)
    after = _mode_name(all(prefs.values()))

    row = db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=conversation_id).first()
    if row is None:
        row = models.ConversationDisappearingSetting(
            conversation_id=conversation_id, duration_seconds=0, chat_mode=after, updated_by=user.id
        )
        db.add(row)
    if before == "regular" and after == "disappearing":
        # Everything sent so far was sent in regular mode: keep it.
        row.disappearing_since_message_id = db.query(func.max(models.Message.id)).filter(
            models.Message.conversation_id == conversation_id).scalar() or 0
    row.chat_mode = after
    row.updated_by = user.id
    row.updated_at = datetime.now(timezone.utc)
    db.commit()

    for uid in prefs:
        await manager.send_to_user(uid, {
            "type": "chat_mode_updated", "updated_by": user.id, "changed": before != after,
            **_mode_out(conversation_id, prefs, uid),
        })
    return {"message": "Chat mode updated", **_mode_out(conversation_id, prefs, user.id)}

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
from pydantic import Field, model_validator
from sqlalchemy import func, select

from app.services import chat_read_service, media_service
from app.ws_manager import manager

extra_router = APIRouter(prefix="/api/chat", tags=["Chat Settings"])

# ---- Option catalogue for the Chat Settings screens (values + labels as
# shown in the app). Served together by GET /api/chat/settings/options.
DEFAULT_SHOT_REPLAYS = 1
MAX_SHOT_REPLAYS = 2
SHOT_REPLAY_OPTIONS = [
    {"value": 0, "label": "No replays", "description": "Shots can be viewed once"},
    {"value": 1, "label": "1 replay", "description": "Watch once more, right after viewing"},
    {"value": 2, "label": "2 replays", "description": None},
]
MUTE_DURATIONS = {  # key -> (label, timedelta | None)
    "off": ("Don't mute", None), "1h": ("1 hour", timedelta(hours=1)), "8h": ("8 hours", timedelta(hours=8)),
    "1w": ("1 week", timedelta(days=7)), "always": ("Until I turn it back on", None),
}
PREVIEW_MODES = {
    "name_and_message": ("Name and message", None),
    "name_only": ("Name only", None),
    "nothing": ("Nothing", 'Shows "New message" with no details'),
}
NOTIFICATION_SOUNDS = {"default": "Default", "none": "None", "chime": "Chime", "pop": "Pop", "ping": "Ping",
                       "bell": "Bell"}
EXPIRY_LABELS = {"off": "Off", "24h": "24 hours", "7d": "7 days", "90d": "90 days"}
EXPIRY_NOTE = "Messages sent after this change disappear after the time you choose. Existing messages won't be affected."
EXPIRY_OFF_NOTE = "New messages sent in this chat will stay until manually deleted. Existing messages won't be affected."
CHAT_TINTS = {  # key -> (label, hex)
    "blue": ("Blue", "#29B6F6"), "pink": ("Pink", "#F06292"), "orange": ("Orange", "#FF9800"),
    "green": ("Green", "#4CAF50"), "lavender": ("Lavender", "#9FA8DA"), "grey": ("Grey", "#E0E0E0"),
}
DEFAULT_TINT = "blue"
WALLPAPER_TYPES = ("default", "solid", "preset", "photo")
WALLPAPER_PRESETS = {"aurora": "Aurora", "sage": "Sage", "mellow": "Mellow", "mist": "Mist", "sky": "Sky"}
FONT_STYLES = {  # key -> (label, family)
    "system": ("System", "Sans"), "editor": ("Editor", "Serif"), "rounded": ("Rounded", "Rounded"),
    "mono": ("Mono", "Mono"), "classic_sans": ("Classic Sans", "Sans"),
}
FONT_SIZES = {"small": "Small", "medium": "Medium", "large": "Large"}
DEFAULT_FONT_STYLE, DEFAULT_FONT_SIZE = "system", "medium"
CLEAR_SCOPES = {
    "messages": ("Saved messages only", "Photos and videos stay in the Media tab"),
    "messages_and_media": ("Saved messages and media", None),
}
LOCK_NOTE = "You'll need your fingerprint or face to open this chat."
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
    replay_allowance: int | None = Field(None, ge=0, le=MAX_SHOT_REPLAYS,
                                         description="Replays per Shot: 0 = No replays, 1, or 2")
    replay_alerts: bool | None = Field(None, description='"Tell me when they replay"')

    @model_validator(mode="after")
    def _one_field(self):
        if self.replay_allowance is None and self.replay_alerts is None:
            raise ValueError("Send replay_allowance and/or replay_alerts")
        return self


def shot_replay_allowance(row) -> int:
    """Effective replays per Shot for a chat (older rows above 2 count as 2)."""
    value = row.shot_replay_allowance if row is not None else None
    return DEFAULT_SHOT_REPLAYS if value is None else min(value, MAX_SHOT_REPLAYS)


def shot_replay_alerts(pref) -> bool:
    value = pref.shot_replay_alerts if pref is not None else None
    return True if value is None else bool(value)


def _shot_replay_out(conversation_id: int, row, pref):
    value = row.shot_replay_allowance if row is not None else None
    allowance = shot_replay_allowance(row)
    return {"conversation_id": conversation_id,
            "replay_allowance": allowance,
            "label": next(o["label"] for o in SHOT_REPLAY_OPTIONS if o["value"] == allowance),
            "is_default": value is None, "max_allowed": MAX_SHOT_REPLAYS,
            "replay_alerts": shot_replay_alerts(pref),
            "options": SHOT_REPLAY_OPTIONS,
            "updated_by": row.updated_by if row is not None and value is not None else None,
            "updated_at": _iso(row.updated_at) if row is not None and value is not None else None}


@router.get("/{conversation_id}/shot-replay")
def get_shot_replay(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Shot Replays screen: replays per Shot (shared by the chat) and your
    "Tell me when they replay" alert (yours only)."""
    _participant(db, conversation_id, user.id)
    return _shot_replay_out(conversation_id, _settings_row(db, conversation_id, user.id),
                            _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/shot-replay")
def set_shot_replay(conversation_id: int, payload: ShotReplayUpdate, db: Session = Depends(get_db),
                    user: models.User = Depends(get_current_user)):
    """Save the Shot Replays screen. replay_allowance applies to everyone in
    the chat; replay_alerts only to you."""
    _participant(db, conversation_id, user.id)
    row = _settings_row(db, conversation_id, user.id)
    if payload.replay_allowance is not None:
        row = _settings_row(db, conversation_id, user.id, create=True)
        row.shot_replay_allowance = payload.replay_allowance
        row.updated_by = user.id
        row.updated_at = _now()
    pref = _pref(db, conversation_id, user.id, create=payload.replay_alerts is not None)
    if payload.replay_alerts is not None:
        pref.shot_replay_alerts = payload.replay_alerts
        pref.updated_at = _now()
    db.commit()
    if row is not None:
        db.refresh(row)
    return {"message": "Shot replays updated", **_shot_replay_out(conversation_id, row, pref)}


# ---------------------------------------------------------------- Chat Wallpaper

WALLPAPER_MAX_BYTES = 10 * 1024 * 1024  # a chat wallpaper does not need a 50 MB original


class WallpaperSelect(BaseModel):
    preset: str | None = Field(None, description="A key from GET /api/chat/wallpapers, or null to remove the wallpaper")


def _darken(hex_color: str, factor: float = 0.55) -> str:
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return "#{:02X}{:02X}{:02X}".format(int(r * factor), int(g * factor), int(b * factor))


def _tint_key(pref) -> str:
    value = pref.tint if pref is not None else None
    return value if value in CHAT_TINTS else DEFAULT_TINT


def _wallpaper_type(pref) -> str:
    if pref is None:
        return "default"
    if pref.wallpaper_type in WALLPAPER_TYPES:
        return pref.wallpaper_type
    # rows saved before wallpaper_type existed
    if pref.wallpaper_url:
        return "photo"
    return "preset" if pref.wallpaper_preset in WALLPAPER_PRESETS else "default"


def _wallpaper_info(pref) -> dict:
    kind = _wallpaper_type(pref)
    preset = pref.wallpaper_preset if kind == "preset" else None
    return {"type": kind, "preset": preset, "preset_name": WALLPAPER_PRESETS.get(preset) if preset else None,
            "url": pref.wallpaper_url if kind == "photo" else None,
            "solid_color": _darken(CHAT_TINTS[_tint_key(pref)][1]) if kind == "solid" else None}


def _wallpaper_out(conversation_id: int, pref):
    info = _wallpaper_info(pref)
    return {"conversation_id": conversation_id, **info,
            "updated_at": _iso(pref.updated_at) if pref is not None and info["type"] != "default" else None,
            "scope": "user"}


@extra_router.get("/wallpapers")
def list_wallpaper_presets(user: models.User = Depends(get_current_user)):
    """Preset wallpapers on the Chat theme screen (the images ship with the app)."""
    return {"items": [{"key": k, "name": v} for k, v in WALLPAPER_PRESETS.items()]}


@router.get("/{conversation_id}/wallpaper")
def get_wallpaper(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    _active_participant(db, conversation_id, user.id)
    return _wallpaper_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/wallpaper")
@retry_on_conflict
def select_wallpaper(conversation_id: int, payload: WallpaperSelect, db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Select a preset wallpaper, or send {"preset": null} to remove it (only for you)."""
    _active_participant(db, conversation_id, user.id)
    preset = payload.preset.strip().lower() if payload.preset else None
    if preset is not None and preset not in WALLPAPER_PRESETS:
        raise HTTPException(400, "preset must be one of: " + ", ".join(WALLPAPER_PRESETS))
    pref = _pref(db, conversation_id, user.id, create=True)
    pref.wallpaper_preset = preset
    pref.wallpaper_type = "preset" if preset else "default"
    pref.updated_at = _now()
    db.commit()
    db.refresh(pref)
    return {"message": "Wallpaper updated" if preset else "Wallpaper removed", **_wallpaper_out(conversation_id, pref)}


@router.post("/{conversation_id}/wallpaper")
def upload_wallpaper(conversation_id: int, file: UploadFile = File(...), db: Session = Depends(get_db),
                     user: models.User = Depends(get_current_user)):
    """Upload your own wallpaper image for this chat (multipart field `file`, image only)."""
    _active_participant(db, conversation_id, user.id)
    url, kind = media_service.save_upload_file(
        file, "chat_wallpapers", allow_video=False,
        verify_image_content=True, max_image_bytes=WALLPAPER_MAX_BYTES,
    )
    if kind != "image":
        media_service.delete_media_file(url)  # the file just sent in this request
        raise HTTPException(400, "Wallpaper must be an image file")
    pref = _pref(db, conversation_id, user.id, create=True)
    previous_url = pref.wallpaper_url
    pref.wallpaper_url = url
    pref.wallpaper_preset = None
    pref.wallpaper_type = "photo"
    pref.updated_at = _now()
    try:
        db.commit()
    except Exception:
        db.rollback()
        media_service.delete_media_file(url)  # nothing references the new file
        raise
    db.refresh(pref)
    if previous_url and previous_url != url:
        media_service.delete_media_file(previous_url)  # replaced photo is no longer referenced
    return {"message": "Wallpaper updated", **_wallpaper_out(conversation_id, pref)}

@router.delete("/{conversation_id}/wallpaper")
def delete_wallpaper(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Remove your wallpaper for this chat (preset or photo). An uploaded photo
    is deleted from the server. Tint and theme are left as they are."""
    _active_participant(db, conversation_id, user.id)
    pref = _pref(db, conversation_id, user.id)
    old_photo = None
    if pref is not None:
        old_photo = pref.wallpaper_url
        pref.wallpaper_type = None
        pref.wallpaper_preset = None
        pref.wallpaper_url = None
        pref.updated_at = _now()
        db.commit()
        db.refresh(pref)
        if old_photo:
            media_service.delete_media_file(old_photo)  # no row references it any more
    return {"message": "Wallpaper removed", **_wallpaper_out(conversation_id, pref)}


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
    locked: bool = Field(..., description='"Lock this chat" (opens with fingerprint or face)')
    hide_from_chat_list: bool | None = Field(None, description='"Hide from chat list" - find it in Locked chats instead')
    hide_notification_content: bool | None = Field(None, description='"Hide notification content" - alerts say "New message" only')


def lock_flags(pref) -> tuple[bool, bool, bool]:
    """(locked, hidden from chat list, notification content hidden). Locks
    saved before the "When locked" options existed keep hiding the chat."""
    locked = bool(pref.is_locked) if pref is not None else False
    if not locked:
        return False, False, False
    hide_list = True if pref.lock_hide_from_list is None else bool(pref.lock_hide_from_list)
    return True, hide_list, bool(pref.lock_hide_notification_content)


def _lock_out(conversation_id: int, pref):
    locked, hide_list, hide_content = lock_flags(pref)
    return {"conversation_id": conversation_id, "locked": locked,
            "hide_from_chat_list": hide_list, "hide_notification_content": hide_content,
            "requires_biometric": locked, "note": LOCK_NOTE if locked else None,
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
    if not payload.locked and (payload.hide_from_chat_list or payload.hide_notification_content):
        raise HTTPException(400, "Turn on 'Lock this chat' to use the 'When locked' options")
    pref = _pref(db, conversation_id, user.id, create=True)
    was_locked, was_hidden, was_content_hidden = lock_flags(pref)
    pref.is_locked = payload.locked
    if payload.locked:
        # omitted options keep their value (a first lock hides the chat, as before)
        pref.lock_hide_from_list = payload.hide_from_chat_list if payload.hide_from_chat_list is not None else (
            was_hidden if was_locked else True)
        pref.lock_hide_notification_content = (
            payload.hide_notification_content if payload.hide_notification_content is not None else was_content_hidden)
    else:
        pref.lock_hide_from_list = None
        pref.lock_hide_notification_content = None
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
                models.Message.id > chat_read_service.hidden_before(me),
                chat_read_service.not_deleted_for(user.id))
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

class ClearHistoryIn(BaseModel):
    scope: Literal["messages", "messages_and_media"] = Field(
        "messages_and_media", description="messages = Saved messages only (photos and videos stay in the Media tab)")
    clear_starred: bool = Field(False, description='"Also clear starred messages". An empty request clears them too')


@router.post("/{conversation_id}/clear")
async def clear_chat_history(conversation_id: int, payload: ClearHistoryIn | None = None,
                             db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Clear Chat - for you only (the others keep theirs; nothing is deleted
    from the server). The chat stays in your list and you stay in the group.

    - No body, or `{}`: every message is cleared, starred ones too.
    - scope=messages keeps photos and videos in the Media tab. With a body,
      starred messages stay (in the chat and in Starred) unless
      clear_starred is true.
    Works for 1:1 and group chats. Can't be undone."""
    from app.routers.chat_routes import _lock_conversation
    if payload is None or not payload.model_fields_set:
        payload = ClearHistoryIn(clear_starred=True)
    _lock_conversation(db, conversation_id)
    me = _participant(db, conversation_id, user.id)
    hidden = chat_read_service.hidden_before(me)
    media_hidden = chat_read_service.media_hidden_before(me)
    last_id = db.query(func.max(models.Message.id)).filter(models.Message.conversation_id == conversation_id).scalar() or 0
    # starred = favourite messages (POST /api/chat/messages/{id}/favorite)
    in_chat = select(models.Message.id).where(models.Message.conversation_id == conversation_id,
                                              models.Message.id <= last_id)
    starred_q = db.query(models.MessageFavorite).filter(
        models.MessageFavorite.user_id == user.id, models.MessageFavorite.message_id.in_(in_chat))
    starred_ids = [r.message_id for r in starred_q.all()]
    cleared_q = db.query(func.count(models.Message.id)).filter(
        models.Message.conversation_id == conversation_id, models.Message.id > hidden,
        models.Message.id <= last_id, models.Message.is_deleted.is_(False),
        chat_read_service.not_deleted_for(user.id))
    if starred_ids and not payload.clear_starred:
        cleared_q = cleared_q.filter(models.Message.id.notin_(starred_ids))
    cleared = cleared_q.scalar() or 0
    me.cleared_before_message_id = max(hidden, last_id)
    # media cut-off: NULL follows cleared_before (media cleared too)
    me.media_cleared_before_message_id = None if payload.scope == "messages_and_media" else media_hidden
    me.last_read_message_id = max(me.last_read_message_id or 0, last_id)
    starred_cleared = 0
    if payload.clear_starred and starred_ids:
        starred_cleared = starred_q.delete(synchronize_session=False)
    db.commit()
    await manager.send_to_users([user.id], {"type": "conversation_history_cleared", "conversation_id": conversation_id,
                                            "scope": payload.scope, "clear_starred": payload.clear_starred})
    return {"message": "Chat history cleared", "conversation_id": conversation_id, "scope": payload.scope,
            "clear_starred": payload.clear_starred, "cleared_count": cleared,
            "media_kept_in_media_tab": payload.scope == "messages",
            "starred_cleared_count": starred_cleared,
            "starred_kept_count": 0 if payload.clear_starred else len(starred_ids),
            "cleared_before_message_id": me.cleared_before_message_id, "conversation_kept": True}


# ---------------------------------------------------------------- Chat theme (tint + wallpaper)

class WallpaperChoice(BaseModel):
    type: Literal["default", "solid", "preset", "photo"]
    preset: str | None = Field(None, description="aurora | sage | mellow | mist | sky (type=preset)")


class ChatThemeUpdate(BaseModel):
    tint: str | None = Field(None, description="blue | pink | orange | green | lavender | grey")
    wallpaper: WallpaperChoice | None = None
    theme: str | None = Field(None, description="Older theme names, still accepted")

    @model_validator(mode="after")
    def _one_field(self):
        if self.tint is None and self.wallpaper is None and self.theme is None:
            raise ValueError("Send tint and/or wallpaper")
        return self


def _theme_out(conversation_id: int, pref):
    tint = _tint_key(pref)
    label, hex_color = CHAT_TINTS[tint]
    wallpaper = _wallpaper_info(pref)
    return {"conversation_id": conversation_id,
            "theme": pref.theme if pref is not None else "default",
            "tint": {"key": tint, "label": label, "hex": hex_color},
            "wallpaper": wallpaper,
            "is_default": tint == DEFAULT_TINT and wallpaper["type"] == "default",
            "scope": "user"}


@router.get("/{conversation_id}/theme")
def get_theme(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Chat theme screen: tint and wallpaper (yours only)."""
    _active_participant(db, conversation_id, user.id)
    return _theme_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/theme")
def set_theme(conversation_id: int, payload: ChatThemeUpdate, db: Session = Depends(get_db),
              user: models.User = Depends(get_current_user)):
    """Save the Chat theme screen. To use your own photo, upload it first with
    POST .../wallpaper (it is selected straight away); type=photo re-selects
    the last uploaded photo."""
    _active_participant(db, conversation_id, user.id)
    pref = _pref(db, conversation_id, user.id)
    if payload.theme is not None:
        theme = payload.theme.strip().lower()
        if theme not in THEMES:
            raise HTTPException(400, "theme must be one of: " + ", ".join(sorted(THEMES)))
    if payload.tint is not None and payload.tint.strip().lower() not in CHAT_TINTS:
        raise HTTPException(400, "tint must be one of: " + ", ".join(CHAT_TINTS))
    wp = payload.wallpaper
    preset = wp.preset.strip().lower() if wp is not None and wp.preset else None
    if wp is not None and wp.type == "preset" and preset not in WALLPAPER_PRESETS:
        raise HTTPException(400, "wallpaper.preset must be one of: " + ", ".join(WALLPAPER_PRESETS))
    if wp is not None and wp.type == "photo" and not (pref is not None and pref.wallpaper_url):
        raise HTTPException(400, "Upload a photo first: POST /api/chat/conversations/{id}/wallpaper")
    pref = pref or _pref(db, conversation_id, user.id, create=True)
    if payload.theme is not None:
        pref.theme = payload.theme.strip().lower()
    if payload.tint is not None:
        pref.tint = payload.tint.strip().lower()
    if wp is not None:
        pref.wallpaper_type = wp.type
        pref.wallpaper_preset = preset if wp.type == "preset" else None
    pref.updated_at = _now()
    db.commit()
    db.refresh(pref)
    return {"message": "Chat theme updated", **_theme_out(conversation_id, pref)}


@router.delete("/{conversation_id}/theme")
def reset_chat_theme(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """"Reset to default": blue tint, default wallpaper (only for you).
    An uploaded photo wallpaper is removed from the server."""
    _active_participant(db, conversation_id, user.id)
    pref = _pref(db, conversation_id, user.id)
    old_photo = None
    if pref is not None:
        old_photo = pref.wallpaper_url
        pref.theme = "default"
        pref.tint = None
        pref.wallpaper_type = None
        pref.wallpaper_preset = None
        pref.wallpaper_url = None
        pref.updated_at = _now()
        db.commit()
        if old_photo:
            media_service.delete_media_file(old_photo)  # no row references it any more
    return {"message": "Chat theme reset to default", **_theme_out(conversation_id, pref)}


# ---------------------------------------------------------------- Text & Font

class TextFontUpdate(BaseModel):
    font_style: str | None = Field(None, description="system | editor | rounded | mono | classic_sans")
    font_size: Literal["small", "medium", "large"] | None = None

    @model_validator(mode="after")
    def _one_field(self):
        if self.font_style is None and self.font_size is None:
            raise ValueError("Send font_style and/or font_size")
        return self


def _font_out(conversation_id: int, pref):
    style = (pref.font_style if pref is not None else None) or DEFAULT_FONT_STYLE
    style = style if style in FONT_STYLES else DEFAULT_FONT_STYLE
    size = (pref.font_size if pref is not None else None) or DEFAULT_FONT_SIZE
    label, family = FONT_STYLES[style]
    return {"conversation_id": conversation_id,
            "font_style": {"key": style, "label": label, "family": family},
            "font_size": {"key": size, "label": FONT_SIZES[size]},
            "is_default": style == DEFAULT_FONT_STYLE and size == DEFAULT_FONT_SIZE, "scope": "user"}


@router.get("/{conversation_id}/text-font")
def get_text_font(conversation_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    """Text & Font screen: font style and size for this chat (yours only)."""
    _participant(db, conversation_id, user.id)
    return _font_out(conversation_id, _pref(db, conversation_id, user.id))


@router.put("/{conversation_id}/text-font")
def set_text_font(conversation_id: int, payload: TextFontUpdate, db: Session = Depends(get_db),
                  user: models.User = Depends(get_current_user)):
    _participant(db, conversation_id, user.id)
    style = payload.font_style.strip().lower() if payload.font_style is not None else None
    if style is not None and style not in FONT_STYLES:
        raise HTTPException(400, "font_style must be one of: " + ", ".join(FONT_STYLES))
    pref = _pref(db, conversation_id, user.id, create=True)
    if style is not None:
        pref.font_style = style
    if payload.font_size is not None:
        pref.font_size = payload.font_size
    pref.updated_at = _now()
    db.commit()
    return {"message": "Text & font updated", **_font_out(conversation_id, pref)}


# ---------------------------------------------------------------- options for every screen

def _opts(mapping: dict, *, description_index: int | None = None) -> list[dict]:
    out = []
    for key, value in mapping.items():
        label = value[0] if isinstance(value, tuple) else value
        item = {"value": key, "label": label}
        if description_index is not None:
            item["description"] = value[description_index]
        out.append(item)
    return out


@extra_router.get("/settings/options")
def chat_settings_options(user: models.User = Depends(get_current_user)):
    """Every option list on the Chat Settings screens, with the labels the
    app shows - so the screens can be built from the server."""
    from app.routers.report_routes import ACCOUNT_REPORT_REASONS
    return {
        "mute_durations": _opts(MUTE_DURATIONS),
        "notification_previews": _opts(PREVIEW_MODES, description_index=1),
        "notification_sounds": _opts(NOTIFICATION_SOUNDS),
        "shot_replays": SHOT_REPLAY_OPTIONS,
        "disappearing_messages": _opts(EXPIRY_LABELS),
        "tints": [{"value": k, "label": v[0], "hex": v[1]} for k, v in CHAT_TINTS.items()],
        "wallpaper_types": [
            {"value": "default", "label": "Default", "description": None},
            {"value": "solid", "label": "Solid colour", "description": "Uses your tint, darkened"},
            {"value": "preset", "label": "Preset", "description": None},
            {"value": "photo", "label": "Upload a photo", "description": "Choose one from your gallery"},
        ],
        "wallpaper_presets": _opts(WALLPAPER_PRESETS),
        "font_styles": [{"value": k, "label": v[0], "family": v[1]} for k, v in FONT_STYLES.items()],
        "font_sizes": _opts(FONT_SIZES),
        "clear_history_scopes": _opts(CLEAR_SCOPES, description_index=1),
        "report_reasons": ACCOUNT_REPORT_REASONS,
        "defaults": {"mute_duration": "off", "notification_preview": "name_and_message", "notification_sound": "default",
                     "shot_replays": DEFAULT_SHOT_REPLAYS, "disappearing_messages": "off", "tint": DEFAULT_TINT,
                     "wallpaper_type": "default", "font_style": DEFAULT_FONT_STYLE, "font_size": DEFAULT_FONT_SIZE,
                     "clear_history_scope": "messages_and_media"},
    }
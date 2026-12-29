"""Support code for test_api_endpoint_sweep.py.

Every HTTP route in app.main:app is called several ways (see CASES in the
test module). Requests are built from the app's own OpenAPI spec, sent with
REAL JWT bearer tokens (app.auth.create_access_token -> get_current_user),
against a fresh SQLite database seeded so that every path id resolves:

* users: 1 owner, 2 friend (mutual follow, in a chat with owner),
  3 stranger (no relationship), 4 admin
* every resource a path id can point to has a row with id 1 owned by the
  owner (or addressed to them), so `{video_id}` = 1 works whether a route
  reads reels or long videos, `{comment_id}` = 1 whether it reads post, video
  or live comments, and so on. Reels and long videos share one UID.

Nothing here touches MySQL, the network, or the real static folder.
"""
from __future__ import annotations

import json
import os
import re
import socket
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import models as M
from app.auth import create_access_token

MEDIA = Path(__file__).parent / "sweep_media"
RESULTS_FILE = Path(os.environ.get("SWEEP_RESULTS", "/tmp/api_sweep_results.jsonl"))

SHARED_UID = "11111111-2222-4333-8444-555555555555"
MISSING_UID = "99999999-8888-4777-8666-555555555555"
OWNER, FRIEND, STRANGER, ADMIN = 1, 2, 3, 4
NOW = datetime.now(timezone.utc).replace(tzinfo=None)

# ---------------------------------------------------------------- network


class NetworkBlocked(OSError):
    pass


def block_network(monkeypatch):
    """Outside services (geocoding, translation, MSG91, Firebase, Discord)
    must fail fast and be handled, never reach the internet."""
    real_connect = socket.socket.connect

    def _connect(self, address, *a, **kw):
        host = address[0] if isinstance(address, tuple) else address
        if host in ("127.0.0.1", "localhost", "::1") or isinstance(address, (str, bytes)):
            return real_connect(self, address, *a, **kw)
        raise NetworkBlocked(f"network disabled in tests ({host})")

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket, "create_connection",
                        lambda *a, **k: (_ for _ in ()).throw(NetworkBlocked("network disabled in tests")))
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: (_ for _ in ()).throw(NetworkBlocked("network disabled in tests")))


# ---------------------------------------------------------------- seeding


def _add(db, obj):
    db.add(obj)
    db.flush()
    return obj


def seed(db):
    """The fixed world every sweep case runs against."""
    users = {}
    for uid, name, extra in ((OWNER, "owner", {}), (FRIEND, "friend", {}),
                             (STRANGER, "stranger", {}), (ADMIN, "admin", {"is_admin": True})):
        users[uid] = _add(db, M.User(id=uid, username=f"sweep_{name}", email=f"{name}@sweep.test",
                                     full_name=f"Sweep {name.title()}", hashed_password="x",
                                     is_active=True, is_private=False, **extra))
    _add(db, M.Follow(follower_id=OWNER, following_id=FRIEND))
    _add(db, M.Follow(follower_id=FRIEND, following_id=OWNER))

    _add(db, M.Location(id=1, name="Sweep Park", latitude=12.97, longitude=77.59))
    audio = _add(db, M.Audio(id=1, title="Sweep beat", audio_url="/static/audio/sweep.m4a"))
    _add(db, M.Hashtag(id=1, name="travel"))

    _add(db, M.Post(id=1, user_id=OWNER, media_url="/static/posts/sweep.jpg", caption="hello #travel @sweep_friend",
                    location_id=1))
    _add(db, M.Reel(id=1, user_id=OWNER, video_uid=SHARED_UID, video_url="/static/reels/sweep.mp4",
                    thumbnail_url="/static/thumbnails/sweep.jpg", caption="reel #travel", duration_seconds=1.5,
                    audio_id=audio.id, location_id=1, upload_status="PUBLISHED"))
    _add(db, M.Video(id=1, user_id=OWNER, video_uid=SHARED_UID, title="Sweep video",
                     video_url="/static/videos/sweep.mp4", thumbnail_url="/static/thumbnails/sweep.jpg",
                     upload_status="PUBLISHED", visibility="public", duration_seconds=1.5,
                     orientation="horizontal", file_size=1, tags=["travel"], tag_user_ids=[], location_id=1))
    _add(db, M.Story(id=1, user_id=OWNER, media_url="/static/stories/sweep.jpg", media_type="image",
                     expires_at=NOW + timedelta(hours=20)))

    _add(db, M.Comment(id=1, post_id=1, user_id=FRIEND, content="nice"))
    _add(db, M.Comment(id=2, reel_id=1, user_id=FRIEND, content="nice reel"))
    _add(db, M.VideoComment(id=1, video_id=1, user_id=FRIEND, content="nice video"))
    _add(db, M.Like(id=1, user_id=OWNER, target_type="post", target_id=1))

    conv = _add(db, M.Conversation(id=1, is_group=False, created_by_id=OWNER))
    _add(db, M.ConversationParticipant(conversation_id=conv.id, user_id=OWNER, status="accepted"))
    _add(db, M.ConversationParticipant(conversation_id=conv.id, user_id=FRIEND, status="accepted"))
    _add(db, M.Message(id=1, conversation_id=conv.id, sender_id=FRIEND, content="hi https://example.com"))
    _add(db, M.Message(id=2, conversation_id=conv.id, sender_id=OWNER, content="hello"))
    _add(db, M.ChatMessageOption(id=1, message_id=1, title="Prices", action="prices"))

    _add(db, M.LiveSession(id=1, user_id=OWNER, title="Sweep live", status="live"))
    _add(db, M.LiveComment(id=1, live_id=1, user_id=FRIEND, content="hey"))
    _add(db, M.CommentDMAutomation(id=1, user_id=OWNER))
    _add(db, M.ReelDraft(id=1, user_id=OWNER, video_url="/static/reels/draft.mp4"))
    _add(db, M.StoryDraft(id=1, user_id=OWNER, media_url="/static/stories/draft.jpg"))
    _add(db, M.Sticker(id=1, owner_id=OWNER, name="Smile", sticker_url="/static/stickers/smile.png", mime_type="image/png"))
    _add(db, M.FollowRequest(id=1, requester_id=STRANGER, target_id=OWNER))
    _add(db, M.CreatorCollaborationRequest(id=1, requester_id=FRIEND, partner_id=OWNER, reel_id=1))
    _add(db, M.Highlight(id=1, user_id=OWNER, title="Trips"))
    _add(db, M.HighlightItem(id=1, highlight_id=1, media_url="/static/stories/sweep.jpg"))
    _add(db, M.BrandCollaboration(id=1, created_by_id=FRIEND, creator_id=OWNER, brand_name="Acme",
                                  campaign_title="Launch", offer_amount_cents=10000))
    saved = _add(db, M.SavedItem(id=1, user_id=OWNER, target_type="reel", target_id=1))
    _add(db, M.SavedCollection(id=1, user_id=OWNER, name="Faves"))
    _add(db, M.SavedCollectionItem(id=1, collection_id=1, saved_item_id=saved.id))
    _add(db, M.Report(id=1, reporter_id=OWNER, target_type="post", target_id=1, reason="spam"))
    _add(db, M.Call(id=1, caller_id=OWNER, receiver_id=FRIEND, call_type="audio"))
    _add(db, M.MediaProcessingJob(id=1, upload_id=SHARED_UID, user_id=OWNER, target_type="reel", target_id=1,
                                  kind="reel_create", source_url="/static/reels/sweep.mp4"))
    _add(db, M.Notification(id=1, user_id=OWNER, actor_id=FRIEND, type="like", message="liked your post",
                            target_type="post", target_id=1))
    _add(db, M.UserHiddenWord(id=1, user_id=OWNER, word="spoiler"))
    _add(db, M.ReelCaptionTrack(id=1, reel_id=1, language="en", format="vtt", file_url="/static/captions/x.vtt"))
    _add(db, M.KPPApplication(id=1, user_id=OWNER, eligibility_snapshot={}))
    _add(db, M.UserSocialLink(user_id=OWNER, platform="instagram", url="https://instagram.com/sweep"))
    _add(db, M.MembershipPlan(id=1, name="Gold", price_amount=9900))
    db.commit()
    return users


def token(user_id):
    return {"Authorization": f"Bearer {create_access_token({'sub': str(user_id)})}"}


BAD_TOKEN = {"Authorization": "Bearer not-a-real-jwt"}

# ---------------------------------------------------------------- path params

FRIEND_PARAMS = {"user_id"}
STRING_PARAMS = {
    "video_uid": SHARED_UID, "reel_uid": SHARED_UID, "upload_id": SHARED_UID,
    "content_uid": SHARED_UID, "content_id": SHARED_UID,   # content_type below is a reel: named by UID
    "name": "travel", "platform": "instagram", "content_type": "reel",
}
MISSING_STRINGS = {
    "video_uid": MISSING_UID, "reel_uid": MISSING_UID, "upload_id": MISSING_UID,
    "content_uid": MISSING_UID, "content_id": MISSING_UID,
    "name": "zzmissingtag", "platform": "myspace", "content_type": "reel",
}


def path_params(path):
    return re.findall(r"{([^}:]+)(?::[^}]*)?}", path)


def fill_path(path, mode="valid"):
    """mode: valid (seeded ids), missing (ids that don't exist), badtype."""
    def _value(name):
        if name in STRING_PARAMS:
            if mode == "valid":
                return STRING_PARAMS[name]
            if mode == "missing":
                return MISSING_STRINGS[name]
            return STRING_PARAMS[name]  # strings can't have a "bad type"
        if mode == "valid":
            return str(FRIEND if name in FRIEND_PARAMS else 1)
        if mode == "missing":
            return "999999"
        return "not-a-number"

    return re.sub(r"{([^}:]+)(?::[^}]*)?}", lambda m: _value(m.group(1)), path)


# ---------------------------------------------------------------- bodies from OpenAPI

_USERISH = re.compile(r"(^|_)(user|participant|member|creator|partner|receiver|recipient|target_user|"
                      r"tag_user|collaborator|mention|invitee|blocked|muted|restricted|close_friend)s?(_ids?|$)")


class Spec:
    def __init__(self, openapi):
        self.doc = openapi

    def resolve(self, schema):
        seen = 0
        while isinstance(schema, dict) and "$ref" in schema and seen < 20:
            ref = schema["$ref"].split("/")[-1]
            schema = self.doc["components"]["schemas"][ref]
            seen += 1
        return schema or {}

    def operation(self, method, path):
        return self.doc["paths"].get(path, {}).get(method.lower(), {})

    # -- example values
    def example(self, schema, name="", depth=0):
        schema = self.resolve(schema)
        if depth > 6:
            return None
        if schema.get("format") == "date-time" or (name.endswith("_at") and schema.get("type") != "boolean"):
            return (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        pattern = schema.get("pattern") or ""
        alt = re.match(r"^\^\(\??:?([A-Za-z0-9_\-]+)\|", pattern) or re.match(r"^\^\(\??:?([A-Za-z0-9_\-]+)\)\$$", pattern)
        if alt:
            return alt.group(1)
        if "example" in schema:
            return schema["example"]
        if schema.get("examples"):
            ex = schema["examples"]
            return ex[0] if isinstance(ex, list) else next(iter(ex.values()), None)
        if "default" in schema and schema["default"] is not None:
            return schema["default"]
        if "enum" in schema:
            return schema["enum"][0]
        if "const" in schema:
            return schema["const"]
        for key in ("anyOf", "oneOf"):
            if key in schema:
                options = [self.resolve(s) for s in schema[key]]
                options = [s for s in options if s.get("type") != "null"] or options
                return self.example(options[0], name, depth + 1)
        if "allOf" in schema:
            merged = {}
            for part in schema["allOf"]:
                merged.update(self.resolve(part))
            return self.example(merged, name, depth + 1)
        t = schema.get("type")
        if isinstance(t, list):
            t = next((x for x in t if x != "null"), "string")
        if t == "object" or "properties" in schema:
            props = schema.get("properties", {})
            required = set(schema.get("required", []))
            out = {}
            for key, sub in props.items():
                if key in required:
                    out[key] = self.example(sub, key, depth + 1)
            return out
        if t == "array":
            n = max(1, schema.get("minItems", 1))
            return [self.example(schema.get("items", {}), name.rstrip("s"), depth + 1) for _ in range(n)]
        if t == "integer":
            if _USERISH.search(name):
                return FRIEND
            lo = schema.get("minimum", schema.get("exclusiveMinimum", 0) + 1 if "exclusiveMinimum" in schema else 1)
            hi = schema.get("maximum")
            v = max(1, int(lo)) if not name.endswith("_id") and "id" not in name else 1
            v = max(v, int(lo))
            return min(v, int(hi)) if hi is not None else v
        if t == "number":
            lo = schema.get("minimum", 0)
            hi = schema.get("maximum")
            if "lat" in name:
                return 12.97
            if "lon" in name or "lng" in name:
                return 77.59
            v = max(float(lo), 1.0)
            return min(v, float(hi)) if hi is not None else v
        if t == "boolean":
            return True
        return self._string(schema, name)

    def _string(self, schema, name):
        fmt = schema.get("format", "")
        n = name.lower()
        if fmt == "binary":
            return None
        if fmt == "date-time" or n.endswith("_at") or n in ("scheduled_at", "start", "end"):
            return (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        if fmt == "date" or n.endswith("_date") or n in ("dob", "date_of_birth", "birthday"):
            return "2000-01-01"
        if fmt == "email" or "email" in n:
            return "new_user@sweep.test"
        if fmt in ("uri", "url") or n.endswith("url") or n in ("link", "website"):
            return "https://example.com/sweep"
        if fmt == "uuid" or n.endswith("uid"):
            return SHARED_UID
        if "phone" in n or n in ("mobile", "number"):
            return "+919876543210"
        if n in ("username", "handle"):
            return "sweep_newname"
        if "password" in n:
            return "Sweep-Passw0rd!"
        if n in ("otp", "code") or n.endswith("_otp"):
            return "123456"
        if n in ("language", "lang", "target_language", "source_language", "language_code"):
            return "en"
        if n in ("hashtag", "tag", "hashtags"):
            return "travel"
        if n in ("currency",):
            return "INR"
        if n in ("color", "colour") or n.endswith("_color"):
            return "#FF0000"
        if n in ("timezone", "tz"):
            return "Asia/Kolkata"
        if n == "q" or n == "query" or n == "search":
            return "sweep"
        lo = schema.get("minLength", 1)
        hi = schema.get("maxLength")
        value = "sweep test"
        if len(value) < lo:
            value = value + "x" * (lo - len(value))
        if hi is not None:
            value = value[:hi]
        return value

    # -- request pieces
    def query(self, method, path, mode="valid"):
        params = {}
        for p in self.operation(method, path).get("parameters", []):
            if p.get("in") != "query":
                continue
            schema = self.resolve(p.get("schema", {}))
            if mode == "invalid":
                t = schema.get("type") or next((self.resolve(s).get("type") for s in schema.get("anyOf", [])
                                                if self.resolve(s).get("type") != "null"), None)
                if t in ("integer", "number"):
                    params[p["name"]] = "not-a-number"
                elif t == "boolean":
                    params[p["name"]] = "maybe"
                elif "enum" in schema:
                    params[p["name"]] = "not-a-valid-choice"
                continue
            if p.get("required"):
                params[p["name"]] = self.example(schema, p["name"])
        return params

    def body(self, method, path):
        """-> (kind, payload) with kind in json | form | None."""
        rb = self.operation(method, path).get("requestBody")
        if not rb:
            return None, None
        content = rb.get("content", {})
        if "application/json" in content:
            schema = content["application/json"].get("schema", {})
            return "json", self.example(schema, "")
        for ctype in ("multipart/form-data", "application/x-www-form-urlencoded"):
            if ctype in content:
                schema = self.resolve(content[ctype].get("schema", {}))
                data, files = {}, {}
                for key, sub in schema.get("properties", {}).items():
                    sub_r = self.resolve(sub)
                    if _is_file(sub_r, self):
                        many = sub_r.get("type") == "array"
                        f = media_for(key, path)
                        files[key] = [f, f] if many else f
                        continue
                    if key in schema.get("required", []):
                        v = FORM_VALUES.get(key, self.example(sub, key)) if key in FORM_VALUES else self.example(sub, key)
                        if v is None:
                            continue
                        data[key] = json.dumps(v) if isinstance(v, (dict, list)) else (
                            str(v).lower() if isinstance(v, bool) else str(v))
                return "form", (data, files)
        return None, None


FORM_VALUES = {"editor_state": "{}", "tag_user_ids": "2", "location_id": "1", "source": "gallery"}


def _is_file(schema, spec):
    if schema.get("format") == "binary" or schema.get("contentMediaType") == "application/octet-stream":
        return True
    if schema.get("type") == "array":
        return _is_file(spec.resolve(schema.get("items", {})), spec)
    for key in ("anyOf", "oneOf"):
        if any(_is_file(spec.resolve(s), spec) for s in schema.get(key, [])):
            return True
    return False


def media_for(field, path):
    f = field.lower()
    p = path.lower()
    last = p.rstrip("/").split("/")[-1]
    jpg = ("image.jpg", (MEDIA / "image.jpg").read_bytes(), "image/jpeg")
    if "caption" in f or "caption" in last or f in ("subtitle", "subtitles", "vtt"):
        return ("captions.vtt", (MEDIA / "captions.vtt").read_bytes(), "text/vtt")
    if any(k in f for k in ("thumb", "image", "avatar", "photo", "cover", "icon", "picture")) or \
            any(k in last for k in ("thumbnail", "avatar", "image", "cover")) or "comments/media" in p:
        return jpg
    if "sticker" in p or "sticker" in f:
        return ("image.png", (MEDIA / "image.png").read_bytes(), "image/png")
    if "remix" in p or "video" in f:
        return ("clip.mp4", (MEDIA / "clip.mp4").read_bytes(), "video/mp4")
    if "audio" in f or "voice" in f or p.startswith("/api/audio"):
        return ("audio.m4a", (MEDIA / "audio.m4a").read_bytes(), "audio/mp4")
    videoish = any(k in p for k in ("reel", "video", "live", "upload", "media/jobs", "series"))
    if videoish and f in ("file", "media", "chunk", "files", "media_files"):
        return ("clip.mp4", (MEDIA / "clip.mp4").read_bytes(), "video/mp4")
    return jpg


# ---------------------------------------------------------------- recording


def record(case_id, method, path, case, status, ok, note=""):
    with RESULTS_FILE.open("a") as fh:
        fh.write(json.dumps({"id": case_id, "method": method, "path": path, "case": case,
                             "status": status, "ok": ok, "note": note}) + "\n")

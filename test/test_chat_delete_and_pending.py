"""Regression tests for the chat bug report:
- the sender of a DM to a private account that doesn't follow them sees the
  request as waiting (awaiting_acceptance), not just their own "accepted";
- deleting a 1:1 chat is "delete for me": the other person still sees who
  they're chatting with, the same chat is reused, and a new message brings
  it back with old history hidden;
- older dangling chats (other person's row already removed) show the other
  person and get repaired instead of duplicated;
- /api/chat/requests returns real counts."""
from app import models


def _real_png() -> bytes:
    """A real (tiny) PNG: wallpaper uploads are fully decoded, so a bare
    PNG signature followed by filler bytes is correctly rejected."""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (10, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _dm(client, me, other):
    client.login(me)
    r = client.post("/api/chat/conversations", json={"participant_ids": [other.id]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _send(client, user, cid, text):
    client.login(user)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})
    assert r.status_code == 201, r.text
    return r.json()


def _item(client, user, cid, **params):
    client.login(user)
    r = client.get("/api/chat/conversations", params=params)
    assert r.status_code == 200, r.text
    return next((i for i in r.json()["items"] if i["id"] == cid), None), r.json()


def test_sender_sees_awaiting_acceptance_for_private_recipient(client, make_user):
    a, b = make_user("pa_sender"), make_user("pa_private", is_private=True)
    cid = _dm(client, a, b)
    _send(client, a, cid, "hi")

    mine, _ = _item(client, a, cid)
    assert mine["status"] == "pending"             # request not accepted yet (both sides)
    assert mine["my_participant_status"] == "accepted" and mine["request_direction"] == "outgoing"
    assert mine["other_participant_status"] == "pending"
    assert mine["awaiting_acceptance"] is True
    assert mine["is_request"] is False

    theirs, body = _item(client, b, cid, filter="requests")
    assert theirs["status"] == "pending" and theirs["is_request"] is True
    assert theirs["other_participant"]["id"] == a.id

    client.login(b)
    r = client.get("/api/chat/requests")
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 1 and d["requests_count"] == 1
    assert d["unread_conversations_count"] == 0 and d["has_more"] is False


def test_accepted_both_ways_is_not_awaiting(client, make_user, follow):
    a, b = make_user("pb_a"), make_user("pb_b", is_private=True)
    follow(b, a)
    cid = _dm(client, a, b)
    mine, _ = _item(client, a, cid)
    assert mine["other_participant_status"] == "accepted"
    assert mine["awaiting_acceptance"] is False


def test_delete_direct_chat_is_delete_for_me(client, make_user, follow, db):
    a, b = make_user("dl_a"), make_user("dl_b")
    follow(b, a); follow(a, b)
    cid = _dm(client, a, b)
    _send(client, a, cid, "old 1")
    _send(client, b, cid, "old 2")

    client.login(a)
    assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200

    # gone from A's list
    mine, body = _item(client, a, cid)
    assert mine is None
    # B still sees A as the other participant (no empty chat)
    theirs, _ = _item(client, b, cid)
    assert theirs["other_participant"]["id"] == a.id
    assert theirs["display_name"]
    assert db.query(models.ConversationParticipant).filter_by(conversation_id=cid).count() == 2

    # B writes again -> chat comes back for A, old history hidden, same id
    _send(client, b, cid, "new")
    mine, body = _item(client, a, cid)
    assert mine is not None and mine["unread_count"] == 1
    assert mine["last_message"]["content"] == "new"
    client.login(a)
    msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()
    contents = [m["content"] for m in (msgs["items"] if isinstance(msgs, dict) else msgs)]
    assert contents == ["new"]

    # starting a chat with B again reuses the same conversation
    client.login(a)
    r = client.post("/api/chat/conversations", json={"participant_ids": [b.id]})
    assert r.status_code in (200, 201) and r.json()["id"] == cid


def test_both_deleting_removes_the_chat(client, make_user, follow, db):
    a, b = make_user("bd_a"), make_user("bd_b")
    follow(b, a); follow(a, b)
    cid = _dm(client, a, b)
    _send(client, a, cid, "x")
    client.login(a); client.delete(f"/api/chat/conversations/{cid}")
    client.login(b); client.delete(f"/api/chat/conversations/{cid}")
    db.expire_all()
    assert db.get(models.Conversation, cid) is None


def test_reopen_deleted_chat_from_new_message_shows_it(client, make_user, follow):
    a, b = make_user("ro_a"), make_user("ro_b")
    follow(b, a); follow(a, b)
    cid = _dm(client, a, b)
    _send(client, a, cid, "x")
    client.login(a); client.delete(f"/api/chat/conversations/{cid}")
    client.login(a)
    r = client.post("/api/chat/conversations", json={"participant_ids": [b.id]})
    assert r.json()["id"] == cid
    mine, _ = _item(client, a, cid)
    assert mine is not None and mine["last_message"] is None


def test_legacy_dangling_chat_shows_partner_and_is_repaired(client, make_user, follow, db):
    """Like conversation 12: B's row was removed by the old delete."""
    a, b = make_user("lg_a"), make_user("lg_b")
    follow(b, a); follow(a, b)
    cid = _dm(client, a, b)
    _send(client, a, cid, "hello")
    _send(client, b, cid, "hey")
    db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=b.id).delete()
    db.commit()

    mine, _ = _item(client, a, cid)
    assert mine["other_participant"]["id"] == b.id
    assert mine["display_name"]
    assert mine["other_participant_left"] is True

    client.login(a)
    d = client.get(f"/api/chat/conversations/{cid}").json()
    assert d.get("other_participant_left") is True

    # B starting a chat with A reuses conversation 12 instead of a duplicate
    client.login(b)
    r = client.post("/api/chat/conversations", json={"participant_ids": [a.id]})
    assert r.json()["id"] == cid
    db.expire_all()
    assert db.query(models.ConversationParticipant).filter_by(conversation_id=cid).count() == 2
    # B doesn't get the history they deleted
    msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()
    assert (msgs["items"] if isinstance(msgs, dict) else msgs) == []


def test_sending_into_dangling_chat_puts_partner_back(client, make_user, db):
    a, b = make_user("sd_a"), make_user("sd_b")  # b doesn't follow a
    cid = _dm(client, a, b)
    _send(client, b, cid, "hey")
    db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=b.id).delete()
    db.commit()

    _send(client, a, cid, "still there?")
    db.expire_all()
    row = db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=b.id).one()
    assert row.status == models.ParticipantStatus.pending   # b doesn't follow a -> request
    theirs, _ = _item(client, b, cid, filter="requests")
    assert theirs is not None and theirs["last_message"]["content"] == "still there?"
    mine, _ = _item(client, a, cid)
    assert mine["other_participant_left"] is False and mine["awaiting_acceptance"] is True


def test_group_delete_does_not_leave(client, make_user, db):
    a, b, c = make_user("gd_a"), make_user("gd_b"), make_user("gd_c")
    client.login(a)
    cid = client.post("/api/chat/conversations",
                      json={"participant_ids": [b.id, c.id], "title": "T"}).json()["id"]
    assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200
    db.expire_all()
    assert db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=a.id).one().role == "admin"


def _orphan(db, conv_id, user_id):
    db.query(models.ConversationParticipant).filter_by(conversation_id=conv_id, user_id=user_id).delete()
    db.commit()


def test_dangling_chat_after_disappearing_leave_finds_partner_from_notifications(client, make_user, db):
    """Like conversation 12: disappearing mode deleted every message on
    /leave, then B's row was removed by the old delete. The notification A's
    message created for B still says who B was."""
    a, b = make_user("dn_a"), make_user("dn_b")
    cid = _dm(client, a, b)
    _send(client, a, cid, "hi")          # b is offline -> notification row for b
    client.login(a)
    assert client.post(f"/api/chat/conversations/{cid}/leave").json()["messages_cleared"] is True
    assert db.query(models.Message).filter_by(conversation_id=cid).count() == 0
    assert db.query(models.Notification).filter_by(target_type="conversation", target_id=cid).count() >= 1
    _orphan(db, cid, b.id)

    mine, body = _item(client, a, cid)
    assert mine is not None
    assert mine["other_participant"]["id"] == b.id and mine["display_name"]
    assert mine["other_participant_left"] is True


def test_dangling_chat_with_no_trace_of_partner_is_left_out(client, make_user, db):
    a, b, c = make_user("nt_a"), make_user("nt_b"), make_user("nt_c")
    cid = _dm(client, a, b)                # only the automatic intro message
    ok = _dm(client, a, c)
    client.login(a)
    client.post(f"/api/chat/conversations/{cid}/leave")   # disappearing mode clears it
    _orphan(db, cid, b.id)

    mine, body = _item(client, a, cid)
    assert mine is None
    assert any(i["id"] == ok for i in body["items"])
    assert body["total"] == len(body["items"]) == 1
    assert body["requests_count"] == 0
    assert body["unread_conversations_count"] == 1   # only the healthy chat with c (its intro)
    # the rows are kept, nothing deleted
    assert db.get(models.Conversation, cid) is not None


def test_conversations_list_always_returns_counts(client, make_user, follow):
    a, b = make_user("cc_a"), make_user("cc_b")
    follow(b, a)
    cid = _dm(client, a, b)
    _send(client, b, cid, "yo")
    for params in ({}, {"filter": "all"}, {"filter": "unread"}, {"filter": "requests"},
                   {"filter": "direct"}, {"filter": "groups"}, {"page": 1, "limit": 10}, {"q": "cc"}):
        _, body = _item(client, a, cid, **params)
        assert isinstance(body["total"], int), params
        assert isinstance(body["requests_count"], int), params
        assert isinstance(body["unread_conversations_count"], int), params
    _, body = _item(client, a, cid)
    assert body["unread_conversations_count"] == 1


# ==========================================================================
# Chat settings: shot replay, wallpaper, media visibility, lock, encryption
# verify, export, clear history.
# ==========================================================================
import base64
import io
import json
import zipfile

import pytest

from app.routers import chat_conversation_settings_routes as chat_settings
from app.services import media_service


def _friends_dm(client, make_user, follow, prefix):
    a, b = make_user(f"{prefix}_a"), make_user(f"{prefix}_b")
    follow(a, b); follow(b, a)
    return a, b, _dm(client, a, b)


@pytest.fixture()
def tmp_media(tmp_path, monkeypatch):
    """Uploads and exports go to a temp dir, never the project's static folder."""
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path / "static")
    monkeypatch.setattr(chat_settings, "CHAT_EXPORT_DIR", tmp_path / "exports")
    return tmp_path


def test_shot_replay_default_update_and_validation(client, make_user, follow):
    a, b, cid = _friends_dm(client, make_user, follow, "sr")
    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/shot-replay")
    assert r.status_code == 200
    # Shot Replays screen: No replays / 1 replay / 2 replays
    assert r.json()["replay_allowance"] == 1 and r.json()["is_default"] is True and r.json()["max_allowed"] == 2

    r = client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": 2})
    assert r.status_code == 200 and r.json()["replay_allowance"] == 2 and r.json()["updated_by"] == a.id

    client.login(b)  # shared per chat
    assert client.get(f"/api/chat/conversations/{cid}/shot-replay").json()["replay_allowance"] == 2
    for bad in (-1, 3, "x"):
        assert client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": bad}).status_code == 400
    assert client.put(f"/api/chat/conversations/{cid}/shot-replay", json={}).status_code == 400

    outsider = make_user("sr_out")
    client.login(outsider)
    assert client.get(f"/api/chat/conversations/{cid}/shot-replay").status_code == 403


def test_wallpaper_presets_select_upload_and_remove(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "wp")
    client.login(a)
    presets = client.get("/api/chat/wallpapers").json()["items"]
    # Chat theme screen presets
    assert [p["key"] for p in presets] == ["aurora", "sage", "mellow", "mist", "sky"]
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"

    r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": "Sage"})
    assert r.status_code == 200 and r.json()["type"] == "preset" and r.json()["preset"] == "sage"
    assert client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": "nope"}).status_code == 400

    png = _real_png()
    r = client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": ("bg.png", io.BytesIO(png), "image/png")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "photo" and "/static/chat_wallpapers/" in body["url"] and body["preset"] is None
    assert (tmp_media / "static" / body["url"].split("/static/")[1]).exists()

    r = client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": ("a.txt", io.BytesIO(b"hi"), "text/plain")})
    assert r.status_code == 400

    client.login(b)  # per user: B still has the default
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"
    client.login(a)
    r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": None})
    assert r.json()["type"] == "default" and r.json()["message"] == "Wallpaper removed"


def test_media_visibility(client, make_user, follow):
    a, b, cid = _friends_dm(client, make_user, follow, "mv")
    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/media-visibility")
    assert r.json()["setting"] == "default" and r.json()["save_to_gallery"] is True
    r = client.put(f"/api/chat/conversations/{cid}/media-visibility", json={"setting": "off"})
    assert r.status_code == 200 and r.json()["save_to_gallery"] is False
    assert client.put(f"/api/chat/conversations/{cid}/media-visibility", json={"setting": "maybe"}).status_code == 400
    client.login(b)
    assert client.get(f"/api/chat/conversations/{cid}/media-visibility").json()["setting"] == "default"


def test_chat_lock_hides_chat_from_lists_and_syncs(client, make_user, follow, monkeypatch):
    a, b, cid = _friends_dm(client, make_user, follow, "lk")
    _send(client, b, cid, "secret")
    pushed = []

    async def fake_send(user_ids, payload):
        pushed.append((list(user_ids), payload))
    monkeypatch.setattr(chat_settings.manager, "send_to_users", fake_send)

    client.login(a)
    assert client.get(f"/api/chat/conversations/{cid}/lock").json()["locked"] is False
    r = client.put(f"/api/chat/conversations/{cid}/lock", json={"locked": True})
    assert r.status_code == 200 and r.json()["locked"] is True
    assert pushed and pushed[-1][0] == [a.id] and pushed[-1][1]["type"] == "chat_lock_updated"

    mine, body = _item(client, a, cid)
    assert mine is None                              # hidden from All
    assert _item(client, a, cid, filter="unread")[0] is None
    locked, _ = _item(client, a, cid, filter="locked")
    assert locked is not None and locked["is_locked"] is True

    theirs, _ = _item(client, b, cid)                # only locked for A
    assert theirs is not None and theirs["is_locked"] is False
    assert client.put(f"/api/chat/conversations/{cid}/lock", json={"locked": "yes please"}).status_code == 400

    client.login(a)
    client.put(f"/api/chat/conversations/{cid}/lock", json={"locked": False})
    assert _item(client, a, cid)[0]["is_locked"] is False


def _key(seed: int) -> str:
    return base64.b64encode(bytes((seed + i) % 256 for i in range(32))).decode()


def test_encryption_identity_key_safety_number_and_verify(client, make_user, follow):
    a, b, cid = _friends_dm(client, make_user, follow, "ek")
    client.login(a)
    assert client.get("/api/chat/encryption/identity-key").status_code == 404
    info = client.get(f"/api/chat/conversations/{cid}/encryption").json()
    assert info["keys_ready"] is False and set(info["missing_key_user_ids"]) == {a.id, b.id}

    assert client.put("/api/chat/encryption/identity-key", json={"public_key": "not base64!!" * 5}).status_code == 400
    assert client.put("/api/chat/encryption/identity-key", json={"public_key": _key(1)}).status_code == 200
    client.login(b)
    assert client.put("/api/chat/encryption/identity-key", json={"public_key": _key(9)}).status_code == 200

    sa = client.get(f"/api/chat/conversations/{cid}/encryption").json()
    client.login(a)
    info = client.get(f"/api/chat/conversations/{cid}/encryption").json()
    assert info["keys_ready"] is True and info["safety_number"] == sa["safety_number"]   # same for both
    assert len(info["safety_number"].replace(" ", "")) == 60
    assert info["my_fingerprint"] == sa["their_fingerprint"]

    bad = "0" * 60
    assert client.post(f"/api/chat/conversations/{cid}/encryption/verify", json={"safety_number": bad}).status_code == 400
    r = client.post(f"/api/chat/conversations/{cid}/encryption/verify", json={"safety_number": info["safety_number"]})
    assert r.status_code == 200 and r.json()["verified"] is True

    client.login(b)  # B rotates their key -> A sees key_changed
    client.put("/api/chat/encryption/identity-key", json={"public_key": _key(50)})
    client.login(a)
    info = client.get(f"/api/chat/conversations/{cid}/encryption").json()
    assert info["verified"] is False and info["key_changed"] is True
    r = client.delete(f"/api/chat/conversations/{cid}/encryption/verify")
    assert r.status_code == 200 and r.json()["key_changed"] is False


def test_encryption_not_available_in_groups(client, make_user):
    a, b, c = make_user("eg_a"), make_user("eg_b"), make_user("eg_c")
    client.login(a)
    cid = client.post("/api/chat/conversations", json={"participant_ids": [b.id, c.id], "title": "G"}).json()["id"]
    assert client.get(f"/api/chat/conversations/{cid}/encryption").status_code == 400


def test_export_chat_zip_and_download_permissions(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "ex")
    _send(client, a, cid, "hello")
    _send(client, b, cid, "hi back")
    client.login(a)
    r = client.post(f"/api/chat/conversations/{cid}/export", json={"include_media": True})
    assert r.status_code == 201, r.text
    out = r.json()
    # + the automatic greeting every new DM starts with
    assert out["message_count"] == 3 and out["download_url"] == f"/api/chat/exports/{out['export_id']}/download"

    d = client.get(out["download_url"])
    assert d.status_code == 200 and d.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(d.content))
    assert {"chat.txt", "messages.json"} <= set(zf.namelist())
    assert "hi back" in zf.read("chat.txt").decode()
    assert [m["content"] for m in json.loads(zf.read("messages.json"))["messages"]][-2:] == ["hello", "hi back"]

    client.login(b)                                  # someone else's export
    assert client.get(out["download_url"]).status_code == 404
    client.login(make_user("ex_out"))
    assert client.post(f"/api/chat/conversations/{cid}/export", json={}).status_code == 403


def test_export_expired_is_410(client, make_user, follow, tmp_media, db):
    from datetime import datetime, timedelta, timezone
    a, b, cid = _friends_dm(client, make_user, follow, "ee")
    client.login(a)
    out = client.post(f"/api/chat/conversations/{cid}/export", json={"include_media": False}).json()
    row = db.query(models.ChatExport).filter_by(export_uid=out["export_id"]).first()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert client.get(out["download_url"]).status_code == 410


def test_clear_history_keeps_chat_for_me_only(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "cl")
    _send(client, a, cid, "one")
    _send(client, b, cid, "two")
    client.login(a)
    r = client.post(f"/api/chat/conversations/{cid}/clear")
    # greeting + 2 messages
    assert r.status_code == 200 and r.json()["cleared_count"] == 3 and r.json()["conversation_kept"] is True

    mine, _ = _item(client, a, cid)
    assert mine is not None and mine["unread_count"] == 0       # still listed
    client.login(a)
    assert client.get(f"/api/chat/conversations/{cid}/messages").json()["items"] == []
    client.login(b)
    assert len(client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]) == 3

    _send(client, b, cid, "three")                   # new messages show again
    client.login(a)
    assert [m["content"] for m in client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]] == ["three"]
    export = client.post(f"/api/chat/conversations/{cid}/export", json={}).json()
    assert export["message_count"] == 1               # export respects the clear


# ==========================================================================
# Chat Settings screens (Samsung Galaxy Ultra designs): Mute notifications,
# Notifications, Shot Replays, Disappearing Messages, Chat theme, Text &
# Font, Chat Lock, Clear Saved Chat History, Restrict, Report.
# ==========================================================================
from datetime import datetime as _dt, timedelta as _td, timezone as _tz

from app.services import notification_service


@pytest.fixture()
def pushes(monkeypatch, db):
    """Capture FCM pushes; give every user created later a device token."""
    sent = []
    monkeypatch.setattr(notification_service, "send_push",
                        lambda tokens, title, body, data=None: sent.append({"title": title, "body": body, "data": data or {}}))
    return sent


def _token(db, user):
    db.add(models.DeviceToken(user_id=user.id, token=f"tok-{user.id}")); db.commit()


def _shot(client, user, cid, tmp=None):
    client.login(user)
    jpg = b"\xff\xd8\xff" + b"0" * 64
    r = client.post(f"/api/chat/conversations/{cid}/media", files={"file": ("s.jpg", io.BytesIO(jpg), "image/jpeg")})
    assert r.status_code == 201, r.text
    return r.json()


def _msg_notes(db, user, cid):
    return db.query(models.Notification).filter_by(user_id=user.id, type=models.NotificationType.message,
                                                   target_type="conversation", target_id=cid).count()


# ---------------------------------------------------------------- Mute notifications

def test_mute_screen_durations_toggles_and_expiry(client, make_user, follow, db):
    a, b, cid = _friends_dm(client, make_user, follow, "mu")
    client.login(b)
    r = client.get(f"/api/chat/conversations/{cid}/mute")
    assert r.status_code == 200
    assert r.json() | {} == {"message": "Mute settings", "conversation_id": cid, "muted": False, "duration": "off",
                             "duration_label": "Don't mute", "muted_until": None, "messages": True, "shot_sounds": True}

    r = client.post(f"/api/chat/conversations/{cid}/mute", json={"duration": "8h", "messages": True, "shot_sounds": False})
    assert r.status_code == 200 and r.json()["muted"] is True and r.json()["duration_label"] == "8 hours"
    until = _dt.fromisoformat(r.json()["muted_until"].replace("Z", "+00:00"))
    assert _td(hours=7, minutes=59) < until - _dt.now(_tz.utc) <= _td(hours=8)

    before = _msg_notes(db, b, cid)
    _send(client, a, cid, "muted text")
    assert _msg_notes(db, b, cid) == before                 # messages silenced
    _shot(client, a, cid)
    assert _msg_notes(db, b, cid) == before + 1             # Shot sounds not silenced

    # the mute runs out
    row = db.query(models.ConversationMute).filter_by(user_id=b.id, conversation_id=cid).first()
    row.muted_until = _dt.now(_tz.utc) - _td(minutes=1); db.commit()
    client.login(b)
    assert client.get(f"/api/chat/conversations/{cid}/mute").json()["duration"] == "off"
    _send(client, a, cid, "after expiry")
    assert _msg_notes(db, b, cid) == before + 2
    item, _ = _item(client, b, cid)
    assert item["is_muted"] is False


def test_mute_until_turned_back_on_and_legacy_no_body(client, make_user, follow, db):
    a, b, cid = _friends_dm(client, make_user, follow, "mu2")
    client.login(b)
    r = client.post(f"/api/chat/conversations/{cid}/mute")           # old clients: no body
    assert r.status_code == 200 and r.json()["duration"] == "always" and r.json()["muted_until"] is None
    assert r.json()["message"] == "Conversation muted"
    before = _msg_notes(db, b, cid)
    _shot(client, a, cid)
    assert _msg_notes(db, b, cid) == before                 # both silenced
    client.login(b)
    r = client.post(f"/api/chat/conversations/{cid}/mute", json={"duration": "off"})
    assert r.json()["muted"] is False and r.json()["message"] == "Conversation unmuted"
    assert client.delete(f"/api/chat/conversations/{cid}/mute").json()["duration"] == "off"


@pytest.mark.parametrize("body", [{"duration": "2h"}, {"duration": "1h", "messages": False, "shot_sounds": False},
                                  {"duration": "1w", "messages": "maybe"}])
def test_mute_validation(client, make_user, follow, body):
    a, b, cid = _friends_dm(client, make_user, follow, f"mv{len(str(body))}")
    client.login(b)
    assert client.post(f"/api/chat/conversations/{cid}/mute", json=body).status_code == 400
    client.login(make_user(f"mv_out{len(str(body))}"))
    assert client.get(f"/api/chat/conversations/{cid}/mute").status_code == 403


# ---------------------------------------------------------------- Notifications

def test_notifications_screen_settings_and_push(client, make_user, follow, db, pushes):
    a, b, cid = _friends_dm(client, make_user, follow, "nt")
    _token(db, b)
    client.login(b)
    r = client.get(f"/api/chat/conversations/{cid}/notification-settings")
    assert r.json() == {"conversation_id": cid, "mute_messages": False, "mute_calls": False,
                        "hide_message_previews": False, "show_notifications": True, "show_on_lock_screen": True,
                        "preview": "name_and_message", "preview_label": "Name and message", "sound": "default",
                        "sound_label": "Default", "vibrate": True}
    _send(client, a, cid, "see you at 6")
    assert pushes[-1]["title"] == a.username and pushes[-1]["body"] == "see you at 6"

    client.login(b)
    r = client.put(f"/api/chat/conversations/{cid}/notification-settings",
                   json={"show_on_lock_screen": False, "preview": "nothing", "sound": "Chime", "vibrate": False})
    assert r.status_code == 200
    assert r.json()["preview"] == "nothing" and r.json()["hide_message_previews"] is True and r.json()["sound"] == "chime"
    _send(client, a, cid, "secret plans")
    assert pushes[-1]["title"] == "New message" and pushes[-1]["body"] == ""
    assert pushes[-1]["data"]["show_on_lock_screen"] == "false" and pushes[-1]["data"]["sound"] == "chime"
    assert pushes[-1]["data"]["vibrate"] == "false"

    client.login(b)
    client.put(f"/api/chat/conversations/{cid}/notification-settings", json={"preview": "name_only"})
    _send(client, a, cid, "hidden text")
    assert pushes[-1]["title"] == a.username and pushes[-1]["body"] == "New message"

    client.login(b)
    client.put(f"/api/chat/conversations/{cid}/notification-settings", json={"show_notifications": False})
    count = len(pushes)
    _send(client, a, cid, "no banner")
    assert len(pushes) == count


def test_notification_settings_validation_and_legacy_field(client, make_user, follow, db, pushes):
    a, b, cid = _friends_dm(client, make_user, follow, "nv")
    client.login(b)
    url = f"/api/chat/conversations/{cid}/notification-settings"
    assert client.put(url, json={"preview": "everything"}).status_code == 400
    assert client.put(url, json={"sound": "airhorn"}).status_code == 400
    r = client.put(url, json={"hide_message_previews": True})      # older field still works
    assert r.json()["preview"] == "nothing"
    _token(db, b)
    _send(client, a, cid, "legacy")
    assert pushes[-1]["body"] == "You received a new message"
    client.login(make_user("nv_out"))
    assert client.get(url).status_code == 403


# ---------------------------------------------------------------- Shot Replays

def test_shot_replays_limit_alerts_and_replay(client, make_user, follow, tmp_media, monkeypatch):
    a, b, cid = _friends_dm(client, make_user, follow, "rp")
    events = []

    async def fake_send(user_ids, payload):
        events.append((list(user_ids), payload))
    monkeypatch.setattr(chat_settings.manager, "send_to_users", fake_send)
    from app.routers import chat_routes
    monkeypatch.setattr(chat_routes.manager, "send_to_users", fake_send)

    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/shot-replay")
    assert r.json()["replay_alerts"] is True and [o["label"] for o in r.json()["options"]] == ["No replays", "1 replay", "2 replays"]
    shot = _shot(client, a, cid)
    assert shot["is_shot"] is True

    client.login(b)
    r = client.post(f"/api/chat/messages/{shot['id']}/replay")
    assert r.status_code == 200 and r.json() | {} == {"message": "Shot replayed", "message_id": shot["id"], "conversation_id": cid,
                                                      "replays_used": 1, "replays_allowed": 1, "replays_left": 0}
    assert any(p["type"] == "shot_replayed" and uids == [a.id] for uids, p in events)
    assert client.post(f"/api/chat/messages/{shot['id']}/replay").status_code == 409     # 1 replay only
    mine = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    assert next(m for m in mine if m["id"] == shot["id"])["replays_left"] == 0

    client.login(a)                                          # sender sees "Replayed"
    theirs = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    assert next(m for m in theirs if m["id"] == shot["id"])["is_replayed"] is True
    assert client.post(f"/api/chat/messages/{shot['id']}/replay").status_code == 400     # own Shot

    # alerts off: no event, no "Replayed"; 2 replays allowed
    r = client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": 2, "replay_alerts": False})
    assert r.json()["replay_allowance"] == 2 and r.json()["replay_alerts"] is False
    shot2 = _shot(client, a, cid)
    events.clear()
    client.login(b)
    assert client.post(f"/api/chat/messages/{shot2['id']}/replay").json()["replays_left"] == 1
    assert not [p for _, p in events if p["type"] == "shot_replayed"]
    client.login(a)
    theirs = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    assert next(m for m in theirs if m["id"] == shot2["id"])["is_replayed"] is False


def test_no_replays_and_text_messages(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "rp0")
    client.login(a)
    client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": 0})
    shot = _shot(client, a, cid)
    text = _send(client, a, cid, "not a shot")
    client.login(b)
    r = client.post(f"/api/chat/messages/{shot['id']}/replay")
    assert r.status_code == 409 and r.json()["message"] == "This Shot can only be viewed once"
    assert client.post(f"/api/chat/messages/{text['id']}/replay").status_code == 400
    assert client.post("/api/chat/messages/999999/replay").status_code == 404
    client.login(make_user("rp0_out"))
    assert client.post(f"/api/chat/messages/{shot['id']}/replay").status_code == 403


# ---------------------------------------------------------------- Disappearing Messages

def test_disappearing_messages_screen(client, make_user, follow):
    a, b, cid = _friends_dm(client, make_user, follow, "dm")
    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/expiry")
    assert r.json()["expiry"] == "off" and r.json()["label"] == "Off"
    assert [o["label"] for o in r.json()["options"]] == ["Off", "24 hours", "7 days", "90 days"]
    assert r.json()["note"].startswith("New messages sent in this chat will stay until manually deleted")
    for value, label, seconds in (("24h", "24 hours", 86400), ("7d", "7 days", 604800), ("90d", "90 days", 7776000)):
        r = client.put(f"/api/chat/conversations/{cid}/expiry", json={"expiry": value})
        assert r.status_code == 200 and r.json()["label"] == label and r.json()["duration_seconds"] == seconds
    msg = _send(client, a, cid, "goes away")
    assert msg["expires_at"] is not None
    r = client.put(f"/api/chat/conversations/{cid}/expiry", json={"expiry": "off"})      # Reset
    assert r.json()["is_default"] is True
    assert client.put(f"/api/chat/conversations/{cid}/expiry", json={"expiry": "30d"}).status_code == 400


# ---------------------------------------------------------------- Chat theme

def test_chat_theme_tint_wallpaper_photo_and_reset(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "th")
    client.login(a)
    url = f"/api/chat/conversations/{cid}/theme"
    r = client.get(url)
    assert r.json()["tint"] == {"key": "blue", "label": "Blue", "hex": "#29B6F6"} and r.json()["wallpaper"]["type"] == "default"
    assert r.json()["is_default"] is True

    r = client.put(url, json={"tint": "pink", "wallpaper": {"type": "solid"}})
    assert r.status_code == 200 and r.json()["tint"]["key"] == "pink"
    assert r.json()["wallpaper"]["type"] == "solid" and r.json()["wallpaper"]["solid_color"] == "#843550"

    r = client.put(url, json={"wallpaper": {"type": "preset", "preset": "Mist"}})
    assert r.json()["wallpaper"] | {} == {"type": "preset", "preset": "mist", "preset_name": "Mist", "url": None, "solid_color": None}
    assert client.put(url, json={"wallpaper": {"type": "photo"}}).status_code == 400   # nothing uploaded yet

    png = _real_png()
    up = client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": ("bg.png", io.BytesIO(png), "image/png")})
    assert up.json()["type"] == "photo"
    assert client.get(url).json()["wallpaper"]["url"] == up.json()["url"]
    client.put(url, json={"wallpaper": {"type": "default"}})
    assert client.put(url, json={"wallpaper": {"type": "photo"}}).json()["wallpaper"]["url"] == up.json()["url"]

    for bad in ({"tint": "purple"}, {"wallpaper": {"type": "preset", "preset": "ocean"}},
                {"wallpaper": {"type": "gradient"}}, {}):
        assert client.put(url, json=bad).status_code == 400

    r = client.delete(url)                                    # Reset to default
    assert r.status_code == 200 and r.json()["is_default"] is True and r.json()["wallpaper"]["type"] == "default"
    client.login(b)
    assert client.get(url).json()["is_default"] is True       # per user
    assert client.put(url, json={"theme": "ocean"}).json()["theme"] == "ocean"   # older field still accepted


# ---------------------------------------------------------------- Text & Font

def test_text_and_font(client, make_user, follow):
    a, b, cid = _friends_dm(client, make_user, follow, "tf")
    client.login(a)
    url = f"/api/chat/conversations/{cid}/text-font"
    r = client.get(url)
    assert r.json()["font_style"] == {"key": "system", "label": "System", "family": "Sans"}
    assert r.json()["font_size"] == {"key": "medium", "label": "Medium"} and r.json()["is_default"] is True
    r = client.put(url, json={"font_style": "Mono", "font_size": "small"})
    assert r.status_code == 200 and r.json()["font_style"]["key"] == "mono" and r.json()["font_size"]["label"] == "Small"
    assert client.put(url, json={"font_size": "large"}).json()["font_style"]["key"] == "mono"   # partial update
    for bad in ({"font_style": "comic"}, {"font_size": "huge"}, {}):
        assert client.put(url, json=bad).status_code == 400
    client.login(b)
    assert client.get(url).json()["is_default"] is True
    client.login(make_user("tf_out"))
    assert client.get(url).status_code == 403


# ---------------------------------------------------------------- Chat Lock

def test_chat_lock_when_locked_options(client, make_user, follow, db, pushes, monkeypatch):
    async def fake_send(user_ids, payload):
        return None
    monkeypatch.setattr(chat_settings.manager, "send_to_users", fake_send)
    a, b, cid = _friends_dm(client, make_user, follow, "lo")
    _token(db, b)
    client.login(b)
    url = f"/api/chat/conversations/{cid}/lock"
    assert client.get(url).json() | {} == {"conversation_id": cid, "locked": False, "hide_from_chat_list": False,
                                          "hide_notification_content": False, "requires_biometric": False,
                                          "note": None, "updated_at": None}
    assert client.put(url, json={"locked": False, "hide_from_chat_list": True}).status_code == 400

    r = client.put(url, json={"locked": True, "hide_from_chat_list": False, "hide_notification_content": True})
    assert r.json()["locked"] is True and r.json()["note"] == "You'll need your fingerprint or face to open this chat."
    item, _ = _item(client, b, cid)
    assert item is not None and item["is_locked"] is True    # locked but still in the list
    assert _item(client, b, cid, filter="locked")[0] is not None
    _send(client, a, cid, "top secret")
    assert pushes[-1]["title"] == "New message" and pushes[-1]["body"] == ""
    note = db.query(models.Notification).filter_by(user_id=b.id, target_id=cid).order_by(models.Notification.id.desc()).first()
    assert note.message == "New message"

    client.login(b)
    client.put(url, json={"locked": True, "hide_from_chat_list": True})
    assert _item(client, b, cid)[0] is None                    # now only in Locked chats
    assert client.get(url).json()["hide_notification_content"] is True   # kept
    r = client.put(url, json={"locked": False})
    assert r.json()["hide_from_chat_list"] is False and r.json()["hide_notification_content"] is False


# ---------------------------------------------------------------- Clear Saved Chat History (+ starred)

def test_clear_saved_messages_only_keeps_media_and_starred(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "cs")
    keep = _send(client, a, cid, "star me")
    _send(client, a, cid, "plain")
    photo = _shot(client, a, cid)
    client.login(b)
    assert client.post(f"/api/chat/messages/{keep['id']}/favorite").status_code == 200
    r = client.post(f"/api/chat/conversations/{cid}/clear", json={"scope": "messages", "clear_starred": False})
    assert r.status_code == 200
    body = r.json()
    assert body["scope"] == "messages" and body["media_kept_in_media_tab"] is True
    assert body["starred_kept_count"] == 1 and body["starred_cleared_count"] == 0

    msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    assert [m["id"] for m in msgs] == [keep["id"]] and msgs[0]["is_starred"] is True   # starred stays
    media = client.get(f"/api/chat/conversations/{cid}/media").json()["items"]
    assert [m["id"] for m in media] == [photo["id"]]           # Media tab keeps photos and videos
    fav = client.get("/api/chat/favorites", params={"conversation_id": cid}).json()
    assert fav["total"] == 1

    client.login(a)                                             # the other person keeps theirs
    assert len(client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]) >= 4


def test_clear_messages_and_media_and_starred(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "cs2")
    keep = _send(client, a, cid, "star me")
    _shot(client, a, cid)
    client.login(b)
    client.post(f"/api/chat/messages/{keep['id']}/favorite")
    r = client.post(f"/api/chat/conversations/{cid}/clear", json={"scope": "messages_and_media", "clear_starred": True})
    assert r.json()["starred_cleared_count"] == 1 and r.json()["media_kept_in_media_tab"] is False
    assert client.get(f"/api/chat/conversations/{cid}/messages").json()["items"] == []
    assert client.get(f"/api/chat/conversations/{cid}/media").json()["items"] == []
    assert client.get("/api/chat/favorites", params={"conversation_id": cid}).json()["total"] == 0
    assert client.post(f"/api/chat/conversations/{cid}/clear", json={"scope": "everything"}).status_code == 400
    _item(client, b, cid)[0] is not None                         # chat kept


# ---------------------------------------------------------------- Restrict

def test_restrict_screen_status_and_chat_effects(client, make_user, follow, db, pushes):
    me, them, cid = _friends_dm(client, make_user, follow, "rs")
    _token(db, me)
    _send(client, them, cid, "hi")
    client.login(me)
    url = f"/api/privacy/restrict/{them.id}"
    assert client.get(url).json() | {} == {"user_id": them.id, "username": them.username, "is_restricted": False,
                                          "restricted_at": None}
    assert client.post(url).json()["is_restricted"] is True
    assert client.get(url).json()["is_restricted"] is True

    # their new messages go to Message requests, with no notification
    count = len(pushes)
    _send(client, them, cid, "after restrict")
    assert len(pushes) == count
    assert _item(client, me, cid)[0] is None
    req, _ = _item(client, me, cid, filter="requests")
    assert req is not None and req["request_direction"] == "incoming"

    # they can't see when I've read their messages
    client.login(me)
    client.post(f"/api/chat/conversations/{cid}/read")
    client.login(them)
    msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    assert all(m["status"] != "read" for m in msgs if m["sender_id"] == them.id)

    # I can still message them (that accepts the request again)
    _send(client, me, cid, "still friends")
    assert _item(client, me, cid)[0] is not None
    client.login(me)
    assert client.delete(url).json()["is_restricted"] is False
    assert client.post(f"/api/privacy/restrict/{me.id}").status_code == 400
    assert client.get("/api/privacy/restrict/999999").status_code == 404


# ---------------------------------------------------------------- Report

def test_report_account_screen(client, make_user, db):
    me, them = make_user("rep_me"), make_user("rep_them")
    client.login(me)
    r = client.get("/api/reports/reasons", params={"target_type": "user"})
    assert r.status_code == 200
    assert [x["label"] for x in r.json()["reasons"]] == ["Spam or scam", "Harassment or bullying", "Hate speech",
                                                        "Nudity or sexual content", "Pretending to be someone else",
                                                        "Something else"]
    assert r.json()["title"] == "Why are you reporting this account?"
    assert "impersonation" in [x["id"] for x in client.get("/api/reports/reasons").json()["reasons"]]

    r = client.post("/api/reports", json={"target_type": "user", "target_id": them.id, "reason": "impersonation"})
    assert r.status_code == 201 and r.json()["reason"] == "impersonation" and r.json()["status"] == "pending"
    r = client.post("/api/reports", json={"target_type": "user", "target_id": them.id, "reason": "other",
                                          "description": "Keeps sending links"})
    assert r.status_code == 201 and r.json()["description"] == "Keeps sending links"
    for bad in ({"target_type": "user", "target_id": them.id},
                {"target_type": "user", "target_id": them.id, "reason": "rude"},
                {"target_type": "user", "target_id": me.id, "reason": "spam"}):
        assert client.post("/api/reports", json=bad).status_code == 400
    assert client.post("/api/reports", json={"target_type": "user", "target_id": 999999, "reason": "spam"}).status_code == 404


def test_settings_options_endpoint(client, make_user):
    client.login(make_user("opt_user"))
    r = client.get("/api/chat/settings/options")
    assert r.status_code == 200
    body = r.json()
    assert [o["label"] for o in body["mute_durations"]] == ["Don't mute", "1 hour", "8 hours", "1 week", "Until I turn it back on"]
    assert [o["label"] for o in body["notification_previews"]] == ["Name and message", "Name only", "Nothing"]
    assert [o["label"] for o in body["font_sizes"]] == ["Small", "Medium", "Large"]
    assert [o["value"] for o in body["wallpaper_presets"]] == ["aurora", "sage", "mellow", "mist", "sky"]
    assert len(body["tints"]) == 6 and body["report_reasons"][4]["id"] == "impersonation"


# ---------------------------------------------------------------- delete only your own messages

def test_delete_message_only_your_own(client, make_user, follow, db, monkeypatch):
    from app.routers import chat_routes
    events = []

    async def _capture(user_ids, payload):
        events.append((list(user_ids), payload))
    monkeypatch.setattr(chat_routes.manager, "send_to_users", _capture)
    a, b, outsider = make_user("own_a"), make_user("own_b"), make_user("own_out")
    follow(a, b); follow(b, a)
    cid = _dm(client, a, b)
    mine = _send(client, a, cid, "from a")
    theirs = _send(client, b, cid, "from b")

    client.login(b)                                                   # another participant
    r = client.delete(f"/api/chat/messages/{mine['id']}")
    assert r.status_code == 403 and r.json() == {"message": "You can only delete your own messages"}
    client.login(outsider)                                            # not in the chat at all
    assert client.delete(f"/api/chat/messages/{mine['id']}").status_code == 403
    db.expire_all()
    assert db.get(models.Message, mine["id"]).is_deleted is False     # untouched

    client.login(a)
    assert client.delete(f"/api/chat/messages/{mine['id']}").json() == {"message": "Message deleted"}
    first_deleted_at = db.get(models.Message, mine["id"]).deleted_at
    n_events = len([e for e in events if e[1]["type"] == "message_deleted"])
    assert client.delete(f"/api/chat/messages/{mine['id']}").status_code == 200        # idempotent
    db.expire_all()
    assert db.get(models.Message, mine["id"]).deleted_at == first_deleted_at
    assert len([e for e in events if e[1]["type"] == "message_deleted"]) == n_events  # no second broadcast
    assert client.delete(f"/api/chat/messages/{theirs['id']}").status_code == 403
    assert client.delete("/api/chat/messages/999999").status_code == 404
    client.login(None)
    assert client.delete(f"/api/chat/messages/{theirs['id']}").status_code == 401
    client.login(b)
    items = {i["id"]: i for i in client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]}
    assert items[mine["id"]]["is_deleted"] is True and items[theirs["id"]]["content"] == "from b"


def test_bulk_delete_only_your_own(client, make_user, follow, db):
    a, b, outsider = make_user("bulk_a"), make_user("bulk_b"), make_user("bulk_out")
    follow(a, b); follow(b, a)
    cid = _dm(client, a, b)
    m1, m2 = _send(client, a, cid, "a1"), _send(client, a, cid, "a2")
    other = _send(client, b, cid, "b1")
    client.login(a)
    r = client.post("/api/chat/messages/bulk-delete", json={"chat_id": cid, "message_ids": [m1["id"], other["id"]]})
    assert r.status_code == 403 and "your own messages" in r.json()["message"]
    db.expire_all()
    assert db.get(models.Message, m1["id"]).is_deleted is False       # all-or-nothing
    client.login(outsider)
    assert client.post("/api/chat/messages/bulk-delete",
                       json={"chat_id": cid, "message_ids": [m1["id"]]}).status_code == 403
    client.login(a)
    r = client.post("/api/chat/messages/bulk-delete", json={"chat_id": cid, "message_ids": [m1["id"], m2["id"]]})
    assert r.status_code == 200 and r.json()["deleted_count"] == 2
    assert client.post("/api/chat/messages/bulk-delete",
                       json={"chat_id": cid, "message_ids": [999999]}).status_code == 404
    assert client.post("/api/chat/messages/bulk-delete", json={"chat_id": cid, "message_ids": []}).status_code == 400

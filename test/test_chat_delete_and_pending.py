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


def test_group_delete_still_leaves(client, make_user, db):
    a, b, c = make_user("gd_a"), make_user("gd_b"), make_user("gd_c")
    client.login(a)
    cid = client.post("/api/chat/conversations",
                      json={"participant_ids": [b.id, c.id], "title": "T"}).json()["id"]
    assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200
    db.expire_all()
    assert db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=a.id).first() is None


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
    assert r.json()["replay_allowance"] == 1 and r.json()["is_default"] is True and r.json()["max_allowed"] == 5

    r = client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": 3})
    assert r.status_code == 200 and r.json()["replay_allowance"] == 3 and r.json()["updated_by"] == a.id

    client.login(b)  # shared per chat
    assert client.get(f"/api/chat/conversations/{cid}/shot-replay").json()["replay_allowance"] == 3
    for bad in (-1, 6, "x"):
        assert client.put(f"/api/chat/conversations/{cid}/shot-replay", json={"replay_allowance": bad}).status_code == 400
    assert client.put(f"/api/chat/conversations/{cid}/shot-replay", json={}).status_code == 400

    outsider = make_user("sr_out")
    client.login(outsider)
    assert client.get(f"/api/chat/conversations/{cid}/shot-replay").status_code == 403


def test_wallpaper_presets_select_upload_and_remove(client, make_user, follow, tmp_media):
    a, b, cid = _friends_dm(client, make_user, follow, "wp")
    client.login(a)
    presets = client.get("/api/chat/wallpapers").json()["items"]
    assert {"key": "ocean", "name": "Ocean"} in presets
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "none"

    r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": "Ocean"})
    assert r.status_code == 200 and r.json()["type"] == "preset" and r.json()["preset"] == "ocean"
    assert client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": "nope"}).status_code == 400

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    r = client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": ("bg.png", io.BytesIO(png), "image/png")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "custom" and "/static/chat_wallpapers/" in body["url"] and body["preset"] is None
    assert (tmp_media / "static" / body["url"].split("/static/")[1]).exists()

    r = client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": ("a.txt", io.BytesIO(b"hi"), "text/plain")})
    assert r.status_code == 400

    client.login(b)  # per user: B still has none
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "none"
    client.login(a)
    r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": None})
    assert r.json()["type"] == "none" and r.json()["message"] == "Wallpaper removed"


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

"""Disappearing Messages per-user preferences + mandatory profile name.

Chat mode = user_a_enabled AND user_b_enabled:
    ON  + ON  -> disappearing
    ON  + OFF -> regular
    OFF + ON  -> regular
    OFF + OFF -> regular
"""
import io

import pytest

from app import database, models
from app.routers import chat_conversation_settings_routes as chat_settings
from app.schema_sync import sync_schema
from app.services import media_service
from media_support import tiny_video


# ---------------------------------------------------------------- helpers

@pytest.fixture()
def chat(client, make_user):
    a, b = make_user("dm_a"), make_user("dm_b")
    client.login(a)
    r = client.post("/api/chat/conversations", json={"participant_ids": [b.id]})
    assert r.status_code == 201, r.text
    return a, b, r.json()["id"]


@pytest.fixture()
def ws_events(monkeypatch):
    """Capture what the existing WebSocket manager would push."""
    sent = []

    async def fake_send_to_user(user_id, payload):
        sent.append((user_id, payload))

    monkeypatch.setattr(chat_settings.manager, "send_to_user", fake_send_to_user)
    return sent


@pytest.fixture()
def tmp_static(tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path / "static")
    return tmp_path


def _set(client, user, cid, on: bool):
    client.login(user)
    r = client.put(f"/api/chat/conversations/{cid}/mode",
                   json={"mode": "disappearing" if on else "regular"})
    assert r.status_code == 200, r.text
    return r.json()


def _get(client, user, cid):
    client.login(user)
    r = client.get(f"/api/chat/conversations/{cid}/mode")
    assert r.status_code == 200, r.text
    return r.json()


def _send_text(client, user, cid, text):
    client.login(user)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _stored_prefs(db, cid):
    db.expire_all()
    rows = db.query(models.ConversationParticipant).filter_by(conversation_id=cid).all()
    return {r.user_id: r.disappearing_enabled for r in rows}


# ============================================= the 4 preference combinations

@pytest.mark.parametrize(
    "a_on, b_on, expected",
    [
        (True, True, "disappearing"),
        (True, False, "regular"),
        (False, True, "regular"),
        (False, False, "regular"),
    ],
    ids=["A_on-B_on", "A_on-B_off", "A_off-B_on", "A_off-B_off"],
)
def test_mode_is_and_of_both_preferences(client, db, chat, ws_events, a_on, b_on, expected):
    a, b, cid = chat
    _set(client, a, cid, a_on)
    last = _set(client, b, cid, b_on)

    assert last["mode"] == expected
    assert last["my_preference"] == ("disappearing" if b_on else "regular")
    for user, own in ((a, a_on), (b, b_on)):
        body = _get(client, user, cid)
        assert body["mode"] == expected
        assert body["disappearing_enabled"] is own
        assert {p["user_id"]: p["disappearing_enabled"] for p in body["participants"]} == {a.id: a_on, b.id: b_on}
    # persisted separately per user
    assert _stored_prefs(db, cid) == {a.id: a_on, b.id: b_on}
    # chat_mode column kept in sync for existing readers
    db.expire_all()
    assert db.query(models.ConversationDisappearingSetting).filter_by(conversation_id=cid).one().chat_mode == expected


def test_new_chat_defaults_to_both_on(client, chat):
    a, b, cid = chat
    for user in (a, b):
        body = _get(client, user, cid)
        assert body["mode"] == "disappearing" and body["my_preference"] == "disappearing"


def test_one_user_cannot_turn_on_for_both(client, chat):
    a, b, cid = chat
    _set(client, a, cid, False)
    # B turning ON again (already ON) does not override A's OFF
    assert _set(client, b, cid, True)["mode"] == "regular"
    # only A switching back ON makes it disappearing
    assert _set(client, a, cid, True)["mode"] == "disappearing"


# ====================================================== WebSocket updates

def test_both_users_get_websocket_event_with_their_own_preference(client, chat, ws_events):
    a, b, cid = chat
    _set(client, a, cid, False)

    by_user = {uid: p for uid, p in ws_events}
    assert set(by_user) == {a.id, b.id}
    for uid, payload in by_user.items():
        assert payload["type"] == "chat_mode_updated"
        assert payload["conversation_id"] == cid
        assert payload["mode"] == "regular"
        assert payload["updated_by"] == a.id
        assert payload["changed"] is True
    assert by_user[a.id]["my_preference"] == "regular"
    assert by_user[b.id]["my_preference"] == "disappearing"

    ws_events.clear()
    _set(client, b, cid, False)  # still regular: event sent, but changed=False
    assert {uid for uid, _ in ws_events} == {a.id, b.id}
    assert all(p["changed"] is False and p["mode"] == "regular" for _, p in ws_events)


# ======================================================== persistence

def test_preferences_survive_restart(client, db, chat):
    a, b, cid = chat
    _set(client, a, cid, False)
    _set(client, b, cid, True)
    # "Restart": read back through a brand-new session (no cached objects).
    fresh = database.SessionLocal()
    try:
        rows = {r.user_id: r.disappearing_enabled for r in fresh.query(models.ConversationParticipant)
                .filter_by(conversation_id=cid).all()}
    finally:
        fresh.close()
    assert rows == {a.id: False, b.id: True}
    assert _get(client, a, cid)["mode"] == "regular"


def test_schema_sync_keeps_legacy_regular_chats_regular(client, db, chat):
    """Chats switched to regular before per-user preferences existed."""
    a, b, cid = chat
    db.add(models.ConversationDisappearingSetting(
        conversation_id=cid, duration_seconds=0, chat_mode="regular", updated_by=a.id))
    db.commit()
    assert _stored_prefs(db, cid) == {a.id: None, b.id: None}

    applied = sync_schema(database.engine)
    assert any("disappearing_enabled" in x for x in applied)
    assert _stored_prefs(db, cid) == {a.id: False, b.id: None}
    assert _get(client, b, cid)["mode"] == "regular"
    # idempotent
    assert not any("disappearing_enabled" in x for x in sync_schema(database.engine))


# ===================================== sending must not change preferences

@pytest.mark.parametrize("a_on, b_on", [(True, True), (True, False), (False, True), (False, False)])
def test_sending_text_image_video_keeps_preferences(client, db, chat, tmp_static, a_on, b_on):
    a, b, cid = chat
    _set(client, a, cid, a_on)
    _set(client, b, cid, b_on)
    before = _stored_prefs(db, cid)
    mode_before = _get(client, a, cid)["mode"]

    _send_text(client, a, cid, "hello")
    client.login(b)
    jpg = b"\xff\xd8\xff" + b"0" * 64
    assert client.post(f"/api/chat/conversations/{cid}/media",
                       files={"file": ("p.jpg", io.BytesIO(jpg), "image/jpeg")}).status_code == 201
    client.login(a)
    assert client.post(f"/api/chat/conversations/{cid}/media",
                       files={"file": ("v.mp4", io.BytesIO(tiny_video()), "video/mp4")}).status_code == 201

    assert _stored_prefs(db, cid) == before
    assert _get(client, a, cid)["mode"] == mode_before


# ==================================== switching never deletes old messages

def test_switching_modes_never_deletes_messages(client, db, chat):
    a, b, cid = chat
    first = _send_text(client, a, cid, "sent while disappearing, before switching")
    _set(client, a, cid, False)                      # -> regular
    regular_msg = _send_text(client, b, cid, "sent in regular mode")
    _set(client, a, cid, True)                       # -> disappearing again
    db.expire_all()
    # switching itself removed nothing
    assert db.query(models.Message).filter(models.Message.id.in_([first, regular_msg])).count() == 2

    new_msg = _send_text(client, a, cid, "sent after re-enabling")
    client.login(a)
    left = client.post(f"/api/chat/conversations/{cid}/leave")
    assert left.status_code == 200 and left.json()["messages_cleared"] is True
    db.expire_all()
    kept = {m.id for m in db.query(models.Message).filter_by(conversation_id=cid).all()}
    assert first in kept and regular_msg in kept     # old messages survive
    assert new_msg not in kept                       # disappearing-era message cleared


def test_leave_in_regular_mode_keeps_everything(client, db, chat):
    a, b, cid = chat
    _set(client, b, cid, False)
    mid = _send_text(client, a, cid, "keep")
    client.login(a)
    r = client.post(f"/api/chat/conversations/{cid}/leave")
    assert r.json()["messages_cleared"] is False and r.json()["mode"] == "regular"
    assert db.query(models.Message).filter_by(id=mid).count() == 1


def test_mode_validation_and_access(client, make_user, chat):
    a, _b, cid = chat
    client.login(a)
    assert client.put(f"/api/chat/conversations/{cid}/mode", json={"mode": "bogus"}).status_code == 422
    assert client.put(f"/api/chat/conversations/{cid}/mode", json={}).status_code == 422
    client.login(make_user("dm_outsider"))
    assert client.put(f"/api/chat/conversations/{cid}/mode", json={"mode": "regular"}).status_code == 403
    client.login(None)
    assert client.get(f"/api/chat/conversations/{cid}/mode").status_code == 401


# ================================================ Profile name mandatory

def _update(client, user, body):
    client.login(user)
    return client.put(f"/api/users/{user.id}", json=body)


@pytest.mark.parametrize("bad", [None, "", "   ", "\t\n "], ids=["null", "empty", "spaces", "whitespace"])
def test_profile_update_rejects_blank_name(client, db, make_user, bad):
    user = make_user("named_user")
    user.full_name = "Original Name"
    db.commit()
    r = _update(client, user, {"full_name": bad})
    assert r.status_code == 400, r.text
    assert r.json()["message"] == "Name is required"
    db.expire_all()
    assert db.get(models.User, user.id).full_name == "Original Name"


def test_profile_creation_requires_name(client, db, make_user):
    user = make_user("fresh_user")          # account with no name yet
    r = _update(client, user, {"bio": "hi"})
    assert r.status_code == 400 and r.json()["message"] == "Name is required"
    r = _update(client, user, {"full_name": "   Asha Rao  ", "bio": "hi"})
    assert r.status_code == 200, r.text
    assert r.json()["full_name"] == "Asha Rao"


def test_profile_update_without_name_keeps_existing_name(client, db, make_user):
    user = make_user("has_name")
    user.full_name = "Ravi"
    db.commit()
    r = _update(client, user, {"bio": "new bio"})
    assert r.status_code == 200, r.text
    assert r.json()["full_name"] == "Ravi" and r.json()["bio"] == "new bio"


def test_profile_name_too_long_rejected(client, make_user):
    user = make_user("long_name")
    assert _update(client, user, {"full_name": "x" * 101}).status_code == 400
    assert _update(client, user, {"full_name": "x" * 100}).status_code == 200

# ================================================================ Group chats

@pytest.fixture()
def group(client, make_user):
    a, b, c = make_user("grp_admin"), make_user("grp_b"), make_user("grp_c")
    client.login(a)
    r = client.post("/api/chat/conversations", json={"participant_ids": [b.id, c.id], "title": "Team"})
    assert r.status_code == 201, r.text
    return a, b, c, r.json()["id"]


def _member_ids(db, cid):
    db.expire_all()
    return {r.user_id for r in db.query(models.ConversationParticipant).filter_by(conversation_id=cid).all()}


def test_group_mode_is_always_regular(client, db, group, ws_events):
    a, b, c, cid = group
    body = _get(client, a, cid)
    assert body["mode"] == "regular" and body["is_group"] is True
    assert body["my_preference"] == "regular" and body["disappearing_enabled"] is False
    # turning it on is accepted but changes nothing and notifies nobody
    r = _set(client, b, cid, True)
    assert r["mode"] == "regular" and r["is_group"] is True
    assert _stored_prefs(db, cid) == {a.id: None, b.id: None, c.id: None}
    assert ws_events == []
    assert _get(client, c, cid)["mode"] == "regular"


def test_group_leave_only_removes_membership_and_keeps_messages(client, db, group, monkeypatch):
    a, b, c, cid = group
    from app.routers import chat_group_routes
    events = []

    async def fake_send_to_users(ids, payload):
        events.append((sorted(ids), payload))
    monkeypatch.setattr(chat_group_routes.manager, "send_to_users", fake_send_to_users)

    m1 = _send_text(client, a, cid, "hello team")
    before = {m.id for m in db.query(models.Message).filter_by(conversation_id=cid).all()}
    assert m1 in before

    client.login(b)
    r = client.post(f"/api/chat/conversations/{cid}/leave")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["left_group"] is True and body["mode"] == "regular"
    assert body["deleted_count"] == 0 and body["messages_cleared"] is False
    assert body["remaining_members"] == 2

    assert _member_ids(db, cid) == {a.id, c.id}
    assert {m.id for m in db.query(models.Message).filter_by(conversation_id=cid).all()} == before
    # remaining members still read the full history; the leaver can't
    client.login(c)
    assert client.get(f"/api/chat/conversations/{cid}/messages").status_code == 200
    client.login(b)
    assert client.get(f"/api/chat/conversations/{cid}/messages").status_code == 403
    # remaining members are told who left
    assert events and events[-1][0] == sorted([a.id, c.id])
    assert events[-1][1]["change"] == "member_left" and events[-1][1]["user_id"] == b.id


def test_group_last_admin_leaving_hands_off_admin(client, db, group):
    a, b, c, cid = group
    client.login(a)
    assert client.post(f"/api/chat/conversations/{cid}/leave").json()["left_group"] is True
    db.expire_all()
    roles = {r.user_id: r.role for r in db.query(models.ConversationParticipant).filter_by(conversation_id=cid)}
    assert set(roles) == {b.id, c.id}
    assert "admin" in {str(getattr(v, "value", v)) for v in roles.values()}


def test_group_messages_survive_everyone_leaving(client, db, group):
    a, b, c, cid = group
    _send_text(client, a, cid, "keep me")
    for user in (b, c, a):
        client.login(user)
        assert client.post(f"/api/chat/conversations/{cid}/leave").status_code == 200
    db.expire_all()
    assert db.get(models.Conversation, cid) is not None
    assert db.query(models.Message).filter_by(conversation_id=cid).count() >= 1


def test_group_leave_requires_membership(client, make_user, group):
    *_, cid = group
    client.login(make_user("grp_outsider"))
    assert client.post(f"/api/chat/conversations/{cid}/leave").status_code == 403
    client.login(None)
    assert client.post(f"/api/chat/conversations/{cid}/leave").status_code == 401

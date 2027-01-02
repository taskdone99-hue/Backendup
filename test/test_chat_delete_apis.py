"""Delete for me / for everyone, bulk message delete and bulk conversation delete."""
import io
import json
import zipfile

import pytest
from PIL import Image
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app import models
from app.routers import chat_routes

BULK = "/api/chat/messages/bulk-delete"
BULK_CHATS = "/api/chat/conversations/bulk-delete"


@pytest.fixture()
def events(monkeypatch):
    """Every chat socket event as (user_id, payload)."""
    sent = []

    async def capture(user_id, payload):
        sent.append((user_id, payload))
    monkeypatch.setattr(chat_routes.manager, "send_to_user", capture)
    return sent


def _got(events, kind):
    return {uid: p for uid, p in events if p["type"] == kind}


@pytest.fixture()
def dm(client, make_user, follow):
    a, b = make_user("del_a"), make_user("del_b")
    follow(a, b); follow(b, a)
    return a, b, _chat(client, a, b)


@pytest.fixture()
def group(client, make_user, follow):
    a, b, c = make_user("grp_a"), make_user("grp_b"), make_user("grp_c")
    for x in (a, b, c):
        for y in (a, b, c):
            if x is not y:
                follow(x, y)
    return a, b, c, _chat(client, a, b, c, title="G")


def _chat(client, me, *others, title=None):
    client.login(me)
    body = {"participant_ids": [o.id for o in others]}
    if title:
        body |= {"is_group": True, "title": title}
    r = client.post("/api/chat/conversations", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _send(client, user, cid, text, **extra):
    client.login(user)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text, **extra})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _messages(client, user, cid):
    client.login(user)
    body = client.get(f"/api/chat/conversations/{cid}/messages").json()
    assert body["total"] == len(body["items"])
    return {m["id"]: m for m in body["items"]}


def _inbox(client, user, cid):
    client.login(user)
    return next((i for i in client.get("/api/chat/conversations").json()["items"] if i["id"] == cid), None)


def _statuses(body, key="message_id"):
    return {r[key]: r["status"] for r in body["results"]}


# ---------------------------------------------------------------- one message

def test_delete_for_me_hides_it_from_me_only(client, group, events):
    a, b, c, cid = group
    first, second = _send(client, a, cid, "one"), _send(client, a, cid, "two")
    events.clear()

    client.login(b)                                     # not the sender: allowed for me
    r = client.delete(f"/api/chat/messages/{second}?scope=me")
    assert r.status_code == 200 and r.json() == {"message": "Message deleted for you"}
    assert events == [(b.id, {"type": "messages_deleted_for_me", "conversation_id": cid, "message_ids": [second]})]

    assert second not in _messages(client, b, cid) and first in _messages(client, b, cid)
    for other in (a, c):
        assert _messages(client, other, cid)[second]["content"] == "two"
        assert _inbox(client, other, cid)["last_message"]["id"] == second
    assert _inbox(client, b, cid)["last_message"]["id"] == first
    assert _inbox(client, b, cid)["unread_count"] == 1 and _inbox(client, c, cid)["unread_count"] == 2

    client.login(b)                                     # again: same answer, no second event
    events.clear()
    assert client.delete(f"/api/chat/messages/{second}?scope=me").status_code == 200
    assert events == []


def test_deleting_the_only_message_for_me_keeps_the_chat(client, dm):
    a, b, cid = dm
    ids = list(_messages(client, a, cid)) + [_send(client, b, cid, "hi")]
    client.login(a)
    assert client.post(BULK, json={"chat_id": cid, "message_ids": ids, "scope": "me"}).json()["success"] is True
    item = _inbox(client, a, cid)
    assert item["last_message"] is None and item["unread_count"] == 0
    new = _send(client, b, cid, "new one")
    assert list(_messages(client, a, cid)) == [new] and _inbox(client, a, cid)["last_message"]["id"] == new


def test_message_deleted_for_me_is_gone_from_every_screen_of_mine(client, dm, db):
    a, b, cid = dm
    mid = _send(client, b, cid, "see https://example.com")
    photo = models.Message(conversation_id=cid, sender_id=b.id, media_url="/static/x.jpg", media_type="image",
                           message_type="image")
    place = models.Message(conversation_id=cid, sender_id=b.id, message_type="location",
                           attachment={"kind": "location", "latitude": 1, "longitude": 2})
    db.add_all([photo, place]); db.commit()
    gone = [mid, photo.id, place.id]
    client.login(a)
    for m in gone:
        assert client.post(f"/api/chat/messages/{m}/favorite").status_code == 200
        assert client.post(f"/api/chat/conversations/{cid}/messages/{m}/pin").status_code == 200

    base = f"/api/chat/conversations/{cid}"

    def totals():
        export = client.get(client.post(f"{base}/export", json={}).json()["download_url"])
        exported = json.loads(zipfile.ZipFile(io.BytesIO(export.content)).read("messages.json"))["messages"]
        details = client.get(f"{base}?include_shared_media=true").json()
        return {
            "links": client.get(f"{base}/messages?filter=links").json()["total"],
            "media": client.get(f"{base}/media").json()["total"],
            "attachments": client.get(f"{base}/attachments").json()["total"],
            "pins": len(client.get(f"{base}/pinned-messages").json()["items"]),
            "stars": client.get("/api/chat/favorites").json()["total"],
            "export": len([m for m in exported if m["id"] in gone]),
            "details": (details["shared_media_count"], details["shared_links_count"], len(details["shared_media"])),
        }
    full = {"links": 1, "media": 1, "attachments": 1, "pins": 3, "stars": 3, "export": 3, "details": (1, 1, 1)}
    assert totals() == full

    assert client.post(BULK, json={"chat_id": cid, "message_ids": gone, "scope": "me"}).json()["deleted_count"] == 3
    assert totals() == {"links": 0, "media": 0, "attachments": 0, "pins": 0, "stars": 0, "export": 0,
                        "details": (0, 0, 0)}
    for method, path, body in [
        ("POST", f"/api/chat/messages/{mid}/react", {"emoji": "x"}),
        ("POST", f"/api/chat/messages/{mid}/favorite", None),
        ("POST", f"/api/chat/messages/{mid}/forward", {"target_chat_ids": [cid]}),
        ("GET", f"/api/chat/messages/{mid}/info", None),
        ("POST", f"/api/chat/messages/{photo.id}/replay", None),
        ("GET", f"/api/chat/messages/{place.id}/poll", None),
        ("POST", f"{base}/messages/{mid}/pin", None),
    ]:
        assert client.request(method, path, json=body).status_code == 404, path

    client.login(b)                                     # nothing changed for the other person
    assert totals() == full | {"stars": 0}


def test_edits_and_quotes_do_not_bring_it_back(client, dm, events):
    a, b, cid = dm
    mid = _send(client, a, cid, "secret")
    client.login(b)
    client.delete(f"/api/chat/messages/{mid}?scope=me")
    events.clear()

    client.login(a)
    assert client.put(f"/api/chat/messages/{mid}", json={"content": "secret 2"}).status_code == 200
    assert _got(events, "message_edited") == {}
    reply = _send(client, a, cid, "reply", reply_to_message_id=mid)
    assert _got(events, "message")[b.id]["message"]["reply_to"] is None
    assert _messages(client, b, cid)[reply]["reply_to"] is None
    assert _messages(client, a, cid)[reply]["reply_to"]["content"] == "secret 2"


def test_delete_for_everyone(client, group, events):
    a, b, c, cid = group
    mid = _send(client, a, cid, "oops")
    events.clear()
    client.login(b)
    r = client.delete(f"/api/chat/messages/{mid}?scope=everyone")
    assert r.status_code == 403 and r.json() == {"message": "You can only delete your own messages"}
    assert events == []

    client.login(a)
    assert client.delete(f"/api/chat/messages/{mid}?scope=everyone").json() == {"message": "Message deleted"}
    event = {"type": "message_deleted", "conversation_id": cid, "message_id": mid}
    assert _got(events, "message_deleted") == {a.id: event, b.id: event, c.id: event}
    for user in (a, b, c):
        m = _messages(client, user, cid)[mid]
        assert m["is_deleted"] is True and m["content"] == "This message was deleted"

    client.login(b)                                     # the placeholder can be removed for me
    assert client.delete(f"/api/chat/messages/{mid}?scope=me").status_code == 200
    assert mid not in _messages(client, b, cid) and mid in _messages(client, c, cid)


def test_single_delete_permissions(client, group, make_user, db):
    a, b, c, cid = group
    mid = _send(client, b, cid, "hello")
    url = f"/api/chat/messages/{mid}"
    client.login(make_user("del_outsider"))
    for scope in ("me", "everyone"):
        assert client.delete(f"{url}?scope={scope}").status_code == 403
    client.login(b)
    assert client.post(f"/api/chat/conversations/{cid}/leave").status_code == 200
    for scope in ("me", "everyone"):                    # the sender left the group
        r = client.delete(f"{url}?scope={scope}")
        assert r.status_code == 403 and r.json() == {"message": "You're not a participant in this conversation"}
    client.login(a)
    assert client.delete("/api/chat/messages/999999?scope=me").status_code == 404
    assert client.delete(f"{url}?scope=nobody").status_code == 400
    client.login(None)
    assert client.delete(f"{url}?scope=me").status_code == 401
    db.expire_all()
    assert db.get(models.Message, mid).is_deleted is False and db.query(models.MessageDeletion).count() == 0


def test_double_tap_on_delete_for_me(client, dm, db, monkeypatch):
    a, b, cid = dm
    mid = _send(client, b, cid, "x")
    real, calls = chat_routes.chat_read_service.deleted_for_me_ids, []

    def lost_race(db_, user_id, ids):                   # the other tap inserts right after our look
        found = real(db_, user_id, ids)
        if not calls:
            calls.append(1)
            db_.add(models.MessageDeletion(message_id=mid, user_id=user_id)); db_.commit()
        return found
    monkeypatch.setattr(chat_routes.chat_read_service, "deleted_for_me_ids", lost_race)
    client.login(a)
    assert client.delete(f"/api/chat/messages/{mid}?scope=me").status_code == 200
    assert db.query(models.MessageDeletion).filter_by(message_id=mid, user_id=a.id).count() == 1
    with pytest.raises(IntegrityError):
        db.add(models.MessageDeletion(message_id=mid, user_id=a.id)); db.flush()
    db.rollback()


# ---------------------------------------------------------------- many messages

def test_bulk_for_me(client, group, events):
    a, b, c, cid = group
    mine, theirs, kept = _send(client, a, cid, "1"), _send(client, b, cid, "2"), _send(client, b, cid, "3")
    client.login(a)
    events.clear()
    r = client.post(BULK, json={"chat_id": cid, "message_ids": [mine, theirs, mine, 999999], "scope": "me"})
    assert r.status_code == 200
    assert r.json() == {
        "success": False, "message": "Some messages could not be deleted", "chat_id": cid, "scope": "me",
        "deleted_count": 2, "deleted_message_ids": [mine, theirs], "failed_count": 1,
        "results": [
            {"message_id": mine, "success": True, "status": "deleted", "message": "Message deleted"},
            {"message_id": theirs, "success": True, "status": "deleted", "message": "Message deleted"},
            {"message_id": 999999, "success": False, "status": "not_found",
             "message": "Message not found in this chat"},
        ],
    }
    assert [(uid, p["type"], p["message_ids"]) for uid, p in events] == \
        [(a.id, "messages_deleted_for_me", [mine, theirs])]
    assert not {mine, theirs} & set(_messages(client, a, cid)) and kept in _messages(client, a, cid)
    for other in (b, c):
        assert {mine, theirs, kept} <= set(_messages(client, other, cid))

    client.login(a)
    body = client.post(BULK, json={"chat_id": cid, "message_ids": [mine], "scope": "me"}).json()
    assert body["success"] is True and body["deleted_count"] == 0 and _statuses(body) == {mine: "already_deleted"}


def test_bulk_for_everyone_reports_each_message(client, group, events):
    a, b, c, cid = group
    elsewhere = _send(client, a, _chat(client, a, b), "other chat")
    m1, m2, gone = (_send(client, a, cid, t) for t in "123")
    client.login(a)
    client.delete(f"/api/chat/messages/{gone}")
    events.clear()
    r = client.post(BULK, json={"chat_id": cid, "scope": "everyone",
                                "message_ids": [m1, gone, elsewhere, m2, m1]})
    body = r.json()
    assert r.status_code == 200 and body["success"] is False and body["failed_count"] == 1
    assert _statuses(body) == {m1: "deleted", gone: "already_deleted",
                               elsewhere: "not_found", m2: "deleted"}
    assert body["deleted_message_ids"] == [m1, m2]
    event = {"type": "messages_bulk_deleted", "conversation_id": cid, "message_ids": [m1, m2]}
    assert _got(events, "messages_bulk_deleted") == {a.id: event, b.id: event, c.id: event}
    seen = _messages(client, c, cid)
    assert seen[m1]["is_deleted"] and seen[m2]["is_deleted"]


@pytest.mark.parametrize("already_gone", [False, True])
def test_mixed_selection_can_only_be_deleted_for_me(client, group, events, already_gone):
    a, b, c, cid = group
    mine, theirs = _send(client, a, cid, "a"), _send(client, b, cid, "b")
    if already_gone:                                                  # b's placeholder is still b's message
        client.delete(f"/api/chat/messages/{theirs}")
    events.clear()
    client.login(a)                                                   # a is the admin: no exception
    for ids in ([mine, theirs], [theirs], [theirs, 999999, mine]):
        r = client.post(BULK, json={"chat_id": cid, "scope": "everyone", "message_ids": ids})
        assert r.status_code == 403
        assert r.json() == {"message": "This selection has other people's messages. You can only delete it for yourself"}
    assert events == [] and not _messages(client, c, cid)[mine]["is_deleted"]     # all or nothing

    client.login(a)
    r = client.post(BULK, json={"chat_id": cid, "scope": "me", "message_ids": [mine, theirs]})
    assert r.status_code == 200 and r.json()["deleted_message_ids"] == [mine, theirs]
    assert not {mine, theirs} & set(_messages(client, a, cid))
    assert {mine, theirs} <= set(_messages(client, b, cid)) and {mine, theirs} <= set(_messages(client, c, cid))


def test_bulk_without_scope_answers_as_before(client, dm):
    a, b, cid = dm
    mine, theirs = _send(client, a, cid, "a"), _send(client, b, cid, "b")
    client.login(a)
    assert client.post(BULK, json={"chat_id": cid, "message_ids": [mine, theirs]}).status_code == 403
    assert client.post(BULK, json={"chat_id": cid, "message_ids": [mine, 999999]}).status_code == 404
    assert client.post(BULK, json={"chat_id": cid, "message_ids": [mine]}).json() == {
        "success": True, "message": "Messages deleted successfully", "chat_id": cid,
        "deleted_count": 1, "deleted_message_ids": [mine]}


def test_bulk_messages_bad_requests(client, dm, make_user):
    a, b, cid = dm
    mid = _send(client, a, cid, "a")
    for body in ({"chat_id": cid, "message_ids": []}, {"chat_id": cid, "message_ids": ["x"]},
                 {"chat_id": cid, "message_ids": [mid], "scope": "nobody"}, {"message_ids": [mid]},
                 {"chat_id": cid, "message_ids": list(range(1, 502))}):
        assert client.post(BULK, json=body | {"scope": body.get("scope", "me")}).status_code == 400, body
    client.login(make_user("bulk_outsider"))
    assert client.post(BULK, json={"chat_id": cid, "message_ids": [mid], "scope": "me"}).status_code == 403
    client.login(None)
    assert client.post(BULK, json={"chat_id": cid, "message_ids": [mid], "scope": "me"}).status_code == 401


# ---------------------------------------------------------------- conversations

def test_bulk_delete_conversations_for_me_only(client, make_user, follow, db):
    a, b, c, d = (make_user(f"conv_{x}") for x in "abcd")
    for x in (b, c, d):
        follow(a, x); follow(x, a)
    follow(c, d); follow(d, c)
    ab, ac, group_id, cd = _chat(client, a, b), _chat(client, a, c), _chat(client, a, b, c, title="G"), _chat(client, c, d)
    hello = {cid: _send(client, a, cid, "hello") for cid in (ab, ac, group_id)}

    client.login(a)
    r = client.post(BULK_CHATS, json={"conversation_ids": [ab, group_id, ab, cd, 999999]})
    assert r.status_code == 200
    assert r.json() == {
        "success": False, "message": "Some conversations could not be deleted",
        "deleted_count": 2, "deleted_conversation_ids": [ab, group_id], "failed_count": 2,
        "results": [
            {"conversation_id": ab, "success": True, "status": "deleted", "message": "Conversation deleted"},
            {"conversation_id": group_id, "success": True, "status": "deleted", "message": "Conversation deleted"},
            {"conversation_id": cd, "success": False, "status": "forbidden",
             "message": "You're not a participant in this conversation"},
            {"conversation_id": 999999, "success": False, "status": "not_found",
             "message": "Conversation not found"},
        ],
    }
    assert _inbox(client, a, ab) is None and _inbox(client, a, group_id) is None and _inbox(client, a, ac)
    for other, cid in ((b, ab), (b, group_id), (c, group_id)):       # they keep the chat and its history
        assert _inbox(client, other, cid) and _messages(client, other, cid)[hello[cid]]["content"] == "hello"
    assert _inbox(client, c, cd) is not None
    db.expire_all()
    assert db.query(models.ConversationParticipant).filter_by(conversation_id=group_id).count() == 3

    new = _send(client, b, ab, "are you there?")                     # a new message brings the chat back
    assert _inbox(client, a, ab)["last_message"]["id"] == new and list(_messages(client, a, ab)) == [new]


def test_bulk_delete_conversations_bad_requests(client, dm):
    a, b, cid = dm
    client.login(a)
    for ids in ([], ["x"], list(range(1, 102)), None):
        assert client.post(BULK_CHATS, json={"conversation_ids": ids}).status_code == 400
    client.login(None)
    assert client.post(BULK_CHATS, json={"conversation_ids": [cid]}).status_code == 401
    assert _inbox(client, a, cid) is not None


def test_conversation_delete_locks_the_chat_and_commits_once(client, db, dm):
    """SQLite can't run two deletes at once, so check what makes it safe on
    MySQL: the chat row is locked before anything is read, and one commit."""
    a, b, cid = dm
    _send(client, a, cid, "hello")
    seen = []

    def on_query(state):
        seen.append("lock" if getattr(state.statement, "_for_update_arg", None) is not None else "read")

    def on_commit(session):
        seen.append("commit")

    for user in (a, b):
        user_id = user.id
        seen.clear()
        event.listen(db, "do_orm_execute", on_query)
        event.listen(db, "after_commit", on_commit)
        try:
            chat_routes._delete_conversation_for(db, cid, user_id)
        finally:
            event.remove(db, "do_orm_execute", on_query)
            event.remove(db, "after_commit", on_commit)
        assert seen[0] == "lock" and seen.count("commit") == 1 and seen[-1] == "commit"
    assert db.query(models.Conversation).filter_by(id=cid).count() == 0      # both deleted it
    assert db.query(models.Message).filter_by(conversation_id=cid).count() == 0


def test_sending_into_a_chat_that_was_just_removed_is_404(client, db, dm, monkeypatch):
    a, b, cid = dm
    client.login(a)
    real_commit, failed = db.commit, []

    def commit():
        if not failed and any(isinstance(x, models.Message) for x in db.new):
            failed.append(True)          # what MySQL does: the chat is gone, the foreign key fails
            db.rollback()
            db.delete(db.get(models.Conversation, cid))
            real_commit()
            raise IntegrityError("insert", {}, Exception(1452, "foreign key"))
        real_commit()
    monkeypatch.setattr(db, "commit", commit)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "late"})
    assert failed and r.status_code == 404 and r.json() == {"message": "Conversation not found"}


# ---------------------------------------------------------------- deleting a group only hides it

def _members(db, cid):
    db.expire_all()
    return sorted((p.user_id, p.role) for p in db.query(models.ConversationParticipant).filter_by(conversation_id=cid))


def _lists(client, user, cid):
    """In which chat lists the group is, and the unread badge."""
    client.login(user)
    found = [f for f in ("all", "unread", "groups")
             if any(i["id"] == cid for i in client.get("/api/chat/conversations", params={"filter": f}).json()["items"])]
    return found, client.get("/api/chat/conversations").json()["unread_conversations_count"]


@pytest.mark.parametrize("bulk", [False, True])
def test_deleting_a_group_only_hides_it_for_me(client, group, db, events, bulk):
    a, b, c, cid = group
    old = _send(client, b, cid, "before")
    before = _members(db, cid)
    assert _lists(client, a, cid) == (["all", "unread", "groups"], 1)
    events.clear()

    client.login(a)
    for _ in range(2):                                                # again: same answer
        if bulk:
            r = client.post(BULK_CHATS, json={"conversation_ids": [cid]})
            assert r.json()["deleted_conversation_ids"] == [cid] and r.json()["success"] is True
        else:
            r = client.delete(f"/api/chat/conversations/{cid}")
            assert r.json() == {"message": "Conversation deleted"}
        assert r.status_code == 200
    assert events == []                                               # nobody is told
    assert _lists(client, a, cid) == ([], 0)
    assert _members(db, cid) == before                                # a is still a member, and its admin
    client.login(a)
    assert client.get(f"/api/chat/conversations/{cid}").json()["my_role"] == "admin"
    assert old in _messages(client, a, cid)                           # the history stays readable
    for other in (b, c):
        assert _inbox(client, other, cid) and old in _messages(client, other, cid)

    new = _send(client, b, cid, "after")                              # the next message brings it back
    assert {uid for uid, p in events if p["type"] == "message"} >= {a.id}
    item = _inbox(client, a, cid)
    assert item["last_message"]["id"] == new and item["unread_count"] == 2
    assert {old, new} <= set(_messages(client, a, cid))

    client.login(a)
    client.delete(f"/api/chat/conversations/{cid}")                   # hide it again; my own message counts too
    assert _inbox(client, a, cid) is None
    _send(client, a, cid, "mine")
    assert _inbox(client, a, cid) is not None


def test_group_stays_when_every_member_deletes_it(client, group, db):
    a, b, c, cid = group
    old = _send(client, a, cid, "hello")
    for u in (a, b, c):
        client.login(u)
        assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200
    assert len(_members(db, cid)) == 3
    assert all(_inbox(client, u, cid) is None for u in (a, b, c))
    new = _send(client, c, cid, "still here")
    assert all({old, new} <= set(_messages(client, u, cid)) and _inbox(client, u, cid) for u in (a, b, c))


def test_group_without_messages_can_be_hidden(client, group, db):
    a, b, c, cid = group
    db.query(models.MessageStatus).delete(); db.query(models.Message).filter_by(conversation_id=cid).delete(); db.commit()
    client.login(a)
    assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200
    assert _inbox(client, a, cid) is None and _inbox(client, b, cid)
    _send(client, b, cid, "first")
    assert _inbox(client, a, cid)


def test_leaving_is_only_the_leave_request(client, group, db):
    a, b, c, cid = group
    client.login(a)
    client.delete(f"/api/chat/conversations/{cid}")
    r = client.post(f"/api/chat/conversations/{cid}/leave")           # also from a hidden group
    assert r.status_code == 200 and r.json()["left_group"] is True and r.json()["remaining_members"] == 2
    assert dict(_members(db, cid)) == {b.id: "admin", c.id: "member"}
    for r in (client.delete(f"/api/chat/conversations/{cid}"), client.get(f"/api/chat/conversations/{cid}/messages")):
        assert r.status_code == 403

    client.login(b)                                                   # added again: a fresh member who sees the group
    assert client.post(f"/api/chat/conversations/{cid}/members", json={"user_ids": [a.id]}).status_code == 200
    assert _inbox(client, a, cid) is not None


def test_deleted_group_is_found_by_search(client, group):
    a, b, c, cid = group
    client.login(a)
    client.delete(f"/api/chat/conversations/{cid}")
    find = lambda q: [i["id"] for i in client.get("/api/chat/conversations", params={"q": q}).json()["items"]]
    assert find("g") == [cid] and find("grp_b") == [cid]              # by title or by member
    assert find("  ") == [] and _lists(client, a, cid) == ([], 0)     # the list itself still hides it
    client.post(f"/api/chat/conversations/{cid}/leave")
    assert find("g") == []


def test_group_media_stays_after_delete(client, group, db):
    a, b, c, cid = group
    png = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(png, "PNG")
    client.login(b)
    r = client.post(f"/api/chat/conversations/{cid}/media", files={"file": ("p.png", png.getvalue(), "image/png")})
    assert r.status_code == 201, r.text
    photo, url = r.json()["id"], r.json()["media_url"]
    client.login(a)
    client.post(BULK_CHATS, json={"conversation_ids": [cid]})
    for user in (a, b, c):
        assert _messages(client, user, cid)[photo]["media_url"] == url
        assert client.get(f"/api/chat/conversations/{cid}/media").json()["total"] == 1
    assert client.get(url).status_code == 200


@pytest.mark.parametrize("meanwhile", ["message", "leave"])
def test_group_delete_while_something_else_happens(client, group, db, meanwhile):
    """Something lands between reading the newest message and hiding the group."""
    a, b, c, cid = group
    old = _send(client, b, cid, "old")
    client.login(a)
    done = []

    def on_update(conn, cursor, statement, params, context, many):
        if not done and statement.startswith("UPDATE conversation_participants") and "list_hidden_until" in statement:
            done.append(1)
            if meanwhile == "message":
                conn.execute(models.Message.__table__.insert().values(
                    conversation_id=cid, sender_id=b.id, content="late", message_type="text"))
            else:
                conn.execute(models.ConversationParticipant.__table__.delete().where(
                    models.ConversationParticipant.conversation_id == cid,
                    models.ConversationParticipant.user_id == a.id))

    event.listen(db.get_bind(), "before_cursor_execute", on_update)
    try:
        assert client.delete(f"/api/chat/conversations/{cid}").status_code == 200
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", on_update)
    assert done
    members = [uid for uid, _ in _members(db, cid)]
    if meanwhile == "message":
        assert members == [a.id, b.id, c.id]
        assert _inbox(client, a, cid)["last_message"]["content"] == "late"   # not hidden, not lost
    else:
        assert members == [b.id, c.id] and _inbox(client, a, cid) is None    # not put back into the group
    assert old in _messages(client, b, cid)


def test_group_delete_leaves_no_orphans(client, group, dm, db):
    """Mixed bulk delete, messages from others, then leaving."""
    a, b, c, cid = group
    x, y, chat = dm
    other = _chat(client, a, b)
    sent = [_send(client, b, cid, "1"), _send(client, a, other, "2")]
    client.login(a)
    r = client.post(BULK_CHATS, json={"conversation_ids": [other, cid, chat]}).json()
    assert _statuses(r, "conversation_id") == {other: "deleted", cid: "deleted", chat: "forbidden"}
    sent += [_send(client, c, cid, "3"), _send(client, b, other, "4")]
    client.login(a)
    client.post(f"/api/chat/conversations/{cid}/leave")
    db.expire_all()
    assert db.query(models.Message).filter(models.Message.id.in_(sent)).count() == 4
    for child, column, parent in (
        (models.Message, models.Message.conversation_id, models.Conversation),
        (models.ConversationParticipant, models.ConversationParticipant.conversation_id, models.Conversation),
        (models.MessageStatus, models.MessageStatus.message_id, models.Message),
    ):
        assert db.query(child).filter(~column.in_(db.query(parent.id))).count() == 0


# ---------------------------------------------------------------- clear chat

@pytest.mark.parametrize("body", [None, {}])
def test_clear_chat_empties_every_view_of_mine_only(client, group, db, events, body):
    a, b, c, cid = group
    text = _send(client, b, cid, "see https://example.com")
    png = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(png, "PNG")
    photo = client.post(f"/api/chat/conversations/{cid}/media",
                        files={"file": ("p.png", png.getvalue(), "image/png")}).json()["id"]
    for user in (a, b):
        client.login(user)
        assert client.post(f"/api/chat/messages/{text}/favorite").status_code == 200
    for mid in (text, photo):
        assert client.post(f"/api/chat/conversations/{cid}/messages/{mid}/pin").status_code == 200

    def counts(user):
        client.login(user)
        get = lambda path: client.get(f"/api/chat{path}").json()
        detail = get(f"/conversations/{cid}?include_shared_media=true")
        return [get(f"/conversations/{cid}/messages")["total"], get(f"/conversations/{cid}/messages?filter=links")["total"],
                get(f"/conversations/{cid}/media")["total"], get(f"/conversations/{cid}/pinned-messages")["total"],
                get(f"/favorites?conversation_id={cid}")["total"], detail["shared_media_count"],
                detail["shared_links_count"]]

    before = {u.id: counts(u) for u in (a, b, c)}
    assert before[a.id] == [2, 1, 1, 2, 1, 1, 1]
    members, rows = _members(db, cid), db.query(models.Message).count()
    events.clear()
    client.login(a)
    r = client.post(f"/api/chat/conversations/{cid}/clear", json=body)
    assert r.status_code == 200 and r.json()["clear_starred"] is True and r.json()["cleared_count"] == 2
    assert {uid for uid, _ in events} == {a.id}                       # only my own devices are told

    assert counts(a) == [0] * 7
    item = _inbox(client, a, cid)                                     # the chat stays in my list
    assert item["last_message"] is None and item["unread_count"] == 0
    assert [counts(u) for u in (b, c)] == [before[b.id], before[c.id]]
    assert _members(db, cid) == members and db.query(models.Message).count() == rows

    client.login(a)                                                   # again: nothing left to clear
    assert client.post(f"/api/chat/conversations/{cid}/clear").json()["cleared_count"] == 0
    new = _send(client, b, cid, "new")
    assert list(_messages(client, a, cid)) == [new]


def test_clear_chat_options_keep_starred_and_pinned(client, group):
    a, b, c, cid = group
    star, plain = _send(client, b, cid, "star"), _send(client, b, cid, "plain")
    client.login(a)
    client.post(f"/api/chat/messages/{star}/favorite")
    for mid in (star, plain):
        client.post(f"/api/chat/conversations/{cid}/messages/{mid}/pin")
    client.post(f"/api/chat/conversations/{cid}/clear", json={"scope": "messages_and_media"})
    assert list(_messages(client, a, cid)) == [star]
    pinned = client.get(f"/api/chat/conversations/{cid}/pinned-messages").json()["items"]
    assert [p["message"]["id"] for p in pinned] == [star]


def test_clear_chat_bad_requests(client, group, make_user):
    a, b, c, cid = group
    mid = _send(client, a, cid, "keep")
    url = f"/api/chat/conversations/{cid}/clear"
    client.login(a)
    assert client.post(url, json={"scope": "everyone"}).status_code == 400
    assert client.post("/api/chat/conversations/abc/clear").status_code == 400
    client.login(c)
    client.post(f"/api/chat/conversations/{cid}/leave")
    for user in (c, make_user("outsider")):                           # left / never in the chat
        client.login(user)
        r = client.post(url)
        assert r.status_code == 403 and r.json() == {"message": "You are not a participant in this conversation"}
    client.login(a)
    assert client.post("/api/chat/conversations/999999/clear").status_code == 403
    assert mid in _messages(client, b, cid) and mid in _messages(client, a, cid)


def test_clear_chat_locks_the_chat_first(client, db, dm):
    """A message being sent at the same moment must not be hidden unseen."""
    a, b, cid = dm
    seen = []
    on_query = lambda state: seen.append(getattr(state.statement, "_for_update_arg", None) is not None)
    client.login(a)
    event.listen(db, "do_orm_execute", on_query)
    try:
        assert client.post(f"/api/chat/conversations/{cid}/clear").status_code == 200
    finally:
        event.remove(db, "do_orm_execute", on_query)
    assert seen[0] is True

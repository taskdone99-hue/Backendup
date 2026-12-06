"""Message-request flow (Conversation 13: User A id 1 -> User B id 5).

Each user calls the API with their OWN real JWT (app.auth.create_access_token
-> get_current_user), not the stubbed login, so the two sides are tested
exactly as two phones would call it.

Expected for a 1:1 request that isn't accepted yet:
  sender (A):   status pending, request_direction outgoing, is_request false,
                awaiting_acceptance true, other_participant_status pending,
                my_participant_status accepted
  receiver (B): status pending, request_direction incoming, is_request true,
                awaiting_acceptance false, other_participant_status accepted,
                my_participant_status pending
Lists: A sees it in the main list and in requests?direction=outgoing;
B sees it in requests (default direction=incoming), not the main list.
"""
import pytest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient

from app import models
from app.auth import create_access_token
from app.database import get_db
from app.main import app


@pytest.fixture()
def api(db):
    def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    client = TestClient(app)

    class Api:
        def __init__(self, user):
            self.h = {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}

        def get(self, url, **kw):
            return client.get(url, headers=self.h, **kw)

        def post(self, url, **kw):
            return client.post(url, headers=self.h, **kw)

        def delete(self, url, **kw):
            return client.delete(url, headers=self.h, **kw)

    yield Api
    app.dependency_overrides.clear()


@pytest.fixture()
def users(make_user):
    """User A = id 1, User B = id 5 (as in Conversation 13)."""
    a = make_user("user_a")
    fillers = [make_user(f"filler{i}") for i in range(3)]
    b = make_user("user_b")
    c = make_user("user_c", is_private=True)
    assert (a.id, b.id) == (1, 5)
    return a, b, c, fillers


def _row(body, cid):
    return next((i for i in body["items"] if i["id"] == cid), None)


def _request(api_user, other):
    r = api_user.post("/api/chat/conversations", json={"participant_ids": [other.id]})
    assert r.status_code == 201, r.text
    return r.json()


SENDER = dict(status="pending", request_direction="outgoing", is_request=False, awaiting_acceptance=True,
              other_participant_status="pending", my_participant_status="accepted")
RECEIVER = dict(status="pending", request_direction="incoming", is_request=True, awaiting_acceptance=False,
                other_participant_status="accepted", my_participant_status="pending")
ACCEPTED = dict(status="accepted", request_direction=None, is_request=False, awaiting_acceptance=False,
                other_participant_status="accepted", my_participant_status="accepted")


def _check(row, expected):
    assert row is not None
    assert {k: row[k] for k in expected} == expected


def _assert_pending_request(api, a, b, cid):
    A, B = api(a), api(b)
    # ---- sender
    main_a = A.get("/api/chat/conversations").json()
    _check(_row(main_a, cid), SENDER)
    assert main_a["requests_count"] == 0 and main_a["outgoing_requests_count"] == 1
    assert _row(A.get("/api/chat/conversations", params={"filter": "requests"}).json(), cid) is None
    _check(_row(A.get("/api/chat/conversations", params={"filter": "requests", "direction": "outgoing"}).json(), cid), SENDER)
    out_a = A.get("/api/chat/requests", params={"direction": "outgoing"}).json()
    _check(_row(out_a, cid), SENDER)
    assert out_a["total"] == 1 and out_a["requests_count"] == 0 and out_a["outgoing_requests_count"] == 1
    assert A.get("/api/chat/requests").json()["total"] == 0
    det_a = A.get(f"/api/chat/conversations/{cid}").json()
    assert (det_a["request_status"], det_a["request_direction"], det_a["awaiting_acceptance"], det_a["is_request"]) == \
        ("pending", "outgoing", True, False)
    # ---- receiver
    main_b = B.get("/api/chat/conversations").json()
    assert _row(main_b, cid) is None
    assert main_b["requests_count"] == 1 and main_b["outgoing_requests_count"] == 0
    _check(_row(B.get("/api/chat/conversations", params={"filter": "requests"}).json(), cid), RECEIVER)
    req_b = B.get("/api/chat/requests").json()
    _check(_row(req_b, cid), RECEIVER)
    assert req_b["total"] == 1 and req_b["requests_count"] == 1 and req_b["outgoing_requests_count"] == 0
    assert B.get("/api/chat/requests", params={"direction": "outgoing"}).json()["total"] == 0
    det_b = B.get(f"/api/chat/conversations/{cid}").json()
    assert (det_b["request_status"], det_b["request_direction"], det_b["is_request"], det_b["my_status"]) == \
        ("pending", "incoming", True, "pending")


def test_conversation_13_public_receiver_not_following(api, users):
    a, b, _, _ = users
    conv = _request(api(a), b)
    _check(conv, SENDER)  # POST response itself already shows the outgoing request
    api(a).post(f"/api/chat/conversations/{conv['id']}/messages", json={"content": "Hi B"})
    _assert_pending_request(api, a, b, conv["id"])


def test_private_receiver_gets_a_request(api, users, follow):
    a, _, c, _ = users          # c is private, doesn't follow a (a following c doesn't matter)
    follow(a, c)
    conv = _request(api(a), c)
    _assert_pending_request(api, a, c, conv["id"])


def test_receiver_who_follows_sender_is_accepted_immediately(api, users, follow):
    a, b, _, _ = users
    follow(b, a)
    cid = _request(api(a), b)["id"]
    for user in (a, b):
        body = api(user).get("/api/chat/conversations").json()
        _check(_row(body, cid), ACCEPTED)
        assert body["requests_count"] == 0 and body["outgoing_requests_count"] == 0
    assert api(b).get("/api/chat/requests").json()["total"] == 0


def test_accept_moves_both_sides_to_accepted(api, users):
    a, b, _, _ = users
    cid = _request(api(a), b)["id"]
    r = api(a).post(f"/api/chat/conversations/{cid}/accept")
    assert r.status_code == 400 and "only the other person" in r.json()["message"]
    assert api(b).post(f"/api/chat/conversations/{cid}/accept").status_code == 200
    assert api(b).post(f"/api/chat/conversations/{cid}/accept").status_code == 200  # idempotent
    for user in (a, b):
        body = api(user).get("/api/chat/conversations").json()
        _check(_row(body, cid), ACCEPTED)
        assert body["requests_count"] == 0 and body["outgoing_requests_count"] == 0
        assert api(user).get("/api/chat/requests", params={"direction": "all"}).json()["total"] == 0


def test_receiver_replying_accepts(api, users):
    a, b, _, _ = users
    cid = _request(api(a), b)["id"]
    assert api(b).post(f"/api/chat/conversations/{cid}/messages", json={"content": "hey"}).status_code == 201
    _check(_row(api(a).get("/api/chat/conversations").json(), cid), ACCEPTED)
    _check(_row(api(b).get("/api/chat/conversations").json(), cid), ACCEPTED)


def test_rejected_request(api, users, db):
    a, b, _, _ = users
    cid = _request(api(a), b)["id"]
    assert api(a).post(f"/api/chat/conversations/{cid}/decline").status_code == 400  # sender can't decline
    assert api(b).post(f"/api/chat/conversations/{cid}/decline").status_code == 200
    for user in (a, b):
        body = api(user).get("/api/chat/conversations").json()
        assert _row(body, cid) is None
        assert body["requests_count"] == 0 and body["outgoing_requests_count"] == 0
    # A can send a new request afterwards: one new chat, pending again
    new = _request(api(a), b)
    assert new["is_new_conversation"] is True   # a fresh chat (SQLite may reuse the deleted id)
    _assert_pending_request(api, a, b, new["id"])
    assert db.query(models.Conversation).filter_by(is_group=False).count() == 1


def test_no_duplicate_conversations(api, users, db, follow):
    a, b, _, _ = users
    follow(a, b)                          # story replies need A to follow B; B still doesn't follow A
    cid = _request(api(a), b)["id"]
    assert _request(api(a), b)["id"] == cid
    back = _request(api(b), a)            # B opening a chat with A finds the same one
    assert back["id"] == cid
    _check(back, RECEIVER)                # opening it doesn't accept it; replying does
    # a story reply from A to B uses the same chat too
    story = models.Story(user_id=b.id, media_url="/static/stories/s.jpg", media_type="image",
                         expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=5))
    db.add(story); db.commit()
    r = api(a).post(f"/api/stories/{story.id}/reply", json={"content": "nice story"})
    assert r.status_code in (200, 201), r.text
    assert db.query(models.Conversation).filter_by(is_group=False).count() == 1
    _assert_pending_request(api, a, b, cid)


def test_story_reply_reuses_chat_the_sender_deleted(api, users, follow, db):
    a, b, _, _ = users
    follow(b, a); follow(a, b)
    cid = _request(api(a), b)["id"]
    assert api(a).delete(f"/api/chat/conversations/{cid}").status_code == 200
    story = models.Story(user_id=b.id, media_url="/static/stories/s.jpg", media_type="image",
                         expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=5))
    db.add(story); db.commit()
    assert api(a).post(f"/api/stories/{story.id}/reply", json={"content": "hi"}).status_code in (200, 201)
    assert db.query(models.Conversation).filter_by(is_group=False).count() == 1


def test_groups_have_no_request_state(api, users, follow):
    a, b, c, f = users
    gid = api(a).post("/api/chat/conversations", json={"participant_ids": [b.id, f[0].id], "title": "G"}).json()["id"]
    row = _row(api(a).get("/api/chat/conversations").json(), gid)
    assert (row["status"], row["request_direction"], row["awaiting_acceptance"], row["is_request"]) == \
        ("accepted", None, False, False)


def test_tokens_are_required(api, users):   # api: wires the test DB
    client = TestClient(app)
    assert client.get("/api/chat/requests").status_code in (401, 403)
    assert client.get("/api/chat/requests", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/chat/requests", params={"direction": "sideways"},
                      headers={"Authorization": f"Bearer {create_access_token({'sub': '1'})}"}).status_code == 400


# ---------------------------------------------------------------- staging data: conversations 12 and 13

def _old_style_broken_chat(db, keep_user, removed_user, keep_status="accepted"):
    """What the old 'delete chat' left behind: a 1:1 chat with one row, the
    removed person still named by their messages."""
    conv = models.Conversation(is_group=False)
    db.add(conv); db.flush()
    db.add(models.ConversationParticipant(conversation_id=conv.id, user_id=keep_user.id,
                                          status=getattr(models.ParticipantStatus, keep_status)))
    db.add(models.Message(conversation_id=conv.id, sender_id=removed_user.id, content="old chat"))
    db.commit()
    return conv.id


def _old_style_request(db, sender, receiver):
    """A request chat as the old code stored it (sender accepted, receiver pending)."""
    conv = models.Conversation(is_group=False)
    db.add(conv); db.flush()
    db.add(models.ConversationParticipant(conversation_id=conv.id, user_id=sender.id, status=models.ParticipantStatus.accepted))
    db.add(models.ConversationParticipant(conversation_id=conv.id, user_id=receiver.id, status=models.ParticipantStatus.pending))
    db.add(models.Message(conversation_id=conv.id, sender_id=sender.id, content="Hi B"))
    db.commit()
    return conv.id


def _same_lists(api_user, direction):
    via_filter = api_user.get("/api/chat/conversations", params={"filter": "requests", "direction": direction}).json()
    via_requests = api_user.get("/api/chat/requests", params={"direction": direction}).json()
    assert [i["id"] for i in via_filter["items"]] == [i["id"] for i in via_requests["items"]]
    for key in ("total", "requests_count", "outgoing_requests_count", "unread_conversations_count"):
        assert via_filter[key] == via_requests[key], key
    return via_requests


def test_staging_conversations_12_and_13_public_to_public(api, users, db):
    a, b, _, _ = users                               # both public, no follows
    c12 = _old_style_broken_chat(db, keep_user=a, removed_user=b)
    c13 = _old_style_request(db, a, b)
    A, B = api(a), api(b)

    main_a = A.get("/api/chat/conversations").json()
    ids_a = [i["id"] for i in main_a["items"]]
    assert c12 not in ids_a                          # invalid duplicate hidden
    _check(_row(main_a, c13), SENDER)                # A: outgoing, not incoming
    assert main_a["total"] == 1 and main_a["requests_count"] == 0 and main_a["outgoing_requests_count"] == 1

    out_a = _same_lists(A, "outgoing")
    assert [i["id"] for i in out_a["items"]] == [c13]
    assert _same_lists(A, "incoming")["items"] == []

    in_b = _same_lists(B, "incoming")
    assert [i["id"] for i in in_b["items"]] == [c13]  # B sees the incoming request
    _check(in_b["items"][0], RECEIVER)
    assert in_b["requests_count"] == 1 and in_b["outgoing_requests_count"] == 0
    assert _same_lists(B, "outgoing")["items"] == []
    for d in ("all",):
        _same_lists(A, d); _same_lists(B, d)

    # starting the chat again reuses 13, not 12, and creates nothing new
    assert _request(api(a), b)["id"] == c13
    assert db.query(models.Conversation).count() == 2


def test_reusing_broken_chat_where_the_receivers_row_was_removed(api, users, db):
    """Old chat: A was the RECEIVER (pending) and B's row was removed. A now
    sends B a request: A must be the sender (outgoing), B must see it."""
    a, b, _, _ = users
    cid = _old_style_broken_chat(db, keep_user=a, removed_user=b, keep_status="pending")
    conv = _request(api(a), b)
    assert conv["id"] == cid                          # reused, no duplicate
    _check(conv, SENDER)
    _assert_pending_request(api, a, b, cid)
    msgs = api(b).get(f"/api/chat/conversations/{cid}/messages").json()
    assert (msgs["items"] if isinstance(msgs, dict) else msgs) == []   # B doesn't get the old history


def test_reusing_broken_chat_where_the_senders_row_was_removed(api, users, db):
    """Old chat: only B is left (A's row removed). A sends B a request."""
    a, b, _, _ = users
    cid = _old_style_broken_chat(db, keep_user=b, removed_user=a, keep_status="accepted")
    db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=b.id).update(
        {"status": models.ParticipantStatus.pending})
    db.commit()
    conv = _request(api(a), b)
    assert conv["id"] == cid
    _check(conv, SENDER)
    _assert_pending_request(api, a, b, cid)


def test_reusing_broken_chat_when_receiver_follows_sender_is_accepted(api, users, db, follow):
    a, b, _, _ = users
    follow(b, a)
    cid = _old_style_broken_chat(db, keep_user=a, removed_user=b, keep_status="pending")
    _check(_request(api(a), b), ACCEPTED)
    _check(_row(api(b).get("/api/chat/conversations").json(), cid), ACCEPTED)


def test_broken_chat_without_a_working_chat_is_still_shown(api, users, db):
    """Only superseded broken chats are hidden; a lone broken chat still
    shows who it was with (other_participant_left)."""
    a, b, _, _ = users
    cid = _old_style_broken_chat(db, keep_user=a, removed_user=b)
    row = _row(api(a).get("/api/chat/conversations").json(), cid)
    assert row["other_participant"]["id"] == b.id and row["other_participant_left"] is True


def test_requests_endpoint_matches_filter_with_many_chats(api, users, db, follow):
    a, b, c, f = users
    follow(f[1], a)
    _request(api(a), b)                         # outgoing (pending)
    _request(api(c), a)                         # incoming for a
    _request(api(f[0]), a)                      # incoming for a
    acc = _request(api(a), f[1])["id"]          # accepted (f1 follows a)
    deleted = _request(api(f[2]), a)["id"]      # incoming, then a deletes it
    api(a).delete(f"/api/chat/conversations/{deleted}")
    A = api(a)
    inc = _same_lists(A, "incoming")
    assert len(inc["items"]) == 2 and inc["requests_count"] == 2 and deleted not in [i["id"] for i in inc["items"]]
    out = _same_lists(A, "outgoing")
    assert len(out["items"]) == 1 and out["outgoing_requests_count"] == 1
    assert len(_same_lists(A, "all")["items"]) == 3
    main = A.get("/api/chat/conversations").json()
    assert acc in [i["id"] for i in main["items"]]
    assert main["requests_count"] == 2 and main["outgoing_requests_count"] == 1


def test_streak_dashboard_reports_who_follows_you(api, users, follow, db):
    """GET /api/chat/streaks: is_followed_by was never filled (always false)."""
    from app.services import chat_streak_service as streaks
    a, b, c, f = users
    follow(a, b); follow(b, a); follow(a, c)            # b follows a back, c doesn't
    today = streaks.streak_day()
    for other in (b, c):
        cid = _request(api(a), other)["id"]
        lo, hi = sorted((a.id, other.id))
        row = db.query(models.ChatStreak).filter_by(conversation_id=cid).first() or models.ChatStreak(
            conversation_id=cid, user_low_id=lo, user_high_id=hi)
        row.current_count, row.longest_count, row.last_streak_day = 3, 3, today
        row.user_low_last_shot_day = row.user_high_last_shot_day = today
        db.add(row)
    db.commit()
    body = api(a).get("/api/chat/streaks").json()
    flags = {s["user"]["id"]: (s["user"]["is_following"], s["user"]["is_followed_by"]) for s in body["streaks"]}
    assert flags == {b.id: (True, True), c.id: (True, False)}
    board = {e["user"]["id"]: e["user"]["is_followed_by"] for e in body["leaderboard"] if not e["is_me"]}
    assert board[b.id] is True and board[c.id] is False

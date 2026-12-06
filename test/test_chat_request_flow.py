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

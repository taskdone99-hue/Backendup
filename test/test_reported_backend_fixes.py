"""Regression tests for: message-request gating, hashtag search, reel retry."""

import asyncio

import pytest

from app import models
from app.routers import chat_routes, story_routes
from app.services.hashtag_service import register_hashtags, sync_post_hashtags


def _ids(resp):
    return [c["id"] for c in resp.json()["items"]]


# --------------------------------------------------------------------------
# 1. Message requests
# --------------------------------------------------------------------------

def _start_chat(client, sender, recipient, text="hi"):
    client.login(sender)
    conv = client.post("/api/chat/conversations", json={"participant_ids": [recipient.id]})
    assert conv.status_code == 201, conv.text
    cid = conv.json()["id"]
    sent = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})
    assert sent.status_code == 201, sent.text
    return cid


def test_dm_between_private_non_followers_stays_pending_until_accepted(client, make_user):
    u1 = make_user(is_private=True)
    u3 = make_user(is_private=True)
    cid = _start_chat(client, u1, u3)

    client.login(u3)
    assert cid in _ids(client.get("/api/chat/requests"))
    assert cid not in _ids(client.get("/api/chat/conversations"))

    client.login(u1)  # sender still sees their own thread
    assert cid in _ids(client.get("/api/chat/conversations"))

    client.login(u3)
    assert client.post(f"/api/chat/conversations/{cid}/accept").status_code == 200
    assert cid in _ids(client.get("/api/chat/conversations"))
    assert cid not in _ids(client.get("/api/chat/requests"))


def test_story_dm_thread_is_a_pending_request_for_non_follower(db, make_user):
    a, b = make_user(), make_user()
    conv = story_routes._get_or_create_direct_conversation(db, a.id, b.id)
    status = {p.user_id: p.status for p in conv.participants}
    assert status[a.id] == models.ParticipantStatus.accepted
    assert status[b.id] == models.ParticipantStatus.pending


def test_story_dm_thread_is_accepted_when_recipient_follows_sender(db, make_user, follow):
    a, b = make_user(), make_user()
    follow(b, a)
    conv = story_routes._get_or_create_direct_conversation(db, a.id, b.id)
    assert all(p.status == models.ParticipantStatus.accepted for p in conv.participants)


def test_system_message_sent_as_recipient_does_not_accept_request(db, client, make_user):
    u1, u3 = make_user(), make_user()
    cid = _start_chat(client, u1, u3)

    greeting = models.Message(conversation_id=cid, sender_id=u3.id, content="auto", is_auto_message=True)
    asyncio.run(chat_routes._create_and_dispatch_message(
        db, cid, greeting, u3, "auto", mark_sender_read=False, accept_pending=False,
    ))
    row = db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=u3.id).one()
    assert row.status == models.ParticipantStatus.pending

    # a real reply from the recipient still accepts the request
    client.login(u3)
    assert client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "yo"}).status_code == 201
    db.refresh(row)
    assert row.status == models.ParticipantStatus.accepted


# --------------------------------------------------------------------------
# 2. Hashtag search
# --------------------------------------------------------------------------

def _search(client, q):
    r = client.get("/api/hashtags/search", params={"q": q})
    assert r.status_code == 200, r.text
    return [h["name"] for h in r.json()]


def test_register_hashtags_normalizes_and_dedupes(db):
    names = register_hashtags(db, ["#Music", "music", " Dance ", "bad tag", ""], "new #Rock post")
    db.commit()
    assert names == ["music", "dance", "rock"]
    assert db.query(models.Hashtag).count() == 3


def test_search_matches_case_hash_and_partial(client, db, make_user, make_post):
    user = make_user()
    sync_post_hashtags(db, make_post(user), "#Music #musical #AmusementPark #dance")
    db.commit()
    for q in ("music", "MUSIC", "#music", "#Mus", "sic"):
        found = _search(client, q)
        assert "music" in found, q
    assert _search(client, "music")[:2] == ["music", "musical"]  # prefix matches first
    assert "dance" not in _search(client, "music")


def test_search_treats_percent_and_underscore_literally(client, db, make_user, make_post):
    sync_post_hashtags(db, make_post(make_user()), "#music")
    db.commit()
    assert _search(client, "%") == []
    assert _search(client, "m_sic") == []
    assert _search(client, "#") == []


def test_published_reel_hashtags_become_searchable(client, db, make_user, tmp_path, monkeypatch):
    from app.services import media_service
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels" / "x.mp4").write_bytes(b"video")     # complete needs the uploaded file to exist
    owner = make_user()
    client.login(owner)
    r = client.post("/api/reels/initiate", data={"hashtags": '["#Music", "Dance"]'})
    assert r.status_code == 201, r.text
    uid = r.json()["reel_uid"]

    assert _search(client, "music") == []  # nothing public before publish

    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    reel.video_url = "/static/reels/x.mp4"
    db.commit()
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    assert client.post(f"/api/reels/{uid}/publish").status_code == 200

    assert _search(client, "music") == ["music"]
    assert _search(client, "#DAN") == ["dance"]


# --------------------------------------------------------------------------
# 3. Reel retry
# --------------------------------------------------------------------------

def _reel(make_reel, owner, status, uid):
    return make_reel(owner, video_uid=uid, upload_status=status, upload_progress=40)


def test_retry_failed_reel_resets_to_pending(client, make_user, make_reel):
    owner = make_user()
    _reel(make_reel, owner, "FAILED", "uid-failed")
    client.login(owner)
    r = client.post("/api/reels/uid-failed/retry")
    assert r.status_code == 200, r.text
    assert r.json()["upload_status"] == "PENDING"
    assert r.json()["upload_progress"] == 0


def test_retry_accepts_lowercase_failed(client, make_user, make_reel):
    owner = make_user()
    _reel(make_reel, owner, "failed", "uid-lower")
    client.login(owner)
    assert client.post("/api/reels/uid-lower/retry").status_code == 200


@pytest.mark.parametrize("status", ["PUBLISHED", "READY", "PENDING", "UPLOADING", "PROCESSING"])
def test_retry_rejects_non_failed_reels_with_409(client, db, make_user, make_reel, status):
    owner = make_user()
    reel = _reel(make_reel, owner, status, f"uid-{status}")
    client.login(owner)
    r = client.post(f"/api/reels/uid-{status}/retry")
    assert r.status_code == 409, r.text
    db.refresh(reel)
    assert reel.upload_status == status and reel.upload_progress == 40  # untouched


def test_second_retry_is_a_conflict(client, make_user, make_reel):
    owner = make_user()
    _reel(make_reel, owner, "FAILED", "uid-dup")
    client.login(owner)
    assert client.post("/api/reels/uid-dup/retry").status_code == 200
    assert client.post("/api/reels/uid-dup/retry").status_code == 409


def test_retry_by_non_owner_is_forbidden_and_changes_nothing(client, db, make_user, make_reel):
    owner, other = make_user(), make_user()
    reel = _reel(make_reel, owner, "FAILED", "uid-own")
    client.login(other)
    assert client.post("/api/reels/uid-own/retry").status_code == 403
    db.refresh(reel)
    assert reel.upload_status == "FAILED"


def test_retry_unknown_reel_is_404(client, make_user):
    client.login(make_user())
    assert client.post("/api/reels/nope/retry").status_code == 404


# --------------------------------------------------------------------------
# Blocked accounts list + chat mode
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/api/privacy/blocked", "/api/users/blocked"])
def test_blocked_users_list_returns_user_details(client, make_user, path):
    me, target = make_user("me_blocker"), make_user("blocked_one")
    client.login(me)
    assert client.post(f"/api/privacy/block/{target.id}").status_code == 200
    r = client.get(path)
    assert r.status_code == 200, r.text
    item = r.json()["items"][0]
    assert r.json()["total"] == 1
    assert {"id", "username", "full_name", "avatar_url"} <= set(item)
    assert item["id"] == target.id and item["username"] == "blocked_one"


def test_chat_mode_get_put(client, make_user):
    a, b = make_user(), make_user()
    client.login(a)
    cid = client.post("/api/chat/conversations", json={"participant_ids": [b.id]}).json()["id"]
    assert client.get(f"/api/chat/conversations/{cid}/mode").json()["mode"] == "disappearing"
    assert client.put(f"/api/chat/conversations/{cid}/mode", json={"mode": "regular"}).status_code == 200
    assert client.get(f"/api/chat/conversations/{cid}/mode").json()["mode"] == "regular"
    assert client.put(f"/api/chat/conversations/{cid}/mode", json={"mode": "bogus"}).status_code == 422
    client.login(make_user())
    assert client.get(f"/api/chat/conversations/{cid}/mode").status_code == 403


def test_register_hashtags_tolerates_odd_input(db):
    assert register_hashtags(db, "#Solo", None) == ["solo"]
    assert register_hashtags(db, None, None) == []
    assert register_hashtags(db, [None, 5, {"a": 1}, "ok"], "") == ["5", "ok"]


# --------------------------------------------------------------------------
# Reel list endpoints must not 500 on legacy / unpublished rows
# --------------------------------------------------------------------------

def test_reel_with_null_hashtags_does_not_break_feed_or_profile(client, db, make_user, make_reel):
    owner = make_user()
    reel = make_reel(owner)
    reel.hashtags = None
    db.commit()
    assert client.get("/api/reels/feed").status_code == 200
    r = client.get(f"/api/users/{owner.id}/reels")
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["hashtags"] == []


def test_profile_reels_skip_unpublished_uploads_without_video(client, db, make_user, make_reel):
    owner = make_user()
    good = make_reel(owner)
    pending = make_reel(owner, upload_status="PENDING")
    pending.video_url = None
    db.commit()
    r = client.get(f"/api/users/{owner.id}/reels")
    assert r.status_code == 200, r.text
    uids = [i["reel_uid"] for i in r.json()["items"]]   # this list has no numeric reel id
    assert good.video_uid in uids and pending.video_uid not in uids

"""Comment-to-DM: permissions on every sub-route, pagination, empty data,
duplicate/conflict handling and lifecycle transitions."""
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func

from app import models
from app.services import comment_automation_service as svc

from test_comment_dm_automation import BASE, full_payload, setup  # noqa: F401


def _create(client, **kw):
    r = client.post(BASE, json=full_payload(**kw))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize("method,suffix,body", [
    ("get", "", None), ("patch", "", {"name": "x"}), ("put", "", {"name": "x"}),
    ("delete", "", None), ("post", "/activate", None), ("post", "/pause", None),
    ("get", "/preview", None), ("post", "/test", {"comment_text": "link"}),
    ("get", "/logs", None),
])
def test_other_user_and_anonymous_are_blocked_on_every_route(client, setup, method, suffix, body):
    owner, fan, _ = setup
    client.login(owner)
    aid = _create(client)["id"]

    client.login(fan)
    r = getattr(client, method)(f"{BASE}/{aid}{suffix}", **({"json": body} if body else {}))
    assert r.status_code == 404, (method, suffix, r.text)

    client.login(None)
    r = getattr(client, method)(f"{BASE}/{aid}{suffix}", **({"json": body} if body else {}))
    assert r.status_code == 401, (method, suffix, r.text)


def test_missing_automation_is_404(client, setup):
    owner, _, _ = setup
    client.login(owner)
    for path in ("", "/preview", "/logs"):
        assert client.get(f"{BASE}/99999{path}").status_code == 404
    assert client.post(f"{BASE}/99999/pause").status_code == 404


def test_list_empty_and_pagination(client, setup):
    owner, _, _ = setup
    client.login(owner)
    empty = client.get(BASE).json()
    assert empty == {"total": 0, "limit": 20, "offset": 0, "items": []}

    ids = [_create(client, keywords=[f"kw{i}"])["id"] for i in range(5)]
    p1 = client.get(BASE, params={"limit": 2, "offset": 0}).json()
    p2 = client.get(BASE, params={"limit": 2, "offset": 2}).json()
    p3 = client.get(BASE, params={"limit": 2, "offset": 4}).json()
    beyond = client.get(BASE, params={"limit": 2, "offset": 10}).json()
    assert p1["total"] == p2["total"] == p3["total"] == beyond["total"] == 5
    got = [i["id"] for i in p1["items"] + p2["items"] + p3["items"]]
    assert got == sorted(ids, reverse=True) and len(set(got)) == 5
    assert beyond["items"] == []


@pytest.mark.parametrize("params", [
    {"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "bogus"},
    {"content_type": "story"},
])
def test_list_rejects_bad_query_params(client, setup, params):
    owner, _, _ = setup
    client.login(owner)
    assert client.get(BASE, params=params).status_code == 400
    # an id that names no post, or a post id for a reel, is a 422
    for bad in ({"content_id": 0}, {"content_type": "post", "content_id": 0}, {"content_type": "reel", "content_id": 5}):
        assert client.get(BASE, params=bad).status_code == 422


def test_list_filters_by_status_and_scope(client, setup):
    owner, _, reel = setup
    client.login(owner)
    scoped = _create(client, keywords=["a1"], content_type="reel", content_id=reel.video_uid, activate=True)
    _create(client, keywords=["b1"])
    assert client.get(BASE, params={"status": "active"}).json()["total"] == 1
    r = client.get(BASE, params={"content_type": "reel", "content_id": reel.video_uid}).json()
    assert [i["id"] for i in r["items"]] == [scoped["id"]]


def test_pause_and_reactivate_lifecycle_and_idempotency(client, setup):
    owner, _, _ = setup
    client.login(owner)
    a = _create(client, activate=True)
    assert a["status"] == "active"
    assert client.post(f"{BASE}/{a['id']}/activate").json()["status"] == "active"  # idempotent
    assert client.post(f"{BASE}/{a['id']}/pause").json()["status"] == "paused"
    assert client.post(f"{BASE}/{a['id']}/pause").json()["status"] == "paused"     # idempotent
    assert client.post(f"{BASE}/{a['id']}/activate").json()["status"] == "active"


def test_reactivating_paused_conflicting_automation_is_409(client, setup):
    owner, _, _ = setup
    client.login(owner)
    first = _create(client, keywords=["promo"], activate=True)
    client.post(f"{BASE}/{first['id']}/pause")
    second = _create(client, keywords=["promo"], activate=True)   # takes the keyword while first is paused
    assert second["status"] == "active"
    r = client.post(f"{BASE}/{first['id']}/activate")
    assert r.status_code == 409 and "PROMO" in r.json()["message"]


def test_duplicate_keywords_inside_one_request_are_collapsed(client, setup):
    owner, _, _ = setup
    client.login(owner)
    a = _create(client, keywords=["Link", "LINK", " link "])
    assert a["keywords"] == ["LINK"]


def test_logs_empty_pagination_filters_and_bad_params(client, setup):
    owner, _, _ = setup
    client.login(owner)
    aid = _create(client)["id"]
    assert client.get(f"{BASE}/{aid}/logs").json()["total"] == 0
    for i in range(3):
        client.post(f"{BASE}/{aid}/test", json={"comment_text": "link" if i else "nope"})
    all_ = client.get(f"{BASE}/{aid}/logs").json()
    assert all_["total"] == 3
    page = client.get(f"{BASE}/{aid}/logs", params={"limit": 2, "offset": 2}).json()
    assert len(page["items"]) == 1 and page["total"] == 3
    assert client.get(f"{BASE}/{aid}/logs", params={"include_tests": False}).json()["total"] == 0
    assert client.get(f"{BASE}/{aid}/logs", params={"status": "dry_run"}).json()["total"] == 3
    assert client.get(f"{BASE}/{aid}/logs", params={"status": "failed"}).json()["total"] == 0
    assert client.get(f"{BASE}/{aid}/logs", params={"limit": 0}).status_code == 400
    assert client.get(f"{BASE}/{aid}/logs", params={"status": "bogus"}).status_code == 400


def test_test_endpoint_validates_body(client, setup):
    owner, _, _ = setup
    client.login(owner)
    aid = _create(client)["id"]
    assert client.post(f"{BASE}/{aid}/test", json={}).status_code == 400
    assert client.post(f"{BASE}/{aid}/test", json={"comment_text": ""}).status_code == 400


def test_put_behaves_like_patch_and_empty_patch_is_safe(client, setup):
    owner, _, _ = setup
    client.login(owner)
    a = _create(client)
    assert client.put(f"{BASE}/{a['id']}", json={"name": "Renamed"}).json()["name"] == "Renamed"
    r = client.patch(f"{BASE}/{a['id']}", json={})
    assert r.status_code == 200 and r.json()["name"] == "Renamed"


def test_delete_twice_and_other_users_unaffected(client, setup):
    owner, fan, _ = setup
    client.login(owner)
    a = _create(client)
    client.login(fan)
    mine = _create(client, keywords=["link"])      # same keyword, different owner: allowed
    client.login(owner)
    assert client.delete(f"{BASE}/{a['id']}").status_code == 200
    assert client.delete(f"{BASE}/{a['id']}").status_code == 404
    client.login(fan)
    assert client.get(f"{BASE}/{mine['id']}").status_code == 200


# ---------------------------------------------------------------- regressions (QA 2026-12-12)

def _mysql_like_keyword_collation(db):
    """Make uq_cdm_keyword behave like MySQL's utf8mb4_0900_ai_ci (accent- and
    case-insensitive), which SQLite doesn't do by default: CAFÉ == CAFE."""
    import unicodedata
    from sqlalchemy import text

    def fold(s):
        return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()

    raw = db.connection().connection.dbapi_connection
    raw.create_collation("AI_CI", lambda a, b: (fold(a) > fold(b)) - (fold(a) < fold(b)))
    db.execute(text("CREATE UNIQUE INDEX uq_cdm_keyword_ai_ci ON comment_dm_automation_keywords "
                    "(automation_id, keyword COLLATE AI_CI)"))
    db.commit()


def test_update_with_collation_duplicate_keywords_is_409_not_500(client, setup, db):
    owner, _, _ = setup
    client.login(owner)
    a = _create(client)
    _mysql_like_keyword_collation(db)
    for method in ("patch", "put"):
        r = getattr(client, method)(f"{BASE}/{a['id']}", json={"keywords": ["CAFÉ", "CAFE"]})
        assert r.status_code == 409, (method, r.status_code, r.text)
    # Nothing half-applied: the original keywords survive the failed update.
    assert client.get(f"{BASE}/{a['id']}").json()["keywords"] == ["LINK", "GUIDE"]
    # Create already mapped the same clash to 409; keep both paths consistent.
    assert client.post(BASE, json=full_payload(keywords=["CAFÉ", "CAFE"])).status_code == 409


def test_dry_runs_never_collide_on_event_key(client, setup, monkeypatch):
    """The dry-run event_key used timestamp + id(dict); a repeated clock
    reading plus CPython reusing the freed dict's id() hit
    uq_cdm_execution_event and returned 500."""
    from datetime import datetime, timezone
    from app.services import comment_automation_service as svc

    owner, _, _ = setup
    client.login(owner)
    aid = _create(client)["id"]
    frozen = datetime(2026, 12, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(svc, "_now", lambda: frozen)
    # Deterministically reproduce CPython handing the next preview dict the
    # freed one's address (module global shadows the builtin id()).
    monkeypatch.setattr(svc, "id", lambda _obj: 140000000000000, raising=False)
    for _ in range(5):
        r = client.post(f"{BASE}/{aid}/test", json={"comment_text": "send the link"})
        assert r.status_code == 200, r.text
    assert client.get(f"{BASE}/{aid}/logs", params={"status": "dry_run"}).json()["total"] == 5


# ---------------------------------------------------------------- 30 Dec: duplicates, the creator's own inbox, long-video reply threads

def _live(client, owner, **overrides):
    client.login(owner)
    r = client.post(BASE, json=full_payload(activate=True, **overrides))
    assert r.status_code == 201, r.text
    return r.json()


def _comment(client, who, reel, text="link please"):
    client.login(who)
    r = client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": text})
    assert r.status_code == 201, r.text
    return r.json()


def _runs(db):
    db.expire_all()
    return db.query(models.CommentDMAutomationExecution).order_by(models.CommentDMAutomationExecution.id).all()


@pytest.mark.parametrize("minutes_old, expected", [(0, ("skipped", "already_sent_to_user")), (10, ("completed", None))])
def test_a_dm_being_sent_right_now_counts_but_a_crashed_one_does_not(client, db, setup, minutes_old, expected):
    owner, fan, reel = setup
    a = _live(client, owner)
    now = db.query(func.now()).scalar()
    db.add(models.CommentDMAutomationExecution(
        automation_id=a["id"], event_key="other-worker", commenter_id=fan.id, status="processing",
        created_at=now - timedelta(minutes=minutes_old)))
    db.commit()
    _comment(client, fan, reel)
    last = _runs(db)[-1]
    assert (last.status, last.skip_reason) == expected
    assert db.query(models.Message).filter_by(sender_id=owner.id, is_auto_message=False).count() == (expected[0] == "completed")


def test_two_taps_at_the_same_moment_send_the_link_once(client, db, setup, monkeypatch):
    owner, fan, reel = setup
    _live(client, owner)
    _comment(client, fan, reel)
    run = _runs(db)[0]
    option = db.query(models.ChatMessageOption).filter_by(message_id=run.dm_message_id).one()
    # The other worker claims the hook after this request has read the row.
    real, run_id = svc._now, run.id

    def claimed_by_the_other_worker():
        db.query(models.CommentDMAutomationExecution).filter_by(id=run_id).update(
            {"hook_sent_at": real()}, synchronize_session=False)
        return real()

    monkeypatch.setattr(svc, "_now", claimed_by_the_other_worker)
    client.login(fan)
    r = client.post(f"/api/chat/messages/{run.dm_message_id}/option", json={"option_id": option.id})
    assert r.status_code == 200, r.text
    assert db.query(models.Message).filter_by(content=full_payload()["hook_message"]).count() == 0


def test_automatic_dms_leave_the_creators_request_and_unread_question_alone(client, db, setup):
    owner, fan, reel = setup
    _live(client, owner)
    client.login(fan)
    cid = client.post("/api/chat/conversations", json={"participant_ids": [owner.id]}).json()["id"]
    client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "Do you ship to Pune?"})
    _comment(client, fan, reel)
    run = _runs(db)[0]
    assert (run.status, run.conversation_id) == ("completed", cid)
    option = db.query(models.ChatMessageOption).filter_by(message_id=run.dm_message_id).one()
    client.post(f"/api/chat/messages/{run.dm_message_id}/option", json={"option_id": option.id})

    db.expire_all()
    mine = db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=owner.id).one()
    question = db.query(models.Message).filter_by(content="Do you ship to Pune?").one()
    assert mine.status == models.ParticipantStatus.pending          # still a request
    assert (mine.last_read_message_id or 0) < question.id           # still unread
    client.login(owner)
    assert cid in [c["id"] for c in client.get("/api/chat/requests").json()["items"]]


def test_automatic_dm_does_not_leave_an_unread_badge_on_a_new_chat(client, db, setup):
    owner, fan, reel = setup
    _live(client, owner)
    _comment(client, fan, reel)
    client.login(owner)
    chats = client.get("/api/chat/conversations").json()["items"]
    assert [(c["id"], c["unread_count"]) for c in chats] == [(_runs(db)[0].conversation_id, 0)]


def test_long_video_auto_reply_is_in_the_comments_thread_like_on_reels(client, db, setup):
    owner, fan, _ = setup
    video = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="t", video_url="/static/v.mp4", file_size=1)
    db.add(video)
    db.commit()
    _live(client, owner, content_type="video", content_id=video.video_uid)
    client.login(fan)
    path = f"/api/videos/uid/{video.video_uid}/comments"
    c = client.post(path, json={"content": "guide please"}).json()
    listed = client.get(path).json()["items"]
    assert [(i["id"], i["replies_count"]) for i in listed] == [(c["id"], 1)]
    replies = client.get(f"{path}/{c['id']}/replies").json()["items"]
    assert [i["content"] for i in replies] == [f"@{fan.username} Check your DMs!"]


def test_an_individual_comment_is_not_a_share_target(client, db, setup, make_user):
    """There is no share-a-comment API: both send routes refuse it, nothing is sent."""
    owner, fan, reel = setup
    c = _comment(client, fan, reel, "nice")
    cid = client.post("/api/chat/conversations", json={"participant_ids": [owner.id]}).json()["id"]
    before = db.query(models.Message).count()
    target = {"target_type": "comment", "target_id": c["id"]}
    assert client.post("/api/share/internal", json={**target, "recipient_ids": [owner.id]}).status_code == 422
    assert client.post(f"/api/chat/conversations/{cid}/messages", json=target).status_code == 422
    assert db.query(models.Message).count() == before

"""Unified chat-screen APIs: conversation list (filters/search/pagination/
unread), group details + management, participant details, daily shot
streaks + leaderboard, and query-count (N+1) guards."""
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app import database, models
from app.routers import chat_routes
from app.services import chat_streak_service as streaks
from app.ws_manager import manager


# ---------------------------------------------------------------- helpers

@contextmanager
def count_queries():
    counter = {"n": 0}

    def _before(*_args, **_kwargs):
        counter["n"] += 1

    event.listen(database.engine, "before_cursor_execute", _before)
    try:
        yield counter
    finally:
        event.remove(database.engine, "before_cursor_execute", _before)


def _dm(client, me, other):
    client.login(me)
    r = client.post("/api/chat/conversations", json={"participant_ids": [other.id]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _group(client, me, others, title="Team", description=None):
    client.login(me)
    body = {"participant_ids": [o.id for o in others], "title": title}
    if description is not None:
        body["description"] = description
    r = client.post("/api/chat/conversations", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _send(client, user, cid, text):
    client.login(user)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})
    assert r.status_code == 201, r.text
    return r.json()


def _list(client, user, **params):
    client.login(user)
    r = client.get("/api/chat/conversations", params=params)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture()
def fake_media_upload(monkeypatch):
    """Skip disk writes for chat media; content-type decides the kind."""
    def _fake(file, subfolder, **kwargs):
        ct = (file.content_type or "").lower()
        if ct.startswith("video/"):
            return f"/static/{subfolder}/x.mp4", "video"
        if ct.startswith("audio/"):
            return f"/static/{subfolder}/x.m4a", "audio"
        if ct.startswith("image/"):
            return f"/static/{subfolder}/x.jpg", "image"
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Unsupported file type")

    monkeypatch.setattr(chat_routes, "save_upload_file", _fake)
    from app.routers import chat_group_routes
    monkeypatch.setattr(chat_group_routes, "save_upload_file", _fake)


def _send_shot(client, user, cid, ctype="image/jpeg"):
    client.login(user)
    return client.post(
        f"/api/chat/conversations/{cid}/media",
        files={"file": ("shot.bin", b"data", ctype)},
    )


# ======================================================= API 1: list

def test_unified_list_returns_direct_and_group_with_last_message_and_unread(client, make_user, follow):
    a, b, c = make_user("alice"), make_user("bob"), make_user("carol")
    follow(b, a); follow(c, a)  # so DMs from alice aren't requests
    dm = _dm(client, a, b)
    grp = _group(client, a, [b, c], title="Weekend")
    _send(client, b, dm, "hey alice")
    _send(client, b, dm, "you there?")
    _send(client, c, grp, "group hello")

    body = _list(client, a)
    by_id = {i["id"]: i for i in body["items"]}
    assert set(by_id) == {dm, grp}
    assert body["page"] is None and body["has_more"] is False  # legacy: no params, no paging

    d = by_id[dm]
    assert d["conversation_type"] == "direct"
    assert d["other_participant"]["username"] == "bob"
    assert d["display_name"] == "bob"
    assert d["unread_count"] == 3  # bob's auto-intro DM + 2 messages (unchanged semantics)
    assert d["last_message"]["content"] == "you there?"
    assert d["member_count"] == 2
    assert d["my_role"] is None

    g = by_id[grp]
    assert g["conversation_type"] == "group"
    assert g["display_name"] == "Weekend"
    assert g["member_count"] == 3
    assert g["my_role"] == "admin"
    assert g["unread_count"] == 1
    assert {p["username"]: p["role"] for p in g["participants"]} == {
        "alice": "admin", "bob": "member", "carol": "member"
    }
    # most recently active first
    assert body["items"][0]["id"] == grp
    assert body["unread_conversations_count"] == 2
    assert body["requests_count"] == 0

    # reading clears the unread count
    client.login(a)
    client.post(f"/api/chat/conversations/{dm}/read")
    assert {i["id"]: i["unread_count"] for i in _list(client, a)["items"]}[dm] == 0


def test_filters_all_unread_requests_direct_groups(client, make_user, follow):
    a, b, c, stranger = make_user("a1"), make_user("b1"), make_user("c1"), make_user("str1")
    follow(b, a)
    follow(a, b)
    dm = _dm(client, a, b)
    grp = _group(client, a, [b, c])
    req = _dm(client, stranger, a)  # alice doesn't follow stranger -> request for alice
    _send(client, b, dm, "unread for alice")

    ids = lambda **p: [i["id"] for i in _list(client, a, **p)["items"]]  # noqa: E731
    assert set(ids()) == {dm, grp}
    assert set(ids(filter="all")) == {dm, grp}
    assert ids(filter="unread") == [dm]
    assert ids(filter="requests") == [req]
    assert ids(filter="direct") == [dm]
    assert ids(filter="groups") == [grp]
    req_item = _list(client, a, filter="requests")["items"][0]
    assert req_item["is_request"] is True and req_item["status"] == "pending"
    assert _list(client, a)["requests_count"] == 1

    client.login(a)
    assert client.get("/api/chat/conversations", params={"filter": "bogus"}).status_code == 400  # app maps validation errors to 400


def test_search_matches_username_full_name_and_group_title(client, make_user, db, follow):
    a, b, c = make_user("searcher"), make_user("zebra_k"), make_user("lion")
    c.full_name = "Mufasa King"; db.commit()
    for u in (b, c):
        follow(u, a)
    dm_b = _dm(client, a, b)
    dm_c = _dm(client, a, c)
    grp = _group(client, a, [b, c], title="Safari Plans")

    ids = lambda q: {i["id"] for i in _list(client, a, q=q)["items"]}  # noqa: E731
    assert ids("zebra") == {dm_b, grp}  # zebra is also in the group
    assert ids("mufasa") == {dm_c, grp}
    assert ids("safari") == {grp}
    assert ids("searcher") == set()  # never matches yourself
    assert ids("100%") == set()  # LIKE wildcards are escaped


def test_pagination_is_done_in_sql_with_totals(client, make_user, follow):
    me = make_user("pager")
    cids = []
    for i in range(5):
        u = make_user(f"p{i}")
        follow(u, me)
        cid = _dm(client, me, u)
        _send(client, u, cid, f"m{i}")
        cids.append(cid)
    newest_first = list(reversed(cids))

    p1 = _list(client, me, page=1, limit=2)
    p2 = _list(client, me, page=2, limit=2)
    p3 = _list(client, me, page=3, limit=2)
    assert [i["id"] for i in p1["items"] + p2["items"] + p3["items"]] == newest_first
    assert p1["total"] == 5 and p1["has_more"] is True and p3["has_more"] is False
    assert p1["page"] == 1 and p1["limit"] == 2
    assert _list(client, me, page=1)["limit"] == 20


def test_list_query_count_is_constant(client, make_user, follow):
    """No N+1: building 3 or 12 rows issues the same number of queries."""
    me = make_user("nplus")

    def add_chats(n, start):
        for i in range(n):
            u = make_user(f"n{start + i}")
            follow(u, me)
            cid = _dm(client, me, u)
            _send(client, u, cid, "hi")
            _send(client, me, cid, "hello")

    add_chats(3, 0)
    client.login(me)
    _ = me.username  # load the fixture user outside the measured window
    with count_queries() as small:
        assert len(client.get("/api/chat/conversations").json()["items"]) == 3
    add_chats(9, 100)
    g = _group(client, me, [make_user("g1"), make_user("g2")])
    _send(client, me, g, "group")
    client.login(me)
    _ = me.username
    with count_queries() as large:
        assert len(client.get("/api/chat/conversations").json()["items"]) == 13
    assert large["n"] == small["n"], (small["n"], large["n"])
    assert large["n"] <= 15


def test_online_status_respects_activity_privacy(client, make_user, db, follow, monkeypatch):
    a, b = make_user("viewer_on"), make_user("hidden_on")
    follow(b, a)
    cid = _dm(client, a, b)
    monkeypatch.setattr(manager, "is_online", lambda uid: True)
    other = lambda: _list(client, a)["items"][0]["other_participant"]  # noqa: E731
    assert other()["is_online"] is True
    db.add(models.UserPrivacySettings(user_id=b.id, show_activity_status=False))
    db.commit()
    assert other()["is_online"] is False
    assert cid


def test_active_story_flag_follows_story_visibility(client, make_user, db, follow):
    a, pub, priv = make_user("st_viewer"), make_user("st_public"), make_user("st_private", is_private=True)
    follow(pub, a); follow(priv, a)
    _dm(client, a, pub)
    _dm(client, a, priv)
    soon = datetime.now(timezone.utc) + timedelta(hours=5)
    db.add_all([
        models.Story(user_id=pub.id, media_url="/s.jpg", expires_at=soon),
        models.Story(user_id=priv.id, media_url="/s.jpg", expires_at=soon),
    ])
    db.commit()
    flags = {i["other_participant"]["username"]: i["other_participant"]["has_active_story"]
             for i in _list(client, a)["items"]}
    # public account: visible; private account alice doesn't follow: hidden
    assert flags == {"st_public": True, "st_private": False}


# ======================================================= API 2: details

def test_group_details_members_roles_and_counts(client, make_user, fake_media_upload):
    a, b, c, outsider = make_user("ga"), make_user("gb"), make_user("gc"), make_user("gout")
    grp = _group(client, a, [b, c], title="Climbers", description="Sunday sessions")
    _send(client, b, grp, "see https://example.com/route")
    assert _send_shot(client, c, grp).status_code == 201

    client.login(b)
    r = client.get(f"/api/chat/conversations/{grp}", params={"include_shared_media": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["title"] == "Climbers" and d["description"] == "Sunday sessions"
    assert d["member_count"] == 3 and d["members_total"] == 3
    assert d["my_role"] == "member" and d["can_manage"] is False
    assert d["admin_ids"] == [a.id]
    assert d["created_by"]["id"] == a.id
    assert d["members"][0]["id"] == a.id and d["members"][0]["role"] == "admin"  # admins first
    assert [m["is_me"] for m in d["members"]].count(True) == 1
    assert d["shared_links_count"] == 1 and d["shared_media_count"] == 1
    assert len(d["shared_media"]) == 1

    paged = client.get(f"/api/chat/conversations/{grp}",
                       params={"members_limit": 2, "members_page": 2}).json()
    assert len(paged["members"]) == 1 and paged["members_has_more"] is False
    assert client.get(f"/api/chat/conversations/{grp}",
                      params={"include_members": False}).json()["members"] is None

    client.login(outsider)
    assert client.get(f"/api/chat/conversations/{grp}").status_code == 403
    assert client.get("/api/chat/conversations/999999").status_code == 404


def test_group_details_query_count_does_not_grow_with_members(client, make_user):
    a = make_user("qa")
    small = _group(client, a, [make_user("q1"), make_user("q2")])
    big = _group(client, a, [make_user(f"qq{i}") for i in range(20)])
    client.login(a)
    _ = a.username
    with count_queries() as c_small:
        client.get(f"/api/chat/conversations/{small}")
    _ = a.username
    with count_queries() as c_big:
        client.get(f"/api/chat/conversations/{big}")
    assert c_small["n"] == c_big["n"]


# ======================================================= group management

def test_group_management_permissions(client, make_user, fake_media_upload):
    a, b, c, d = make_user("adm"), make_user("mem"), make_user("mem2"), make_user("newbie")
    grp = _group(client, a, [b, c])

    # members can't manage
    client.login(b)
    assert client.patch(f"/api/chat/conversations/{grp}", json={"title": "x"}).status_code == 403
    assert client.post(f"/api/chat/conversations/{grp}/members", json={"user_ids": [d.id]}).status_code == 403
    assert client.put(f"/api/chat/conversations/{grp}/members/{b.id}/role",
                      json={"role": "admin"}).status_code == 403  # can't promote self
    assert client.delete(f"/api/chat/conversations/{grp}/members/{c.id}").status_code == 403

    # admin can
    client.login(a)
    r = client.patch(f"/api/chat/conversations/{grp}", json={"title": "Renamed", "description": "New desc"})
    assert r.status_code == 200 and r.json()["conversation"]["title"] == "Renamed"
    assert r.json()["conversation"]["description"] == "New desc"
    assert client.patch(f"/api/chat/conversations/{grp}", json={}).status_code == 400
    assert client.patch(f"/api/chat/conversations/{grp}", json={"title": "  "}).status_code == 400

    r = client.post(f"/api/chat/conversations/{grp}/avatar", files={"file": ("a.jpg", b"x", "image/jpeg")})
    assert r.status_code == 200 and r.json()["conversation"]["avatar_url"].endswith(".jpg")
    r = client.patch(f"/api/chat/conversations/{grp}", json={"remove_avatar": True})
    assert r.json()["conversation"]["avatar_url"] is None

    r = client.post(f"/api/chat/conversations/{grp}/members", json={"user_ids": [d.id, b.id]})
    assert r.status_code == 200 and r.json()["conversation"]["member_count"] == 4
    assert client.post(f"/api/chat/conversations/{grp}/members",
                       json={"user_ids": [424242]}).status_code == 404

    r = client.put(f"/api/chat/conversations/{grp}/members/{b.id}/role", json={"role": "admin"})
    assert r.status_code == 200 and sorted(r.json()["conversation"]["admin_ids"]) == sorted([a.id, b.id])
    assert client.put(f"/api/chat/conversations/{grp}/members/{a.id}/role",
                      json={"role": "member"}).status_code == 403  # own role
    assert client.put(f"/api/chat/conversations/{grp}/members/{b.id}/role",
                      json={"role": "owner"}).status_code == 400
    r = client.put(f"/api/chat/conversations/{grp}/members/{b.id}/role", json={"role": "member"})
    assert r.json()["conversation"]["admin_ids"] == [a.id]

    r = client.delete(f"/api/chat/conversations/{grp}/members/{d.id}")
    assert r.status_code == 200 and r.json()["conversation"]["member_count"] == 3
    assert client.delete(f"/api/chat/conversations/{grp}/members/{a.id}").status_code == 400

    # removed member loses access
    client.login(d)
    assert client.get(f"/api/chat/conversations/{grp}").status_code == 403


def test_group_endpoints_reject_direct_chats_and_blocked_users(client, make_user, db, follow):
    a, b, c = make_user("dd_a"), make_user("dd_b"), make_user("dd_c")
    follow(b, a)
    dm = _dm(client, a, b)
    client.login(a)
    assert client.patch(f"/api/chat/conversations/{dm}", json={"title": "x"}).status_code == 400
    grp = _group(client, a, [b, make_user("dd_d")])
    db.add(models.UserBlock(blocker_id=c.id, blocked_id=a.id)); db.commit()
    client.login(a)
    assert client.post(f"/api/chat/conversations/{grp}/members", json={"user_ids": [c.id]}).status_code == 403


def test_last_admin_leaving_hands_over_admin(client, make_user):
    a, b, c = make_user("la"), make_user("lb"), make_user("lc")
    grp = _group(client, a, [b, c])
    client.login(a)
    assert client.delete(f"/api/chat/conversations/{grp}").status_code == 200  # existing leave endpoint
    client.login(b)
    d = client.get(f"/api/chat/conversations/{grp}").json()
    assert d["member_count"] == 2 and len(d["admin_ids"]) == 1 and d["admin_ids"][0] in (b.id, c.id)


def test_legacy_group_without_roles_gets_an_implicit_admin(client, make_user, db):
    a, b, c = make_user("old_a"), make_user("old_b"), make_user("old_c")
    conv = models.Conversation(is_group=True, title="Legacy")
    db.add(conv); db.flush()
    for u in (a, b, c):
        db.add(models.ConversationParticipant(conversation_id=conv.id, user_id=u.id, role=None))
    db.commit()
    client.login(b)
    d = client.get(f"/api/chat/conversations/{conv.id}").json()
    assert d["admin_ids"] == [a.id] and d["my_role"] == "member"
    client.login(a)
    r = client.put(f"/api/chat/conversations/{conv.id}/members/{b.id}/role", json={"role": "admin"})
    assert r.status_code == 200
    roles = {p.user_id: p.role for p in db.query(models.ConversationParticipant).filter_by(conversation_id=conv.id)}
    assert roles[a.id] == "admin" and roles[b.id] == "admin"


# ======================================================= API 3: participant

def test_participant_details_counts_relationship_and_privacy(client, make_user, db, follow, make_post):
    a, b, outsider = make_user("pd_a"), make_user("pd_b"), make_user("pd_out")
    b.bio = "hello there"; b.last_seen_at = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc); db.commit()
    follow(b, a); follow(a, b); follow(outsider, b)
    make_post(b); make_post(b)
    cid = _dm(client, a, b)
    _send(client, b, cid, "link https://x.test")

    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/participants/{b.id}/details")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["username"] == "pd_b" and d["bio"] == "hello there"
    assert d["posts_count"] == 2 and d["followers_count"] == 2 and d["following_count"] == 1
    assert d["is_following"] is True and d["is_followed_by"] is True
    assert d["activity_status_visible"] is True and d["last_seen_at"].startswith("2026-12-01")
    assert d["shared_links_count"] == 1
    for private_field in ("email", "phone_number", "date_of_birth", "hashed_password"):
        assert private_field not in d

    # target hides activity -> no last seen / online
    db.add(models.UserPrivacySettings(user_id=b.id, show_activity_status=False)); db.commit()
    d = client.get(f"/api/chat/conversations/{cid}/participants/{b.id}/details").json()
    assert d["last_seen_at"] is None and d["is_online"] is False and d["activity_status_visible"] is False

    # reciprocal: viewer hiding their own also hides others'
    db.query(models.UserPrivacySettings).filter_by(user_id=b.id).update({"show_activity_status": True})
    db.add(models.UserPrivacySettings(user_id=a.id, show_activity_status=False)); db.commit()
    assert client.get(f"/api/chat/conversations/{cid}/participants/{b.id}/details").json()["last_seen_at"] is None

    # not a member of this conversation
    assert client.get(f"/api/chat/conversations/{cid}/participants/{outsider.id}/details").status_code == 404
    client.login(outsider)
    assert client.get(f"/api/chat/conversations/{cid}/participants/{b.id}/details").status_code == 403


def test_participant_details_blocked_returns_basics_only(client, make_user, db, follow):
    a, b = make_user("bl_a"), make_user("bl_b")
    b.bio = "secret bio"; db.commit()
    follow(b, a)
    cid = _dm(client, a, b)
    db.add(models.UserBlock(blocker_id=b.id, blocked_id=a.id)); db.commit()
    client.login(a)
    d = client.get(f"/api/chat/conversations/{cid}/participants/{b.id}/details").json()
    assert d["is_blocked"] is True and d["bio"] is None and d["followers_count"] == 0


def test_messages_links_filter(client, make_user, follow):
    a, b = make_user("lk_a"), make_user("lk_b")
    follow(b, a)
    cid = _dm(client, a, b)
    _send(client, a, cid, "plain")
    _send(client, a, cid, "go to https://example.org")
    client.login(a)
    r = client.get(f"/api/chat/conversations/{cid}/messages", params={"filter": "links"}).json()
    assert [m["content"] for m in r["items"]] == ["go to https://example.org"] and r["total"] == 1
    # unchanged default
    assert client.get(f"/api/chat/conversations/{cid}/messages").json()["total"] >= 3


# ======================================================= API 4: streaks

D0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _row(db, cid):
    db.expire_all()
    return db.query(models.ChatStreak).filter_by(conversation_id=cid).one()


def test_streak_requires_mutual_exchange_and_counts_once_per_day(client, make_user, db, follow):
    a, b = make_user("s_a"), make_user("s_b")
    follow(b, a)
    cid = _dm(client, a, b)

    assert streaks.record_shot(db, cid, a.id, at=D0) is True
    assert _row(db, cid).current_count == 0  # only one side
    assert streaks.record_shot(db, cid, a.id, at=D0 + timedelta(hours=1)) is False  # duplicate
    assert streaks.record_shot(db, cid, b.id, at=D0 + timedelta(hours=2)) is True
    assert _row(db, cid).current_count == 1
    assert streaks.record_shot(db, cid, b.id, at=D0 + timedelta(hours=3)) is False
    assert _row(db, cid).current_count == 1

    # next day: both again -> 2
    d1 = D0 + timedelta(days=1)
    streaks.record_shot(db, cid, b.id, at=d1)
    streaks.record_shot(db, cid, a.id, at=d1)
    row = _row(db, cid)
    assert row.current_count == 2 and row.longest_count == 2
    assert row.started_on == D0.date()  # a continuing streak keeps its start day

    st = streaks.state_for(row, a.id, today=d1.date())
    assert st.is_active and st.completed_today and st.days == 2 and st.expires_at is None
    st = streaks.state_for(row, a.id, today=(d1 + timedelta(days=1)).date())
    assert st.is_active and not st.completed_today and st.expires_at is not None  # at risk
    st = streaks.state_for(row, a.id, today=(d1 + timedelta(days=2)).date())
    assert not st.is_active and st.days == 0  # missed a full day


def test_missed_day_breaks_and_restarts_at_one(client, make_user, db, follow):
    a, b = make_user("m_a"), make_user("m_b")
    follow(b, a)
    cid = _dm(client, a, b)
    for day in (0, 1):
        streaks.record_shot(db, cid, a.id, at=D0 + timedelta(days=day))
        streaks.record_shot(db, cid, b.id, at=D0 + timedelta(days=day))
    assert _row(db, cid).current_count == 2
    # day 2: only a sends -> not mutual; day 3 both -> streak restarts
    streaks.record_shot(db, cid, a.id, at=D0 + timedelta(days=2))
    streaks.record_shot(db, cid, a.id, at=D0 + timedelta(days=3))
    streaks.record_shot(db, cid, b.id, at=D0 + timedelta(days=3))
    row = _row(db, cid)
    assert row.current_count == 1 and row.longest_count == 2
    assert row.started_on == (D0 + timedelta(days=3)).date()


def test_streak_day_uses_configured_timezone(monkeypatch):
    monkeypatch.setenv("STREAK_TIMEZONE", "Asia/Kolkata")
    # 20:00 UTC on Dec 1 is already Dec 2 in India
    assert streaks.streak_day(datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)).isoformat() == "2026-12-02"
    monkeypatch.setenv("STREAK_TIMEZONE", "Not/AZone")
    assert streaks.streak_day(datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)).isoformat() == "2026-12-01"


def test_only_sent_photo_video_shots_in_direct_chats_count(client, make_user, db, follow, fake_media_upload):
    a, b, c = make_user("sh_a"), make_user("sh_b"), make_user("sh_c")
    follow(b, a)
    cid = _dm(client, a, b)
    _send(client, a, cid, "text never counts")
    _send(client, b, cid, "text never counts")
    assert db.query(models.ChatStreak).count() == 0

    assert _send_shot(client, a, cid, "audio/mpeg").status_code == 201  # voice note: no
    assert db.query(models.ChatStreak).filter_by(conversation_id=cid).count() == 0
    assert _send_shot(client, a, cid, "application/pdf").status_code == 400  # failed upload: no
    assert db.query(models.ChatStreak).filter_by(conversation_id=cid).count() == 0

    assert _send_shot(client, a, cid, "image/jpeg").status_code == 201
    assert _send_shot(client, b, cid, "video/mp4").status_code == 201
    assert _send_shot(client, b, cid, "video/mp4").status_code == 201  # same-day duplicate
    assert _row(db, cid).current_count == 1

    grp = _group(client, a, [b, c])
    assert _send_shot(client, a, grp).status_code == 201
    assert db.query(models.ChatStreak).filter_by(conversation_id=grp).count() == 0  # groups: no streaks

    item = next(i for i in _list(client, a)["items"] if i["id"] == cid)
    assert item["streak"]["days"] == 1 and item["streak"]["completed_today"] is True


def test_concurrent_shots_count_a_day_exactly_once():
    """Real threads, separate connections, one file database: both people
    sending several shots at the same moment must produce exactly 1 day."""
    from app.database import Base
    path = os.path.join(tempfile.mkdtemp(), "streak_race.db")
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 30, "check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    u1 = models.User(username="r1", email="r1@x.t"); u2 = models.User(username="r2", email="r2@x.t")
    s.add_all([u1, u2]); s.flush()
    conv = models.Conversation(is_group=False); s.add(conv); s.flush()
    s.add_all([models.ConversationParticipant(conversation_id=conv.id, user_id=u.id) for u in (u1, u2)])
    s.commit()
    cid, ids = conv.id, [u1.id, u2.id]
    s.close()

    barrier = threading.Barrier(8)
    errors = []

    def worker(uid):
        session = Session()
        try:
            barrier.wait()
            streaks.record_shot(session, cid, uid, at=D0)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker, args=(ids[i % 2],)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert not errors, errors
    check = Session()
    rows = check.query(models.ChatStreak).all()
    assert len(rows) == 1 and rows[0].current_count == 1 and rows[0].longest_count == 1
    check.close()
    engine.dispose()


def test_streak_dashboard_my_streaks_leaderboard_and_rank(client, make_user, db, follow, monkeypatch):
    me, f1, f2, stranger, s2 = (make_user(n) for n in ("me_s", "friend1", "friend2", "stranger_s", "stranger2"))
    for u in (f1, f2, stranger):
        follow(u, me)
    follow(me, f1); follow(me, f2)  # me follows friends -> they're on my leaderboard

    today = streaks.streak_day()

    def make_streak(x, y, days):
        cid = _dm(client, x, y)
        for d in range(days, 0, -1):
            at = datetime.now(timezone.utc) - timedelta(days=d - 1)
            streaks.record_shot(db, cid, x.id, at=at)
            streaks.record_shot(db, cid, y.id, at=at)
        return cid

    make_streak(me, f1, 3)
    make_streak(me, stranger, 1)
    make_streak(f2, s2, 5)  # friend's streak with someone else

    client.login(me)
    r = client.get("/api/chat/streaks")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["today"] == today.isoformat()
    assert d["total_active_streaks"] == 2 and d["longest_active_streak"] == 3
    assert [s["user"]["username"] for s in d["streaks"]] == ["friend1", "stranger_s"]
    assert d["streaks"][0]["days"] == 3 and d["streaks"][0]["completed_today"] is True

    board = [(e["rank"], e["user"]["username"], e["best_streak_days"], e["active_streaks"]) for e in d["leaderboard"]]
    # friend2 (5) > me (3, 2 streaks) > friend1 (3, 1 streak). Strangers not on it.
    assert board == [(1, "friend2", 5, 1), (2, "me_s", 3, 2), (3, "friend1", 3, 1)]
    assert d["my_rank"] == 2 and d["my_best_streak_days"] == 3
    assert "stranger2" not in str(d["leaderboard"])  # friend's partners never exposed

    p2 = client.get("/api/chat/streaks", params={"page": 2, "limit": 2}).json()
    assert [e["rank"] for e in p2["leaderboard"]] == [3] and p2["has_more"] is False
    assert client.get("/api/chat/streaks", params={"q": "friend1"}).json()["streaks"][0]["user"]["username"] == "friend1"

    # blocked users disappear from both lists
    db.add(models.UserBlock(blocker_id=me.id, blocked_id=f2.id)); db.commit()
    d = client.get("/api/chat/streaks").json()
    assert "friend2" not in [e["user"]["username"] for e in d["leaderboard"]]
    assert d["my_rank"] == 1


def test_streak_dashboard_status_all_includes_broken(client, make_user, db, follow):
    me, x = make_user("br_me"), make_user("br_x")
    follow(x, me)
    cid = _dm(client, me, x)
    old = datetime.now(timezone.utc) - timedelta(days=10)
    streaks.record_shot(db, cid, me.id, at=old)
    streaks.record_shot(db, cid, x.id, at=old)
    client.login(me)
    assert client.get("/api/chat/streaks").json()["streaks"] == []
    broken = client.get("/api/chat/streaks", params={"status": "all"}).json()["streaks"]
    assert len(broken) == 1 and broken[0]["is_active"] is False and broken[0]["days"] == 0
    assert broken[0]["longest_days"] == 1


# ---------------------------------------------------------------- group send: regular members

def _try_send(client, user, cid, text):
    client.login(user)
    return client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})


def test_regular_members_can_send_in_group(client, make_user):
    admin, m1, m2 = make_user("gs_admin"), make_user("gs_m1", is_private=True), make_user("gs_m2")
    gid = _group(client, admin, [m1, m2])
    late = make_user("gs_late", is_private=True)
    client.login(admin)
    assert client.post(f"/api/chat/conversations/{gid}/members", json={"user_ids": [late.id]}).status_code == 200
    for u in (admin, m1, m2, late):
        r = _try_send(client, u, gid, f"hi from {u.username}")
        assert r.status_code == 201, (u.username, r.text)
    client.login(m2)
    msgs = client.get(f"/api/chat/conversations/{gid}/messages").json()["items"]
    assert {m["sender_id"] for m in msgs} >= {admin.id, m1.id, m2.id, late.id}


def test_block_between_two_members_does_not_silence_them_in_group(client, make_user, db):
    """Regression: one block between two regular members used to return 403
    "Can't send messages in this conversation" to both of them."""
    admin, b, c = make_user("gb_admin"), make_user("gb_b"), make_user("gb_c")
    gid = _group(client, admin, [b, c])
    db.add(models.UserBlock(blocker_id=c.id, blocked_id=b.id)); db.commit()

    assert _try_send(client, b, gid, "from b").status_code == 201
    assert _try_send(client, c, gid, "from c").status_code == 201
    client.login(b)
    r = client.post(f"/api/chat/conversations/{gid}/media",
                    files={"file": ("a.jpg", b"\xff\xd8\xff" + b"0" * 64, "image/jpeg")})
    assert r.status_code == 201, r.text
    # no message notification between the blocked pair; the admin still gets one
    notes = db.query(models.Notification).filter_by(type=models.NotificationType.message,
                                                    target_type="conversation", target_id=gid)
    assert notes.filter_by(user_id=c.id, actor_id=b.id).count() == 0
    assert notes.filter_by(user_id=admin.id, actor_id=b.id).count() >= 1


def test_direct_chat_block_still_stops_messages(client, make_user, follow, db):
    a, b = make_user("gd2_a"), make_user("gd2_b")
    follow(a, b); follow(b, a)
    cid = _dm(client, a, b)
    db.add(models.UserBlock(blocker_id=b.id, blocked_id=a.id)); db.commit()
    r = _try_send(client, a, cid, "hello?")
    assert r.status_code == 403 and r.json()["message"] == "Can't send messages in this conversation"


def test_removed_or_left_member_and_outsider_cannot_send(client, make_user):
    admin, m1, m2, outsider = make_user("gr_admin"), make_user("gr_m1"), make_user("gr_m2"), make_user("gr_out")
    gid = _group(client, admin, [m1, m2])
    client.login(admin)
    assert client.delete(f"/api/chat/conversations/{gid}/members/{m1.id}").status_code == 200
    client.login(m2)
    assert client.delete(f"/api/chat/conversations/{gid}").status_code == 200   # leaves
    for u in (m1, m2, outsider):
        r = _try_send(client, u, gid, "let me in")
        assert r.status_code == 403 and "not a participant" in r.json()["message"]


def test_pending_group_member_send_accepts(client, make_user, db):
    admin, m1, m2 = make_user("gp_admin"), make_user("gp_m1"), make_user("gp_m2")
    gid = _group(client, admin, [m1, m2])
    row = db.query(models.ConversationParticipant).filter_by(conversation_id=gid, user_id=m1.id).first()
    row.status = models.ParticipantStatus.pending   # e.g. legacy data
    db.commit()
    assert _try_send(client, m1, gid, "hi").status_code == 201
    db.refresh(row)
    assert row.status == models.ParticipantStatus.accepted

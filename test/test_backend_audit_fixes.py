"""Regression tests for the bugs confirmed in the 31 Dec 2026 backend audit.
Each test failed on the code before the fix."""
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import DataError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app import models
from app.auth import create_access_token
from app.database import Base
from app.main import app
from app.services import media_service

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


@pytest.fixture()
def block(db):
    def _block(blocker, blocked):
        db.add(models.UserBlock(blocker_id=blocker.id, blocked_id=blocked.id))
        db.commit()
    return _block


@pytest.fixture()
def media_root(tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    (tmp_path / "stories").mkdir()
    return tmp_path


@pytest.fixture()
def make_story(db, media_root):
    def _make(owner, url=None, **kw):
        if url is None:
            url = f"/static/stories/{uuid.uuid4().hex}.jpg"
            (media_root / "stories" / url.rsplit("/", 1)[1]).write_bytes(b"picture")
        story = models.Story(user_id=owner.id, media_url=url, media_type=models.MediaType.image,
                             expires_at=NOW() + timedelta(hours=5), **kw)
        db.add(story)
        db.commit()
        db.refresh(story)
        return story
    return _make


def _exists(root, url):
    return (root / "stories" / url.rsplit("/", 1)[1]).exists()


@pytest.fixture()
def make_video(db):
    def _make(owner, **kw):
        video = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="Goa vlog", video_url="/static/videos/v.mp4", **kw)
        db.add(video)
        db.commit()
        db.refresh(video)
        return video
    return _make


# ---------------------------------------------------------------- stories: blocks and private accounts

def _story_calls(client, story):
    return [client.get(f"/api/stories/{story.id}").status_code, client.post(f"/api/stories/{story.id}/view").status_code,
            client.post(f"/api/stories/{story.id}/react", json={"emoji": "🔥"}).status_code]


def test_blocked_user_cannot_open_view_or_react_to_a_story(client, db, make_user, make_story, block):
    owner, blocked = make_user("st_owner"), make_user("st_blocked")
    story = make_story(owner)
    client.login(blocked)
    assert _story_calls(client, story) == [200, 200, 200]          # before the block
    db.query(models.StoryView).delete()
    db.query(models.StoryReaction).delete()
    block(owner, blocked)
    assert _story_calls(client, story) == [404, 404, 404]
    assert db.query(models.StoryView).count() == db.query(models.StoryReaction).count() == 0


def test_private_account_story_is_for_followers_and_mentioned_people(client, db, make_user, make_story, follow):
    owner = make_user("st_private", is_private=True)
    stranger, fan, mentioned = make_user("st_stranger"), make_user("st_fan"), make_user("st_mentioned")
    story = make_story(owner)
    follow(fan, owner)
    db.add(models.StoryMention(story_id=story.id, user_id=mentioned.id))
    db.commit()
    for who, expected in ((stranger, 404), (fan, 200), (mentioned, 200), (owner, 200)):
        client.login(who)
        assert client.get(f"/api/stories/{story.id}").status_code == expected, who.username


# ---------------------------------------------------------------- shared story files

def test_deleting_a_reshared_story_keeps_the_original_file(client, db, make_user, make_story, media_root):
    owner, friend = make_user("rs_owner"), make_user("rs_friend")
    story = make_story(owner)
    db.add(models.StoryMention(story_id=story.id, user_id=friend.id))
    db.commit()
    client.login(friend)
    copy = client.post(f"/api/stories/{story.id}/reshare").json()
    assert client.delete(f"/api/stories/{copy['id']}").status_code == 200
    assert _exists(media_root, story.media_url)                    # was deleted with the reshare
    client.login(owner)
    assert client.delete(f"/api/stories/{story.id}").status_code == 200
    assert not _exists(media_root, story.media_url)                # nobody uses it any more


def test_highlight_keeps_its_file_after_the_story_is_deleted(client, make_user, make_story, media_root):
    owner = make_user("hl_owner")
    story = make_story(owner)
    client.login(owner)
    highlight = client.post("/api/highlights", json={"title": "Trip", "story_ids": [story.id]}).json()
    assert client.delete(f"/api/stories/{story.id}").status_code == 200
    assert _exists(media_root, story.media_url)
    assert client.delete(f"/api/highlights/{highlight['id']}").status_code == 200
    assert not _exists(media_root, story.media_url)


def test_story_cleanup_keeps_files_highlights_still_use(client, db, make_user, make_story, media_root, monkeypatch):
    from app import cleanup_expired_stories as job
    owner = make_user("cl_owner")
    pinned, plain = make_story(owner), make_story(owner)
    client.login(owner)
    client.post("/api/highlights", json={"title": "Trip", "story_ids": [pinned.id]})
    urls = pinned.media_url, plain.media_url
    db.query(models.Story).update({"expires_at": NOW() - timedelta(days=400)})
    db.commit()
    monkeypatch.setattr(job, "SessionLocal", sessionmaker(bind=db.get_bind(), autoflush=False))
    assert job.cleanup_expired_stories() == 2
    assert [_exists(media_root, u) for u in urls] == [True, False]


# ---------------------------------------------------------------- highlights

def test_highlight_cover_defaults_to_the_first_story(client, make_user, make_story):
    owner = make_user("hc_owner")
    first, second = make_story(owner), make_story(owner)
    client.login(owner)
    r = client.post("/api/highlights", json={"title": "Trip", "story_ids": [first.id, second.id]})
    assert r.status_code == 201 and r.json()["cover_url"] == first.media_url


def test_highlights_follow_blocks_and_account_privacy(client, make_user, make_story, block, follow):
    owner, private = make_user("hp_owner"), make_user("hp_private", is_private=True)
    blocked, fan = make_user("hp_blocked"), make_user("hp_fan")
    ids = {}
    for who in (owner, private):
        client.login(who)
        ids[who.id] = client.post("/api/highlights", json={"title": "T", "story_ids": [make_story(who).id]}).json()["id"]
    block(owner, blocked)
    follow(fan, private)

    def codes(viewer, who):
        client.login(viewer)
        return [client.get(f"/api/highlights/{ids[who.id]}").status_code, client.get(f"/api/users/{who.id}/highlights").status_code]
    assert codes(None, owner) == [200, 200]                        # public account: still open to everyone
    assert codes(blocked, owner) == [404, 404]
    assert codes(None, private) == codes(blocked, private) == [403, 403]
    assert codes(fan, private) == codes(private, private) == [200, 200]


def test_highlight_title_cannot_be_null(client, make_user, make_story):
    owner = make_user("ht_owner")
    client.login(owner)
    hid = client.post("/api/highlights", json={"title": "Trip", "story_ids": [make_story(owner).id]}).json()["id"]
    assert client.put(f"/api/highlights/{hid}", json={"title": None}).status_code == 400
    assert client.put(f"/api/highlights/{hid}", json={"cover_url": None}).status_code == 200


# ---------------------------------------------------------------- profiles, follow, likes

def test_blocked_people_cannot_follow_each_other(client, db, make_user, block):
    a, b = make_user("bf_a"), make_user("bf_b")
    block(a, b)
    for me, other in ((a, b), (b, a)):
        client.login(me)
        assert client.post(f"/api/follow/{other.id}").status_code == 403
    assert db.query(models.Follow).count() == 0


def test_blocked_user_cannot_read_the_profile_or_its_lists(client, make_user, make_post, block):
    owner, blocked = make_user("bp_owner"), make_user("bp_blocked")
    make_post(owner)
    block(owner, blocked)
    client.login(blocked)
    for path in ("", "/posts", "/reels", "/followers", "/following"):
        assert client.get(f"/api/users/{owner.id}{path}").status_code == 404, path
    client.login(owner)
    assert client.get(f"/api/users/{blocked.id}").status_code == 200   # needed to unblock


def test_reel_likes_list_follows_account_privacy(client, make_user, make_reel, follow, block):
    owner = make_user("rl_private", is_private=True)
    stranger, fan = make_user("rl_stranger"), make_user("rl_fan")
    url = f"/api/reels/uid/{make_reel(owner, video_uid=str(uuid.uuid4())).video_uid}/likes"
    follow(fan, owner)
    for who, expected in ((None, 403), (stranger, 403), (fan, 200), (owner, 200)):
        client.login(who)
        assert client.get(url).status_code == expected
    block(owner, stranger)
    client.login(stranger)
    assert client.get(url).status_code == 404


# ---------------------------------------------------------------- calls

def test_blocked_user_cannot_call(client, db, make_user, block):
    a, b = make_user("cb_a"), make_user("cb_b")
    block(a, b)
    client.login(b)
    assert client.post("/api/calls", json={"receiver_id": a.id, "call_type": "audio"}).status_code == 403
    assert db.query(models.Call).count() == 0


def test_unanswered_call_becomes_missed_and_frees_both_people(client, db, make_user):
    a, b, c = make_user("cm_a"), make_user("cm_b"), make_user("cm_c")
    client.login(a)
    old = client.post("/api/calls", json={"receiver_id": b.id, "call_type": "audio"}).json()["id"]
    assert client.post("/api/calls", json={"receiver_id": c.id, "call_type": "audio"}).status_code == 409   # still ringing
    db.query(models.Call).update({"created_at": NOW() - timedelta(minutes=10)})
    db.commit()
    client.login(b)
    assert client.post(f"/api/calls/{old}/action", json={"action": "accept"}).status_code == 409
    assert client.get(f"/api/calls/{old}").json()["status"] == "missed"
    assert client.post("/api/calls", json={"receiver_id": c.id, "call_type": "audio"}).status_code == 201


# ---------------------------------------------------------------- WebSockets

@pytest.fixture()
def sockets(tmp_path, monkeypatch):
    """The three sockets on a database with a real connection pool."""
    from app.routers import call_feature_routes, chat_routes, notification_routes
    engine = create_engine(f"sqlite:///{tmp_path}/ws.db", poolclass=QueuePool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    for module in (call_feature_routes, chat_routes, notification_routes):
        monkeypatch.setattr(module, "SessionLocal", factory)
    session = factory()
    users = [models.User(username=f"ws{i}", is_phone_verified=True) for i in range(2)]
    session.add_all(users)
    session.commit()
    ids = [u.id for u in users]
    session.close()
    yield engine, factory, ids
    engine.dispose()


SOCKETS = ["/api/calls/ws", "/api/chat/ws", "/api/notifications/ws"]


def _url(path, user_id):
    return f"{path}?token={create_access_token({'sub': str(user_id)})}"


@pytest.mark.parametrize("path", SOCKETS)
def test_open_socket_does_not_hold_a_database_connection(sockets, path):
    engine, _, ids = sockets
    with TestClient(app).websocket_connect(_url(path, ids[0])) as ws:
        ws.send_json({"type": "typing", "conversation_id": 1})     # reads the database on the chat socket
        ws.send_json({"type": "ping"})
        while ws.receive_json()["type"] != "pong":
            pass
        assert engine.pool.checkedout() == 0                       # 15 open sockets used to freeze the whole API


@pytest.mark.parametrize("path", SOCKETS)
@pytest.mark.parametrize("bad", ["not json", "[1]", '"x"', "5"])
def test_bad_message_does_not_end_the_socket(sockets, path, bad):
    _, _, ids = sockets
    with TestClient(app).websocket_connect(_url(path, ids[0])) as ws:
        ws.send_text(bad)
        ws.send_json({"type": "ping"})
        types = []
        while not types or types[-1] != "pong":
            types.append(ws.receive_json()["type"])
        assert "error" in types


def test_signaling_works_for_a_call_made_after_connecting(sockets):
    engine, factory, (a, b) = sockets
    client = TestClient(app)
    with client.websocket_connect(_url("/api/calls/ws", a)) as caller, client.websocket_connect(_url("/api/calls/ws", b)) as callee:
        assert caller.receive_json()["type"] == callee.receive_json()["type"] == "connected"
        session = factory()
        call = models.Call(caller_id=a, receiver_id=b, call_type="audio", status=models.CallStatus.ringing)
        session.add(call)
        session.commit()
        call_id = call.id
        session.close()
        caller.send_json({"type": "offer", "call_id": call_id, "payload": {"sdp": "x"}})
        assert callee.receive_json() == {"type": "offer", "call_id": call_id, "sender_id": a, "payload": {"sdp": "x"}}
        assert engine.pool.checkedout() == 0                       # no transaction left open to read stale rows from


# ---------------------------------------------------------------- membership

@pytest.fixture()
def shop(db, make_user):
    user = make_user("shopper")
    cheap, dear = (models.MembershipPlan(name=n, price_amount=p, currency="INR", interval=models.MembershipInterval.monthly,
                                         is_active=True) for n, p in (("Lite", 100), ("Pro", 9900)))
    db.add_all([cheap, dear])
    db.commit()
    order = models.PaymentOrder(user_id=user.id, plan_id=cheap.id, provider=models.PaymentProvider.razorpay,
                                provider_order_id="order_1", amount=100, currency="INR", status=models.PaymentStatus.paid)
    db.add(order)
    db.commit()
    return user, cheap, dear, order


def test_payment_only_buys_its_own_plan(client, db, shop):
    user, cheap, dear, order = shop
    client.login(user)
    r = client.post("/api/membership/subscribe", json={"plan_id": dear.id, "payment_order_id": order.id})
    assert r.status_code == 400 and db.query(models.UserMembership).count() == 0
    assert client.post("/api/membership/subscribe", json={"plan_id": cheap.id, "payment_order_id": order.id}).status_code == 201


def test_one_payment_buys_one_period(client, db, shop):
    user, cheap, _, order = shop
    client.login(user)
    body = {"plan_id": cheap.id, "payment_order_id": order.id}
    first = client.post("/api/membership/subscribe", json=body).json()["membership"]["current_period_end"]
    assert client.post("/api/membership/subscribe", json=body).json()["membership"]["current_period_end"] == first
    db.query(models.UserMembership).update({"current_period_end": NOW() - timedelta(days=1)})
    db.commit()
    assert client.post("/api/membership/subscribe", json=body).status_code == 409


def test_create_order_returns_the_id_subscribe_needs(client, db, shop):
    user, cheap, _, _ = shop
    client.login(user)
    r = client.post("/api/payments/create-order", json={"plan_id": cheap.id, "provider": "razorpay"})
    assert r.status_code == 201
    order = db.query(models.PaymentOrder).filter_by(provider_order_id=r.json()["order_id"]).one()
    assert r.json()["payment_order_id"] == order.id


# ---------------------------------------------------------------- nothing half done

def test_failed_post_update_changes_nothing(client, db, make_user, make_post):
    owner, friend = make_user("pu_owner"), make_user("pu_friend")
    post = make_post(owner, caption="before")
    client.login(owner)
    r = client.put(f"/api/posts/{post.id}", json={"caption": "after @pu_friend", "media": [{"id": 999999, "caption": "x"}]})
    assert r.status_code == 404
    db.rollback()
    db.expire_all()
    assert db.get(models.Post, post.id).caption == "before"
    assert db.query(models.Notification).filter_by(user_id=friend.id).count() == 0


def test_forward_checks_every_chat_before_sending(client, db, make_user):
    me, a, b = make_user("fw_me"), make_user("fw_a"), make_user("fw_b")
    client.login(me)
    first, second = (client.post("/api/chat/conversations", json={"participant_ids": [u.id]}).json()["id"] for u in (a, b))
    message = client.post(f"/api/chat/conversations/{first}/messages", json={"content": "hi"}).json()["id"]
    url = f"/api/chat/messages/{message}/forward"
    assert client.post(url, json={"target_chat_ids": [second, 999999]}).status_code == 404
    assert db.query(models.Message).filter(models.Message.forwarded_from_message_id.isnot(None)).count() == 0
    assert client.post(url, json={"target_chat_ids": [second]}).status_code == 201


# ---------------------------------------------------------------- values MySQL refuses (were 500)

@pytest.mark.parametrize("body, code", [
    ({"visibility": None}, 400), ({"allow_comments": None}, 400), ({"allow_sharing": None}, 400), ({"title": None}, 400),
    ({"location_id": 999999}, 404), ({"location_id": 10**12}, 404),
    ({"location_coordinates": {"latitude": "north", "longitude": 1}}, 400),
    ({"location_coordinates": {"latitude": 91, "longitude": 1}}, 400),
    ({"description": None}, 200), ({"location_coordinates": {"latitude": 15.3, "longitude": 74}}, 200),
])
def test_long_video_update_refuses_bad_values(client, db, make_user, make_video, body, code):
    owner = make_user("vu_owner")
    video = make_video(owner)
    client.login(owner)
    r = client.patch(f"/api/videos/uid/{video.video_uid}", json=body)
    assert r.status_code == code, r.text


@pytest.mark.parametrize("data, code, text", [({"location_id": "999999"}, 404, "Location not found"),
                                              ({"location_coordinates": json.dumps({"latitude": "x"})}, 400, "latitude")])
def test_long_video_create_refuses_bad_location(client, db, make_user, data, code, text):
    client.login(make_user("vc_owner"))
    r = client.post("/api/videos", data={"title": "t", **data}, files={"file": ("v.mp4", io.BytesIO(b"x"), "video/mp4")})
    assert r.status_code == code and text in r.json()["message"] and db.query(models.Video).count() == 0


@pytest.mark.parametrize("path, name", [("/api/posts/feed", "offset"), ("/api/reels/feed", "offset"), ("/api/explore/search", "page")])
def test_absurd_paging_is_a_400(client, make_user, path, name):
    client.login(make_user("pg_user"))
    assert client.get(path, params={name: 10**19}).status_code == 400
    assert client.get(path, params={name: 5}).status_code == 200


def test_value_too_long_for_its_column_is_a_400(client, db, make_user, monkeypatch):
    """SQLite doesn't check lengths, so the MySQL error is raised by hand."""
    client.login(make_user("dl_user"))

    def refuse():
        raise DataError("INSERT ...", {}, Exception(1406, "Data too long for column 'caption' at row 1"))
    monkeypatch.setattr(db, "flush", refuse)
    r = client.post("/api/highlights", json={"title": "Trip", "cover_url": "x" * 9000, "story_ids": [1]})
    assert r.status_code == 400 and r.json() == {"message": "A value is too long or out of range"}


def test_account_search_without_text_never_orders_by_a_number(db, make_user, monkeypatch):
    """`ORDER BY 0` is fine on SQLite and an error on MySQL."""
    from app.routers import explore_routes
    make_user("ex_user")
    seen = []
    real = explore_routes._page
    monkeypatch.setattr(explore_routes, "_page", lambda query, *a: seen.append(query) or real(query, *a))
    explore_routes._accounts(db, "", "relevance", 1, 10, None, {})
    order_by = str(seen[0].statement.compile(dialect=mysql.dialect())).split("ORDER BY")[-1]
    assert "CASE" not in order_by and not order_by.strip().startswith(("%s", "0"))


# ---------------------------------------------------------------- byte ranges for uploaded media

@pytest.mark.parametrize("value, code, body", [
    ("bytes=0-3", 206, b"0123"), ("bytes=6-", 206, b"6789"), ("bytes=-2", 206, b"89"), ("bytes=8-99", 206, b"89"),
    ("bytes=10-", 416, b""), ("bytes=5-2", 200, b"0123456789"), ("bytes=0-1,4-5", 200, b"0123456789"), ("junk", 200, b"0123456789"),
])
def test_static_media_supports_ranges(tmp_path, value, code, body):
    from app.range_static import RangeStaticFiles
    (tmp_path / "v.mp4").write_bytes(b"0123456789")
    r = TestClient(RangeStaticFiles(directory=tmp_path)).get("/v.mp4", headers={"Range": value})
    assert (r.status_code, r.content) == (code, body)
    assert r.headers["accept-ranges"] == "bytes" and int(r.headers["content-length"]) == len(body)
    if code == 206:
        assert r.headers["content-range"].endswith("/10") and r.headers["content-type"] == "video/mp4"


def test_app_serves_static_files_with_ranges():
    from app.range_static import RangeStaticFiles
    assert any(isinstance(getattr(route, "app", None), RangeStaticFiles) for route in app.routes)


# ---------------------------------------------------------------- brand offers

def test_offer_accepted_meanwhile_cannot_be_cancelled(db, make_user, monkeypatch):
    """The brand's cancel read `pending`, then the creator accepted: the
    cancel must lose (it used to win, with the earning already recorded)."""
    from fastapi import HTTPException
    from app.services import brand_collaboration_service as service
    brand, creator = make_user("bo_brand"), make_user("bo_creator")
    offer = models.BrandCollaboration(created_by_id=brand.id, creator_id=creator.id, brand_name="B", campaign_title="C",
                                      offer_amount_cents=100, currency="INR", status=models.BrandCollaborationStatus.pending)
    db.add(offer)
    db.commit()
    assert offer.status == models.BrandCollaborationStatus.pending
    db.query(models.BrandCollaboration).update({"status": models.BrandCollaborationStatus.accepted}, synchronize_session=False)
    with pytest.raises(HTTPException) as err:
        service.cancel_offer(db, offer, brand.id)
    assert err.value.status_code == 409


# ---------------------------------------------------------------- double taps

@pytest.mark.parametrize("method, path, body, model", [
    ("post", "/api/stories/{story}/view", None, models.StoryView),
    ("post", "/api/stories/{story}/react", {"emoji": "🔥"}, models.StoryReaction),
    ("post", "/api/privacy/block/{user}", None, models.UserBlock),
    ("post", "/api/privacy/restrict/{user}", None, models.UserRestrict),
    ("post", "/api/privacy/close-friends/{user}", None, models.CloseFriend),
    ("post", "/api/hashtags/goa/follow", None, models.HashtagFollow),
    ("put", "/api/users/me/theme", {"theme": "dark"}, models.UserThemePreference),
    ("get", "/api/notifications/preferences", None, models.NotificationPreference),
])
def test_two_requests_at_once_are_one_action(client, db, make_user, make_story, monkeypatch, method, path, body, model):
    """The other request commits its row after this one looked for it, so
    this one's insert hits the unique key (that was a 500 on MySQL)."""
    from sqlalchemy.orm import Session
    owner, me = make_user("dt_owner"), make_user("dt_me")
    url = path.format(story=make_story(owner).id, user=owner.id)
    client.login(me)
    real, raced = Session.commit, []

    def commit(session):
        mine = [o for o in session.new if isinstance(o, model)]
        if mine and not raced:
            raced.append(True)
            row = {c.name: getattr(mine[0], c.key) for c in model.__table__.columns if getattr(mine[0], c.key, None) is not None}
            session.expunge(mine[0])
            session.execute(model.__table__.insert().values(**row))
            real(session)
            session.add(model(**row))
        real(session)
    monkeypatch.setattr(Session, "commit", commit)
    r = client.request(method, url, json=body)
    assert raced and r.status_code == 200, r.text
    assert db.query(model).count() == 1

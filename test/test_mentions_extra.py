"""
Additional mention coverage using the shared conftest fixtures (client/db/
make_user), filling gaps left by test_instagram_gaps.py (post/reel/comment
mentions) and test_story_extras.py (story mentions via a standalone harness
that doesn't assert on notifications or the StoryMention table).

- post *comments* (as opposed to reel comments) mentioning a user
- replies to a comment mentioning a user
- story mentions: StoryMention row + notification created
- story self-mention: no row, no notification
"""

import pytest

from app import models


def _make_post(client, caption="hello world"):
    resp = client.post(
        "/api/posts",
        data={"caption": caption},
        files={"file": ("p.jpg", b"fake image bytes", "image/jpeg")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


# ---------------------------------------------------------------- comment / reply mentions


def test_post_comment_mention_creates_notification(client, db, make_user):
    owner, commenter, mentioned = make_user("pcm1owner"), make_user("pcm1"), make_user("pcm1target")

    client.login(owner)
    post_id = _make_post(client)

    client.login(commenter)
    resp = client.post(
        f"/api/posts/{post_id}/comments", json={"content": f"nice @{mentioned.username}"}
    )
    assert resp.status_code == 201, resp.text

    notifs = (
        db.query(models.Notification)
        .filter(
            models.Notification.user_id == mentioned.id,
            models.Notification.type == models.NotificationType.mention,
        )
        .all()
    )
    assert len(notifs) == 1

    mention_rows = db.query(models.Mention).filter(
        models.Mention.target_type == models.MentionTargetType.comment,
        models.Mention.user_id == mentioned.id,
    ).all()
    assert len(mention_rows) == 1


def test_comment_reply_mention_creates_notification(client, db, make_user):
    owner, commenter, replier, mentioned = (
        make_user("crm1owner"),
        make_user("crm1"),
        make_user("crm1replier"),
        make_user("crm1target"),
    )

    client.login(owner)
    post_id = _make_post(client)

    client.login(commenter)
    comment_id = client.post(
        f"/api/posts/{post_id}/comments", json={"content": "top level"}
    ).json()["id"]

    client.login(replier)
    resp = client.post(
        f"/api/comments/{comment_id}/reply", json={"content": f"totally agree @{mentioned.username}"}
    )
    assert resp.status_code == 201, resp.text

    notifs = (
        db.query(models.Notification)
        .filter(
            models.Notification.user_id == mentioned.id,
            models.Notification.type == models.NotificationType.mention,
        )
        .all()
    )
    assert len(notifs) == 1


# ---------------------------------------------------------------- story mentions


def test_story_mention_creates_row_and_notification(client, db, make_user):
    author, mentioned = make_user("sm1"), make_user("sm1target")
    client.login(author)

    resp = client.post(
        "/api/stories",
        data={"caption": "at the beach", "mention_user_ids": str(mentioned.id)},
        files={"file": ("s.jpg", b"fake image bytes", "image/jpeg")},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert len(body["mentions"]) == 1
    assert body["mentions"][0]["user"]["id"] == mentioned.id
    story_id = body["id"]

    row = db.query(models.StoryMention).filter(
        models.StoryMention.story_id == story_id, models.StoryMention.user_id == mentioned.id
    ).first()
    assert row is not None

    notifs = (
        db.query(models.Notification)
        .filter(
            models.Notification.user_id == mentioned.id,
            models.Notification.type == models.NotificationType.mention,
            models.Notification.target_type == "story",
        )
        .all()
    )
    assert len(notifs) == 1


def test_story_self_mention_not_notified(client, db, make_user):
    author = make_user("sm2")
    client.login(author)

    resp = client.post(
        "/api/stories",
        data={"mention_user_ids": str(author.id)},
        files={"file": ("s.jpg", b"fake image bytes", "image/jpeg")},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["mentions"] == []

    row = db.query(models.StoryMention).filter(models.StoryMention.user_id == author.id).first()
    assert row is None

    notifs = db.query(models.Notification).filter(models.Notification.user_id == author.id).all()
    assert len(notifs) == 0


def test_story_mention_unknown_user_404(client, make_user):
    author = make_user("sm3")
    client.login(author)

    resp = client.post(
        "/api/stories",
        data={"mention_user_ids": "999999"},
        files={"file": ("s.jpg", b"fake image bytes", "image/jpeg")},
    )
    assert resp.status_code == 404

# ---------------------------------------------------------------- "Allow @mentions from"

@pytest.mark.parametrize("setting,follows,expected", [
    ("everyone", False, True), ("people_you_follow", False, False),
    ("people_you_follow", True, True), ("no_one", True, False),
])
def test_mention_settings_are_enforced(client, db, make_user, setting, follows, expected):
    author, target = make_user(f"ma_{setting}_{follows}".lower()), make_user(f"mt_{setting}_{follows}".lower())
    if follows:
        db.add(models.Follow(follower_id=target.id, following_id=author.id)); db.commit()
    client.login(target)
    assert client.put("/api/users/me/mention-settings", json={"allow_mentions_from": setting}).status_code == 200
    client.login(author)
    post_id = _make_post(client, caption=f"look @{target.username}")
    mentioned = db.query(models.Mention).filter_by(target_id=post_id, user_id=target.id).count()
    notified = db.query(models.Notification).filter_by(user_id=target.id, type=models.NotificationType.mention).count()
    assert (mentioned == 1) is expected and (notified == 1) is expected


def test_mention_settings_validation_and_blocked(client, db, make_user):
    author, target = make_user("mb_author"), make_user("mb_target")
    client.login(target)
    assert client.put("/api/users/me/mention-settings", json={"allow_mentions_from": "aliens"}).status_code == 400
    db.add(models.UserBlock(blocker_id=target.id, blocked_id=author.id)); db.commit()
    client.login(author)
    post_id = _make_post(client, caption="hey @mb_target")
    assert db.query(models.Mention).filter_by(target_id=post_id, user_id=target.id).count() == 0


# ---------------------------------------------------------------- notifications CRUD

def test_notifications_crud(client, db, make_user):
    me, other = make_user("nc_me"), make_user("nc_other")
    mine = models.Notification(user_id=me.id, actor_id=other.id, type=models.NotificationType.like, message="liked")
    theirs = models.Notification(user_id=other.id, actor_id=me.id, type=models.NotificationType.like, message="liked")
    db.add_all([mine, theirs]); db.commit()
    client.login(me)
    listed = client.get("/api/notifications").json()
    assert listed["total"] == 1 and listed["unread_count"] == 1
    assert client.put(f"/api/notifications/{theirs.id}/read").status_code == 404
    assert client.delete(f"/api/notifications/{theirs.id}").status_code == 404          # was 403
    assert client.put(f"/api/notifications/{mine.id}/read").json()["notification"]["is_read"] is True
    assert client.put("/api/notifications/read-all").status_code == 200
    assert client.delete(f"/api/notifications/{mine.id}").status_code == 200
    assert client.get("/api/notifications").json()["total"] == 0


def test_notification_preferences(client, make_user):
    client.login(make_user("np_me"))
    assert client.get("/api/notifications/preferences").json()["likes_enabled"] is True
    r = client.put("/api/notifications/preferences", json={"likes_enabled": False, "push_enabled": False})
    assert r.status_code == 200 and r.json()["likes_enabled"] is False and r.json()["push_enabled"] is False
    r = client.put("/api/notifications/preferences", json={"likes_enabled": None})           # was a 500
    assert r.status_code == 400 and "likes_enabled" in r.json()["message"]
    assert client.put("/api/notifications/preferences", json={"likes_enabled": "maybe"}).status_code == 400


# ---------------------------------------------------------------- story / message / collaboration notification settings

from datetime import datetime as _dt, timedelta as _td, timezone as _tz


def _story(db, owner):
    s = models.Story(user_id=owner.id, media_url="/static/stories/x.jpg", expires_at=_dt.now(_tz.utc) + _td(hours=24))
    db.add(s); db.commit(); db.refresh(s)
    return s


def _notes(db, user, **flt):
    db.expire_all()
    return db.query(models.Notification).filter_by(user_id=user.id, **flt).all()


@pytest.fixture()
def story_pushes(monkeypatch):
    from app.services import notification_service
    sent = []
    monkeypatch.setattr(notification_service, "send_push", lambda tokens, **kw: sent.append(kw))
    return sent


def test_notification_settings_get_put_new_toggles(client, make_user):
    client.login(make_user("ns_me"))
    body = client.get("/api/notifications/preferences").json()
    assert body["stories_enabled"] is body["messages_enabled"] is body["collaboration_requests_enabled"] is True
    r = client.put("/api/notifications/preferences",
                   json={"stories_enabled": False, "messages_enabled": False, "collaboration_requests_enabled": False})
    assert r.status_code == 200
    assert r.json()["stories_enabled"] is r.json()["messages_enabled"] is False
    assert r.json()["likes_enabled"] is True                                   # partial update
    assert client.get("/api/notifications/preferences").json()["stories_enabled"] is False
    assert client.put("/api/notifications/preferences", json={"stories_enabled": None}).status_code == 400
    assert client.put("/api/notifications/preferences", json={"stories_enabled": "maybe"}).status_code == 400
    client.login(None)
    assert client.get("/api/notifications/preferences").status_code == 401
    assert client.put("/api/notifications/preferences", json={"stories_enabled": True}).status_code == 401


def test_story_notifications_respect_stories_toggle(client, db, make_user, follow, story_pushes):
    owner, fan = make_user("ns_story_owner"), make_user("ns_story_fan")
    follow(fan, owner)                                    # default story-reply audience: people who follow you
    db.add(models.DeviceToken(user_id=owner.id, token="tok-owner")); db.commit()
    story = _story(db, owner)
    client.login(fan)
    assert client.post(f"/api/stories/{story.id}/react", json={"emoji": "🔥"}).status_code == 200
    assert len(_notes(db, owner, target_type="story")) == 1 and len(story_pushes) == 1   # on by default

    client.login(owner)
    client.put("/api/notifications/preferences", json={"stories_enabled": False})
    client.login(fan)
    assert client.post(f"/api/stories/{story.id}/react", json={"emoji": "😍"}).status_code == 200   # action still works
    assert client.post(f"/api/stories/{story.id}/reply", json={"content": "nice"}).status_code == 201
    assert len(_notes(db, owner, target_type="story")) == 1 and len(story_pushes) == 1   # nothing new

    client.login(owner)
    client.put("/api/notifications/preferences", json={"stories_enabled": True, "push_enabled": False})
    client.login(fan)
    client.post(f"/api/stories/{story.id}/react", json={"emoji": "👏"})
    assert len(_notes(db, owner, target_type="story")) == 2 and len(story_pushes) == 1   # in-app only, no push


def test_story_like_also_respects_likes_toggle(client, db, make_user, story_pushes):
    owner, fan = make_user("ns_like_owner"), make_user("ns_like_fan")
    story = _story(db, owner)
    client.login(owner)
    client.put("/api/notifications/preferences", json={"likes_enabled": False})
    client.login(fan)
    client.post(f"/api/stories/{story.id}/react", json={"emoji": "🔥"})
    assert _notes(db, owner, target_type="story") == []


def test_message_notifications_respect_messages_toggle(client, db, make_user, follow):
    a, b = make_user("ns_msg_a"), make_user("ns_msg_b")
    follow(a, b); follow(b, a)
    client.login(a)
    cid = client.post("/api/chat/conversations", json={"participant_ids": [b.id]}).json()["id"]
    assert client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "one"}).status_code == 201
    first = len(_notes(db, b, type=models.NotificationType.message))
    assert first >= 1
    client.login(b)
    client.put("/api/notifications/preferences", json={"messages_enabled": False})
    client.login(a)
    assert client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "two"}).status_code == 201
    assert len(_notes(db, b, type=models.NotificationType.message)) == first          # message delivered, no notification
    client.login(b)
    assert any(m["content"] == "two" for m in client.get(f"/api/chat/conversations/{cid}/messages").json()["items"])


def test_collaboration_notifications_respect_toggle(client, db, make_user):
    a, b, c = make_user("ns_col_a"), make_user("ns_col_b"), make_user("ns_col_c")
    client.login(b)
    client.put("/api/notifications/preferences", json={"collaboration_requests_enabled": False})
    client.login(a)
    r1 = client.post("/api/creator-collaborations", json={"partner_user_id": b.id, "message": "collab?"})
    r2 = client.post("/api/creator-collaborations", json={"partner_user_id": c.id, "message": "collab?"})
    assert r1.status_code == r2.status_code == 201, (r1.text, r2.text)
    assert _notes(db, b, type=models.NotificationType.collaboration_request) == []    # switched off
    assert len(_notes(db, c, type=models.NotificationType.collaboration_request)) == 1  # default on


# ---------------------------------------------------------------- 30 Dec: push notifications (messages, stories, collaboration)

import asyncio  # noqa: E402
import io as _io  # noqa: E402
import json as _json  # noqa: E402
from datetime import datetime as _dt, timedelta as _td, timezone as _tz  # noqa: E402

from firebase_admin import exceptions as fb_errors, messaging  # noqa: E402

from app import ws_manager  # noqa: E402
from app.services import media_jobs, notification_service, push_service  # noqa: E402


class _Session:
    """The test session, not closed by the worker."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return (lambda: None) if name == "close" else getattr(self._db, name)


class FakeFcm:
    """Stands in for Google only: messages are built by the real Firebase SDK.
    `answers[token]` is a list of errors for the next tries; else it's sent."""

    def __init__(self, db):
        self.db, self.sent, self.answers, self.calls = db, [], {}, 0

    def send_each(self, messages, app=None, dry_run=False):
        self.calls += 1
        out = []
        for m in messages:
            errors = self.answers.get(m.token) or []
            if errors:
                out.append(messaging.SendResponse(None, errors.pop(0)))
                continue
            self.sent.append(_json.loads(str(m)))        # exactly what goes over the wire
            out.append(messaging.SendResponse({"name": f"projects/x/messages/{len(self.sent)}"}, None))
        return messaging.BatchResponse(out)

    def to(self, user):
        return [m for m in self.sent if m["token"].startswith(f"tok-{user.id}-")]

    def worker(self):
        done = media_jobs.run_push(lambda: _Session(self.db))
        self.db.expire_all()
        return done

    def rows(self, user):
        self.db.expire_all()
        return self.db.query(models.PushDelivery).filter_by(user_id=user.id).order_by(models.PushDelivery.id).all()

    def make_due(self):
        self.db.query(models.PushDelivery).filter(models.PushDelivery.next_attempt_at.isnot(None)).update(
            {"next_attempt_at": _dt.now(_tz.utc) - _td(seconds=1)}, synchronize_session=False)
        self.db.commit()


@pytest.fixture()
def fcm(monkeypatch, db):
    fake = FakeFcm(db)
    monkeypatch.setattr(notification_service, "send_push", push_service.send_push)
    monkeypatch.setattr(push_service, "_get_firebase_app", lambda: object())
    monkeypatch.setattr(messaging, "send_each", fake.send_each)
    return fake


@pytest.fixture()
def phones(client, make_user):
    """phones("name", "android", "ios") -> a user with those devices registered."""
    def make(name, *platforms, **kw):
        user = make_user(name, **kw)
        client.login(user)
        for p in platforms:
            r = client.post("/api/notifications/device-token", json={"token": f"tok-{user.id}-{p}", "platform": p})
            assert r.status_code == 201, r.text
        return user
    return make


def _dm(client, a, b):
    client.login(a)
    return client.post("/api/chat/conversations", json={"participant_ids": [b.id]}).json()["id"]


def _say(client, who, cid, text):
    client.login(who)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": text})
    assert r.status_code == 201, r.text
    return r.json()


def _post_story(client, who, **form):
    client.login(who)
    from PIL import Image
    buf = _io.BytesIO()
    Image.new("RGB", (40, 60), "red").save(buf, "JPEG")
    r = client.post("/api/stories", files={"file": ("s.jpg", buf.getvalue(), "image/jpeg")}, data=form)
    assert r.status_code == 201, r.text
    return r.json()


# --- messages

def test_push_dm_reaches_android_and_ios_and_status_is_stored(client, fcm, phones, follow):
    a, b = phones("pn_a"), phones("pn_b", "android", "ios")
    follow(b, a)
    msg = _say(client, a, _dm(client, a, b), "see you at 5")
    cid = str(msg["conversation_id"])
    pushes = fcm.to(b)
    assert len(pushes) == 2 and fcm.to(a) == []
    p = pushes[0]
    assert p["notification"] == {"title": "pn_a", "body": "see you at 5"}
    assert (p["data"]["type"], p["data"]["conversation_id"], p["data"]["message_id"]) == ("message", cid, str(msg["id"]))
    ref = f"n{p['data']['notification_id']}"
    # shown by the phone itself while the app is in the background or closed
    assert p["android"]["priority"] == "high"
    assert p["android"]["notification"]["tag"] == ref and p["android"]["notification"]["sound"] == "default"
    assert p["apns"]["headers"]["apns-priority"] == "10" and p["apns"]["headers"]["apns-push-type"] == "alert"
    assert p["apns"]["headers"]["apns-collapse-id"] == ref
    assert p["apns"]["payload"]["aps"] == {"sound": "default", "thread-id": f"chat-{cid}"}

    assert [(r.platform, r.status, r.attempts) for r in fcm.rows(b)] == [("android", "sent", 1), ("ios", "sent", 1)]
    assert all(r.provider_message_id and r.sent_at and r.payload is None for r in fcm.rows(b))
    nid = int(p["data"]["notification_id"])
    client.login(b)
    assert client.get("/api/notifications").json()["items"][0]["id"] == nid                  # history
    body = client.get(f"/api/notifications/{nid}/push-status").json()
    assert body["status"] == "sent" and [d["platform"] for d in body["deliveries"]] == ["android", "ios"]
    assert "tok-" not in str(body)
    client.login(a)
    assert client.get(f"/api/notifications/{nid}/push-status").status_code == 404            # not yours
    client.login(None)
    assert client.get(f"/api/notifications/{nid}/push-status").status_code == 401


def test_push_group_message_names_the_group_and_skips_the_sender(client, fcm, phones, follow):
    a, b, c = phones("pg_a", "android"), phones("pg_b", "android"), phones("pg_c", "ios")
    follow(b, a); follow(c, a); follow(a, b); follow(a, c)
    client.login(a)
    r = client.post("/api/chat/conversations", json={"participant_ids": [b.id, c.id], "is_group": True, "title": "Goa trip"})
    assert r.status_code == 201, r.text
    fcm.sent.clear()
    _say(client, a, r.json()["id"], "tickets booked")
    assert fcm.to(a) == []
    for who in (b, c):
        (p,) = fcm.to(who)
        assert p["notification"] == {"title": "Goa trip", "body": "pg_a: tickets booked"}
        assert p["data"]["is_group"] == "true"


@pytest.mark.parametrize("prefs", [{"messages_enabled": False}, {"push_enabled": False}])
def test_push_respects_message_and_push_switches(client, db, fcm, phones, follow, prefs):
    a, b = phones("pp_a"), phones("pp_b", "android")
    follow(b, a)
    client.put("/api/notifications/preferences", json=prefs)
    _say(client, a, _dm(client, a, b), "hi")
    assert fcm.sent == []
    if "push_enabled" in prefs:      # still in the list, and the status says why nothing was pushed
        assert len(_notes(db, b)) == 1
        assert [(r.status, r.error_code) for r in fcm.rows(b)] == [("skipped", "push_disabled")]
    else:
        assert _notes(db, b) == [] and fcm.rows(b) == []


def test_no_push_for_muted_chat_open_chat_suspended_user(client, db, fcm, phones, follow, monkeypatch):
    a, b = phones("pm_a"), phones("pm_b", "android")
    follow(b, a)
    cid = _dm(client, a, b)
    client.login(b)
    client.post(f"/api/chat/conversations/{cid}/mute")
    _say(client, a, cid, "muted")
    client.login(b)
    client.delete(f"/api/chat/conversations/{cid}/mute")
    monkeypatch.setattr(ws_manager.manager, "is_online", lambda uid: uid == b.id)
    _say(client, a, cid, "chat is open")
    monkeypatch.setattr(ws_manager.manager, "is_online", lambda uid: False)
    b.is_suspended = True; db.commit()
    _say(client, a, cid, "suspended")
    assert fcm.sent == []
    b.is_suspended = False; db.commit()
    _say(client, a, cid, "now")
    assert [p["notification"]["body"] for p in fcm.to(b)] == ["now"]


def test_silent_chat_hidden_from_lock_screen(client, db, fcm, phones, follow):
    a, b = phones("ps_a"), phones("ps_b", "android")
    follow(b, a)
    cid = _dm(client, a, b)
    db.add(models.ConversationMute(user_id=b.id, conversation_id=cid, mute_messages=False, muted_until=_dt.now(_tz.utc) - _td(days=1),
                                   notification_sound="none", vibrate=False, show_on_lock_screen=False))
    db.commit()
    _say(client, a, cid, "quiet")
    (p,) = fcm.to(b)
    assert p["android"]["notification"] == {"tag": f"n{p['data']['notification_id']}", "visibility": "SECRET"}
    assert "sound" not in p["apns"]["payload"]["aps"]


# --- failures, retries, duplicates

def test_dead_token_is_removed_and_other_devices_still_get_it(client, db, fcm, phones, follow):
    a, b = phones("pd_a"), phones("pd_b", "android", "ios")
    follow(b, a)
    fcm.answers[f"tok-{b.id}-android"] = [messaging.UnregisteredError("Requested entity was not found.")]
    cid = _dm(client, a, b)
    _say(client, a, cid, "one")
    assert [(r.platform, r.status, r.error_code) for r in fcm.rows(b)] == [
        ("android", "failed", "unregistered"), ("ios", "sent", None)]
    assert [t.platform.value for t in db.query(models.DeviceToken).filter_by(user_id=b.id)] == ["ios"]
    _say(client, a, cid, "two")
    assert len(fcm.to(b)) == 2      # one per message, ios only


def test_temporary_failure_is_retried_once_it_is_due(client, fcm, phones, follow):
    a, b = phones("pr_a"), phones("pr_b", "android")
    follow(b, a)
    fcm.answers[f"tok-{b.id}-android"] = [fb_errors.UnavailableError("try later")]
    _say(client, a, _dm(client, a, b), "hello")
    (row,) = fcm.rows(b)
    assert (row.status, row.error_code, row.attempts) == ("retry", "unavailable", 1)
    assert fcm.worker() == 0 and fcm.sent == []         # not before its time
    fcm.make_due()
    assert fcm.worker() == 1
    (row,) = fcm.rows(b)
    assert (row.status, row.attempts, row.error_code) == ("sent", 2, None)
    fcm.make_due()
    assert fcm.worker() == 0 and len(fcm.to(b)) == 1    # and never again


def test_retry_stops_after_five_tries_and_when_already_read(client, fcm, phones, follow):
    a, b = phones("pf_a"), phones("pf_b", "android")
    follow(b, a)
    cid = _dm(client, a, b)
    fcm.answers[f"tok-{b.id}-android"] = [fb_errors.UnavailableError("down")] * 6
    _say(client, a, cid, "one")
    for _ in range(6):
        fcm.make_due(); fcm.worker()
    (row,) = fcm.rows(b)
    assert (row.status, row.attempts, row.payload) == ("failed", 5, None)
    _say(client, a, cid, "two")
    client.login(b)
    client.put("/api/notifications/read-all")
    fcm.make_due(); fcm.worker()
    assert (fcm.rows(b)[1].status, fcm.rows(b)[1].error_code) == ("skipped", "already_read")
    assert fcm.sent == []


def test_push_left_by_a_crash_is_sent_by_the_worker_once(client, db, fcm, phones, follow, monkeypatch):
    a, b = phones("pc_a"), phones("pc_b", "android")
    follow(b, a)

    async def crash(*_):
        return None
    from app.routers import chat_routes
    monkeypatch.setattr(chat_routes, "deliver", crash)
    _say(client, a, _dm(client, a, b), "hello")
    assert [r.status for r in fcm.rows(b)] == ["pending"] and fcm.sent == []
    assert fcm.worker() == 0        # its lease is still running
    fcm.make_due()
    fcm.worker(); fcm.worker()
    assert len(fcm.to(b)) == 1 and [r.status for r in fcm.rows(b)] == ["sent"]


def test_server_without_firebase_says_so_and_nothing_breaks(client, db, fcm, phones, follow, monkeypatch):
    monkeypatch.setattr(push_service, "_get_firebase_app", lambda: None)
    a, b = phones("pw_a"), phones("pw_b", "android")
    follow(b, a)
    _say(client, a, _dm(client, a, b), "hello")
    assert len(_notes(db, b)) == 1
    assert [(r.status, r.error_code) for r in fcm.rows(b)] == [("skipped", "fcm_not_configured")]


# --- device tokens

@pytest.mark.parametrize("token", ["ExponentPushToken[abc]", "ab" * 32, "   "])
def test_tokens_firebase_cannot_use_are_refused(client, make_user, db, token):
    client.login(make_user("tk_me"))
    assert client.post("/api/notifications/device-token", json={"token": token, "platform": "ios"}).status_code == 400
    assert db.query(models.DeviceToken).count() == 0


def test_device_token_auth_moves_between_accounts_and_removal(client, db, fcm, phones, make_user, follow):
    a, b, c = make_user("tk_a"), make_user("tk_b"), make_user("tk_c")
    body = {"token": "shared-phone", "platform": "android"}
    client.login(None)
    assert client.post("/api/notifications/device-token", json=body).status_code == 401
    assert client.request("DELETE", "/api/notifications/device-token", json={"token": "shared-phone"}).status_code == 401
    for who in (a, b):      # same phone, second account signs in
        client.login(who)
        assert client.post("/api/notifications/device-token", json=body).status_code == 201
    assert [t.user_id for t in db.query(models.DeviceToken)] == [b.id]
    follow(a, c); follow(b, c)
    _say(client, c, _dm(client, c, a), "for a"); assert fcm.sent == []
    _say(client, c, _dm(client, c, b), "for b"); assert len(fcm.sent) == 1
    client.login(a)         # not a's any more: answers 200, removes nothing
    assert client.request("DELETE", "/api/notifications/device-token", json={"token": "shared-phone"}).status_code == 200
    assert db.query(models.DeviceToken).count() == 1
    client.login(b)
    assert client.request("DELETE", "/api/notifications/device-token", json={"token": "shared-phone"}).status_code == 200
    assert db.query(models.DeviceToken).count() == 0


def test_logout_on_the_last_session_stops_push(client, db, phones):
    from app.auth import create_refresh_token
    me = phones("lo_me", "android", "ios")
    one, two = create_refresh_token(db, me.id), create_refresh_token(db, me.id)
    client.post("/api/auth/logout", json={"refresh_token": one})
    assert db.query(models.DeviceToken).filter_by(user_id=me.id).count() == 2      # still logged in elsewhere
    client.post("/api/auth/logout", json={"refresh_token": two})
    assert db.query(models.DeviceToken).filter_by(user_id=me.id).count() == 0


# --- stories

def test_new_story_goes_to_followers_who_want_it_once(client, db, fcm, phones, make_user, follow):
    author = phones("st_author", "android")
    fan, muted, off, stranger, blocked, named = (phones(f"st_{n}", "android") for n in
                                                  ("fan", "muted", "off", "stranger", "blocked", "named"))
    for u in (fan, muted, off, blocked, named):
        follow(u, author)
    follow(author, named)
    db.add_all([models.UserMute(muter_id=muted.id, muted_id=author.id, mute_stories=True, mute_posts=False),
                models.UserBlock(blocker_id=author.id, blocked_id=blocked.id),
                models.NotificationPreference(user_id=off.id, stories_enabled=False)])
    db.commit()
    story = _post_story(client, author, mention_user_ids=f"{named.id},{named.id}")
    assert [p["notification"]["body"] for p in fcm.sent] == ["st_author mentioned you in their story"]     # once, though listed twice
    assert fcm.sent[0]["data"]["event"] == "story_mention"

    fcm.sent.clear()
    assert fcm.worker() == 1
    assert [p["token"] for p in fcm.sent] == [f"tok-{fan.id}-android"]
    p = fcm.sent[0]
    assert p["notification"] == {"title": "st_author", "body": "st_author added a new story"}
    assert (p["data"]["type"], p["data"]["event"], p["data"]["story_id"]) == ("story", "new_story", str(story["id"]))
    assert 86000 < int(p["android"]["ttl"].rstrip("s")) <= 86400 and "apns-expiration" in p["apns"]["headers"]
    assert [r.status for r in fcm.rows(fan)] == ["sent"]

    # the same job again (worker restarted), then a second story right after
    assert notification_service.notify_new_story(db, story["id"]) == 0
    second = _post_story(client, author)
    fcm.worker()
    assert len(fcm.to(fan)) == 1 and len(_notes(db, fan, target_type="story")) == 1
    # later, a new story is news again
    db.query(models.Notification).filter_by(user_id=fan.id).update({"created_at": _dt.now(_tz.utc) - _td(hours=4)}); db.commit()
    assert notification_service.notify_new_story(db, second["id"]) >= 1
    assert len(fcm.to(fan)) == 2


def test_close_friends_draft_and_reshared_stories(client, db, fcm, phones, follow):
    author, close, fan = phones("cf_author"), phones("cf_close", "android"), phones("cf_fan", "android")
    follow(close, author); follow(fan, author)
    db.add(models.CloseFriend(owner_id=author.id, friend_id=close.id)); db.commit()
    _post_story(client, author, close_friends_only="true")
    fcm.worker()
    assert len(fcm.to(close)) == 1 and fcm.to(fan) == []        # never tells the others that it exists

    draft = models.StoryDraft(user_id=author.id, media_url="/static/a.jpg", media_type=models.MediaType.image)
    db.add(draft); db.commit()
    client.login(author)
    assert client.post(f"/api/stories/drafts/{draft.id}/publish").status_code == 201
    fcm.worker()
    assert len(fcm.to(fan)) == 1 and len(fcm.to(close)) == 1    # close: had one a moment ago


def test_deleted_or_expired_story_tells_nobody(client, db, fcm, phones, follow):
    author, fan = phones("ex_author"), phones("ex_fan", "android")
    follow(fan, author)
    gone = _post_story(client, author)
    client.delete(f"/api/stories/{gone['id']}")
    old = _post_story(client, author)
    db.query(models.Story).filter_by(id=old["id"]).update({"expires_at": _dt.now(_tz.utc) - _td(minutes=1)}); db.commit()
    fcm.worker()
    assert fcm.sent == [] and _notes(db, fan) == []


def test_story_job_that_breaks_half_way_goes_on_without_repeating(client, db, fcm, phones, follow, monkeypatch):
    author = phones("jb_author")
    fans = [phones(f"jb_fan{i}", "android") for i in range(4)]
    for f in fans:
        follow(f, author)
    _post_story(client, author)
    monkeypatch.setattr(notification_service, "STORY_BATCH", 2)
    real, calls = push_service.deliver, []

    def breaks_on_second_batch(db_, ids):
        calls.append(ids)
        if len(calls) == 2:
            raise RuntimeError("database went away")
        return real(db_, ids)

    monkeypatch.setattr(push_service, "deliver", breaks_on_second_batch)
    fcm.worker()
    job = db.query(models.MediaProcessingJob).filter_by(kind=media_jobs.PUSH_JOB).one()
    assert (job.status, job.attempts) == ("queued", 1)
    job.next_attempt_at = None; db.commit()
    fcm.make_due()
    fcm.worker()
    assert job.status == "completed" and [len(fcm.to(f)) for f in fans] == [1, 1, 1, 1]


def test_mention_is_not_sent_to_someone_who_does_not_allow_it(client, db, fcm, phones, monkeypatch):
    from app.services import privacy_service
    author, private = phones("ma_author"), phones("ma_private", "android")
    monkeypatch.setattr(privacy_service, "can_mention", lambda *a, **k: False)
    _post_story(client, author, mention_user_ids=str(private.id))
    assert fcm.sent == [] and _notes(db, private) == [] and db.query(models.Message).count() == 0


def test_story_reply_push_follows_the_chat_settings(client, db, fcm, phones, follow):
    owner, fan = phones("sr_owner", "ios"), phones("sr_fan")
    follow(fan, owner); follow(owner, fan)
    story = _story(db, owner)
    client.login(fan)
    reply = client.post(f"/api/stories/{story.id}/reply", json={"content": "love this"}).json()
    (p,) = fcm.to(owner)
    assert p["notification"] == {"title": "sr_fan", "body": "sr_fan replied to your story: love this"}
    assert (p["data"]["type"], p["data"]["event"], p["data"]["conversation_id"]) == ("story", "story_reply", str(reply["conversation_id"]))
    client.login(owner)
    client.post(f"/api/chat/conversations/{reply['conversation_id']}/mute")
    client.login(fan)
    assert client.post(f"/api/stories/{story.id}/reply", json={"content": "again"}).status_code == 201
    assert len(fcm.to(owner)) == 1 and len(_notes(db, owner)) == 1


def test_same_story_reaction_twice_notifies_once(client, db, fcm, phones, follow):
    owner, fan = phones("rx_owner", "android"), phones("rx_fan")
    follow(fan, owner)
    story = _story(db, owner)
    client.login(fan)
    for _ in range(2):
        assert client.post(f"/api/stories/{story.id}/react", json={"emoji": "🔥"}).status_code == 200
    assert len(fcm.to(owner)) == 1 and len(_notes(db, owner)) == 1


# --- collaboration

@pytest.mark.parametrize("answer, kind, text", [
    ("accept", "collaboration_accepted", "accepted your collaboration request"),
    ("reject", "collaboration_rejected", "declined your collaboration request")])
def test_collaboration_invitation_and_answer_push(client, db, fcm, phones, answer, kind, text):
    a, b = phones("co_a", "ios"), phones("co_b", "android")
    client.login(a)
    r = client.post("/api/creator-collaborations", json={"partner_user_id": b.id, "message": "reel?"})
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert client.post("/api/creator-collaborations", json={"partner_user_id": b.id}).status_code == 409
    (p,) = fcm.to(b)
    assert p["notification"] == {"title": "co_a", "body": "co_a invited you to collaborate"}
    assert (p["data"]["type"], p["data"]["target_type"], p["data"]["target_id"]) == ("collaboration_request", "collab_request", str(rid))
    client.login(b)
    assert client.post(f"/api/creator-collaborations/{rid}/{answer}").status_code == 200
    assert client.post(f"/api/creator-collaborations/{rid}/{answer}").status_code == 409
    (p,) = fcm.to(a)
    assert p["data"]["type"] == kind and p["notification"]["body"] == f"co_b {text}"


def test_two_answers_at_the_same_moment_notify_and_pay_once(client, db, fcm, phones):
    from app.services import collaboration_service as cs
    a, b = phones("cr_a", "android"), phones("cr_b")
    row = models.CreatorCollaborationRequest(requester_id=a.id, partner_id=b.id, proposed_amount_cents=500,
                                             status=models.CollaborationStatus.pending)
    db.add(row); db.commit()
    assert row.status == models.CollaborationStatus.pending
    # the other server process answers after this one has read the row
    db.query(models.CreatorCollaborationRequest).filter_by(id=row.id).update(
        {"status": models.CollaborationStatus.accepted}, synchronize_session=False)
    with pytest.raises(Exception) as exc:
        asyncio.run(cs.accept_request(db, row, b))
    assert exc.value.status_code == 409
    assert fcm.sent == [] and db.query(models.CreatorEarning).count() == 0


def test_collaboration_switch_off(client, db, fcm, phones):
    a, b = phones("cs_a"), phones("cs_b", "android")
    client.put("/api/notifications/preferences", json={"collaboration_requests_enabled": False})
    client.login(a)
    assert client.post("/api/creator-collaborations", json={"partner_user_id": b.id}).status_code == 201
    assert fcm.sent == [] and _notes(db, b) == []


def test_brand_offer_and_answer_push(client, db, fcm, phones):
    brand, creator = phones("br_brand", "android"), phones("br_creator", "ios")
    offers = []
    for answer in ("accept", "reject"):
        client.login(brand)
        r = client.post("/api/brand-collaborations", json={"creator_user_id": creator.id, "brand_name": "Acme",
                                                           "campaign_title": f"Diwali {answer}", "offer_amount_cents": 1000})
        assert r.status_code == 201, r.text
        offers.append(r.json()["id"])
        client.login(creator)
        assert client.post(f"/api/brand-collaborations/{offers[-1]}/{answer}").status_code == 200
    assert [p["data"]["type"] for p in fcm.to(creator)] == ["brand_collaboration_offer"] * 2
    assert [p["data"]["type"] for p in fcm.to(brand)] == ["brand_collaboration_accepted", "brand_collaboration_rejected"]


def _brand_offer(client, brand, creator):
    client.login(brand)
    r = client.post("/api/brand-collaborations", json={"creator_user_id": creator.id, "brand_name": "Acme",
                                                       "campaign_title": "Diwali", "offer_amount_cents": 1000})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_cancelled_brand_offer_tells_the_creator_once(client, db, fcm, phones):
    brand, creator = phones("bc_brand", "android"), phones("bc_creator", "ios")
    offer = _brand_offer(client, brand, creator)
    client.login(creator)
    assert client.post(f"/api/brand-collaborations/{offer}/cancel").status_code == 403
    client.login(brand)
    r = client.post(f"/api/brand-collaborations/{offer}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert client.post(f"/api/brand-collaborations/{offer}/cancel").status_code == 409

    _, p = fcm.to(creator)
    assert p["notification"] == {"title": "bc_brand", "body": "bc_brand cancelled their brand collaboration offer"}
    data = p["data"]
    assert (data["event"], data["type"], data["screen"]) == ("brand_collaboration_cancelled", "other", "brand_collaboration_offer")
    assert (data["target_type"], data["target_id"]) == ("brand_collab_offer", str(offer))
    assert fcm.to(brand) == [] and _notes(db, brand) == []
    client.login(creator)
    item = client.get("/api/notifications").json()["items"][0]
    assert (item["event"], item["target_id"], item["is_read"]) == ("brand_collaboration_cancelled", offer, False)


def test_an_answered_brand_offer_cannot_be_cancelled(client, db, fcm, phones):
    brand, creator = phones("ba_brand"), phones("ba_creator", "android")
    offer = _brand_offer(client, brand, creator)
    client.login(creator)
    assert client.post(f"/api/brand-collaborations/{offer}/accept").status_code == 200
    client.login(brand)
    assert client.post(f"/api/brand-collaborations/{offer}/cancel").status_code == 409
    assert [p["data"]["event"] for p in fcm.to(creator)] == ["brand_collaboration_offer"]


def test_cancelled_brand_offer_respects_the_collaboration_switch(client, db, fcm, phones):
    brand, creator = phones("bs_brand"), phones("bs_creator", "android")
    client.login(creator)
    client.put("/api/notifications/preferences", json={"collaboration_requests_enabled": False})
    offer = _brand_offer(client, brand, creator)
    assert client.post(f"/api/brand-collaborations/{offer}/cancel").status_code == 200
    assert fcm.to(creator) == [] and _notes(db, creator) == []


def test_notifications_of_the_same_second_are_newest_first(client, db, make_user):
    me, other = make_user("or_me"), make_user("or_other")
    same = _dt(2026, 12, 30, 9, 0, tzinfo=_tz.utc)
    for i in range(5):
        db.add(models.Notification(user_id=me.id, actor_id=other.id, type=models.NotificationType.other, message=f"n{i}", created_at=same))
        db.commit()
    client.login(me)
    pages = [client.get("/api/notifications", params={"limit": 2, "offset": o}).json()["items"] for o in (0, 2, 4)]
    assert [n["message"] for page in pages for n in page] == ["n4", "n3", "n2", "n1", "n0"]

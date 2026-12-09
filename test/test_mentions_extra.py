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
    from app.routers import story_routes
    from app.services import notification_service
    sent = []
    monkeypatch.setattr(story_routes, "send_push", lambda tokens, **kw: sent.append(kw))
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

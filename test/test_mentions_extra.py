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

"""POST /api/share/internal with content_type="video" (long-form Videos).
Long videos are shared by `content_uid` (their video_uid) only and never
come back with a numeric id (29 Dec)."""

import pytest

from app import models


@pytest.fixture()
def make_video(db):
    counter = {"n": 0}

    def _make(owner, **kwargs):
        counter["n"] += 1
        fields = dict(
            user_id=owner.id, video_uid=f"share-vid-{counter['n']}", title="My long video",
            description="desc", video_url="/static/videos/long.mp4",
            thumbnail_url="/static/thumbnails/long.jpg", mime_type="video/mp4",
            duration_seconds=125.0, width=1280, height=720, file_size=10,
        )
        fields.update(kwargs)
        row = models.Video(**fields)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row

    return _make


def _share(client, **body):
    return client.post("/api/share/internal", json=body)


def test_share_video_by_uid_creates_chat_card_and_share_row(client, db, make_user, make_video, follow):
    sender, friend = make_user("sender"), make_user("friend")
    follow(friend, sender)
    video = make_video(sender)

    client.login(sender)
    r = _share(client, content_type="video", content_uid=video.video_uid, recipient_ids=[friend.id])
    assert r.status_code == 201, r.text
    body = r.json()
    msg = body["messages"][0]
    assert msg["shared_video_uid"] == video.video_uid and "shared_video_id" not in msg
    assert msg["shared_reel_uid"] is None and msg["shared_post_id"] is None
    card = msg["shared_video"]
    assert card["is_available"] is True
    assert card["video_uid"] == video.video_uid
    assert card["video_url"] == "/static/videos/long.mp4"
    assert card["thumbnail_url"] == "/static/thumbnails/long.jpg"
    assert card["title"] == "My long video" and card["duration_seconds"] == 125.0
    assert card["user"]["username"] == "sender" and "video_id" not in card
    assert body["shares"][0]["content_type"] == "video"
    assert body["shares"][0]["content_uid"] == video.video_uid and "content_id" not in body["shares"][0]
    # the share row still links the video by its database id internally
    assert db.query(models.Share).filter_by(content_type=models.ShareContentType.video, content_id=video.id).count() == 1

    # Recipient sees it in the thread, with the conversation preview text.
    client.login(friend)
    convos = client.get("/api/chat/conversations").json()["items"]
    items = client.get(f"/api/chat/conversations/{convos[0]['id']}/messages").json()["items"]
    shared = [m for m in items if m.get("shared_video")]
    assert len(shared) == 1 and shared[0]["shared_video"]["video_uid"] == video.video_uid
    assert shared[0]["shared_video_uid"] == video.video_uid and "video_id" not in shared[0]["shared_video"]


def test_share_video_by_numeric_id_is_refused(client, db, make_user, make_video):
    sender, friend = make_user("s"), make_user("f")
    video = make_video(sender)
    client.login(sender)
    r = _share(client, content_type="video", content_id=video.id, recipient_ids=[friend.id])
    assert r.status_code == 422 and "UID" in r.json()["message"], r.text
    r = _share(client, content_type="video", content_id=video.id, content_uid=video.video_uid, recipient_ids=[friend.id])
    assert r.status_code == 422
    assert db.query(models.Share).count() == 0 and db.query(models.Message).count() == 0


def test_share_video_validation(client, make_user, make_video):
    sender, friend, owner = make_user("s"), make_user("f"), make_user("o")
    client.login(sender)
    assert _share(client, content_type="video", content_uid="no-such-video", recipient_ids=[friend.id]).status_code == 404
    assert _share(client, content_type="video", recipient_ids=[friend.id]).status_code == 422
    private = make_video(owner, visibility="private")
    assert _share(client, content_type="video", content_uid=private.video_uid, recipient_ids=[friend.id]).status_code == 404
    draft = make_video(owner, upload_status="DRAFT")
    assert _share(client, content_type="video", content_uid=draft.video_uid, recipient_ids=[friend.id]).status_code == 404
    locked = make_video(owner, allow_sharing=False)
    assert _share(client, content_type="video", content_uid=locked.video_uid, recipient_ids=[friend.id]).status_code == 403
    client.login(None)
    assert _share(client, content_type="video", content_uid=locked.video_uid, recipient_ids=[friend.id]).status_code == 401
    # owner may still share their own private video
    client.login(owner)
    assert _share(client, content_type="video", content_uid=private.video_uid, recipient_ids=[friend.id]).status_code == 201


def test_shared_video_card_unavailable_after_video_goes_private(client, db, make_user, make_video):
    sender, friend = make_user("s"), make_user("f")
    video = make_video(sender)
    client.login(sender)
    cid = _share(client, content_type="video", content_uid=video.video_uid, recipient_ids=[friend.id]).json()["messages"][0]["conversation_id"]
    video.visibility = "private"
    db.commit()
    client.login(friend)
    items = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    card = next(m["shared_video"] for m in items if m.get("shared_video_uid"))
    assert card == {**card, "is_available": False, "video_url": None, "user": None}
    assert card["video_uid"] == video.video_uid and "video_id" not in card


def test_post_and_reel_sharing_unchanged(client, make_user, make_post, make_reel):
    sender, friend = make_user("s"), make_user("f")
    client.login(sender)
    p = _share(client, content_type="post", content_id=make_post(sender).id, recipient_ids=[friend.id])
    r = _share(client, content_type="reel", content_uid=make_reel(sender).video_uid, recipient_ids=[friend.id])
    assert p.status_code == r.status_code == 201
    assert p.json()["messages"][0]["shared_post"]["is_available"] is True
    assert r.json()["messages"][0]["shared_reel"]["is_available"] is True
    assert p.json()["messages"][0]["shared_video_uid"] is None
    # posts keep their numeric content_id in the share rows; reels carry their UID
    assert p.json()["shares"][0]["content_id"] > 0 and "content_uid" not in p.json()["shares"][0]
    assert r.json()["shares"][0]["content_uid"] and "content_id" not in r.json()["shares"][0]
    # content_uid is not valid for posts
    assert _share(client, content_type="post", content_uid="x", recipient_ids=[friend.id]).status_code == 422

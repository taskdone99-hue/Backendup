"""POST /api/share/internal with content_type="video" (long-form Videos)."""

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


def test_share_video_by_id_creates_chat_card_and_share_row(client, make_user, make_video, follow):
    sender, friend = make_user("sender"), make_user("friend")
    follow(friend, sender)
    video = make_video(sender)

    client.login(sender)
    r = _share(client, content_type="video", content_id=video.id, recipient_ids=[friend.id])
    assert r.status_code == 201, r.text
    body = r.json()
    msg = body["messages"][0]
    assert msg["shared_video_id"] == video.id
    assert msg["shared_reel_id"] is None and msg["shared_post_id"] is None
    card = msg["shared_video"]
    assert card["is_available"] is True
    assert card["video_uid"] == video.video_uid
    assert card["video_url"] == "/static/videos/long.mp4"
    assert card["thumbnail_url"] == "/static/thumbnails/long.jpg"
    assert card["title"] == "My long video" and card["duration_seconds"] == 125.0
    assert card["user"]["username"] == "sender"
    assert body["shares"][0]["content_type"] == "video"
    assert body["shares"][0]["content_id"] == video.id

    # Recipient sees it in the thread, with the conversation preview text.
    client.login(friend)
    convos = client.get("/api/chat/conversations").json()["items"]
    items = client.get(f"/api/chat/conversations/{convos[0]['id']}/messages").json()["items"]
    shared = [m for m in items if m.get("shared_video")]
    assert len(shared) == 1 and shared[0]["shared_video"]["video_id"] == video.id


def test_share_video_by_uid(client, make_user, make_video):
    sender, friend = make_user("s"), make_user("f")
    video = make_video(sender)
    client.login(sender)
    r = _share(client, content_type="video", content_uid=video.video_uid, recipient_ids=[friend.id])
    assert r.status_code == 201, r.text
    assert r.json()["messages"][0]["shared_video_id"] == video.id
    assert r.json()["shares"][0]["content_id"] == video.id


def test_share_video_validation(client, make_user, make_video):
    sender, friend, owner = make_user("s"), make_user("f"), make_user("o")
    client.login(sender)
    assert _share(client, content_type="video", content_id=999, recipient_ids=[friend.id]).status_code == 404
    assert _share(client, content_type="video", recipient_ids=[friend.id]).status_code == 400
    private = make_video(owner, visibility="private")
    assert _share(client, content_type="video", content_id=private.id, recipient_ids=[friend.id]).status_code == 404
    draft = make_video(owner, upload_status="DRAFT")
    assert _share(client, content_type="video", content_id=draft.id, recipient_ids=[friend.id]).status_code == 404
    locked = make_video(owner, allow_sharing=False)
    assert _share(client, content_type="video", content_id=locked.id, recipient_ids=[friend.id]).status_code == 403
    # owner may still share their own private video
    client.login(owner)
    assert _share(client, content_type="video", content_id=private.id, recipient_ids=[friend.id]).status_code == 201


def test_shared_video_card_unavailable_after_video_goes_private(client, db, make_user, make_video):
    sender, friend = make_user("s"), make_user("f")
    video = make_video(sender)
    client.login(sender)
    cid = _share(client, content_type="video", content_id=video.id, recipient_ids=[friend.id]).json()["messages"][0]["conversation_id"]
    video.visibility = "private"
    db.commit()
    client.login(friend)
    items = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    card = next(m["shared_video"] for m in items if m.get("shared_video_id"))
    assert card == {**card, "is_available": False, "video_url": None, "user": None}


def test_post_and_reel_sharing_unchanged(client, make_user, make_post, make_reel):
    sender, friend = make_user("s"), make_user("f")
    client.login(sender)
    p = _share(client, content_type="post", content_id=make_post(sender).id, recipient_ids=[friend.id])
    r = _share(client, content_type="reel", content_id=make_reel(sender).id, recipient_ids=[friend.id])
    assert p.status_code == r.status_code == 201
    assert p.json()["messages"][0]["shared_post"]["is_available"] is True
    assert r.json()["messages"][0]["shared_reel"]["is_available"] is True
    assert p.json()["messages"][0]["shared_video_id"] is None
    # content_uid is not valid for posts
    assert _share(client, content_type="post", content_uid="x", recipient_ids=[friend.id]).status_code == 400

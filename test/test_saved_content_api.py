"""GET /api/saved — posts, reels and long videos with filtering + pagination."""

from datetime import datetime, timedelta, timezone

import pytest

from app import models


@pytest.fixture()
def world(db, make_user, make_post, make_reel):
    me, creator = make_user("me"), make_user("creator")
    creator.avatar_url = "/static/avatars/c.jpg"
    post = make_post(creator, caption="a post", media_url="/static/posts/p.jpg")
    reel = make_reel(creator, video_url="/static/reels/r.mp4", thumbnail_url="/static/thumbnails/r.jpg",
                     caption="a reel", duration_seconds=12.5, video_uid="reel-uid-1")
    video = models.Video(user_id=creator.id, video_uid="vid-uid-1", title="a video",
                         video_url="/static/videos/v.mp4", thumbnail_url="/static/thumbnails/v.jpg",
                         duration_seconds=300, width=1920, height=1080, file_size=1)
    db.add(video)
    db.commit()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db.add_all([
        models.SavedItem(user_id=me.id, target_type=models.SavedItemType.post, target_id=post.id,
                         created_at=base),
        models.SavedItem(user_id=me.id, target_type=models.SavedItemType.reel, target_id=reel.id,
                         created_at=base + timedelta(minutes=1)),
        models.VideoSavedItem(user_id=me.id, video_id=video.id, created_at=base + timedelta(minutes=2)),
    ])
    db.commit()
    return dict(me=me, creator=creator, post=post, reel=reel, video=video)


def test_all_mixes_posts_reels_videos_newest_first(client, world):
    client.login(world["me"])
    r = client.get("/api/saved")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3 and body["category"] == "all" and body["has_more"] is False
    assert [i["type"] for i in body["items"]] == ["video", "reel", "post"]

    video, reel, post = body["items"]
    assert video["video"]["video_uid"] == "vid-uid-1"
    assert video["video"]["user"]["username"] == "creator"
    assert video["preview"] == {
        **video["preview"], "content_type": "video", "uid": "vid-uid-1", "title": "a video",
        "media_url": "/static/videos/v.mp4", "thumbnail_url": "/static/thumbnails/v.jpg",
        "media_type": "video", "duration_seconds": 300.0, "width": 1920, "height": 1080,
    }
    assert video["preview"]["creator"] == {
        "id": world["creator"].id, "username": "creator", "full_name": None,
        "avatar_url": "/static/avatars/c.jpg", "is_following": False,
    }
    assert reel["preview"]["thumbnail_url"] == "/static/thumbnails/r.jpg"
    assert reel["preview"]["media_url"] == "/static/reels/r.mp4"
    assert reel["preview"]["uid"] == "reel-uid-1" and reel["reel"]["id"] == world["reel"].id
    assert post["preview"]["media_url"] == post["preview"]["thumbnail_url"] == "/static/posts/p.jpg"
    assert post["preview"]["media_type"] == "image" and post["post"]["id"] == world["post"].id


@pytest.mark.parametrize("category,expected", [
    ("posts", ["post"]), ("post", ["post"]), ("reels", ["reel"]),
    ("videos", ["video"]), ("video", ["video"]), ("audio", []),
])
def test_category_filter(client, world, category, expected):
    client.login(world["me"])
    body = client.get(f"/api/saved?category={category}").json()
    assert [i["type"] for i in body["items"]] == expected
    assert body["total"] == len(expected)


def test_pagination_across_both_tables(client, world):
    client.login(world["me"])
    p1 = client.get("/api/saved?limit=2&offset=0").json()
    p2 = client.get("/api/saved?limit=2&offset=2").json()
    assert [i["type"] for i in p1["items"]] == ["video", "reel"] and p1["has_more"] is True
    assert [i["type"] for i in p2["items"]] == ["post"] and p2["has_more"] is False
    assert p1["total"] == p2["total"] == 3
    assert client.get("/api/saved?category=bogus").status_code == 400
    assert client.get("/api/saved?limit=0").status_code == 400


def test_video_that_went_private_drops_out(client, db, world):
    world["video"].visibility = "private"
    db.commit()
    client.login(world["me"])
    body = client.get("/api/saved?category=videos").json()
    assert body["total"] == 0 and body["items"] == []


def test_save_and_unsave_video_through_saved_api_uses_video_saved_items(client, db, make_user, world):
    other = make_user("other")
    client.login(other)
    vid = world["video"].id
    assert client.post("/api/saved", json={"target_type": "video", "target_id": vid}).status_code == 201
    assert db.query(models.VideoSavedItem).filter_by(user_id=other.id, video_id=vid).count() == 1
    assert db.query(models.SavedItem).filter_by(user_id=other.id).count() == 0
    assert client.get("/api/saved?category=videos").json()["total"] == 1
    # same row the legacy endpoint reads
    assert client.get("/api/videos/saved").json()["items"][0]["user"]["username"] == "creator"
    assert client.delete(f"/api/saved?target_type=video&target_id={vid}").status_code == 200
    assert client.get("/api/saved?category=videos").json()["total"] == 0
    assert client.post("/api/saved", json={"target_type": "video", "target_id": 9999}).status_code == 404

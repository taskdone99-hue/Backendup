"""Every feed and list of reels names them by `reel_uid`: never `video_uid`
(a long video's UID) and never a numeric reel id."""
import json
from datetime import datetime, timezone

import pytest

from app import models


@pytest.fixture()
def world(client, db, make_user, make_reel):
    me, other = make_user("rf_me"), make_user("rf_other")
    place = models.Location(name="Goa")
    sound = models.Audio(title="goa song", audio_url="/static/audio/a.m4a", duration_seconds=10)
    db.add_all([place, sound]); db.commit()
    kw = dict(title="goa", caption="goa", audio_id=sound.id, location_id=place.id, location_name="Goa")
    original = make_reel(me, **kw)
    remix = make_reel(me, remixed_from_id=original.id, **kw)
    db.add_all([models.Follow(follower_id=me.id, following_id=other.id),
                models.ReelTag(reel_id=remix.id, user_id=other.id, is_approved=True)]
               + [models.SavedItem(user_id=me.id, target_type=models.SavedItemType.reel, target_id=r.id) for r in (original, remix)]
               + [models.Like(user_id=other.id, target_type=models.LikeTargetType.reel, target_id=r.id) for r in (original, remix)])
    folder = models.SavedCollection(user_id=me.id, name="Goa")
    db.add(folder); db.commit()
    db.add_all([models.SavedCollectionItem(collection_id=folder.id, saved_item_id=i.id) for i in db.query(models.SavedItem)])
    db.commit()
    client.login(me)
    return {"me": me, "other": other, "original": original, "remix": remix, "sound": sound, "place": place, "folder": folder}


FEEDS = {
    "/api/reels/feed": None, "/api/reels/home": None, "/api/reels/trending": None,
    "/api/reels/uid/{original}/remixes": None, "/api/videos/uid/{original}/remixes": None,
    "/api/audio/{sound}/reels": None, "/api/users/{me}/reels": None, "/api/users/{me}/saved/reels": None,
    "/api/locations/{place}/reels": None,
    "/api/saved": "reel", "/api/saved/collections/{folder}": "reel", "/api/users/{other}/tagged": "reel",
    "/api/explore/search?query=goa": "reels",
}


def reels_of(client, world, path):
    ids = {k: getattr(v, "video_uid", None) or v.id for k, v in world.items()}
    r = client.get(path.format(**ids))
    assert r.status_code == 200, r.text
    body = r.json()
    if FEEDS[path] == "reels":
        return body["reels"]["items"]
    return [i["reel"] if FEEDS[path] else i for i in body["items"]]


@pytest.mark.parametrize("path", FEEDS)
def test_feeds_return_reel_uid(client, world, path):
    reels = reels_of(client, world, path)
    both = {world["original"].video_uid, world["remix"].video_uid}
    uids = {r["reel_uid"] for r in reels}
    assert uids and uids <= both
    if path not in ("/api/reels/uid/{original}/remixes", "/api/videos/uid/{original}/remixes", "/api/users/{other}/tagged"):
        assert uids == both
    for reel in reels:
        assert '"video_uid"' not in json.dumps(reel)              # nor in remix_of
        assert not {"id", "reel_id", "remixed_from_id"} & set(reel)


@pytest.mark.parametrize("path", [p for p in FEEDS if "explore" not in p and "locations" not in p])
def test_the_original_of_a_remix_too(client, world, path):
    remix = next(r for r in reels_of(client, world, path) if r["reel_uid"] == world["remix"].video_uid)
    assert remix["remix_of"]["reel_uid"] == remix["remixed_from_uid"] == world["original"].video_uid
    assert remix["remix_of"]["user"]["username"] == "rf_me" and remix["remix_of"]["title"] == "goa"


def test_only_the_name_of_the_uid_differs_from_the_detail(client, world):
    item = next(r for r in client.get("/api/reels/feed").json()["items"] if r["reel_uid"] == world["remix"].video_uid)
    detail = client.get(f"/api/reels/uid/{item['reel_uid']}").json()
    detail["reel_uid"] = detail.pop("video_uid")
    detail["remix_of"]["reel_uid"] = detail["remix_of"].pop("video_uid")
    assert item == detail


def test_long_videos_keep_video_uid(client, db, world):
    db.add(models.Video(user_id=world["me"].id, video_uid="3f0b7a52-1111-4222-8333-444455556666", title="goa", video_url="/static/v.mp4",
                        file_size=1, upload_status="PUBLISHED", visibility="public", orientation="horizontal", tags=[],
                        tag_user_ids=[], created_at=datetime.now(timezone.utc))); db.commit()
    for items in (client.get("/api/videos/feed").json()["items"],
                  client.get("/api/explore/search?query=goa").json()["videos"]["items"]):
        assert [v["video_uid"] for v in items] == ["3f0b7a52-1111-4222-8333-444455556666"]
        assert "reel_uid" not in items[0]


def test_openapi_documents_reel_uid(client):
    spec = client.get("/openapi.json").json()
    item = spec["components"]["schemas"]["ReelFeedItemOut"]["properties"]
    assert "reel_uid" in item and "video_uid" not in item and "id" not in item
    for path in ("/api/reels/feed", "/api/reels/home", "/api/reels/trending"):
        assert "PaginatedReelFeedResponse" in json.dumps(spec["paths"][path]["get"]["responses"]["200"])

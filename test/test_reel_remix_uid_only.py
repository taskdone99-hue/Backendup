"""Reels and remix APIs are addressed by UID only (23 Dec).

* No reel / remix route takes a numeric reel or video id any more; the old
  paths answer 404 (or 405 where another method shares the path).
* New UID routes for what had no UID version: reel tags, the Share Reel
  audience-options picker, the share link + public /r/ page, and the settings
  of a PUBLISHED reel (/api/reel-tools/uid/{reel_uid}/...).
* The UID routes keep the response formats of the removed ID routes.
"""
import re

import pytest

from app import models
from app.main import app
from app.routers import video_routes

# Long videos (models.Video) are not reels or remixes and keep these.
_LONG_VIDEO_ROUTES = {
    "/api/videos/{video_id}", "/api/videos/{video_id}/media", "/api/videos/{video_id}/thumbnail",
    "/api/videos/{video_id}/audience-options",
}


def _reel_or_remix_route(route) -> bool:
    path = getattr(route, "path", "")
    module = getattr(getattr(route, "endpoint", None), "__module__", "")
    return bool(re.search(r"reel|remix", path, re.I)) or module.endswith(
        ("video_routes", "reel_split_routes", "reel_insights_routes")) or path.startswith("/r/")


def test_no_reel_or_remix_route_takes_a_numeric_id():
    offenders = sorted(
        f"{sorted(r.methods)} {r.path}" for r in app.routes
        if _reel_or_remix_route(r) and re.search(r"\{(reel_id|video_id)\}", r.path)
        and r.path not in _LONG_VIDEO_ROUTES
    )
    assert offenders == []
    # remix routes: UID only
    remix = sorted(r.path for r in app.routes if "remix" in getattr(r, "path", ""))
    assert remix and all("{reel_uid}" in p or "{video_uid}" in p for p in remix), remix


REMOVED = [
    ("GET", "/api/reels/{id}"), ("PUT", "/api/reels/{id}"), ("DELETE", "/api/reels/{id}"),
    ("GET", "/api/reels/{id}/audience-options"), ("POST", "/api/reels/{id}/audio-remix"),
    ("GET", "/api/reels/{id}/remixes"), ("POST", "/api/reels/{id}/save"), ("DELETE", "/api/reels/{id}/save"),
    ("POST", "/api/reels/{id}/tags"), ("GET", "/api/reels/{id}/tags"), ("DELETE", "/api/reels/{id}/tags/5"),
    ("GET", "/api/reels/{id}/likes"), ("GET", "/api/reels/{id}/qualities"),
    ("GET", "/api/reels/{id}/insights"), ("GET", "/api/reels/{id}/insights/views"),
    ("POST", "/api/reels/{id}/insights/events"), ("GET", "/api/reels/{id}/audience"),
    ("GET", "/api/reels/{id}/audience/age"), ("GET", "/api/share/reels/{id}/link"),
    ("PUT", "/api/reel-tools/{id}/audience"), ("PUT", "/api/reel-tools/{id}/metadata"),
    ("POST", "/api/reel-tools/{id}/thumbnail"), ("PUT", "/api/videos/{id}/visibility"),
    ("PUT", "/api/videos/{id}/ai-content"), ("PUT", "/api/videos/{id}/metadata"),
    ("POST", "/api/videos/{id}/collaborators"), ("GET", "/api/videos/{id}/captions"),
    ("GET", "/api/videos/{id}/comment-dm-automation"), ("GET", "/api/videos/{id}/revenue-split"),
    ("PUT", "/api/videos/{id}/revenue-split"), ("GET", "/api/videos/{id}/watch-time-split"),
    ("POST", "/api/videos/{id}/audio-remix"), ("GET", "/api/videos/{id}/remixes"),
]


@pytest.mark.parametrize("method,path", REMOVED)
def test_removed_numeric_routes_answer_404(client, make_user, make_reel, method, path):
    owner = make_user()
    reel = make_reel(owner)
    client.login(owner)
    r = client.request(method, path.replace("{id}", str(reel.id)), json={})
    assert r.status_code in (404, 405), (method, path, r.status_code, r.text[:200])
    # nothing was changed on the reel
    assert client.get(f"/api/reels/uid/{reel.video_uid}").status_code == 200


def test_public_numeric_reel_page_is_gone(client, make_user, make_reel):
    reel = make_reel(make_user())
    r = client.get(f"/r/{reel.id}")
    assert r.status_code == 404


# ---------------------------------------------------------------- tags

def test_reel_tags_by_uid(client, db, make_user, make_reel):
    owner, friend, other = make_user("tg_owner"), make_user("tg_friend"), make_user("tg_other")
    reel = make_reel(owner)
    base = f"/api/reels/uid/{reel.video_uid}/tags"

    client.login(None)
    assert client.post(base, json={"tags": [{"user_id": friend.id}]}).status_code == 401
    client.login(other)
    r = client.post(base, json={"tags": [{"user_id": friend.id}]})
    assert r.status_code == 403 and r.json()["message"] == "You can only tag people on your own reels"

    client.login(owner)
    assert client.post(base, json={"tags": []}).status_code == 400
    assert client.post(base, json={"tags": [{"user_id": friend.id}, {"user_id": friend.id}]}).status_code == 400
    r = client.post(base, json={"tags": [{"user_id": friend.id, "x_position": 0.2, "y_position": 0.4}]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["message"] == "Tagged" and [t["user"]["id"] for t in body["tags"]] == [friend.id]
    assert db.query(models.ReelTag).filter_by(reel_id=reel.id, user_id=friend.id).count() == 1

    client.login(None)
    listed = client.get(base)
    assert listed.status_code == 200 and [t["user"]["id"] for t in listed.json()["tags"]] == [friend.id]

    client.login(other)  # neither owner nor the tagged user
    assert client.delete(f"{base}/{friend.id}").status_code == 403
    client.login(owner)
    assert client.delete(f"{base}/{other.id}").status_code == 404  # not tagged
    client.login(friend)  # a tagged user can untag themselves
    r = client.delete(f"{base}/{friend.id}")
    assert r.status_code == 200 and r.json() == {"message": "Tag removed"}
    assert db.query(models.ReelTag).filter_by(reel_id=reel.id).count() == 0

    assert client.get("/api/reels/uid/nope/tags").status_code == 404
    client.login(owner)
    assert client.post("/api/reels/uid/nope/tags", json={"tags": [{"user_id": friend.id}]}).status_code == 404


def test_reel_tags_respect_private_accounts_and_blocks(client, db, make_user, make_reel):
    owner = make_user("tp_owner", is_private=True)
    stranger, blocked = make_user(), make_user()
    reel = make_reel(owner)
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id)); db.commit()
    client.login(stranger)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/tags").status_code == 403
    client.login(blocked)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/tags").status_code == 404


# ---------------------------------------------------------------- audience options

def test_audience_options_by_uid(client, make_user, make_reel):
    owner, other = make_user(), make_user()
    reel = make_reel(owner)
    url = f"/api/reels/uid/{reel.video_uid}/audience-options"
    client.login(None)
    assert client.get(url).status_code == 401
    client.login(other)
    assert client.get(url).status_code == 403
    client.login(owner)
    r = client.get(url)
    assert r.status_code == 200
    assert [a["value"] for a in r.json()["audiences"]] == ["everyone", "followers", "close_friends"]
    assert set(r.json()) == {"audiences", "age_restrictions"}
    assert client.get("/api/reels/uid/nope/audience-options").status_code == 404


# ---------------------------------------------------------------- share link + public page

def test_share_link_and_public_page_use_the_uid(client, db, make_user, make_reel, monkeypatch):
    from app.routers import share_routes
    monkeypatch.setattr(share_routes, "PUBLIC_BASE_URL", "https://app.test")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.test")
    owner = make_user("sh_owner")
    reel = make_reel(owner, caption="sunset")
    client.login(None)
    r = client.get(f"/api/share/reels/uid/{reel.video_uid}/link")
    assert r.status_code == 200
    assert r.json() == {"reel_uid": reel.video_uid, "url": f"https://app.test/r/{reel.video_uid}"}
    assert client.get("/api/share/reels/uid/nope/link").status_code == 404

    page = client.get(f"/r/{reel.video_uid}")
    assert page.status_code == 200 and "sunset" in page.text
    assert f"https://app.test/r/{reel.video_uid}" in page.text  # canonical link by UID
    assert client.get("/r/not-a-reel").status_code == 404


def test_share_link_private_and_blocked(client, db, make_user, make_reel):
    owner = make_user(is_private=True)
    stranger, blocked = make_user(), make_user()
    reel = make_reel(owner)
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id)); db.commit()
    client.login(stranger)
    assert client.get(f"/api/share/reels/uid/{reel.video_uid}/link").status_code == 403
    client.login(blocked)
    assert client.get(f"/api/share/reels/uid/{reel.video_uid}/link").status_code == 404


# ---------------------------------------------------------------- published reel settings

@pytest.fixture()
def published(make_user, make_reel):
    owner, other = make_user("ps_owner"), make_user("ps_other")
    return owner, other, make_reel(owner, upload_status="PUBLISHED")


def test_published_reel_settings_by_uid(client, db, make_user, published):
    owner, other, reel = published
    base = f"/api/reel-tools/uid/{reel.video_uid}"

    client.login(owner)
    r = client.put(f"{base}/audience", json={"audience": "followers"})
    assert r.status_code == 200, r.text
    assert r.json()["audience"] == "followers" and r.json()["reel_uid"] == reel.video_uid and "video_id" not in r.json()
    r = client.put(f"{base}/language", json={"language": "en"})
    assert r.status_code == 200 and r.json()["language"] == "English"
    r = client.put(f"{base}/engagement-settings", json={"hide_like_count": True, "remixing_enabled": False})
    assert r.status_code == 200, r.text
    db.refresh(reel)
    assert reel.audience == "followers" and reel.language == "English"

    collab = make_user("ps_collab")
    r = client.post(f"{base}/collaborators", json={"user_id": collab.id})
    assert r.status_code == 201 and [c["user"]["id"] for c in r.json()["collaborators"]] == [collab.id]
    assert client.post(f"{base}/collaborators", json={"user_id": owner.id}).status_code == 400
    assert client.post(f"{base}/collaborators", json={"user_id": 999999}).status_code == 404

    r = client.put(f"{base}/comment-dm-automation", json={"enabled": True, "message": "Here is the link"})
    assert r.status_code == 200 and r.json()["enabled"] is True
    got = client.get(f"{base}/comment-dm-automation")
    assert got.status_code == 200 and got.json()["message"] == "Here is the link"


def test_published_reel_settings_validation_and_errors(client, published):
    owner, other, reel = published
    base = f"/api/reel-tools/uid/{reel.video_uid}"
    client.login(owner)
    assert client.put(f"{base}/audience", json={"audience": "aliens"}).status_code == 400
    assert client.put(f"{base}/language", json={"language": "Klingon"}).status_code == 400
    assert client.put(f"{base}/engagement-settings", json={}).status_code == 400
    assert client.put(f"{base}/schedule", json={"schedule_enabled": True}).status_code in (400, 409)
    assert client.put("/api/reel-tools/uid/nope/audience", json={"audience": "everyone"}).status_code == 404

    client.login(other)
    r = client.put(f"{base}/audience", json={"audience": "everyone"})
    assert r.status_code == 403 and r.json()["message"] == "You can only manage your own videos"
    assert client.get(f"{base}/captions").status_code == 200     # viewers can list tracks (23 Dec); changing stays owner-only
    assert client.post(f"{base}/captions", files={"file": ("a.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n", "text/vtt")},
                       data={"language": "en"}).status_code == 403
    assert client.get(f"{base}/comment-dm-automation").status_code == 403
    client.login(None)
    assert client.put(f"{base}/audience", json={"audience": "everyone"}).status_code == 401


def test_published_reel_captions_and_thumbnail_by_uid(client, published, monkeypatch, tmp_path):
    owner, other, reel = published
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)
    monkeypatch.setattr(video_routes, "save_upload_file",
                        lambda f, sub, **kw: (f"/static/{sub}/cover.jpg", "image"))
    base = f"/api/reel-tools/uid/{reel.video_uid}"
    client.login(owner)
    srt = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"
    r = client.post(f"{base}/captions", files={"file": ("a.srt", srt, "application/x-subrip")}, data={"language": "en"})
    assert r.status_code == 201, r.text
    cap = r.json()
    assert cap["language"] == "English" and cap["format"] == "srt"
    assert client.post(f"{base}/captions", files={"file": ("a.txt", b"x", "text/plain")},
                       data={"language": "en"}).status_code == 400
    listed = client.get(f"{base}/captions").json()
    assert [i["id"] for i in listed["items"]] == [cap["id"]]
    assert client.delete(f"{base}/captions/999999").status_code == 404
    assert client.delete(f"{base}/captions/{cap['id']}").status_code == 204
    assert client.get(f"{base}/captions").json()["items"] == []

    r = client.post(f"{base}/thumbnail", files={"file": ("c.jpg", b"\xff\xd8\xff", "image/jpeg")})
    assert r.status_code == 200 and r.json() == {"message": "Thumbnail updated", "thumbnail_url": "/static/thumbnails/cover.jpg"}


def test_pre_publish_settings_route_points_to_the_uid_api(client, published):
    owner, _, reel = published
    client.login(owner)
    r = client.put(f"/api/reels/{reel.video_uid}/audience", json={"audience": "everyone"})
    assert r.status_code == 409
    assert "/api/reel-tools/uid/{reel_uid}/" in r.json()["message"]


def test_existing_uid_routes_cover_metadata_visibility_and_splits(client, db, published):
    """The removed /api/videos/{id}/metadata|ai-content|visibility|revenue-split
    routes already had reel UID twins under /api/videos/uid/{video_uid}."""
    owner, other, reel = published
    client.login(owner)
    uid = reel.video_uid
    assert client.put(f"/api/videos/uid/{uid}/metadata", json={"title": "New title"}).status_code == 200
    assert client.put(f"/api/videos/uid/{uid}/visibility", json={"visibility": "private"}).status_code == 200
    assert client.put(f"/api/videos/uid/{uid}/ai-content", json={"ai_generated": True}).status_code in (200, 400)
    split = {"splits": [{"user_id": owner.id, "percentage": 100}]}
    assert client.put(f"/api/videos/uid/{uid}/revenue-split", json=split).status_code == 200
    assert client.get(f"/api/videos/uid/{uid}/revenue-split").json()["splits"] == [{"user_id": owner.id, "percentage": 100}]
    assert client.put(f"/api/videos/uid/{uid}/watch-time-split", json=split).status_code == 200
    db.refresh(reel)
    assert reel.title == "New title"
    client.login(other)
    assert client.put(f"/api/videos/uid/{uid}/metadata", json={"title": "x"}).status_code == 403


# ---------------------------------------------------------------- core reel + remix UID routes

def test_core_reel_uid_routes(client, db, make_user, make_reel):
    owner, fan = make_user("cr_owner"), make_user("cr_fan")
    reel = make_reel(owner, caption="hi")
    uid = reel.video_uid
    client.login(fan)
    got = client.get(f"/api/reels/uid/{uid}")
    assert got.status_code == 200 and got.json()["video_uid"] == uid and "id" not in got.json()
    assert client.post(f"/api/reels/uid/{uid}/save").json() == {"message": "Reel saved"}
    assert client.delete(f"/api/reels/uid/{uid}/save").json() == {"message": "Reel unsaved"}
    assert client.post(f"/api/reels/uid/{uid}/like").status_code == 201
    assert client.get(f"/api/reels/uid/{uid}/likes").json()["total"] == 1
    assert client.get(f"/api/reels/uid/{uid}/remixes").json()["total"] == 0
    assert client.put(f"/api/reels/uid/{uid}/metadata", json={"caption": "x"}).status_code == 403
    assert client.delete(f"/api/reels/uid/{uid}").status_code == 403
    client.login(owner)
    r = client.put(f"/api/reels/uid/{uid}/metadata", json={"caption": "edited"})
    assert r.status_code == 200 and r.json()["caption"] == "edited"
    assert client.get(f"/api/reels/uid/{uid}/insights").status_code == 200
    assert client.delete(f"/api/reels/uid/{uid}").json() == {"message": "Reel deleted"}
    assert client.get(f"/api/reels/uid/{uid}").status_code == 404


def test_audio_share_url_uses_the_reel_uid(client, db, make_user, make_reel, monkeypatch):
    from app.routers import audio_routes
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://app.test")
    reel = make_reel(make_user())
    assert audio_routes._share_url(reel.video_uid) == f"https://app.test/r/{reel.video_uid}"
    assert audio_routes._share_url(None) is None


# ---------------------------------------------------------------- GET /api/users/{user_id}/reels: reel_uid (23 Dec)

def test_user_reels_list_returns_reel_uid_instead_of_video_uid(client, db, make_user, make_reel):
    owner, viewer = make_user("ur_owner"), make_user("ur_viewer")
    sound = models.Audio(title="Song", audio_url="/static/audio/s.m4a", source_type="library", duration_seconds=30)
    db.add(sound)
    db.commit()
    with_sound = make_reel(owner, caption="with sound", audio_id=sound.id)   # nested audio object (used to 500)
    plain = make_reel(owner, caption="plain")
    remix = make_reel(owner, caption="remix", remixed_from_id=plain.id)    # nested remix_of object
    client.login(viewer)
    r = client.get(f"/api/users/{owner.id}/reels")
    assert r.status_code == 200, r.text
    items = {i["reel_uid"]: i for i in r.json()["items"]}
    assert set(items) == {with_sound.video_uid, plain.video_uid, remix.video_uid}   # same UID values
    numeric_reel_ids = {"id", "video_uid", "remixed_from_id"}
    for reel in (with_sound, plain, remix):
        item = items[reel.video_uid]
        assert "video_uid" not in item
        assert "id" not in item and "remixed_from_id" not in item      # no numeric reel ids
        detail = client.get(f"/api/reels/uid/{reel.video_uid}").json()
        assert "id" not in detail and "remixed_from_id" not in detail    # nor in the detail API
        assert set(item) == (set(detail) - numeric_reel_ids) | {"reel_uid"}   # every other field kept
        for key, value in detail.items():
            if key in numeric_reel_ids:
                continue
            if key == "remix_of" and value is not None:
                assert item[key] == {**{k: v for k, v in value.items() if k != "video_uid"}, "reel_uid": value["video_uid"]}
                assert "id" not in value
            else:
                assert item[key] == value, key
    assert items[with_sound.video_uid]["audio"]["id"] == sound.id       # audio / user ids are not reel ids
    assert items[with_sound.video_uid]["user"]["id"] == owner.id
    assert items[remix.video_uid]["remix_of"]["reel_uid"] == plain.video_uid
    assert "id" not in items[remix.video_uid]["remix_of"]
    assert db.get(models.Reel, remix.id).remixed_from_id == plain.id   # the DB row is unchanged
    client.login(None)
    anonymous = client.get(f"/api/users/{owner.id}/reels").json()["items"]
    assert anonymous and all("reel_uid" in i and "video_uid" not in i and "id" not in i for i in anonymous)


def test_feeds_return_reel_uid_and_the_single_reel_keeps_video_uid(client, make_user, make_reel):
    owner, viewer = make_user("ku_owner"), make_user("ku_viewer")
    reel = make_reel(owner)
    client.login(viewer)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/save").status_code == 200
    for path in (f"/api/reels/uid/{reel.video_uid}",):
        body = client.get(path).json()
        assert body["video_uid"] == reel.video_uid and "reel_uid" not in body
    for path in ("/api/reels/feed", f"/api/users/{viewer.id}/saved/reels", "/api/reels/trending"):
        for item in client.get(path).json()["items"]:
            assert item["reel_uid"] == reel.video_uid and "video_uid" not in item, path
            assert "id" not in item, path   # no list returns the numeric id


# ---------------------------------------------------------------- subtitle tracks are listed for viewers (23 Dec)

VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"


def test_viewers_can_list_subtitle_tracks_with_the_reel_rules(client, db, make_user, make_reel, follow, tmp_path, monkeypatch):
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)
    owner, viewer, blocked = make_user("st_owner"), make_user("st_viewer"), make_user("st_blocked")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id)); db.commit()
    reel = make_reel(owner)
    base = f"/api/reel-tools/uid/{reel.video_uid}/captions"
    client.login(owner)
    assert client.post(base, files={"file": ("a.vtt", VTT, "text/vtt")}, data={"language": "en"}).status_code == 201
    for who in (viewer, None):
        client.login(who)
        r = client.get(base)
        assert r.status_code == 200 and [i["language"] for i in r.json()["items"]] == ["English"]
    client.login(viewer)
    assert client.post(base, files={"file": ("a.vtt", VTT, "text/vtt")}, data={"language": "hi"}).status_code == 403
    track = db.query(models.ReelCaptionTrack).filter_by(reel_id=reel.id).one()
    assert client.delete(f"{base}/{track.id}").status_code == 403
    client.login(blocked)
    assert client.get(base).status_code == 404
    assert client.get("/api/reel-tools/uid/no-such-reel/captions").status_code == 404

    private_owner, follower = make_user("st_private", is_private=True), make_user("st_follower")
    follow(follower, private_owner)
    hidden = make_reel(private_owner)
    client.login(viewer)
    assert client.get(f"/api/reel-tools/uid/{hidden.video_uid}/captions").status_code == 403
    client.login(follower)
    assert client.get(f"/api/reel-tools/uid/{hidden.video_uid}/captions").status_code == 200
    client.login(private_owner)
    assert client.get(f"/api/reel-tools/uid/{hidden.video_uid}/captions").status_code == 200


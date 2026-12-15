"""Coverage for the UID APIs added for Reels Remix, Post analytics, Post UID
support and Global comments (post / reel / video).

Existing UID APIs (reel + video insights, reel remix create/list, reel +
video UID comments) already have their own test modules; this file covers
only the new endpoints and the `post_uid` column/backfill.
"""
import uuid

import pytest

from app import database, models
from app.schema_sync import sync_schema
from app.services import media_service


# ---------------------------------------------------------------- fixtures

@pytest.fixture()
def tmp_static(tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    return tmp_path


@pytest.fixture()
def make_video(db):
    def _make(owner, **kwargs):
        row = models.Video(
            user_id=owner.id,
            video_uid=kwargs.pop("video_uid", str(uuid.uuid4())),
            title="global comments video",
            video_url="/static/videos/g.mp4",
            file_size=1,
            **kwargs,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    return _make


@pytest.fixture()
def block(db):
    def _block(blocker, blocked):
        db.add(models.UserBlock(blocker_id=blocker.id, blocked_id=blocked.id))
        db.commit()
    return _block


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


# ================================================================ Post UID

def test_new_posts_get_a_unique_post_uid(make_user, make_post):
    owner = make_user("uid_owner")
    a, b = make_post(owner), make_post(owner)
    assert a.post_uid and b.post_uid and a.post_uid != b.post_uid
    assert len(a.post_uid) == 36


def test_get_post_by_uid_matches_numeric_route(client, make_user, make_post):
    owner = make_user("p_owner")
    post = make_post(owner, caption="hello uid")
    client.login(owner)
    by_uid = client.get(f"/api/posts/uid/{post.post_uid}")
    by_id = client.get(f"/api/posts/{post.id}")
    assert by_uid.status_code == 200, by_uid.text
    assert by_id.status_code == 200
    body = by_uid.json()
    assert body["post_uid"] == post.post_uid and body["id"] == post.id
    # numeric route keeps its format and gains the additive post_uid key
    assert by_id.json() == body


def test_get_post_by_uid_errors(client, make_user, make_post, follow, block):
    owner = make_user("priv_owner", is_private=True)
    other = make_user("stranger")
    post = make_post(owner)
    client.login(other)
    assert client.get("/api/posts/uid/does-not-exist").status_code == 404
    assert client.get(f"/api/posts/uid/{post.post_uid}").status_code == 403
    follow(other, owner)
    assert client.get(f"/api/posts/uid/{post.post_uid}").status_code == 200
    block(owner, other)
    assert client.get(f"/api/posts/uid/{post.post_uid}").status_code == 404
    assert client.get("/api/posts/uid/" + "x" * 65).status_code == 422


def test_schema_sync_backfills_missing_post_uids(db, make_user, make_post):
    owner = make_user("legacy_owner")
    post = make_post(owner)
    db.query(models.Post).filter(models.Post.id == post.id).update({"post_uid": None})
    db.commit()
    applied = sync_schema(database.engine)
    assert any("post_uid" in a for a in applied)
    db.expire_all()
    assert db.get(models.Post, post.id).post_uid
    # idempotent
    assert not any("post_uid" in a for a in sync_schema(database.engine))


# ============================================================= Reels remix

def test_remix_info_for_owner_and_viewer(client, db, make_user, make_reel):
    owner = make_user("remix_owner")
    fan = make_user("remix_fan")
    original = make_reel(owner, video_uid=str(uuid.uuid4()))
    remix = make_reel(fan, video_uid=str(uuid.uuid4()), remixed_from_id=original.id)

    client.login(fan)
    r = client.get(f"/api/reels/uid/{original.video_uid}/remix-info")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reel_uid"] == original.video_uid
    assert body["can_remix"] is True and body["reason"] is None
    assert body["remix_count"] == 1 and body["is_remix"] is False
    assert {"layouts", "speeds", "filters", "max_duration_seconds", "default_layout"} <= set(body["remix_options"])
    assert body["remix_settings"] is None  # not a remix

    r = client.get(f"/api/reels/uid/{remix.video_uid}/remix-info")
    assert r.json()["is_remix"] is True
    assert r.json()["remix_of"]["video_uid"] == original.video_uid


def test_remix_info_respects_remixing_disabled_and_login(client, make_user, make_reel):
    owner = make_user("noremix_owner")
    fan = make_user("noremix_fan")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()), remixing_enabled=False)

    client.login(fan)
    body = client.get(f"/api/reels/uid/{reel.video_uid}/remix-info").json()
    assert body["can_remix"] is False and "disabled" in body["reason"].lower()

    client.login(owner)  # the owner can always remix their own reel
    assert client.get(f"/api/reels/uid/{reel.video_uid}/remix-info").json()["can_remix"] is True

    client.login(None)
    body = client.get(f"/api/reels/uid/{reel.video_uid}/remix-info").json()
    assert body["can_remix"] is False and body["reason"] == "Login required to remix"


def test_remix_info_unknown_private_blocked(client, make_user, make_reel, block):
    owner = make_user("rp_owner", is_private=True)
    other = make_user("rp_other")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(other)
    assert client.get("/api/reels/uid/nope/remix-info").status_code == 404
    assert client.get(f"/api/reels/uid/{reel.video_uid}/remix-info").status_code == 403
    block(owner, other)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/remix-info").status_code == 404


def test_delete_reel_by_uid_owner_only(client, db, make_user, make_reel):
    owner = make_user("del_owner")
    other = make_user("del_other")
    original = make_reel(other, video_uid=str(uuid.uuid4()))
    remix = make_reel(owner, video_uid=str(uuid.uuid4()), remixed_from_id=original.id)

    client.login(None)
    assert client.delete(f"/api/reels/uid/{remix.video_uid}").status_code == 401
    client.login(other)
    assert client.delete(f"/api/reels/uid/{remix.video_uid}").status_code == 403
    client.login(owner)
    assert client.delete("/api/reels/uid/unknown").status_code == 404
    r = client.delete(f"/api/reels/uid/{remix.video_uid}")
    assert r.status_code == 200 and r.json()["message"] == "Reel deleted"
    assert client.get(f"/api/reels/uid/{remix.video_uid}").status_code == 404
    # the original is untouched
    assert client.get(f"/api/reels/uid/{original.video_uid}").status_code == 200


# ========================================================== Post analytics

POST_GET_SUFFIXES = [
    "insights", "insights/engagement", "insights/reach", "insights/interactions",
    "insights/timeline", "audience/viewers",
]


def test_post_insight_events(client, make_user, make_post, follow):
    owner = make_user("pi_owner")
    viewer = make_user("pi_viewer")
    post = make_post(owner)
    url = f"/api/posts/uid/{post.post_uid}/insights/events"

    client.login(None)
    assert client.post(url, json={"event_type": "view"}).status_code == 401
    client.login(viewer)
    r = client.post(url, json={"event_type": "view"})
    assert r.status_code == 201, r.text
    assert r.json()["recorded"] is True and r.json()["audience"] == "non_followers"
    assert r.json()["post_uid"] == post.post_uid
    follow(viewer, owner)
    assert client.post(url).json()["audience"] == "followers"  # body optional
    assert client.post(url, json={"event_type": "like"}).status_code == 422
    assert client.post(url, json={"watched_seconds": -1}).status_code == 422
    assert client.post("/api/posts/uid/nope/insights/events").status_code == 404

    client.login(owner)
    assert client.post(url).status_code == 400


def test_post_insight_events_private_account(client, make_user, make_post):
    owner = make_user("pip_owner", is_private=True)
    viewer = make_user("pip_viewer")
    post = make_post(owner)
    client.login(viewer)
    assert client.post(f"/api/posts/uid/{post.post_uid}/insights/events").status_code == 403


def test_post_insights_owner_only_and_empty_contracts(client, make_user, make_post):
    owner = make_user("pio_owner")
    other = make_user("pio_other")
    post = make_post(owner)
    client.login(other)
    for suffix in POST_GET_SUFFIXES:
        assert client.get(f"/api/posts/uid/{post.post_uid}/{suffix}").status_code == 403, suffix
        assert client.get(f"/api/posts/uid/missing/{suffix}").status_code == 404, suffix
    client.login(owner)
    for suffix in POST_GET_SUFFIXES:
        r = client.get(f"/api/posts/uid/{post.post_uid}/{suffix}")
        assert r.status_code == 200, (suffix, r.text)
        assert r.json()["post_uid"] == post.post_uid
    assert client.get(f"/api/posts/uid/{post.post_uid}/insights?period=2d").status_code == 422


def test_post_insights_numbers(client, db, make_user, make_post, follow):
    owner = make_user("pin_owner")
    fan = make_user("pin_fan")
    stranger = make_user("pin_stranger")
    post = make_post(owner)
    follow(fan, owner)

    for user in (fan, stranger, fan):
        client.login(user)
        assert client.post(f"/api/posts/uid/{post.post_uid}/insights/events").status_code == 201
    db.add_all([
        models.Like(user_id=fan.id, target_type=models.LikeTargetType.post, target_id=post.id),
        models.Comment(post_id=post.id, user_id=stranger.id, content="nice"),
        models.SavedItem(user_id=fan.id, target_type=models.SavedItemType.post, target_id=post.id),
    ])
    db.commit()

    client.login(owner)
    base = f"/api/posts/uid/{post.post_uid}"
    overview = client.get(f"{base}/insights").json()
    assert overview["views"] == 3 and overview["reach"] == 2
    assert overview["engagement"]["likes"] == 1
    assert overview["engagement"]["comments"] == 1
    assert overview["engagement"]["saves"] == 1
    assert overview["engagement"]["shares"] == 0
    assert overview["total_interactions"] == 3
    assert overview["engagement_rate"] == 150.0

    reach = client.get(f"{base}/insights/reach").json()
    assert reach["audience"]["followers"] == 1 and reach["audience"]["non_followers"] == 1

    for period in ("24h", "7d", "lifetime"):
        timeline = client.get(f"{base}/insights/timeline?period={period}").json()
        assert sum(item["views"] for item in timeline["items"]) == 3, period
        assert sum(item["likes"] for item in timeline["items"]) == 1, period

    viewers = client.get(f"{base}/audience/viewers?limit=1").json()
    assert viewers["total"] == 2 and len(viewers["items"]) == 1
    page2 = client.get(f"{base}/audience/viewers?limit=1&offset=1").json()
    assert {viewers["items"][0]["user_id"], page2["items"][0]["user_id"]} == {fan.id, stranger.id}

    interactions = client.get(f"{base}/insights/interactions").json()
    assert interactions["total_interactions"] == 3 and interactions["reposts"] is None


# ======================================================= Post UID comments

def test_post_uid_comments_crud(client, db, make_user, make_post):
    owner = make_user("pc_owner")
    fan = make_user("pc_fan")
    post = make_post(owner)
    other_post = make_post(owner)
    base = f"/api/posts/uid/{post.post_uid}/comments"

    client.login(None)
    assert client.post(base, json={"content": "hi"}).status_code == 401
    client.login(fan)
    assert client.post(base, json={"content": "   "}).status_code == 422
    assert client.post(base, json={"content": "x" * 2201}).status_code == 422
    r = client.post(base, json={"content": "  first!  "})
    assert r.status_code == 201, r.text
    comment = r.json()
    assert comment["content"] == "first!" and comment["post_id"] == post.id

    listing = client.get(base)
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json() == client.get(f"/api/posts/{post.id}/comments").json()

    # comment must belong to this post
    other_url = f"/api/posts/uid/{other_post.post_uid}/comments/{comment['id']}"
    assert client.delete(other_url).status_code == 404
    client.login(owner)  # post/reel comments: author-only delete (existing rule)
    assert client.delete(f"{base}/{comment['id']}").status_code == 403
    client.login(fan)
    assert client.delete(f"{base}/{comment['id']}").status_code == 200
    assert client.get(base).json()["total"] == 0
    assert client.post("/api/posts/uid/nope/comments", json={"content": "x"}).status_code == 404


def test_post_uid_comments_private_and_blocked(client, make_user, make_post, block):
    owner = make_user("pcp_owner", is_private=True)
    other = make_user("pcp_other")
    post = make_post(owner)
    base = f"/api/posts/uid/{post.post_uid}/comments"
    client.login(other)
    assert client.get(base).status_code == 403
    assert client.post(base, json={"content": "hi"}).status_code == 403
    block(owner, other)
    assert client.get(base).status_code == 404


def test_post_uid_media_comment(client, make_user, make_post, tmp_static):
    owner = make_user("pcm_owner")
    fan = make_user("pcm_fan")
    post = make_post(owner)
    client.login(fan)
    url = f"/api/posts/uid/{post.post_uid}/comments/media"
    r = client.post(url, files={"media": ("p.png", PNG, "image/png")}, data={"caption": "pic"})
    assert r.status_code == 201, r.text
    assert r.json()["media_type"] == "photo" and r.json()["post_id"] == post.id
    bad = client.post(url, files={"media": ("a.txt", b"hello", "text/plain")})
    assert bad.status_code == 400


# ========================================================= Global comments

@pytest.fixture()
def content_by_type(make_user, make_post, make_reel, make_video):
    owner = make_user("gc_owner")
    post = make_post(owner)
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    video = make_video(owner)
    return owner, {"post": post.post_uid, "reel": reel.video_uid, "video": video.video_uid}


@pytest.mark.parametrize("content_type", ["post", "reel", "video"])
def test_global_comments_round_trip(client, make_user, content_by_type, content_type):
    _owner, uids = content_by_type
    fan = make_user(f"gc_fan_{content_type}")
    uid = uids[content_type]
    base = f"/api/comments/{content_type}/uid/{uid}"

    client.login(fan)
    r = client.post(base, json={"content": "global hello"})
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["content_type"] == content_type and created["content_uid"] == uid
    assert created["content"] == "global hello"

    listing = client.get(base)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 1 and body["content_type"] == content_type
    assert body["items"][0]["id"] == created["id"]

    # same data as the per-type UID route
    per_type = {
        "post": f"/api/posts/uid/{uid}/comments",
        "reel": f"/api/reels/uid/{uid}/comments",
        "video": f"/api/videos/uid/{uid}/comments",
    }[content_type]
    assert client.get(per_type).json()["items"] == body["items"]

    d = client.delete(f"{base}/{created['id']}")
    assert d.status_code == 200, d.text
    assert d.json()["content_type"] == content_type
    assert client.get(base).json()["total"] == 0


@pytest.mark.parametrize("content_type", ["post", "reel", "video"])
def test_global_media_comments(client, make_user, content_by_type, content_type, tmp_static):
    _owner, uids = content_by_type
    fan = make_user(f"gcm_fan_{content_type}")
    client.login(fan)
    r = client.post(f"/api/comments/{content_type}/uid/{uids[content_type]}/media",
                    files={"media": ("p.png", PNG, "image/png")}, data={"caption": "c"})
    assert r.status_code == 201, r.text
    assert r.json()["media_type"] == "photo" and r.json()["content_type"] == content_type


@pytest.mark.parametrize("content_type", ["post", "reel", "video"])
def test_global_comments_errors(client, make_user, content_by_type, content_type):
    _owner, uids = content_by_type
    fan = make_user(f"gce_fan_{content_type}")
    base = f"/api/comments/{content_type}/uid/{uids[content_type]}"

    client.login(None)
    assert client.post(base, json={"content": "x"}).status_code == 401
    assert client.delete(f"{base}/1").status_code == 401
    client.login(fan)
    assert client.post(base, json={"content": ""}).status_code == 422
    assert client.post(base, json={}).status_code == 422
    assert client.get(f"/api/comments/{content_type}/uid/unknown-uid").status_code == 404
    assert client.delete(f"{base}/999999").status_code == 404
    assert client.delete(f"{base}/0").status_code == 422
    assert client.get(f"{base}?limit=0").status_code == 422


def test_global_comments_reject_unknown_content_type(client, make_user):
    client.login(make_user("gc_type"))
    assert client.get("/api/comments/story/uid/abc").status_code == 422
    assert client.post("/api/comments/story/uid/abc", json={"content": "x"}).status_code == 422


def test_global_video_comments_owner_can_moderate(client, make_user, content_by_type):
    owner, uids = content_by_type
    fan = make_user("gc_mod_fan")
    client.login(fan)
    created = client.post(f"/api/comments/video/uid/{uids['video']}", json={"content": "x"}).json()
    client.login(owner)
    assert client.delete(f"/api/comments/video/uid/{uids['video']}/{created['id']}").status_code == 200


def test_global_comments_respect_reel_comments_off(client, db, make_user, make_reel):
    owner = make_user("gc_off_owner")
    fan = make_user("gc_off_fan")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()), comments_enabled=False)
    client.login(fan)
    r = client.post(f"/api/comments/reel/uid/{reel.video_uid}", json={"content": "x"})
    assert r.status_code == 403

# ================================================== post_uid in responses

@pytest.fixture()
def fake_post_upload(monkeypatch):
    from app.routers import content_routes
    monkeypatch.setattr(content_routes, "save_upload_file",
                        lambda f, folder, allow_video=False: (f"/static/{folder}/fake.jpg", "image"))


def test_create_post_returns_post_uid_that_works_everywhere(client, db, make_user, fake_post_upload):
    owner = make_user("create_owner")
    viewer = make_user("create_viewer")
    client.login(owner)
    r = client.post("/api/posts", files={"file": ("a.jpg", b"x", "image/jpeg")}, data={"caption": "uid post"})
    assert r.status_code == 201, r.text
    created = r.json()
    uid = created["post_uid"]
    assert uid and isinstance(created["id"], int)          # numeric id kept
    assert db.get(models.Post, created["id"]).post_uid == uid

    # same UID in detail (numeric + UID) and listings
    assert client.get(f"/api/posts/{created['id']}").json()["post_uid"] == uid
    assert client.get(f"/api/posts/uid/{uid}").json()["id"] == created["id"]
    listed = client.get(f"/api/users/{owner.id}/posts").json()["items"]
    assert [p["post_uid"] for p in listed if p["id"] == created["id"]] == [uid]

    # the returned UID drives Post Insights
    client.login(viewer)
    assert client.post(f"/api/posts/uid/{uid}/insights/events", json={"event_type": "view"}).status_code == 201
    client.login(owner)
    overview = client.get(f"/api/posts/uid/{uid}/insights").json()
    assert overview["post_uid"] == uid and overview["views"] == 1 and overview["reach"] == 1


def test_explore_posts_carry_post_uid(client, make_user, make_post):
    owner = make_user("explore_owner")
    post = make_post(owner, caption="explore me")
    client.login(make_user("explore_viewer"))
    r = client.get("/api/explore/search", params={"tab": "posts", "sort": "latest"})
    assert r.status_code == 200, r.text
    items = r.json()["posts"]["items"]
    assert [i["post_uid"] for i in items if i["id"] == post.id] == [post.post_uid]


# ============================================== comment items carry UIDs

def test_comment_items_carry_content_uids(client, make_user, make_post, make_reel):
    owner = make_user("cu_owner")
    fan = make_user("cu_fan")
    post = make_post(owner)
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(fan)

    pc = client.post(f"/api/comments/post/uid/{post.post_uid}", json={"content": "on post"}).json()
    assert (pc["post_uid"], pc["reel_uid"]) == (post.post_uid, None)
    rc = client.post(f"/api/comments/reel/uid/{reel.video_uid}", json={"content": "on reel"}).json()
    assert (rc["post_uid"], rc["reel_uid"]) == (None, reel.video_uid)

    listed = client.get(f"/api/comments/reel/uid/{reel.video_uid}").json()["items"]
    assert listed[0]["reel_uid"] == reel.video_uid
    numeric = client.get(f"/api/posts/{post.id}/comments").json()["items"]
    assert numeric[0]["post_uid"] == post.post_uid

    # a reply (numeric comment id API) also tells the client which content it's on
    reply = client.post(f"/api/comments/{pc['id']}/reply", json={"content": "reply"})
    assert reply.status_code == 201, reply.text
    assert reply.json()["post_uid"] == post.post_uid

    # and the UID from a comment item is accepted by the follow-up APIs
    assert client.delete(f"/api/comments/post/uid/{pc['post_uid']}/{pc['id']}").status_code == 200
    assert client.delete(f"/api/comments/reel/uid/{rc['reel_uid']}/{rc['id']}").status_code == 200

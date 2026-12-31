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
    assert body["id"] == post.id and "post_uid" not in body   # responses carry the numeric id only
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
    assert {"speeds", "filters", "max_duration_seconds", "default_speed"} <= set(body["remix_options"])
    assert not {"layouts", "default_layout"} & set(body["remix_options"])   # remix layouts were removed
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


# ======================================================= Post comments (numeric id; UID routes removed 22 Dec)

def test_post_comments_crud(client, db, make_user, make_post):
    owner = make_user("pc_owner")
    fan = make_user("pc_fan")
    post = make_post(owner)
    base = f"/api/posts/{post.id}/comments"

    client.login(None)
    assert client.post(base, json={"content": "hi"}).status_code == 401
    client.login(fan)
    assert client.post(base, json={"content": "   "}).status_code == 400   # numeric route's existing validation code
    assert client.post(base, json={"content": "x" * 2201}).status_code == 400
    r = client.post(base, json={"content": "  first!  "})
    assert r.status_code == 201, r.text
    comment = r.json()
    assert comment["content"] == "first!" and comment["post_id"] == post.id

    listing = client.get(base)
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert client.get(f"/api/posts/uid/{post.post_uid}/comments").status_code == 404   # UID route removed

    # posts delete comments through the shared route
    client.login(owner)  # post/reel comments: author-only delete (existing rule)
    assert client.delete(f"/api/comments/{comment['id']}").status_code == 403
    client.login(fan)
    assert client.delete(f"/api/comments/{comment['id']}").status_code == 200
    assert client.delete(f"/api/comments/{comment['id']}").status_code == 404
    assert client.get(base).json()["total"] == 0
    assert client.post("/api/posts/999999/comments", json={"content": "x"}).status_code == 404


def test_post_comments_private_and_blocked(client, make_user, make_post, block):
    owner = make_user("pcp_owner", is_private=True)
    other = make_user("pcp_other")
    post = make_post(owner)
    base = f"/api/posts/{post.id}/comments"
    client.login(other)
    assert client.get(base).status_code == 403
    assert client.post(base, json={"content": "hi"}).status_code == 403
    block(owner, other)
    assert client.get(base).status_code == 404


def test_post_media_comment(client, make_user, make_post, tmp_static):
    owner = make_user("pcm_owner")
    fan = make_user("pcm_fan")
    post = make_post(owner)
    client.login(fan)
    url = f"/api/posts/{post.id}/comments/media"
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
    return owner, {"post": post.post_uid, "reel": reel.video_uid, "video": video.video_uid}  # post: rejected


@pytest.mark.parametrize("content_type", ["reel", "video"])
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
        "reel": f"/api/reels/uid/{uid}/comments",
        "video": f"/api/videos/uid/{uid}/comments",
    }[content_type]
    assert client.get(per_type).json()["items"] == body["items"]

    d = client.delete(f"{base}/{created['id']}")
    assert d.status_code == 200, d.text
    assert d.json()["content_type"] == content_type
    assert client.get(base).json()["total"] == 0


@pytest.mark.parametrize("content_type", ["reel", "video"])
def test_global_media_comments(client, make_user, content_by_type, content_type, tmp_static):
    _owner, uids = content_by_type
    fan = make_user(f"gcm_fan_{content_type}")
    client.login(fan)
    r = client.post(f"/api/comments/{content_type}/uid/{uids[content_type]}/media",
                    files={"media": ("p.png", PNG, "image/png")}, data={"caption": "c"})
    assert r.status_code == 201, r.text
    assert r.json()["media_type"] == "photo" and r.json()["content_type"] == content_type


@pytest.mark.parametrize("content_type", ["reel", "video"])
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


# ============================== Global comments for posts: numeric post id only

GP_KEYS = {"id", "post_id", "reel_uid", "user_id", "user", "parent_id", "content", "media_url", "media_type",
           "created_at", "edited_at", "likes_count", "replies_count", "is_liked", "like_id"}


def test_global_post_comments_round_trip_by_id(client, db, make_user, make_post):
    owner, fan, other = make_user("gp_owner"), make_user("gp_fan"), make_user("gp_other")
    post = make_post(owner)
    base = f"/api/comments/post/{post.id}"

    client.login(None)
    assert client.post(base, json={"content": "x"}).status_code == 401
    client.login(fan)
    r = client.post(base, json={"content": "  global on post  "})
    assert r.status_code == 201, r.text
    created = r.json()
    assert set(created) == GP_KEYS | {"content_type", "content_id"}               # CommentOut + 2 keys
    assert (created["content_type"], created["content_id"], created["post_id"]) == ("post", post.id, post.id)
    assert created["content"] == "global on post" and "content_uid" not in created
    assert db.get(models.Comment, created["id"]).post_id == post.id

    listing = client.get(base)
    assert listing.status_code == 200
    body = listing.json()
    assert (body["total"], body["content_type"], body["content_id"]) == (1, "post", post.id)
    assert body["items"] == client.get(f"/api/posts/{post.id}/comments").json()["items"]  # same data as the post route

    # replies / likes stay on the shared routes and show in the global list
    client.post(f"/api/comments/{created['id']}/reply", json={"content": "reply"})
    client.post(f"/api/comments/{created['id']}/like")
    item = client.get(base).json()["items"][0]
    assert (item["replies_count"], item["likes_count"], item["is_liked"]) == (1, 1, True)

    client.login(other)                                                         # author only
    assert client.delete(f"{base}/{created['id']}").status_code == 403
    client.login(owner)                                                         # post owner too (existing rule)
    assert client.delete(f"{base}/{created['id']}").status_code == 403
    client.login(fan)
    d = client.delete(f"{base}/{created['id']}")
    assert d.status_code == 200 and d.json() == {"message": "Comment deleted", "content_type": "post", "content_id": post.id}
    assert client.get(base).json()["total"] == 0
    assert db.query(models.Comment).filter_by(post_id=post.id).count() == 0     # reply removed with it
    assert client.delete(f"{base}/{created['id']}").status_code == 404


def test_global_post_media_comment_by_id(client, make_user, make_post, tmp_static):
    owner, fan = make_user("gpm_owner"), make_user("gpm_fan")
    post = make_post(owner)
    client.login(fan)
    r = client.post(f"/api/comments/post/{post.id}/media", files={"media": ("p.png", PNG, "image/png")},
                    data={"caption": "pic"})
    assert r.status_code == 201, r.text
    assert (r.json()["media_type"], r.json()["post_id"], r.json()["content_id"]) == ("photo", post.id, post.id)
    bad = client.post(f"/api/comments/post/{post.id}/media", files={"media": ("a.txt", b"hello", "text/plain")})
    assert bad.status_code == 400


def test_global_post_comments_errors_and_no_uid(client, db, make_user, make_post, make_reel):
    owner, fan = make_user("gpe_owner"), make_user("gpe_fan")
    post, other_post = make_post(owner, post_uid="gpe-post-uid"), make_post(owner)
    client.login(fan)
    assert client.post("/api/comments/post/999999", json={"content": "x"}).json() == {"message": "Post not found"}
    assert client.get("/api/comments/post/999999").status_code == 404
    assert client.post(f"/api/comments/post/{post.id}", json={"content": ""}).status_code == 400   # post route's code
    assert client.get(f"/api/comments/post/{post.id}?limit=0").status_code in (400, 422)
    # a UID is never accepted for posts
    assert client.get(f"/api/comments/post/{post.post_uid}").status_code in (400, 422)
    assert client.post(f"/api/comments/post/{post.post_uid}", json={"content": "x"}).status_code in (400, 422)
    assert client.post(f"/api/comments/post/uid/{post.post_uid}", json={"content": "x"}).status_code in (400, 422)
    # the comment must belong to this post
    cid = client.post(f"/api/comments/post/{post.id}", json={"content": "mine"}).json()["id"]
    assert client.delete(f"/api/comments/post/{other_post.id}/{cid}").status_code == 404
    assert db.get(models.Comment, cid) is not None


def test_global_post_comments_follow_post_visibility(client, db, make_user, make_post, follow, block):
    owner, fan, stranger = make_user("gpv_owner", is_private=True), make_user("gpv_fan"), make_user("gpv_stranger")
    follow(fan, owner)
    post = make_post(owner)
    base = f"/api/comments/post/{post.id}"
    client.login(stranger)
    assert client.get(base).status_code == 403
    assert client.post(base, json={"content": "x"}).status_code == 403
    client.login(None)
    assert client.get(base).status_code == 403
    client.login(fan)
    assert client.post(base, json={"content": "ok"}).status_code == 201
    assert client.get(base).json()["total"] == 1
    client.login(owner)
    assert client.post(base, json={"content": "own"}).status_code == 201
    owner.is_private = False; db.commit()
    block(owner, stranger)
    client.login(stranger)
    assert client.get(base).status_code == 404
    assert client.post(base, json={"content": "x"}).status_code == 403                  # post route's create code
    assert db.query(models.Comment).filter_by(post_id=post.id).count() == 2


def test_global_post_comments_respect_account_comments_off(client, db, make_user, make_post):
    owner, fan = make_user("gpo_owner"), make_user("gpo_fan")
    post = make_post(owner)
    db.add(models.UserCommentSettings(user_id=owner.id, allow_comments_from="off")); db.commit()
    client.login(fan)
    r = client.post(f"/api/comments/post/{post.id}", json={"content": "x"})
    assert r.status_code == 403 and r.json()["message"] == "Comments are turned off for this account"


def test_global_post_uid_form_is_rejected(client, db, make_user, content_by_type, tmp_static):
    """Posts have no UID comment routes: the global UID form rejects `post`
    (the global post API is /api/comments/post/{post_id})."""
    _owner, uids = content_by_type
    client.login(make_user("gc_nopost"))
    base = f"/api/comments/post/uid/{uids['post']}"
    assert client.get(base).status_code == 422
    assert client.post(base, json={"content": "x"}).status_code == 422
    assert client.post(f"{base}/media", files={"media": ("p.png", PNG, "image/png")}).status_code == 422
    assert client.delete(f"{base}/1").status_code == 422
    assert db.query(models.Comment).count() == 0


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


# ===================== Comment identifiers clients actually have
# Post responses expose only the numeric `id`: posts comment by that id.
# The global reel route accepts video_uid or numeric id.

def test_comments_on_newly_created_post_by_its_id(
        client, db, make_user, fake_post_upload, tmp_static):
    owner, fan = make_user("gcn_owner"), make_user("gcn_fan")
    client.login(owner)
    post_id = client.post("/api/posts", files={"file": ("a.jpg", b"x", "image/jpeg")},
                          data={"caption": "fresh"}).json()["id"]

    client.login(fan)
    text = client.post(f"/api/posts/{post_id}/comments", json={"content": "text on new post"})
    assert text.status_code == 201, text.text
    assert text.json()["post_id"] == post_id
    photo = client.post(f"/api/posts/{post_id}/comments/media",
                        files={"media": ("p.png", PNG, "image/png")}, data={"caption": "pic"})
    assert photo.status_code == 201, photo.text
    assert photo.json()["post_id"] == post_id and photo.json()["media_type"] == "photo"
    assert photo.json()["media_url"]

    # Shows under the right post; the stored UID no longer has comment routes.
    ids = [c["id"] for c in client.get(f"/api/posts/{post_id}/comments").json()["items"]]
    assert ids == [text.json()["id"], photo.json()["id"]]
    stored_uid = db.get(models.Post, post_id).post_uid
    assert client.post(f"/api/posts/uid/{stored_uid}/comments", json={"content": "by uid"}).status_code == 404
    assert client.delete(f"/api/comments/{text.json()['id']}").status_code == 200
    assert client.get(f"/api/posts/{post_id}/comments").json()["total"] == 1


def test_global_comments_on_reel_by_uid_only(client, make_user, make_reel, tmp_static):
    owner, fan = make_user("gcr_owner"), make_user("gcr_fan")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(fan)
    for ref in (reel.video_uid, reel.video_uid):
        r = client.post(f"/api/comments/reel/uid/{ref}", json={"content": f"on {ref}"})
        assert r.status_code == 201, r.text
        assert (r.json()["reel_uid"], r.json()["post_id"]) == (reel.video_uid, None)
        m = client.post(f"/api/comments/reel/uid/{ref}/media",
                        files={"media": ("p.png", PNG, "image/png")})
        assert m.status_code == 201, m.text
        assert m.json()["reel_uid"] == reel.video_uid
    # the numeric id is refused and adds nothing
    assert client.post(f"/api/comments/reel/uid/{reel.id}", json={"content": "by id"}).status_code == 422
    assert client.post(f"/api/comments/reel/uid/{reel.id}/media",
                       files={"media": ("p.png", PNG, "image/png")}).status_code == 422
    assert client.get(f"/api/reels/uid/{reel.video_uid}/comments").json()["total"] == 4


def test_global_post_route_given_a_reel_uid_is_rejected(
        client, make_user, make_reel, tmp_static):
    owner, fan = make_user("gcx_owner"), make_user("gcx_fan")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(fan)
    assert client.post(f"/api/comments/post/uid/{reel.video_uid}", json={"content": "reel via post"}).status_code == 422
    m = client.post(f"/api/comments/post/uid/{reel.video_uid}/media",
                    files={"media": ("p.png", PNG, "image/png")})
    assert m.status_code == 422
    assert client.get(f"/api/reels/uid/{reel.video_uid}/comments").json()["total"] == 0


def test_global_comments_invalid_ids_are_refused(client, make_user, make_reel, tmp_static):
    owner = make_user("gci_owner")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))   # a reel, but no post with that id
    client.login(make_user("gci_fan"))
    for path, expected in (("reel/uid/999999", 422), ("reel/uid/not-a-real-uid", 404), ("reel/uid/%20", 422),
                           ("video/uid/999999", 422), ("video/uid/not-a-real-uid", 404)):
        assert client.post(f"/api/comments/{path}", json={"content": "x"}).status_code == expected, path
        assert client.post(f"/api/comments/{path}/media",
                           files={"media": ("p.png", PNG, "image/png")}).status_code == expected, path
    assert client.post("/api/posts/999999/comments", json={"content": "x"}).json() == {
        "message": "Post not found"}


def test_post_comments_numeric_id_keeps_visibility_rules(client, db, make_user, make_post, block):
    owner, fan = make_user("gcv_owner"), make_user("gcv_fan")
    post = make_post(owner)
    owner.is_private = True
    db.commit()
    client.login(fan)
    assert client.post(f"/api/posts/{post.id}/comments", json={"content": "x"}).status_code == 403
    client.login(owner)   # owner can always comment on their own private post
    assert client.post(f"/api/posts/{post.id}/comments", json={"content": "x"}).status_code == 201
    owner.is_private = False
    db.commit()
    block(owner, fan)
    client.login(fan)
    assert client.post(f"/api/posts/{post.id}/comments", json={"content": "x"}).status_code == 403   # existing create response
    assert client.get(f"/api/posts/{post.id}/comments").status_code == 404                           # reading stays hidden

# ================================================== post_uid in responses

@pytest.fixture()
def fake_post_upload(monkeypatch):
    from app.routers import content_routes
    monkeypatch.setattr(content_routes, "save_upload_file",
                        lambda f, folder, allow_video=False, **_: (f"/static/{folder}/fake.jpg", "image"))


def test_post_responses_carry_numeric_id_only(client, db, make_user, fake_post_upload):
    """Create / detail / user listing return the numeric `id` and no UID
    (original response format). The stored post_uid still resolves for the
    /api/posts/uid/{post_uid} detail route."""
    owner = make_user("create_owner")
    client.login(owner)
    r = client.post("/api/posts", files={"file": ("a.jpg", b"x", "image/jpeg")}, data={"caption": "id post"})
    assert r.status_code == 201, r.text
    created = r.json()
    assert isinstance(created["id"], int) and "post_uid" not in created

    detail = client.get(f"/api/posts/{created['id']}").json()
    assert detail["id"] == created["id"] and "post_uid" not in detail
    listed = client.get(f"/api/users/{owner.id}/posts").json()["items"]
    assert [p["id"] for p in listed] == [created["id"]] and all("post_uid" not in p for p in listed)
    for p in client.get("/api/posts/feed").json()["items"]:
        assert "post_uid" not in p

    stored_uid = db.get(models.Post, created["id"]).post_uid
    assert stored_uid and client.get(f"/api/posts/uid/{stored_uid}").json()["id"] == created["id"]


def test_explore_posts_carry_numeric_id_only(client, make_user, make_post):
    owner = make_user("explore_owner")
    post = make_post(owner, caption="explore me")
    client.login(make_user("explore_viewer"))
    r = client.get("/api/explore/search", params={"tab": "posts", "sort": "latest"})
    assert r.status_code == 200, r.text
    items = r.json()["posts"]["items"]
    assert [i["id"] for i in items if i["id"] == post.id] == [post.id]
    assert all("post_uid" not in i for i in items)


# ========================================= comment items: numeric post id, reel UID

def test_comment_items_carry_the_post_id_or_the_reel_uid(client, make_user, make_post, make_reel):
    owner = make_user("cu_owner")
    fan = make_user("cu_fan")
    post = make_post(owner)
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(fan)

    pc = client.post(f"/api/posts/{post.id}/comments", json={"content": "on post"}).json()
    assert (pc["post_id"], pc["reel_uid"]) == (post.id, None)
    rc = client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "on reel"}).json()
    assert (rc["post_id"], rc["reel_uid"]) == (None, reel.video_uid)
    reply = client.post(f"/api/comments/{pc['id']}/reply", json={"content": "reply"})
    assert reply.status_code == 201, reply.text
    assert reply.json()["post_id"] == post.id

    for item in (pc, rc, reply.json(), *client.get(f"/api/posts/{post.id}/comments").json()["items"]):
        assert "post_uid" not in item and "reel_id" not in item

    # the comment's own numeric id drives the follow-up calls
    assert client.delete(f"/api/comments/{pc['id']}").status_code == 200
    assert client.delete(f"/api/comments/{rc['id']}").status_code == 200


# ================================ one numeric post_id across every post API

def test_same_post_id_across_create_feed_like_save_share_and_analytics(
        client, db, make_user, follow, fake_post_upload):
    owner, fan, friend = make_user("pid_owner"), make_user("pid_fan"), make_user("pid_friend")
    follow(fan, owner)

    # Create Post: request/response unchanged; the numeric `id` is THE post id.
    client.login(owner)
    created = client.post("/api/posts", files={"file": ("a.jpg", b"x", "image/jpeg")}, data={"caption": "one id"})
    assert created.status_code == 201, created.text
    post_id = created.json()["id"]
    assert isinstance(post_id, int)

    client.login(fan)
    feed_ids = [p["id"] for p in client.get("/api/posts/feed").json()["items"]]
    assert post_id in feed_ids                                                       # Feed
    assert client.post("/api/likes", json={"target_type": "post", "target_id": post_id}).status_code == 201   # Like
    assert client.post(f"/api/posts/{post_id}/save").status_code == 200              # Save
    share = client.post("/api/share/internal", json={"content_type": "post", "content_id": post_id,
                                                      "recipient_ids": [friend.id]})
    assert share.status_code == 201, share.text                                     # Share
    assert client.post(f"/api/posts/{post_id}/comments", json={"content": "nice"}).status_code == 201
    view = client.post(f"/api/analytics/content/post/{post_id}/interactions", json={"event_type": "view"})
    assert view.status_code == 201 and view.json()["content_id"] == post_id         # View
    # The owner's own view is recorded by the generic route but never counted.
    client.login(owner)
    assert client.post(f"/api/analytics/content/post/{post_id}/interactions",
                       json={"event_type": "view"}).status_code == 201

    base = f"/api/posts/{post_id}"
    post_uid = db.get(models.Post, post_id).post_uid
    overview = client.get(f"{base}/insights").json()
    # Insights by post_id and by post_uid return the same body (both ids).
    assert overview["post_id"] == post_id and overview["post_uid"] == post_uid
    assert client.get(f"/api/posts/uid/{post_uid}/insights").json() == overview
    assert (overview["views"], overview["reach"]) == (1, 1)
    assert overview["engagement"] == {"likes": 1, "comments": 1, "shares": 1, "saves": 1, "reposts": None}
    assert overview["total_interactions"] == 4

    engagement = client.get(f"{base}/insights/engagement").json()
    assert engagement["interactions"]["total_interactions"] == 4 and engagement["reach"]["total_views"] == 1
    reach = client.get(f"{base}/insights/reach").json()
    assert reach["audience"]["followers"] == 1 and reach["audience"]["non_followers"] == 0
    interactions = client.get(f"{base}/insights/interactions").json()
    assert (interactions["likes"], interactions["saves"], interactions["shares"]) == (1, 1, 1)
    timeline = client.get(f"{base}/insights/timeline?period=24h").json()
    assert sum(i["views"] for i in timeline["items"]) == 1
    assert sum(i["shares"] for i in timeline["items"]) == 1
    viewers = client.get(f"{base}/audience/viewers").json()
    assert [v["user_id"] for v in viewers["items"]] == [fan.id] and viewers["items"][0]["is_follower"] is True
    for body in (engagement, reach, interactions, timeline, viewers):
        assert body["post_id"] == post_id and body["post_uid"] == post_uid

    # The existing generic analytics endpoint takes the same id.
    generic = client.get(f"/api/analytics/content/post/{post_id}/interactions").json()
    assert generic["content_id"] == post_id and generic["counts"]["view"] == 2   # raw log: owner's view included


NUMERIC_POST_SUFFIXES = ["insights", "insights/engagement", "insights/reach",
                         "insights/interactions", "insights/timeline", "audience/viewers"]


def test_numeric_post_analytics_auth_and_errors(client, make_user, make_post):
    owner, other = make_user("pn_owner"), make_user("pn_other")
    post = make_post(owner)
    client.login(None)
    assert client.get(f"/api/posts/{post.id}/insights").status_code == 401
    client.login(other)
    for suffix in NUMERIC_POST_SUFFIXES:
        assert client.get(f"/api/posts/{post.id}/{suffix}").status_code == 403, suffix
        assert client.get(f"/api/posts/999999/{suffix}").status_code == 404, suffix
    client.login(owner)
    for suffix in NUMERIC_POST_SUFFIXES:
        r = client.get(f"/api/posts/{post.id}/{suffix}")
        assert r.status_code == 200 and r.json()["post_id"] == post.id, suffix
    # same validation status as the reel/video numeric analytics (app-wide 400)
    assert client.get(f"/api/posts/{post.id}/insights?period=2d").status_code == 400


def test_post_uid_analytics_aliases_match_numeric(client, make_user, make_post):
    owner, fan = make_user("pa_owner"), make_user("pa_fan")
    post = make_post(owner)
    client.login(fan)
    assert client.post(f"/api/analytics/content/post/{post.id}/interactions",
                       json={"event_type": "view"}).status_code == 201
    client.login(owner)
    for suffix in NUMERIC_POST_SUFFIXES:
        numeric = client.get(f"/api/posts/{post.id}/{suffix}").json()
        by_uid = client.get(f"/api/posts/uid/{post.post_uid}/{suffix}").json()
        # Same body by id and by UID: both carry post_id and post_uid.
        assert by_uid == numeric, suffix
        assert numeric["post_id"] == post.id and numeric["post_uid"] == post.post_uid, suffix
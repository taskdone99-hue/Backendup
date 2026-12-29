"""Tag approval: pending list pagination/ordering across content types,
cross-user and anonymous access, duplicates and state transitions."""
from datetime import datetime, timedelta, timezone

import pytest

from app import models


@pytest.fixture()
def make_story(db):
    def _make(owner):
        s = models.Story(user_id=owner.id, media_url="/static/stories/x.jpg",
                         expires_at=datetime.now(timezone.utc) + timedelta(hours=24))
        db.add(s); db.commit(); db.refresh(s)
        return s
    return _make


@pytest.fixture()
def manual(db):
    def _set(user):
        db.add(models.UserTagSettings(user_id=user.id, approve_tags_manually=True))
        db.commit()
    return _set


def tag_body(user):
    return {"tags": [{"user_id": user.id, "x_position": None, "y_position": None}]}


@pytest.fixture()
def scene(client, make_user, manual):
    owner, me, other = make_user("owner"), make_user("me"), make_user("other")
    manual(me)
    return owner, me, other


def _tag(client, owner, me, kind, obj):
    client.login(owner)
    plural = {"story": "stories"}.get(kind, kind + "s")
    # reels are addressed by UID only (23 Dec); posts / stories keep their id
    path = f"/api/reels/uid/{obj.video_uid}/tags" if kind == "reel" else f"/api/{plural}/{obj.id}/tags"
    r = client.post(path, json=tag_body(me))
    assert r.status_code == 201, r.text


def test_pending_empty_and_requires_login(client, scene):
    owner, me, _ = scene
    client.login(me)
    assert client.get("/api/tags/pending").json() == {"total": 0, "limit": 20, "offset": 0, "items": []}
    client.login(None)
    assert client.get("/api/tags/pending").status_code == 401


def test_pending_mixed_types_pagination_order_and_no_duplicates(client, db, scene, make_post, make_reel, make_story):
    owner, me, _ = scene
    objs = [("post", make_post(owner)), ("reel", make_reel(owner)),
            ("post", make_post(owner)), ("story", make_story(owner)), ("reel", make_reel(owner))]
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    models_by = {"post": (models.PostTag, "post_id"), "reel": (models.ReelTag, "reel_id"),
                 "story": (models.StoryTag, "story_id")}
    for i, (kind, obj) in enumerate(objs):
        _tag(client, owner, me, kind, obj)
        M, fk = models_by[kind]
        db.query(M).filter(getattr(M, fk) == obj.id).update({"tagged_at": base + timedelta(seconds=i)})
        db.commit()   # distinct timestamps: tagged_at has 1s resolution, ties across types are arbitrary

    client.login(me)
    full = client.get("/api/tags/pending", params={"limit": 100}).json()
    assert full["total"] == 5
    ref = lambda i: (i["content_type"], i["content_uid"] if i["content_type"] == "reel" else i["content_id"])  # noqa: E731
    keys = [ref(i) for i in full["items"]]
    assert len(set(keys)) == 5                                   # no duplicates
    assert keys == [(k, o.video_uid if k == "reel" else o.id) for k, o in reversed(objs)]        # newest first

    pages = [client.get("/api/tags/pending", params={"limit": 2, "offset": o}).json() for o in (0, 2, 4, 8)]
    assert [len(p["items"]) for p in pages] == [2, 2, 1, 0]
    assert all(p["total"] == 5 for p in pages)
    paged = [ref(i) for p in pages for i in p["items"]]
    assert paged == keys


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
def test_pending_rejects_bad_pagination(client, scene, params):
    _, me, _ = scene
    client.login(me)
    assert client.get("/api/tags/pending", params=params).status_code == 400


def test_pending_only_lists_my_own_tags(client, scene, make_post):
    owner, me, other = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    client.login(other)
    assert client.get("/api/tags/pending").json()["total"] == 0


@pytest.mark.parametrize("path", ["approve", "decline", "hide"])
def test_someone_else_cannot_act_on_my_pending_tag(client, db, scene, make_post, path):
    owner, me, other = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    for who in (other, owner):                # a stranger and even the content owner
        client.login(who)
        assert client.post(f"/api/tags/post/{post.id}/{path}").status_code == 404
    tag = db.query(models.PostTag).one()
    assert tag.user_id == me.id and tag.is_approved is False and not tag.hidden_from_profile


@pytest.mark.parametrize("method,path", [("post", "approve"), ("post", "decline"),
                                         ("post", "hide"), ("delete", "hide")])
def test_tag_actions_require_login(client, scene, make_post, method, path):
    owner, me, _ = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    client.login(None)
    assert getattr(client, method)(f"/api/tags/post/{post.id}/{path}").status_code == 401


def test_approve_unknown_content_is_404_and_bad_type_is_400(client, scene):
    _, me, _ = scene
    client.login(me)
    assert client.post("/api/tags/post/999999/approve").status_code == 404
    assert client.post("/api/tags/banana/1/approve").status_code == 400


def test_approve_then_decline_removes_approved_tag_and_second_decline_404(client, db, scene, make_reel):
    owner, me, _ = scene
    reel = make_reel(owner)
    _tag(client, owner, me, "reel", reel)
    client.login(me)
    assert client.post(f"/api/tags/reel/{reel.video_uid}/approve").status_code == 200
    assert db.query(models.ReelTag).one().is_approved is True
    assert client.post(f"/api/tags/reel/{reel.video_uid}/decline").status_code == 200
    assert db.query(models.ReelTag).count() == 0
    assert client.post(f"/api/tags/reel/{reel.video_uid}/approve").status_code == 404


def test_approve_story_tag_and_pending_drops_it(client, db, scene, make_story):
    owner, me, _ = scene
    story = make_story(owner)
    _tag(client, owner, me, "story", story)
    client.login(me)
    assert client.get("/api/tags/pending").json()["items"][0]["content_type"] == "story"
    assert client.post(f"/api/tags/story/{story.id}/approve").status_code == 200
    assert client.get("/api/tags/pending").json()["total"] == 0


def test_retagging_while_pending_does_not_create_duplicate_pending(client, db, scene, make_post):
    owner, me, _ = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    client.login(owner)
    client.post(f"/api/posts/{post.id}/tags", json=tag_body(me))
    assert db.query(models.PostTag).count() == 1
    client.login(me)
    assert client.get("/api/tags/pending").json()["total"] == 1


def test_pending_hides_content_of_blocked_owner(client, db, scene, make_post):
    owner, me, _ = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    db.add(models.UserBlock(blocker_id=me.id, blocked_id=owner.id)); db.commit()
    client.login(me)
    assert client.get("/api/tags/pending").json()["total"] == 0


def test_hidden_tag_stays_on_content_and_unhide_is_idempotent(client, db, scene, make_post):
    owner, me, _ = scene
    post = make_post(owner)
    _tag(client, owner, me, "post", post)
    client.login(me)
    client.post(f"/api/tags/post/{post.id}/approve")
    for _ in range(2):
        assert client.post(f"/api/tags/post/{post.id}/hide").status_code == 200
    assert db.query(models.PostTag).one().hidden_from_profile is True
    for _ in range(2):
        assert client.delete(f"/api/tags/post/{post.id}/hide").status_code == 200
    assert db.query(models.PostTag).one().hidden_from_profile is False

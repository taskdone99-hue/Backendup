from app import models


def test_engagement_screen_endpoints(client, db, make_user, make_reel):
    owner = make_user("engagement_owner")
    viewer = make_user("engagement_viewer")
    reel = make_reel(owner)

    db.add_all([
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="view",
            audience_type="non_followers", source="suggested_content",
        ),
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="skip",
            audience_type="non_followers", source="suggested_content",
        ),
    ])
    db.add(models.Like(
        user_id=viewer.id, target_type=models.LikeTargetType.reel,
        target_id=reel.id,
    ))
    db.commit()

    client.login(owner)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights/engagement")
    assert response.status_code == 200
    payload = response.json()
    assert payload["reach"]["total_reach"] == 1
    assert payload["reach"]["unique_accounts_reached"] == 1
    assert payload["viewing"]["viewed"] == 1
    assert payload["viewing"]["skipped"] == 1
    assert payload["reach_sources"]["data"][0]["source"] == "suggested_content"
    assert payload["interactions"]["likes"] == 1
    assert payload["interactions"]["reposts"] is None
    assert payload["engagement_rate"] == 100.0

    for suffix, expected_key in [
        ("reach", "unique_accounts_reached"),
        ("views", "viewed"),
        ("sources", "data"),
        ("interactions", "likes"),
    ]:
        result = client.get(f"/api/reels/uid/{reel.video_uid}/insights/{suffix}")
        assert result.status_code == 200
        assert expected_key in result.json()


def test_engagement_endpoints_are_owner_only(client, make_user, make_reel):
    owner = make_user("engagement_private_owner")
    other = make_user("engagement_private_other")
    reel = make_reel(owner)
    client.login(other)
    for suffix in ("engagement", "reach", "views", "sources", "interactions"):
        response = client.get(f"/api/reels/uid/{reel.video_uid}/insights/{suffix}")
        assert response.status_code == 403


# ---------------------------------------------------------------- 24 Dec: likes follow the comment rules
# A user blocked by the creator could like the reel (POST /api/reels/uid/{uid}/like
# and POST /api/likes checked the reel's own visibility but not blocks or private
# accounts); commenting already answered 404 / 403.

def test_blocked_and_private_rules_apply_to_reel_and_post_likes(client, db, make_user, make_reel, make_post, follow):
    owner, fan, blocked = make_user("lk_owner"), make_user("lk_fan"), make_user("lk_blocked")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id))
    db.commit()
    reel, post = make_reel(owner), make_post(owner)

    def likes(target_type, target_id):
        return db.query(models.Like).filter_by(target_type=target_type, target_id=target_id).count()

    client.login(blocked)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/like").status_code == 404
    assert client.post("/api/likes", json={"target_type": "reel", "target_id": reel.video_uid}).status_code == 404
    assert client.post("/api/likes", json={"target_type": "post", "target_id": post.id}).status_code == 404
    assert likes(models.LikeTargetType.reel, reel.id) == 0 and likes(models.LikeTargetType.post, post.id) == 0

    client.login(fan)
    first = client.post(f"/api/reels/uid/{reel.video_uid}/like")
    again = client.post(f"/api/reels/uid/{reel.video_uid}/like")                 # idempotent
    assert (first.status_code, again.status_code) == (201, 201) and again.json()["likes_count"] == 1
    assert client.post("/api/likes", json={"target_type": "post", "target_id": post.id}).status_code == 201
    assert likes(models.LikeTargetType.reel, reel.id) == 1 and likes(models.LikeTargetType.post, post.id) == 1

    private = make_user("lk_private", is_private=True)
    private_reel, private_post = make_reel(private), make_post(private)
    r = client.post(f"/api/reels/uid/{private_reel.video_uid}/like")
    assert r.status_code == 403 and r.json()["message"] == "This account is private"
    assert client.post("/api/likes", json={"target_type": "post", "target_id": private_post.id}).status_code == 403
    follow(fan, private)
    assert client.post(f"/api/reels/uid/{private_reel.video_uid}/like").status_code == 201
    client.login(private)                                                     # the owner can like their own
    assert client.post("/api/likes", json={"target_type": "post", "target_id": private_post.id}).status_code == 201


# ------------------------------------------------------------ likes lists + like / unlike (round 18)

import contextlib

import pytest
from sqlalchemy import event


@contextlib.contextmanager
def _count_queries(db):
    engine = db.get_bind()
    seen = []
    listener = lambda *a, **k: seen.append(a[2])            # noqa: E731  (statement)
    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listener)


def _likers(db, make_user, n, prefix):
    return [make_user(f"{prefix}{i}") for i in range(n)]


def _like_all(db, users, target_type, target_id):
    for u in users:
        db.add(models.Like(user_id=u.id, target_type=target_type, target_id=target_id))
    db.commit()


def test_post_likes_list_follows_post_privacy(client, db, make_user, make_post, follow):
    owner, fan, blocked = make_user("pl_owner", is_private=True), make_user("pl_fan"), make_user("pl_blocked")
    post = make_post(owner)
    _like_all(db, [owner], models.LikeTargetType.post, post.id)
    path = f"/api/posts/{post.id}/likes"
    client.login(None)
    assert client.get(path).status_code == 403                 # was 200: anyone could list a private post's likers
    client.login(fan)
    r = client.get(path)
    assert r.status_code == 403 and r.json()["message"] == "This account is private"
    follow(fan, owner)
    assert client.get(path).status_code == 200
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id))
    db.commit()
    follow(blocked, owner)
    client.login(blocked)
    assert client.get(path).status_code == 404
    client.login(owner)
    assert client.get(path).json()["total"] == 1


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_likes_lists_report_is_following_without_a_query_per_liker(client, db, make_user, make_post, make_reel, follow, kind):
    owner, viewer = make_user(f"{kind}_lo"), make_user(f"{kind}_lv")
    target = make_post(owner) if kind == "post" else make_reel(owner)
    target_type = models.LikeTargetType.post if kind == "post" else models.LikeTargetType.reel
    path = f"/api/posts/{target.id}/likes" if kind == "post" else f"/api/reels/uid/{target.video_uid}/likes"
    first = _likers(db, make_user, 2, f"{kind}_a")
    _like_all(db, first, target_type, target.id)
    follow(viewer, first[0])
    client.login(viewer)
    with _count_queries(db) as few:
        small = client.get(path).json()
    more = _likers(db, make_user, 5, f"{kind}_b")
    _like_all(db, more, target_type, target.id)
    follow(viewer, more[2])
    with _count_queries(db) as many:
        big = client.get(path).json()
    assert big["total"] == 7 and len(big["items"]) == 7
    assert len(many) == len(few), (len(few), len(many))      # no per-liker follow lookups
    following = {i["id"] for i in big["items"] if i["is_following"]}
    assert following == {first[0].id, more[2].id}
    assert small["items"][0].keys() >= {"id", "username", "full_name", "avatar_url", "is_following"}


def test_post_like_unlike_is_idempotent_and_counts_stay_right(client, db, make_user, make_post):
    owner, fan, other = make_user("pi_owner"), make_user("pi_fan"), make_user("pi_other")
    post = make_post(owner)
    count = lambda: db.query(models.Like).filter_by(target_type=models.LikeTargetType.post, target_id=post.id).count()  # noqa: E731
    client.login(fan)
    for _ in range(3):
        r = client.post("/api/likes", json={"target_type": "post", "target_id": post.id})
        assert r.status_code == 201 and r.json()["likes_count"] == 1
    assert count() == 1
    client.login(other)
    assert client.post("/api/likes", json={"target_type": "post", "target_id": post.id}).json()["likes_count"] == 2
    assert client.get(f"/api/posts/{post.id}").json()["likes_count"] == 2
    assert client.get(f"/api/posts/{post.id}/likes").json()["total"] == 2
    for _ in range(2):
        r = client.delete("/api/likes", params={"target_type": "post", "target_id": post.id})
        assert r.status_code == 200 and r.json()["message"] == "Unliked"
    assert count() == 1 and client.get(f"/api/posts/{post.id}").json()["likes_count"] == 1
    assert client.get(f"/api/posts/{post.id}").json()["is_liked"] is False
    assert client.post("/api/likes", json={"target_type": "post", "target_id": 999999}).status_code == 404
    client.login(None)
    assert client.post("/api/likes", json={"target_type": "post", "target_id": post.id}).status_code == 401
    assert client.delete("/api/likes", params={"target_type": "post", "target_id": post.id}).status_code == 401


def test_reel_like_unlike_is_idempotent_and_counts_stay_right(client, db, make_user, make_reel):
    owner, fan, other = make_user("ri_owner"), make_user("ri_fan"), make_user("ri_other")
    reel = make_reel(owner)
    path = f"/api/reels/uid/{reel.video_uid}/like"
    count = lambda: db.query(models.Like).filter_by(target_type=models.LikeTargetType.reel, target_id=reel.id).count()  # noqa: E731
    client.login(fan)
    for _ in range(3):
        r = client.post(path)
        assert r.status_code == 201 and r.json()["likes_count"] == 1
    client.login(other)
    assert client.post(path).json()["likes_count"] == 2
    detail = client.get(f"/api/reels/uid/{reel.video_uid}").json()
    assert (detail["likes_count"], detail["is_liked"]) == (2, True)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/likes").json()["total"] == 2
    for _ in range(2):
        assert client.delete(path).json() == {"message": "Unliked"}
    assert count() == 1 and client.get(f"/api/reels/uid/{reel.video_uid}").json()["likes_count"] == 1
    assert client.post("/api/reels/uid/no-such-reel/like").status_code == 404
    client.login(None)
    assert client.post(path).status_code == 401


class _MissFirstLookup:
    """Session proxy whose first Like lookup finds nothing, as when two like
    requests arrive at the same moment and both pass the "already liked?" check."""
    def __init__(self, session):
        self._s, self._missed = session, False

    def query(self, *entities):
        q = self._s.query(*entities)
        if len(entities) == 1 and entities[0] is models.Like and not self._missed:
            return _Chain(q, self)
        return q

    def __getattr__(self, name):
        return getattr(self._s, name)


class _Chain:
    def __init__(self, q, owner):
        self._q, self._owner = q, owner

    def filter(self, *a, **k):
        return _Chain(self._q.filter(*a, **k), self._owner)

    def filter_by(self, **k):
        return _Chain(self._q.filter_by(**k), self._owner)

    def first(self):
        self._owner._missed = True
        return None

    def __getattr__(self, name):
        return getattr(self._q, name)


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_simultaneous_like_keeps_one_row(client, db, make_user, make_post, make_reel, kind):
    from app.database import get_db
    from app.main import app
    owner, fan = make_user(f"race_{kind}_o"), make_user(f"race_{kind}_f")
    target = make_post(owner) if kind == "post" else make_reel(owner)
    target_type = models.LikeTargetType.post if kind == "post" else models.LikeTargetType.reel
    db.add(models.Like(user_id=fan.id, target_type=target_type, target_id=target.id))   # the other request won
    db.commit()

    def _racing_db():
        yield _MissFirstLookup(db)
    app.dependency_overrides[get_db] = _racing_db
    client.login(fan)
    r = (client.post("/api/likes", json={"target_type": "post", "target_id": target.id}) if kind == "post"
         else client.post(f"/api/reels/uid/{target.video_uid}/like"))
    assert r.status_code == 201, r.text
    assert r.json()["likes_count"] == 1
    assert db.query(models.Like).filter_by(target_type=target_type, target_id=target.id).count() == 1

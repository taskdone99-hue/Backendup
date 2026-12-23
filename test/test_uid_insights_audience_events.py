"""UID-based Reel/Video insights: valid UID, invalid UID, access control, duplicates.

Complements test_uid_analytics_routes.py (route sweep) with data-bearing cases:
events recorded through the UID routes must be visible through both the UID and
the legacy numeric routes (one implementation, no divergence).
"""
import uuid

import pytest

from app import models


@pytest.fixture
def make_video(db):
    def _make(owner, **kwargs):
        row = models.Video(
            user_id=owner.id,
            video_uid=kwargs.pop("video_uid", str(uuid.uuid4())),
            title="uid insights video",
            video_url="/static/videos/uid-insights.mp4",
            **kwargs,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    return _make


def _views(client, kind, uid):
    """Total views from the overview payload (same key for reels and videos)."""
    resp = client.get(f"/api/{kind}/uid/{uid}/insights")
    assert resp.status_code == 200, resp.text
    return resp.json()["views"]


def _kinds(make_reel, make_video):
    return [
        ("reels", lambda owner: make_reel(owner, video_uid=str(uuid.uuid4()))),
        ("videos", lambda owner: make_video(owner)),
    ]


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_valid_uid_event_then_owner_sees_same_data_via_uid_and_numeric(
    client, make_user, make_reel, make_video, kind
):
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner, viewer = make_user(f"{kind}_o"), make_user(f"{kind}_v")
    item = maker(owner)

    client.login(viewer)
    r = client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events",
                    json={"event_type": "view", "source": "feed", "watched_seconds": 5})
    assert r.status_code == 201, r.text

    client.login(owner)
    by_uid = client.get(f"/api/{kind}/uid/{item.video_uid}/insights")
    by_id = client.get(f"/api/{kind}/{item.id}/insights")
    assert by_uid.status_code == 200
    if kind == "reels":  # reels are UID-only since 23 Dec: the numeric route is gone
        assert by_id.status_code in (404, 405)
    else:
        assert by_id.status_code == 200 and by_uid.json() == by_id.json()
    assert by_uid.json()["views"] == 1
    # numeric id is still reported internally for relationships
    assert by_uid.json().get(f"{kind[:-1]}_id") == item.id


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_duplicate_client_event_id_via_uid_counts_once(
    client, make_user, make_reel, make_video, kind
):
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner, viewer = make_user(f"{kind}_do"), make_user(f"{kind}_dv")
    item = maker(owner)
    body = {"event_type": "view", "client_event_id": "evt-123", "watched_seconds": 3}

    client.login(viewer)
    first = client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events", json=body)
    second = client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events", json=body)
    assert first.status_code == 201
    assert second.status_code in (200, 201)
    assert second.json().get("duplicate") is True or second.json().get("recorded") is False \
        or second.json().get("deduplicated") is True

    # a retry through the legacy numeric route is the same logical event
    # (long videos only: the numeric reel route was removed 23 Dec)
    third = client.post(f"/api/{kind}/{item.id}/insights/events", json=body)
    assert third.status_code in ((200, 201) if kind == "videos" else (404, 405))

    client.login(owner)
    assert _views(client, kind, item.video_uid) == 1


@pytest.mark.parametrize("kind", ["reels", "videos"])
@pytest.mark.parametrize("bad_uid", ["does-not-exist", "%20", "0", "123456789"])
def test_invalid_uid_is_404_for_read_and_write(client, make_user, kind, bad_uid):
    user = make_user(f"{kind}_inv")
    client.login(user)
    assert client.get(f"/api/{kind}/uid/{bad_uid}/insights").status_code == 404
    assert client.get(f"/api/{kind}/uid/{bad_uid}/audience").status_code == 404
    assert client.post(f"/api/{kind}/uid/{bad_uid}/insights/events",
                       json={"event_type": "view"}).status_code == 404


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_numeric_id_is_not_accepted_as_uid(client, make_user, make_reel, make_video, kind):
    """A numeric id placed in the UID slot must not resolve (UIDs only)."""
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner = make_user(f"{kind}_nu")
    item = maker(owner)
    client.login(owner)
    assert client.get(f"/api/{kind}/uid/{item.id}/insights").status_code == 404


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_unauthenticated_and_non_owner_blocked_with_data_present(
    client, make_user, make_reel, make_video, kind
):
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner, viewer = make_user(f"{kind}_ao"), make_user(f"{kind}_av")
    item = maker(owner)
    client.login(viewer)
    client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events", json={"event_type": "view"})

    assert client.get(f"/api/{kind}/uid/{item.video_uid}/audience").status_code == 403
    assert client.get(f"/api/{kind}/uid/{item.video_uid}/insights").status_code == 403
    client.login(None)
    assert client.get(f"/api/{kind}/uid/{item.video_uid}/audience").status_code == 401
    assert client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events",
                       json={"event_type": "view"}).status_code == 401


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_owner_cannot_inflate_own_views_via_uid(client, make_user, make_reel, make_video, kind):
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner = make_user(f"{kind}_self")
    item = maker(owner)
    client.login(owner)
    r = client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events", json={"event_type": "view"})
    assert r.status_code == 400
    client.login(owner)
    assert _views(client, kind, item.video_uid) == 0


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_invalid_event_payload_is_rejected_via_uid(client, make_user, make_reel, make_video, kind):
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner, viewer = make_user(f"{kind}_po"), make_user(f"{kind}_pv")
    item = maker(owner)
    client.login(viewer)
    assert client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events",
                       json={"event_type": "bogus"}).status_code == 400
    assert client.post(f"/api/{kind}/uid/{item.video_uid}/insights/events",
                       json={"event_type": "view", "progress_percent": 101}).status_code == 400


# ======================================================================
# Post Insights and Video Insights: every ID endpoint and its UID twin
# return the same body (same keys and numbers), share permissions, period
# filters and event records.
# ======================================================================

POST_GETS = ["insights", "insights/engagement", "insights/reach", "insights/interactions",
             "insights/timeline", "audience/viewers"]
VIDEO_GETS = ["insights", "insights/engagement", "insights/reach", "insights/views",
              "insights/interactions", "insights/timeline", "insights/impact-rates",
              "insights/retention", "insights/sources", "audience", "audience/viewers",
              "audience/age", "audience/countries", "audience/gender"]
PERIOD_GETS = {"posts": ["insights", "insights/reach", "insights/interactions", "insights/timeline"],
               "videos": ["insights", "insights/timeline"]}
PERIODS = ["12h", "24h", "7d", "30d", "6m", "1y", "lifetime"]


def _same_moment(body):
    """period_start is 'now minus period', computed per request."""
    return {k: v for k, v in body.items() if k != "period_start"}


@pytest.fixture
def seeded(db, make_user, make_post, make_video, follow):
    """An owner's post and long video, viewed and liked by a follower and a stranger."""
    owner, fan, stranger = make_user("pv_owner"), make_user("pv_fan"), make_user("pv_stranger")
    follow(fan, owner)
    post = make_post(owner)
    video = make_video(owner)
    db.add(models.VideoLike(user_id=fan.id, video_id=video.id))
    db.commit()
    return {"owner": owner, "fan": fan, "stranger": stranger, "posts": post, "videos": video}


def _record_views(client, s):
    client.login(s["fan"])
    assert client.post("/api/likes", json={"target_type": "post", "target_id": s["posts"].id}).status_code == 201
    for viewer, src in ((s["fan"], "feed"), (s["stranger"], "explore")):
        client.login(viewer)
        assert client.post(f"/api/posts/{s['posts'].id}/insights/events",
                           json={"event_type": "view", "watched_seconds": 2}).status_code == 201
        assert client.post(f"/api/posts/uid/{s['posts'].post_uid}/insights/events",
                           json={"event_type": "view"}).status_code == 201
        assert client.post(f"/api/videos/{s['videos'].id}/insights/events",
                           json={"event_type": "view", "source": src, "watched_seconds": 4,
                                 "progress_percent": 80}).status_code == 201
        assert client.post(f"/api/videos/uid/{s['videos'].video_uid}/insights/events",
                           json={"event_type": "view", "source": src, "watched_seconds": 1,
                                 "progress_percent": 20}).status_code == 201


def _paths(kind, item):
    uid = item.post_uid if kind == "posts" else item.video_uid
    return f"/api/{kind}/{item.id}", f"/api/{kind}/uid/{uid}"


@pytest.mark.parametrize("kind, suffix", [("posts", s) for s in POST_GETS] + [("videos", s) for s in VIDEO_GETS])
def test_id_and_uid_insights_return_identical_bodies(client, seeded, kind, suffix):
    _record_views(client, seeded)
    by_id, by_uid = _paths(kind, seeded[kind])
    client.login(seeded["owner"])
    a, b = client.get(f"{by_id}/{suffix}"), client.get(f"{by_uid}/{suffix}")
    assert a.status_code == b.status_code == 200, (a.text, b.text)
    assert a.json() == b.json()
    assert list(a.json()) == list(b.json())          # same keys in the same order
    item, key = seeded[kind], kind[:-1]
    assert a.json()[f"{key}_id"] == item.id
    assert a.json()[f"{key}_uid"] == (item.post_uid if kind == "posts" else item.video_uid)


@pytest.mark.parametrize("kind", ["posts", "videos"])
@pytest.mark.parametrize("period", PERIODS)
def test_period_filter_same_for_id_and_uid(client, seeded, kind, period):
    _record_views(client, seeded)
    by_id, by_uid = _paths(kind, seeded[kind])
    client.login(seeded["owner"])
    for suffix in PERIOD_GETS[kind]:
        a = client.get(f"{by_id}/{suffix}", params={"period": period})
        b = client.get(f"{by_uid}/{suffix}", params={"period": period})
        assert a.status_code == b.status_code == 200, (suffix, a.text, b.text)
        assert _same_moment(a.json()) == _same_moment(b.json()), suffix
        assert a.json()["period"] == period
    overview = client.get(f"{by_id}/insights", params={"period": period}).json()
    assert overview["views"] == 4 and overview["reach"] == 2   # all events are from just now


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_id_and_uid_events_share_one_record_store(client, db, seeded, kind):
    item = seeded[kind]
    by_id, by_uid = _paths(kind, item)
    client.login(seeded["fan"])
    body = {"event_type": "view"} if kind == "posts" else {"event_type": "view", "client_event_id": "same-evt"}
    a = client.post(f"{by_id}/insights/events", json=body)
    assert a.status_code == 201, a.text
    if kind == "posts":
        b = client.post(f"{by_uid}/insights/events", json=body)
        assert b.status_code == 201
        assert set(a.json()) == set(b.json()) == {"recorded", "event_id", "post_id", "post_uid", "audience"}
        assert a.json()["audience"] == "followers"
        rows = db.query(models.ContentInteractionEvent).filter_by(content_type="post", content_id=item.id).count()
        assert rows == 2                                  # one row per call, in the existing table
    else:
        # The same client_event_id sent to the UID route is a retry of the same view.
        b = client.post(f"{by_uid}/insights/events", json=body)
        assert b.status_code == 201
        assert b.json() == {"recorded": False, "duplicate": True, "video_id": item.id, "video_uid": item.video_uid}
        assert set(a.json()) == {"recorded", "event_id", "video_id", "video_uid"}
        rows = db.query(models.VideoInsightEvent).filter_by(video_id=item.id).count()
        assert rows == 1
    client.login(seeded["owner"])
    views = client.get(f"{by_id}/insights").json()["views"]
    assert views == client.get(f"{by_uid}/insights").json()["views"] == (2 if kind == "posts" else 1)


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_owner_only_and_auth_for_id_and_uid(client, seeded, kind):
    _record_views(client, seeded)
    by_id, by_uid = _paths(kind, seeded[kind])
    suffixes = POST_GETS if kind == "posts" else VIDEO_GETS
    for base in (by_id, by_uid):
        client.login(None)
        for suffix in suffixes:
            assert client.get(f"{base}/{suffix}").status_code == 401, (base, suffix)
        assert client.post(f"{base}/insights/events", json={"event_type": "view"}).status_code == 401
        client.login(seeded["stranger"])
        for suffix in suffixes:
            r = client.get(f"{base}/{suffix}")
            assert r.status_code == 403, (base, suffix, r.text)
            assert "owner" in r.json()["message"]
        client.login(seeded["owner"])          # the creator's own views are never counted
        assert client.post(f"{base}/insights/events", json={"event_type": "view"}).status_code == 400


def test_private_account_post_views_need_a_follow_for_id_and_uid(client, db, seeded):
    seeded["owner"].is_private = True
    db.commit()
    by_id, by_uid = _paths("posts", seeded["posts"])
    for base in (by_id, by_uid):
        client.login(seeded["stranger"])
        assert client.post(f"{base}/insights/events", json={}).status_code == 403
        client.login(seeded["fan"])           # follows the owner
        assert client.post(f"{base}/insights/events", json={}).status_code == 201


@pytest.mark.parametrize("suffix", POST_GETS + ["insights/events"])
@pytest.mark.parametrize("bad_uid, expected", [("does-not-exist", 404), ("0", 404), ("x" * 65, 422)])
def test_invalid_post_uid(client, make_user, make_post, suffix, bad_uid, expected):
    owner = make_user("bad_post_uid")
    post = make_post(owner)
    client.login(owner)
    method = client.post if suffix == "insights/events" else client.get
    assert method(f"/api/posts/uid/{bad_uid}/{suffix}").status_code == expected
    # a numeric id is not a UID
    assert method(f"/api/posts/uid/{post.id}/{suffix}").status_code == 404


@pytest.mark.parametrize("suffix", VIDEO_GETS + ["insights/events"])
def test_invalid_video_uid(client, make_user, make_video, suffix):
    owner = make_user("bad_video_uid")
    video = make_video(owner)
    client.login(owner)
    method = client.post if suffix == "insights/events" else client.get
    kwargs = {"json": {"event_type": "view"}} if suffix == "insights/events" else {}
    for bad in ("does-not-exist", str(video.id), "0"):
        assert method(f"/api/videos/uid/{bad}/{suffix}", **kwargs).status_code == 404, (bad, suffix)


@pytest.mark.parametrize("kind, suffixes", [("posts", POST_GETS), ("videos", VIDEO_GETS)])
def test_invalid_numeric_ids(client, make_user, kind, suffixes):
    client.login(make_user(f"bad_{kind}_id"))
    for suffix in suffixes + ["insights/events"]:
        method = client.post if suffix == "insights/events" else client.get
        kwargs = {"json": {"event_type": "view"}} if suffix == "insights/events" else {}
        assert method(f"/api/{kind}/999999/{suffix}", **kwargs).status_code == 404, suffix
        assert method(f"/api/{kind}/abc/{suffix}", **kwargs).status_code == 400, suffix


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_invalid_period_rejected_for_id_and_uid(client, make_user, make_post, make_video, kind):
    owner = make_user(f"bad_period_{kind}")
    item = make_post(owner) if kind == "posts" else make_video(owner)
    by_id, by_uid = _paths(kind, item)
    client.login(owner)
    assert client.get(f"{by_id}/insights", params={"period": "2w"}).status_code == 400
    # UID post routes report validation errors as 422 (existing rule, app/main.py)
    assert client.get(f"{by_uid}/insights", params={"period": "2w"}).status_code == (422 if kind == "posts" else 400)
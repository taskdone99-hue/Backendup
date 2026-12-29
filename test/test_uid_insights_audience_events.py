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
    # reels (23 Dec) and long videos (29 Dec) are UID-only: the numeric route is gone
    assert by_id.status_code in (404, 405)
    assert by_uid.json()["views"] == 1
    # neither returns its numeric id
    key = kind[:-1]
    assert f"{key}_id" not in by_uid.json() and by_uid.json()[f"{key}_uid"] == item.video_uid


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

    # the numeric routes are gone (reels 23 Dec, long videos 29 Dec): not a way in
    third = client.post(f"/api/{kind}/{item.id}/insights/events", json=body)
    assert third.status_code in (404, 405)

    client.login(owner)
    assert _views(client, kind, item.video_uid) == 1


@pytest.mark.parametrize("kind", ["reels", "videos"])
@pytest.mark.parametrize("bad_uid, expected", [("does-not-exist", 404), ("%20", 422), ("0", 422), ("123456789", 422)])
def test_invalid_uid_is_refused_for_read_and_write(client, make_user, kind, bad_uid, expected):
    """Unknown UID: 404. Blank or numeric: 422."""
    user = make_user(f"{kind}_inv")
    client.login(user)
    assert client.get(f"/api/{kind}/uid/{bad_uid}/insights").status_code == expected
    assert client.get(f"/api/{kind}/uid/{bad_uid}/audience").status_code == expected
    assert client.post(f"/api/{kind}/uid/{bad_uid}/insights/events",
                       json={"event_type": "view"}).status_code == expected


@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_numeric_id_is_not_accepted_as_uid(client, make_user, make_reel, make_video, kind):
    """A numeric id placed in the UID slot must not resolve (UIDs only)."""
    maker = dict(_kinds(make_reel, make_video))[kind]
    owner = make_user(f"{kind}_nu")
    item = maker(owner)
    client.login(owner)
    assert client.get(f"/api/{kind}/uid/{item.id}/insights").status_code == 422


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
        assert client.post(f"/api/videos/uid/{s['videos'].video_uid}/insights/events",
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
    if kind == "videos":   # long videos are UID-only (29 Dec): no numeric route, no numeric id
        assert a.status_code == 404 and b.status_code == 200, b.text
        assert "video_id" not in b.json() and b.json()["video_uid"] == seeded["videos"].video_uid
        return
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
        if kind == "videos":   # UID-only
            assert a.status_code == 404 and b.status_code == 200, (suffix, b.text)
            assert b.json()["period"] == period
            continue
        assert a.status_code == b.status_code == 200, (suffix, a.text, b.text)
        assert _same_moment(a.json()) == _same_moment(b.json()), suffix
        assert a.json()["period"] == period
    overview = client.get(f"{by_uid if kind == 'videos' else by_id}/insights", params={"period": period}).json()
    assert overview["views"] == 4 and overview["reach"] == 2   # all events are from just now


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_id_and_uid_events_share_one_record_store(client, db, seeded, kind):
    item = seeded[kind]
    by_id, by_uid = _paths(kind, item)
    client.login(seeded["fan"])
    body = {"event_type": "view"} if kind == "posts" else {"event_type": "view", "client_event_id": "same-evt"}
    if kind == "videos":   # the numeric route is gone; the UID route is the only one
        assert client.post(f"{by_id}/insights/events", json=body).status_code == 404
    a = client.post(f"{by_id if kind == 'posts' else by_uid}/insights/events", json=body)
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
        assert b.json() == {"recorded": False, "duplicate": True, "video_uid": item.video_uid}
        assert set(a.json()) == {"recorded", "event_id", "video_uid"}
        rows = db.query(models.VideoInsightEvent).filter_by(video_id=item.id).count()
        assert rows == 1
    client.login(seeded["owner"])
    views = client.get(f"{by_uid}/insights").json()["views"]
    assert views == (2 if kind == "posts" else 1)
    if kind == "posts":
        assert client.get(f"{by_id}/insights").json()["views"] == views


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_owner_only_and_auth_for_id_and_uid(client, seeded, kind):
    _record_views(client, seeded)
    by_id, by_uid = _paths(kind, seeded[kind])
    suffixes = POST_GETS if kind == "posts" else VIDEO_GETS
    if kind == "videos":   # UID-only: every numeric path is unknown, whoever asks
        client.login(seeded["owner"])
        for suffix in suffixes:
            assert client.get(f"{by_id}/{suffix}").status_code == 404, suffix
    for base in ((by_id, by_uid) if kind == "posts" else (by_uid,)):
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
    for bad, expected in (("does-not-exist", 404), (str(video.id), 422), ("0", 422)):
        assert method(f"/api/videos/uid/{bad}/{suffix}", **kwargs).status_code == expected, (bad, suffix)


@pytest.mark.parametrize("kind, suffixes", [("posts", POST_GETS), ("videos", VIDEO_GETS)])
def test_invalid_numeric_ids(client, make_user, kind, suffixes):
    client.login(make_user(f"bad_{kind}_id"))
    for suffix in suffixes + ["insights/events"]:
        method = client.post if suffix == "insights/events" else client.get
        kwargs = {"json": {"event_type": "view"}} if suffix == "insights/events" else {}
        assert method(f"/api/{kind}/999999/{suffix}", **kwargs).status_code == 404, suffix
        # posts: badly formatted id (422); videos: no numeric route at all (404)
        assert method(f"/api/{kind}/abc/{suffix}", **kwargs).status_code == (422 if kind == "posts" else 404), suffix


@pytest.mark.parametrize("kind", ["posts", "videos"])
def test_invalid_period_rejected_for_id_and_uid(client, make_user, make_post, make_video, kind):
    owner = make_user(f"bad_period_{kind}")
    item = make_post(owner) if kind == "posts" else make_video(owner)
    by_id, by_uid = _paths(kind, item)
    client.login(owner)
    assert client.get(f"{by_id}/insights", params={"period": "2w"}).status_code == (400 if kind == "posts" else 404)
    # UID post routes report validation errors as 422 (existing rule, app/main.py)
    assert client.get(f"{by_uid}/insights", params={"period": "2w"}).status_code == (422 if kind == "posts" else 400)

# ---------------------------------------------------------------- shares, shared-link opens, consistency (reels and long videos alike)

import datetime as _dt


def _event(client, kind, uid, **body):
    return client.post(f"/api/{kind}/uid/{uid}/insights/events", json=body)


def _insights(client, kind, uid, path=""):
    r = client.get(f"/api/{kind}/uid/{uid}/insights{path}")
    assert r.status_code == 200, r.text
    return r.json()


def _numbers(body):
    return {k: body[k] for k in ("total_views", "unique_viewers", "total_shares", "total_share_views", "total_saves")}


@pytest.fixture(params=["reels", "videos"])
def owned(request, make_user, make_reel, make_video):
    owner, viewer = make_user("own_er"), make_user("view_er")
    item = make_reel(owner) if request.param == "reels" else make_video(owner, upload_status="PUBLISHED", visibility="public")
    return request.param, owner, viewer, item


def test_share_share_view_and_view_are_counted_apart(client, owned, make_user):
    kind, owner, viewer, item = owned
    singular = kind[:-1]
    client.login(viewer)
    assert _event(client, kind, item.video_uid, event_type="share", client_event_id="s1", source="other").status_code == 201
    client.login(owner)
    assert _numbers(_insights(client, kind, item.video_uid)) == {
        "total_views": 0, "unique_viewers": 0, "total_shares": 1, "total_share_views": 0, "total_saves": 0}     # a share is no view
    friend = make_user("fri_end")
    client.login(friend)
    for eid in ("o1", "o2"):
        assert _event(client, kind, item.video_uid, event_type="share_view", client_event_id=eid).status_code == 201
    assert _event(client, kind, item.video_uid, event_type="view", client_event_id="v1").status_code == 201
    client.login(viewer)
    r = client.post("/api/share/internal", json={"target_type": singular, "target_id": item.video_uid, "recipient_ids": [friend.id]})
    assert r.status_code == 201, r.text
    client.login(owner)
    body = _insights(client, kind, item.video_uid)
    assert _numbers(body) == {"total_views": 1, "unique_viewers": 1, "total_shares": 2, "total_share_views": 2, "total_saves": 0}
    assert body["share_breakdown"] == {"in_app_shares": 1, "external_shares": 1, "total_share_views": 2, "unique_share_viewers": 1}
    assert body["engagement"]["shares"] == 2 and (body["views"], body["reach"]) == (1, 1)
    inter = _insights(client, kind, item.video_uid, "/interactions")
    assert inter["share_views"] == 2 and inter.get("shares", inter.get("engagement", {}).get("shares")) == 2


def test_retry_with_the_same_event_id_counts_once(client, owned):
    kind, owner, viewer, item = owned
    client.login(viewer)
    for event_type in ("share", "share_view", "view"):
        assert _event(client, kind, item.video_uid, event_type=event_type, client_event_id=event_type).json()["recorded"] is True
        again = _event(client, kind, item.video_uid, event_type=event_type, client_event_id=event_type)
        assert again.status_code == 201 and again.json()["duplicate"] is True and again.json()["recorded"] is False
    client.login(owner)
    assert _numbers(_insights(client, kind, item.video_uid)) == {
        "total_views": 1, "unique_viewers": 1, "total_shares": 1, "total_share_views": 1, "total_saves": 0}


def test_share_events_need_an_id_access_and_a_viewer(client, db, owned, make_user):
    kind, owner, viewer, item = owned
    client.login(viewer)
    for event_type in ("share", "share_view"):
        r = _event(client, kind, item.video_uid, event_type=event_type)
        assert r.status_code == 400 and "client_event_id" in r.text
    client.login(owner)
    assert _event(client, kind, item.video_uid, event_type="share_view", client_event_id="x").status_code == 400
    assert _event(client, kind, item.video_uid, event_type="share", client_event_id="y").status_code == 201
    client.login(viewer)
    assert client.get(f"/api/{kind}/uid/{item.video_uid}/insights").status_code == 403
    assert _event(client, kind, "no-such-uid", event_type="share", client_event_id="z").status_code == 404
    assert _event(client, kind, "123", event_type="share", client_event_id="z").status_code == 422
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=viewer.id))
    db.commit()
    assert _event(client, kind, item.video_uid, event_type="share_view", client_event_id="b").status_code in (403, 404)
    client.login(None)
    assert _event(client, kind, item.video_uid, event_type="share", client_event_id="n").status_code == 401


def test_video_with_sharing_off_takes_no_share_events(client, db, make_user, make_video):
    owner, viewer = make_user("so_o"), make_user("so_v")
    video = make_video(owner, upload_status="PUBLISHED", visibility="public", allow_sharing=False)
    client.login(viewer)
    assert _event(client, "videos", video.video_uid, event_type="share", client_event_id="a").status_code == 403


def test_saves_and_collections_show_as_numbers_only(client, owned):
    kind, owner, viewer, item = owned
    client.login(viewer)
    c = client.post("/api/saved/collections", json={"name": "My secret trip"}).json()["id"]
    assert client.post(f"/api/saved/collections/{c}/items", json={"target_type": kind[:-1], "target_id": item.video_uid}).status_code == 200
    client.login(owner)
    r = client.get(f"/api/{kind}/uid/{item.video_uid}/insights")
    assert r.json()["total_saves"] == 1 and r.json()["saves_in_collections"] == 1
    assert "secret" not in r.text and "view_er" not in r.text


def test_audience_uses_real_profile_data_only(client, db, owned, make_user):
    kind, owner, viewer, item = owned
    base = f"/api/{kind}/uid/{item.video_uid}/audience"
    client.login(viewer)
    _event(client, kind, item.video_uid, event_type="view")
    client.login(owner)
    for part in ("age", "gender", "countries"):                          # nobody shared it: nothing is invented
        body = client.get(f"{base}/{part}").json()
        assert body["available"] is False and not body.get("data")
    today = _dt.date.today()
    viewer.date_of_birth, viewer.gender = today.replace(year=today.year - 20, day=1), "female"
    db.add(models.Follow(follower_id=viewer.id, following_id=owner.id))
    db.commit()
    other = make_user("no_data")
    client.login(other)
    _event(client, kind, item.video_uid, event_type="view")
    client.login(owner)
    age, gender = client.get(f"{base}/age").json(), client.get(f"{base}/gender").json()
    assert (age["available"], age["denominator_viewers"]) == (True, 1)
    assert {g["age_group"]: g["viewers"] for g in age["data"] if g["viewers"]} == {"18-24": 1}
    assert {g["gender"]: g["viewers"] for g in gender["data"] if g["viewers"]} == {"female": 1}
    summary = client.get(base).json()
    assert (summary["unique_viewers"], summary["total_views"]) == (2, 2)
    assert summary["audience"]["followers"] == 1 and summary["audience"]["non_followers"] == 1
    client.login(viewer)
    assert client.get(base).status_code == 403


def test_dashboard_and_content_list_agree_with_the_insights_pages(client, make_user, make_reel, make_video):
    owner, viewer = make_user("dash_o"), make_user("dash_v")
    items = {"reels": make_reel(owner), "videos": make_video(owner, upload_status="PUBLISHED", visibility="public")}
    client.login(viewer)
    for n, (kind, item) in enumerate(items.items(), 1):
        for i in range(n):
            _event(client, kind, item.video_uid, event_type="view", client_event_id=f"v{i}")
            _event(client, kind, item.video_uid, event_type="share", client_event_id=f"s{i}")
            _event(client, kind, item.video_uid, event_type="share_view", client_event_id=f"o{i}")
        client.post("/api/saved", json={"target_type": kind[:-1], "target_id": item.video_uid})
    client.login(owner)
    board = client.get("/api/v1/analytics/dashboard").json()
    pages = {kind: _numbers(_insights(client, kind, item.video_uid)) for kind, item in items.items()}
    assert board["by_content_type"] == {"reels": pages["reels"], "long_videos": pages["videos"]}
    metrics = board["metrics"]
    for key in ("total_views", "total_shares", "total_share_views", "total_saves"):
        assert metrics[key]["value"] == pages["reels"][key] + pages["videos"][key], key
    assert metrics["total_views"]["value"] == 3 and metrics["unique_views"]["value"] == 1        # one person watched both
    assert sum(d["views"] for d in board["views_timeline"]) == board["realtime_views"]["total"] == 3
    listed = {i["uid"]: i for i in client.get("/api/analytics/content").json()["items"]}
    for kind, item in items.items():
        row = listed[item.video_uid]
        assert (row["views_count"], row["shares_count"], row["share_views_count"], row["saves_count"]) == tuple(
            pages[kind][k] for k in ("total_views", "total_shares", "total_share_views", "total_saves"))


def test_generic_interaction_events_need_access_to_the_content(client, db, owned):
    kind, owner, viewer, item = owned
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=viewer.id))
    db.commit()
    client.login(viewer)
    r = client.post(f"/api/analytics/content/{kind[:-1]}/{item.video_uid}/interactions", json={"event_type": "view"})
    assert r.status_code in (403, 404)


def test_likes_list_has_the_four_fields_for_every_liker(client, db, owned, make_user):
    kind, owner, viewer, item = owned
    plain, gone, banned = make_user("no_avatar"), make_user("left_app", is_active=False), make_user("banned_one")
    viewer.full_name, viewer.avatar_url = "View Er", "/static/avatars/v.jpg"
    gone.full_name = "Real Name"
    banned.is_suspended = True
    for u in (viewer, plain, gone, banned):
        db.add(models.Like(user_id=u.id, target_type=models.LikeTargetType.reel, target_id=item.id) if kind == "reels"
               else models.VideoLike(user_id=u.id, video_id=item.id))
        db.add(models.Follow(follower_id=owner.id, following_id=u.id))
    db.flush()
    db.query(models.Follow).filter_by(following_id=plain.id).delete()
    db.commit()
    client.login(owner)
    r = client.get(f"/api/{kind}/uid/{item.video_uid}/likes")
    assert r.status_code == 200, r.text
    rows = {i.get("user_id", i.get("id")): i for i in r.json()["items"]}
    pick = lambda u: tuple(rows[u.id][k] for k in ("username", "full_name", "avatar_url", "is_following", "is_available"))  # noqa: E731
    assert r.json()["total"] == 4 and len(rows) == 4
    assert pick(viewer) == ("view_er", "View Er", "/static/avatars/v.jpg", True, True)
    assert pick(plain) == ("no_avatar", None, None, False, True)
    assert pick(gone) == pick(banned) == ("unavailable", None, None, False, False)
    assert "Real Name" not in r.text and "left_app" not in r.text


# ---------------------------------------------------------------- sharing into a group chat

@pytest.mark.parametrize("kind", ["reel", "video"])
def test_share_into_a_group_chat(client, db, make_user, make_reel, make_video, kind):
    a, b, c, out, owner = [make_user(n) for n in ("ga", "gb", "gc", "gout", "gown")]
    item = make_reel(owner) if kind == "reel" else make_video(owner, upload_status="PUBLISHED", visibility="public")
    conv = models.Conversation(is_group=True, title="Trip"); db.add(conv); db.flush()
    for u in (a, b, c): db.add(models.ConversationParticipant(conversation_id=conv.id, user_id=u.id))
    db.commit(); cid = conv.id
    body = {"target_type": kind, "target_id": item.video_uid, "conversation_ids": [cid], "message": "look"}
    client.login(out); assert client.post("/api/share/internal", json=body).status_code == 403
    client.login(a); r = client.post("/api/share/internal", json=body); assert r.status_code == 201
    assert len(r.json()["messages"]) == 1 and {s["recipient_id"] for s in r.json()["shares"]} == {b.id, c.id}
    client.login(b); m = client.get(f"/api/chat/conversations/{cid}/messages"); assert item.video_uid in m.text
    client.login(owner); s = client.get(f"/api/{kind}s/uid/{item.video_uid}/insights").json(); assert (s["total_shares"], s["total_views"]) == (2, 0)
    client.login(a); d = client.post(f"/api/chat/conversations/{cid}/messages", json={"target_type": kind, "target_id": item.video_uid}); assert d.status_code == 201, d.text

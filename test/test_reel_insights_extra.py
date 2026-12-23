"""Reel insights: permissions on every route (numeric + UID), event ingestion
(duplicates, validation), empty data, period validation and derived metrics."""
from datetime import date, datetime, timedelta, timezone

import pytest

from app import models

GET_SUFFIXES = [
    "/insights", "/insights/engagement", "/insights/reach", "/insights/views",
    "/insights/interactions", "/insights/timeline", "/insights/impact-rates",
    "/insights/retention", "/insights/sources", "/audience", "/audience/viewers",
    "/audience/age", "/audience/countries", "/audience/gender",
]


@pytest.fixture()
def scene(db, make_user, make_reel):
    owner, viewer, other = make_user("ins_owner"), make_user("ins_viewer"), make_user("ins_other")
    reel = make_reel(owner)
    if not getattr(reel, "video_uid", None):
        reel.video_uid = "rl_testuid0001"
        db.commit()
    return owner, viewer, other, reel


def ev(db, reel, viewer, event_type="view", **kw):
    row = models.ReelInsightEvent(reel_id=reel.id, viewer_id=viewer.id, event_type=event_type,
                                  audience_type=kw.pop("audience_type", "non_followers"), **kw)
    db.add(row); db.commit()
    return row


@pytest.mark.parametrize("suffix", GET_SUFFIXES)
@pytest.mark.parametrize("by_uid", [False, True])
def test_every_get_route_owner_ok_other_403_missing_404_anon_401(client, scene, suffix, by_uid):
    owner, viewer, _, reel = scene
    if not by_uid:  # reels are UID-only since 23 Dec: the numeric route is gone
        client.login(owner)
        assert client.get(f"/api/reels/{reel.id}" + suffix).status_code in (404, 405)
        return
    base = f"/api/reels/uid/{reel.video_uid}"
    missing = "/api/reels/uid/rl_missing"
    client.login(owner)
    assert client.get(base + suffix).status_code == 200
    assert client.get(missing + suffix).status_code == 404
    client.login(viewer)
    assert client.get(base + suffix).status_code == 403
    client.login(None)
    assert client.get(base + suffix).status_code == 401


def test_empty_reel_returns_zeroed_or_unavailable_not_errors(client, scene):
    owner, _, _, reel = scene
    client.login(owner)
    o = client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()
    assert (o["views"], o["reach"], o["total_watch_time_seconds"], o["followers_gained"]) == (0, 0, 0.0, 0)
    assert o["average_watch_time_seconds"] is None and o["revenue"] is None
    assert o["engagement"]["reposts"] is None
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights/impact-rates").json()["rates_percent"]["like"] is None
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights/sources").json()["available"] is False
    assert client.get(f"/api/reels/uid/{reel.video_uid}/audience/age").json()["data"] == []
    assert client.get(f"/api/reels/uid/{reel.video_uid}/audience/gender").json()["available"] is False
    t = client.get(f"/api/reels/uid/{reel.video_uid}/insights/timeline", params={"period": "lifetime"}).json()
    assert t["total_views"] == 0 and all(p["views"] == 0 for p in t["data"])


@pytest.mark.parametrize("path", ["", "/timeline"])
@pytest.mark.parametrize("period", ["", "1h", "99d", "forever"])
def test_invalid_period_is_rejected(client, scene, path, period):
    owner, _, _, reel = scene
    client.login(owner)
    url = f"/api/reels/uid/{reel.video_uid}/insights" + path
    assert client.get(url, params={"period": period}).status_code == 400


@pytest.mark.parametrize("period", ["12h", "24h", "7d", "30d", "6m", "1y", "lifetime"])
def test_all_periods_accepted(client, scene, period):
    owner, _, _, reel = scene
    client.login(owner)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights", params={"period": period}).json()["period"] == period
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights/timeline", params={"period": period}).status_code == 200


# ------------------------------------------------------------ ingestion

def test_event_ingestion_duplicate_client_event_id_is_idempotent(client, scene):
    owner, viewer, _, reel = scene
    client.login(viewer)
    body = {"event_type": "view", "source": "feed", "watched_seconds": 4, "client_event_id": "abc-1"}
    first = client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=body)
    assert first.status_code == 201 and first.json()["recorded"] is True
    again = client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=body)
    assert again.status_code == 201 and again.json() == {"recorded": False, "duplicate": True}
    client.login(owner)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()["views"] == 1


def test_same_client_event_id_from_different_viewers_both_count(client, scene, make_user):
    owner, viewer, other, reel = scene
    body = {"event_type": "view", "client_event_id": "shared-id"}
    for who in (viewer, other):
        client.login(who)
        assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=body).json()["recorded"] is True
    client.login(owner)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()["reach"] == 2


@pytest.mark.parametrize("body", [
    {}, {"event_type": "like"}, {"event_type": "view", "source": "tv"},
    {"event_type": "view", "watched_seconds": -1}, {"event_type": "view", "watched_seconds": 86401},
    {"event_type": "progress", "progress_percent": 101}, {"event_type": "progress", "progress_percent": -1},
    {"event_type": "view", "client_event_id": ""}, {"event_type": "view", "client_event_id": "x" * 101},
])
def test_event_payload_validation(client, scene, body):
    _, viewer, _, reel = scene
    client.login(viewer)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=body).status_code == 400


def test_event_permissions_and_not_found(client, db, scene):
    owner, viewer, _, reel = scene
    ok = {"event_type": "view"}
    client.login(None)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=ok).status_code == 401
    client.login(viewer)
    assert client.post("/api/reels/999999/insights/events", json=ok).status_code == 404
    assert client.post("/api/reels/uid/rl_missing/insights/events", json=ok).status_code == 404
    client.login(owner)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=ok).status_code == 400
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=viewer.id)); db.commit()
    client.login(viewer)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=ok).status_code in (403, 404)
    assert db.query(models.ReelInsightEvent).count() == 0


def test_event_by_uid_records_audience_type(client, db, scene, follow):
    owner, viewer, other, reel = scene
    follow(viewer, owner)
    client.login(viewer)
    r = client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json={"event_type": "view"})
    assert r.status_code == 201 and r.json()["audience"] == "followers"
    client.login(other)
    assert client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json={"event_type": "view"}).json()["audience"] == "non_followers"


# --------------------------------------------------------- derived metrics

def test_followers_gained_counts_only_follows_after_first_view(client, db, scene, make_user):
    owner, viewer, other, reel = scene
    late = make_user("ins_late")
    now = datetime.now(timezone.utc)
    for u in (viewer, other, late):
        ev(db, reel, u, created_at=now - timedelta(hours=2))
    db.add(models.Follow(follower_id=viewer.id, following_id=owner.id, created_at=now - timedelta(hours=1)))   # after view -> counts
    db.add(models.Follow(follower_id=other.id, following_id=owner.id, created_at=now - timedelta(hours=3)))    # before view -> no
    db.commit()                                                                                                 # late never follows
    client.login(owner)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()["followers_gained"] == 1
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights", params={"period": "12h"}).json()["followers_gained"] == 1
    ev(db, reel, viewer, created_at=now - timedelta(days=40))   # earlier view, outside 30d, same viewer
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights", params={"period": "30d"}).json()["followers_gained"] == 1


def test_retention_never_exceeds_100_percent_for_progress_only_viewers(client, db, scene):
    owner, viewer, other, reel = scene
    ev(db, reel, viewer, "view", progress_percent=50)
    ev(db, reel, other, "progress", progress_percent=50)     # no view event from this account
    client.login(owner)
    data = client.get(f"/api/reels/uid/{reel.video_uid}/insights/retention").json()["data"]
    assert data == [{"progress_percent": 50, "retained_viewers": 2, "retention_percent": 100.0}]


def test_age_percentages_sum_to_100_and_ignore_unbucketed_viewers(client, db, scene, make_user):
    owner, viewer, other, reel = scene
    kid = make_user("ins_kid")
    today = date.today()
    viewer.date_of_birth = date(today.year - 20, 1, 1)
    other.date_of_birth = date(today.year - 30, 1, 1)
    kid.date_of_birth = date(today.year - 9, 1, 1)
    db.commit()
    for u in (viewer, other, kid):
        ev(db, reel, u)
    client.login(owner)
    body = client.get(f"/api/reels/uid/{reel.video_uid}/audience/age").json()
    assert body["denominator_viewers"] == 2
    assert round(sum(g["percentage"] for g in body["data"]), 1) == 100.0
    assert body["data"][0]["viewers"] == 0     # no one in 13-17


def test_sources_use_first_touch_attribution_and_percentages_total_100(client, db, scene):
    owner, viewer, other, reel = scene
    ev(db, reel, viewer, source="search", created_at=datetime.now(timezone.utc) - timedelta(hours=2))
    ev(db, reel, viewer, source="feed")       # later view from the same account
    ev(db, reel, other, source="feed")
    client.login(owner)
    body = client.get(f"/api/reels/uid/{reel.video_uid}/insights/sources").json()
    by = {d["source"]: d for d in body["data"]}
    assert by["search"]["unique_accounts"] == 1 and by["feed"]["unique_accounts"] == 1
    assert by["feed"]["views"] == 2 and body["total_attributed_accounts"] == 2
    assert round(sum(d["percentage"] for d in body["data"]), 1) == 100.0


def test_impact_rates_and_engagement_use_real_counts(client, db, scene):
    owner, viewer, other, reel = scene
    for u in (viewer, other):
        ev(db, reel, u)
    ev(db, reel, viewer, "skip")
    db.add(models.Like(user_id=viewer.id, target_type=models.LikeTargetType.reel, target_id=reel.id))
    db.commit()
    client.login(owner)
    r = client.get(f"/api/reels/uid/{reel.video_uid}/insights/impact-rates").json()
    assert r["denominator_views"] == 2
    assert r["rates_percent"]["like"] == 50.0 and r["rates_percent"]["skip"] == 50.0
    assert r["rates_percent"]["repost"] is None
    i = client.get(f"/api/reels/uid/{reel.video_uid}/insights/interactions").json()
    assert i["likes"] == 1 and i["total_interactions"] == 1 and i["reposts"] is None
    e = client.get(f"/api/reels/uid/{reel.video_uid}/insights/engagement").json()
    assert e["interactions"]["likes"] == 1 and e["reach"]["unique_accounts_reached"] == 2
    assert e["engagement_rate"] == 50.0 and e["viewing"]["skipped"] == 1

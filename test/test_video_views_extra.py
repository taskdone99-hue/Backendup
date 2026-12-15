"""Video views/insights: permissions on every route (numeric + UID), event
ingestion (duplicates, validation, visibility), empty data and retention."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import models

SUFFIXES = [
    "/insights", "/insights/engagement", "/insights/reach", "/insights/views",
    "/insights/interactions", "/insights/timeline", "/insights/impact-rates",
    "/insights/retention", "/insights/sources", "/audience", "/audience/viewers",
    "/audience/age", "/audience/countries", "/audience/gender",
]


@pytest.fixture()
def make_video(db):
    def _make(owner, **kw):
        row = models.Video(user_id=owner.id, video_uid=kw.pop("video_uid", str(uuid.uuid4())),
                           title="vid", video_url="/static/videos/v.mp4", **kw)
        db.add(row); db.commit(); db.refresh(row)
        return row
    return _make


@pytest.fixture()
def scene(make_user, make_video):
    owner, viewer = make_user("vv_owner"), make_user("vv_viewer")
    return owner, viewer, make_video(owner)


def add_event(db, video, viewer, event_type="view", **kw):
    row = models.VideoInsightEvent(video_id=video.id, viewer_id=viewer.id, event_type=event_type, **kw)
    db.add(row); db.commit()
    return row


@pytest.mark.parametrize("suffix", SUFFIXES)
@pytest.mark.parametrize("by_uid", [False, True])
def test_every_get_route_permissions(client, scene, suffix, by_uid):
    owner, viewer, video = scene
    base = f"/api/videos/uid/{video.video_uid}" if by_uid else f"/api/videos/{video.id}"
    missing = "/api/videos/uid/does-not-exist" if by_uid else "/api/videos/999999"
    client.login(owner)
    assert client.get(base + suffix).status_code == 200
    assert client.get(missing + suffix).status_code == 404
    client.login(viewer)
    assert client.get(base + suffix).status_code == 403
    client.login(None)
    assert client.get(base + suffix).status_code == 401


def test_empty_video_insights(client, scene):
    owner, _, video = scene
    client.login(owner)
    o = client.get(f"/api/videos/{video.id}/insights").json()
    assert (o["views"], o["reach"], o["total_watch_time_seconds"]) == (0, 0, 0)
    assert o["average_watch_time_seconds"] is None
    r = client.get(f"/api/videos/{video.id}/insights/retention").json()
    assert r["samples"] == 0 and r["average_progress_percent"] is None and r["items"] == []
    assert client.get(f"/api/videos/{video.id}/insights/timeline").json()["items"] == []
    assert client.get(f"/api/videos/{video.id}/insights/sources").json()["items"] == []


@pytest.mark.parametrize("period", ["", "1h", "forever"])
def test_invalid_period_rejected(client, scene, period):
    owner, _, video = scene
    client.login(owner)
    assert client.get(f"/api/videos/{video.id}/insights", params={"period": period}).status_code == 400


def test_event_recording_counts_views_reach_and_watch_time(client, db, scene, make_user):
    owner, viewer, video = scene
    other = make_user("vv_other")
    for who, secs in ((viewer, 10), (viewer, 5), (other, 3)):
        client.login(who)
        r = client.post(f"/api/videos/{video.id}/insights/events",
                        json={"event_type": "view", "source": "feed", "watched_seconds": secs})
        assert r.status_code == 201 and r.json()["recorded"] is True
    client.login(owner)
    o = client.get(f"/api/videos/{video.id}/insights").json()
    assert o["views"] == 3 and o["reach"] == 2 and o["total_watch_time_seconds"] == 18
    assert o["average_watch_time_seconds"] == 6.0
    assert client.get(f"/api/videos/{video.id}/insights/sources").json()["items"] == [{"source": "feed", "views": 3}]
    assert sum(p["views"] for p in client.get(f"/api/videos/{video.id}/insights/timeline").json()["items"]) == 3


def test_duplicate_client_event_id_is_idempotent_and_not_500(client, db, scene):
    owner, viewer, video = scene
    client.login(viewer)
    body = {"event_type": "view", "client_event_id": "evt-1"}
    assert client.post(f"/api/videos/{video.id}/insights/events", json=body).json()["recorded"] is True
    # Same event again through the UID route: still a duplicate, and the UID
    # route echoes the video's UID (additive key on every UID response).
    again = client.post(f"/api/videos/uid/{video.video_uid}/insights/events", json=body)
    assert again.status_code == 201
    assert again.json() == {"recorded": False, "duplicate": True, "video_uid": video.video_uid}
    # ...and through the numeric route: same duplicate answer, no video_uid key there.
    numeric_again = client.post(f"/api/videos/{video.id}/insights/events", json=body)
    assert numeric_again.status_code == 201 and numeric_again.json() == {"recorded": False, "duplicate": True}
    # the duplicate never created another row
    assert db.query(models.VideoInsightEvent).filter_by(
        video_id=video.id, viewer_id=viewer.id, client_event_id="evt-1").count() == 1
    client.login(owner)
    assert client.get(f"/api/videos/{video.id}/insights").json()["views"] == 1


@pytest.mark.parametrize("body", [
    {}, {"event_type": "like"}, {"event_type": "view", "source": "reels_tab"},
    {"event_type": "view", "watched_seconds": -1}, {"event_type": "progress", "progress_percent": 101},
    {"event_type": "view", "client_event_id": ""},
])
def test_event_payload_validation(client, scene, body):
    _, viewer, video = scene
    client.login(viewer)
    assert client.post(f"/api/videos/{video.id}/insights/events", json=body).status_code == 400


def test_event_permissions_visibility_and_not_found(client, db, scene, make_video, make_user):
    owner, viewer, video = scene
    ok = {"event_type": "view"}
    client.login(None)
    assert client.post(f"/api/videos/{video.id}/insights/events", json=ok).status_code == 401
    client.login(viewer)
    assert client.post("/api/videos/999999/insights/events", json=ok).status_code == 404
    client.login(owner)
    assert client.post(f"/api/videos/{video.id}/insights/events", json=ok).status_code == 400   # creator not counted
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=viewer.id)); db.commit()
    client.login(viewer)
    assert client.post(f"/api/videos/{video.id}/insights/events", json=ok).status_code in (403, 404)
    assert db.query(models.VideoInsightEvent).count() == 0


def test_retention_returns_latest_100_in_stable_order_with_sql_aggregates(client, db, scene):
    owner, viewer, video = scene
    base = datetime.now(timezone.utc) - timedelta(days=1)
    for i in range(120):
        add_event(db, video, viewer, "progress", progress_percent=float(i % 100),
                  created_at=base + timedelta(seconds=i))
    client.login(owner)
    r = client.get(f"/api/videos/{video.id}/insights/retention").json()
    assert r["samples"] == 120 and len(r["items"]) == 100
    assert r["average_progress_percent"] == round(sum(i % 100 for i in range(120)) / 120, 2)
    pcts = [it["progress_percent"] for it in r["items"]]
    assert pcts == [float(i % 100) for i in range(20, 120)]        # latest 100, oldest first


# ------------------------------------------- video_uid round trip (video screen)

def test_video_uid_from_detail_drives_views_apis(client, scene, make_user):
    owner, viewer, video = scene
    client.login(viewer)
    detail = client.get(f"/api/videos/uid/{video.video_uid}")
    assert detail.status_code == 200, detail.text
    uid = detail.json()["video_uid"]
    assert uid == video.video_uid and detail.json()["views_count"] == 0

    r = client.post(f"/api/videos/uid/{uid}/insights/events",
                    json={"event_type": "view", "source": "feed", "watched_seconds": 4})
    assert r.status_code == 201, r.text
    assert r.json()["video_uid"] == uid and r.json()["video_id"] == video.id

    # public count on the video screen, for anyone who can see the video
    assert client.get(f"/api/videos/uid/{uid}").json()["views_count"] == 1
    numeric = client.get(f"/api/videos/{video.id}").json()
    assert numeric["video_uid"] == uid and numeric["views_count"] == 1

    client.login(owner)
    views = client.get(f"/api/videos/uid/{uid}/insights/views").json()
    assert views["total_views"] == 1 and views["video_uid"] == uid and views["video_id"] == video.id
    for suffix in SUFFIXES:
        body = client.get(f"/api/videos/uid/{uid}{suffix}").json()
        assert body["video_uid"] == uid, suffix
    # numeric routes are unchanged (no video_uid key added)
    assert "video_uid" not in client.get(f"/api/videos/{video.id}/insights/views").json()
    assert client.get(f"/api/videos/uid/{uid}").json()["views_count"] == 1
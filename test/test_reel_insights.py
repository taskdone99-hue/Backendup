from datetime import datetime, timezone

from app import models


def test_reel_insights_event_and_overview(client, db, make_user, make_reel, follow):
    owner = make_user("insights_owner")
    viewer = make_user("insights_viewer")
    reel = make_reel(owner, duration_seconds=20)
    follow(viewer, owner)

    client.login(viewer)
    response = client.post(
        f"/api/reels/uid/{reel.video_uid}/insights/events",
        json={"event_type": "view", "source": "feed", "client_event_id": "view-1"},
    )
    assert response.status_code == 201
    assert response.json()["audience"] == "followers"

    duplicate = client.post(
        f"/api/reels/uid/{reel.video_uid}/insights/events",
        json={"event_type": "view", "source": "feed", "client_event_id": "view-1"},
    )
    assert duplicate.status_code == 201
    assert duplicate.json() == {"recorded": False, "duplicate": True}

    client.login(owner)
    overview = client.get(f"/api/reels/uid/{reel.video_uid}/insights")
    assert overview.status_code == 200
    assert overview.json()["views"] == 1
    assert overview.json()["reach"] == 1
    assert overview.json()["engagement"]["reposts"] is None

    timeline = client.get(f"/api/reels/uid/{reel.video_uid}/insights/timeline?audience=followers&days=7")
    assert timeline.status_code == 200
    assert sum(point["views"] for point in timeline.json()["data"]) == 1

    sources = client.get(f"/api/reels/uid/{reel.video_uid}/insights/sources")
    assert sources.status_code == 200
    assert sources.json()["available"] is True
    assert next(x for x in sources.json()["data"] if x["source"] == "feed")["views"] == 1


def test_reel_insights_owner_cannot_record_own_views(client, make_user, make_reel):
    owner = make_user("insights_self_owner")
    reel = make_reel(owner)
    client.login(owner)
    response = client.post(
        f"/api/reels/uid/{reel.video_uid}/insights/events",
        json={"event_type": "view", "source": "profile"},
    )
    assert response.status_code == 400


def test_reel_insights_private_to_owner(client, make_user, make_reel):
    owner = make_user("insights_private_owner")
    other = make_user("insights_private_other")
    reel = make_reel(owner)
    client.login(other)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights")
    assert response.status_code == 403


def test_retention_unavailable_until_progress_events(client, db, make_user, make_reel):
    owner = make_user("insights_retention_owner")
    reel = make_reel(owner)
    client.login(owner)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights/retention")
    assert response.status_code == 200
    assert response.json() == {"reel_uid": reel.video_uid, "available": False, "data": []}


def test_reel_audience_aggregates_age_gender_and_hides_viewer_identities(
    client, db, make_user, make_reel
):
    from datetime import date

    owner = make_user("audience_owner")
    viewer = make_user("audience_viewer")
    viewer.date_of_birth = date(2000, 1, 1)
    viewer.gender = models.Gender.female
    db.commit()
    reel = make_reel(owner)
    db.add(models.ReelInsightEvent(
        reel_id=reel.id, viewer_id=viewer.id, event_type="view",
        audience_type="non_followers", source="feed",
    ))
    db.commit()

    client.login(owner)
    summary = client.get(f"/api/reels/uid/{reel.video_uid}/audience")
    assert summary.status_code == 200
    assert summary.json()["unique_viewers"] == 1
    assert summary.json()["categories"]["age"]["available"] is True
    assert summary.json()["categories"]["gender"]["available"] is True
    assert summary.json()["categories"]["country"]["available"] is False

    age = client.get(f"/api/reels/uid/{reel.video_uid}/audience/age")
    assert age.status_code == 200
    assert age.json()["available"] is True
    assert sum(item["viewers"] for item in age.json()["data"]) == 1

    gender = client.get(f"/api/reels/uid/{reel.video_uid}/audience/gender")
    assert gender.status_code == 200
    assert gender.json()["available"] is True
    assert next(item for item in gender.json()["data"] if item["gender"] == "female")["percentage"] == 100.0

    countries = client.get(f"/api/reels/uid/{reel.video_uid}/audience/countries")
    assert countries.status_code == 200
    assert countries.json()["available"] is False
    assert countries.json()["reason"] == "viewer_country_not_collected"

    viewers = client.get(f"/api/reels/uid/{reel.video_uid}/audience/viewers")
    assert viewers.status_code == 200
    assert viewers.json()["available"] is False
    assert "viewer" not in viewers.json() or "data" not in viewers.json()


def test_reel_insights_period_filters_views_and_event_watch_time(
    client, db, make_user, make_reel
):
    from datetime import timedelta

    owner = make_user("insights_period_owner")
    viewer = make_user("insights_period_viewer")
    reel = make_reel(owner)
    now = datetime.now(timezone.utc)

    db.add_all([
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="view",
            audience_type="non_followers", watched_seconds=30,
            created_at=now,
        ),
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="view",
            audience_type="non_followers", watched_seconds=10,
            created_at=now - timedelta(hours=13),
        ),
    ])
    db.commit()

    client.login(owner)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights?period=12h")
    assert response.status_code == 200
    payload = response.json()
    assert payload["period"] == "12h"
    assert payload["views"] == 1
    assert payload["reach"] == 1
    assert payload["total_watch_time_seconds"] == 30
    assert payload["average_watch_time_seconds"] == 30
    assert payload["watch_time_events"] == 1

    lifetime = client.get(f"/api/reels/uid/{reel.video_uid}/insights?period=lifetime")
    assert lifetime.status_code == 200
    assert lifetime.json()["views"] == 2
    assert lifetime.json()["total_watch_time_seconds"] == 40


def test_reel_insights_timeline_returns_views_and_watch_time_for_period(
    client, db, make_user, make_reel
):
    from datetime import timedelta

    owner = make_user("insights_timeline_owner")
    viewer = make_user("insights_timeline_viewer")
    reel = make_reel(owner)
    now = datetime.now(timezone.utc)

    db.add_all([
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="view",
            audience_type="non_followers", watched_seconds=30,
            created_at=now,
        ),
        models.ReelInsightEvent(
            reel_id=reel.id, viewer_id=viewer.id, event_type="view",
            audience_type="non_followers", watched_seconds=10,
            created_at=now - timedelta(days=5),
        ),
    ])
    db.commit()

    client.login(owner)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights/timeline?period=7d")
    assert response.status_code == 200
    payload = response.json()
    assert payload["period"] == "7d"
    assert payload["total_views"] == 2
    assert payload["total_watch_time_seconds"] == 40
    assert sum(point["views"] for point in payload["data"]) == 2
    assert sum(point["watch_time_seconds"] for point in payload["data"]) == 40

    realtime = client.get(f"/api/reels/uid/{reel.video_uid}/insights/timeline?period=12h")
    assert realtime.status_code == 200
    assert realtime.json()["total_views"] == 1
    assert realtime.json()["total_watch_time_seconds"] == 30


def test_retention_includes_progress_percent_on_view_events(
    client, db, make_user, make_reel
):
    owner = make_user("insights_view_progress_owner")
    viewer = make_user("insights_view_progress_viewer")
    reel = make_reel(owner)
    db.add(models.ReelInsightEvent(
        reel_id=reel.id, viewer_id=viewer.id, event_type="view",
        audience_type="non_followers", progress_percent=75,
        watched_seconds=30,
    ))
    db.commit()

    client.login(owner)
    response = client.get(f"/api/reels/uid/{reel.video_uid}/insights/retention")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is True
    assert payload["data"] == [{
        "progress_percent": 75,
        "retained_viewers": 1,
        "retention_percent": 100.0,
    }]


# ---------------------------------------------------------------- 24 Dec: Watch time by reel_uid (used to be 404), private / blocked creators (could log watch time), and a retention curve that never rises plus completion.

from datetime import timedelta  # noqa: E402

import pytest  # noqa: E402

from app.routers import watch_routes  # noqa: E402

@pytest.fixture()
def ff_scene(db, make_user, make_reel, follow):
    owner, fan, other = make_user("ff_owner"), make_user("ff_fan"), make_user("ff_other")
    follow(fan, owner)
    reel = make_reel(owner, duration_seconds=10)
    return owner, fan, other, reel

@pytest.fixture()
def ff_clock(monkeypatch):
    now = {"t": datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(watch_routes, "_now", lambda: now["t"])

    def advance(seconds):
        now["t"] += timedelta(seconds=seconds)
    return advance

def test_watch_session_by_reel_uid(client, db, ff_scene, ff_clock):
    owner, fan, _, reel = ff_scene
    client.login(fan)
    s = client.post("/api/watch/start", json={"reel_uid": reel.video_uid})
    assert s.status_code == 201, s.text
    assert s.json()["reel_uid"] == reel.video_uid and "reel_id" not in s.json()
    ff_clock(7)
    e = client.post("/api/watch/end", json={"session_id": s.json()["session_id"]})
    assert e.status_code == 200
    assert e.json() == {"session_id": s.json()["session_id"], "reel_uid": reel.video_uid,
                        "watch_seconds": 7, "counted": True}
    row = db.get(models.WatchSession, s.json()["session_id"])
    assert row.watch_seconds == 7 and row.is_valid is True and row.ended_at is not None

    # longer than the reel: capped at its duration (10 s)
    s2 = client.post("/api/watch/start", json={"reel_uid": reel.video_uid}).json()
    ff_clock(25)
    assert client.post("/api/watch/end", json={"session_id": s2["session_id"]}).json()["watch_seconds"] == 10
    # shorter than 2 s: kept but not counted
    s3 = client.post("/api/watch/start", json={"reel_uid": reel.video_uid}).json()
    ff_clock(1)
    assert client.post("/api/watch/end", json={"session_id": s3["session_id"]}).json()["counted"] is False
    history = client.get("/api/watch/history").json()
    # valid sessions only: the 1-second one is left out
    assert sorted(i["session_id"] for i in history["items"]) == sorted([s.json()["session_id"], s2["session_id"]])
    assert {i["reel_uid"] for i in history["items"]} == {reel.video_uid}
    # a numeric reel id is refused
    assert client.post("/api/watch/start", json={"reel_id": reel.id}).status_code == 422
    assert client.post("/api/watch/start", json={"target_type": "reel", "target_id": reel.video_uid}).status_code == 201

def test_watch_start_validation(client, ff_scene):
    _, fan, _, reel = ff_scene
    client.login(fan)
    assert client.post("/api/watch/start", json={}).status_code == 422
    assert client.post("/api/watch/start", json={"reel_uid": reel.video_uid, "reel_id": reel.id}).status_code == 422
    assert client.post("/api/watch/start", json={"reel_uid": "no-such-reel"}).status_code == 404
    client.login(None)
    assert client.post("/api/watch/start", json={"reel_uid": reel.video_uid}).status_code == 401

def test_watch_start_respects_private_accounts_and_blocks(client, db, make_user, make_reel, follow):
    creator = make_user("ff_private", is_private=True)
    stranger, follower, blocked = make_user(), make_user(), make_user()
    follow(follower, creator)
    db.add(models.UserBlock(blocker_id=creator.id, blocked_id=blocked.id)); db.commit()
    reel = make_reel(creator)
    client.login(stranger)
    r = client.post("/api/watch/start", json={"reel_uid": reel.video_uid})
    assert r.status_code == 403 and r.json()["message"] == "This account is private"
    client.login(blocked)
    assert client.post("/api/watch/start", json={"reel_uid": reel.video_uid}).status_code == 404
    assert db.query(models.WatchSession).count() == 0
    client.login(follower)
    assert client.post("/api/watch/start", json={"reel_uid": reel.video_uid}).status_code == 201

def _ff_event(client, reel, **body):
    return client.post(f"/api/reels/uid/{reel.video_uid}/insights/events", json=body)

def test_progress_completion_skip_and_retention(client, db, ff_scene, make_user):
    owner, fan, other, reel = ff_scene
    late = make_user("ff_late")
    client.login(fan)
    assert _ff_event(client, reel, event_type="view", watched_seconds=4, progress_percent=40).status_code == 201
    assert _ff_event(client, reel, event_type="progress", watched_seconds=7, progress_percent=70).status_code == 201
    assert _ff_event(client, reel, event_type="progress", watched_seconds=10, progress_percent=100).status_code == 201
    client.login(late)  # reports only the end
    assert _ff_event(client, reel, event_type="progress", watched_seconds=10, progress_percent=100).status_code == 201
    client.login(other)
    assert _ff_event(client, reel, event_type="view", watched_seconds=1, progress_percent=10).status_code == 201
    assert _ff_event(client, reel, event_type="skip", watched_seconds=1, progress_percent=10).status_code == 201
    assert _ff_event(client, reel, event_type="progress", progress_percent=120).status_code == 400

    client.login(owner)
    ret = client.get(f"/api/reels/uid/{reel.video_uid}/insights/retention").json()
    by_point = {p["progress_percent"]: p["retained_viewers"] for p in ret["data"]}
    assert by_point == {10: 3, 40: 2, 70: 2, 100: 2}          # late viewer counted at 40 % and 70 %
    counts = [p["retained_viewers"] for p in ret["data"]]
    assert counts == sorted(counts, reverse=True)              # never rises
    assert ret["completion"] == {"completed_viewers": 2, "viewers": 3, "completion_rate_percent": 66.67}
    overview = client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()
    assert (overview["views"], overview["reach"], overview["total_watch_time_seconds"]) == (2, 2, 5.0)
    rates = client.get(f"/api/reels/uid/{reel.video_uid}/insights/impact-rates").json()
    assert rates["rates_percent"]["skip"] == 50.0

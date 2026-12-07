"""PUT /api/reels/{uid}/schedule and /api/videos/uid/{uid}/schedule (draft
settings) used to store the raw scheduled_at string in a DateTime column:
a 500 on SQLite and format-dependent on MySQL. It is now parsed like the
published-ID schedule API: ISO 8601, no offset = UTC, must be in the future."""
from datetime import datetime, timezone

import pytest

from app import models


def _draft_reel(client):
    d = client.post("/api/reels/initiate", data={"caption": "draft"}).json()
    return d.get("reel_uid") or d["video_uid"]


def test_draft_reel_schedule_parses_and_stores_utc(client, db, make_user):
    client.login(make_user("sch_owner"))
    uid = _draft_reel(client)
    r = client.put(f"/api/reels/{uid}/schedule", json={"schedule_enabled": True, "scheduled_at": "2030-01-01T15:30:00+05:30"})
    assert r.status_code == 200, r.text
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    db.refresh(reel)
    assert reel.schedule_enabled is True
    stored = reel.scheduled_at if reel.scheduled_at.tzinfo else reel.scheduled_at.replace(tzinfo=timezone.utc)
    assert stored == datetime(2030, 1, 1, 10, 0, tzinfo=timezone.utc)  # 15:30 IST = 10:00 UTC
    assert "2030-01-01T10:00:00Z" in r.text

    r = client.put(f"/api/reels/{uid}/schedule", json={"schedule_enabled": True, "scheduled_at": "2030-01-01T10:00:00Z"})
    assert r.status_code == 200
    r = client.put(f"/api/reels/{uid}/schedule", json={"schedule_enabled": False})
    assert r.status_code == 200
    db.refresh(reel)
    assert reel.schedule_enabled is False and reel.scheduled_at is None


@pytest.mark.parametrize("value, message", [
    ("2001-01-01T10:00:00Z", "future"),
    ("next tuesday", "ISO 8601"),
    ("2030-13-45T99:00:00Z", "ISO 8601"),
])
def test_draft_schedule_rejects_bad_dates(client, make_user, value, message):
    client.login(make_user("sch_bad"))
    uid = _draft_reel(client)
    r = client.put(f"/api/reels/{uid}/schedule", json={"schedule_enabled": True, "scheduled_at": value})
    assert r.status_code == 422
    assert message in r.json()["message"]
    vuid = client.post("/api/videos/initiate", data={"title": "v"}).json()["video_uid"]
    assert client.put(f"/api/videos/uid/{vuid}/schedule",
                      json={"schedule_enabled": True, "scheduled_at": value}).status_code == 422


def test_draft_video_schedule_accepts_valid_date(client, make_user):
    client.login(make_user("sch_video"))
    vuid = client.post("/api/videos/initiate", data={"title": "v"}).json()["video_uid"]
    r = client.put(f"/api/videos/uid/{vuid}/schedule", json={"schedule_enabled": True, "scheduled_at": "2030-06-01T08:00:00"})
    assert r.status_code == 200, r.text
    assert "2030-06-01T08:00:00Z" in r.text  # no offset = UTC

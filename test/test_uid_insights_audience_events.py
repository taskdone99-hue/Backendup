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
    assert by_uid.status_code == by_id.status_code == 200
    assert by_uid.json() == by_id.json()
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
    third = client.post(f"/api/{kind}/{item.id}/insights/events", json=body)
    assert third.status_code in (200, 201)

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
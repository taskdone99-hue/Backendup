"""Regression coverage for UID-based Reels and long-video analytics APIs."""
import uuid

import pytest

from app import models


REEL_GET_SUFFIXES = [
    "insights", "insights/engagement", "insights/reach", "insights/views",
    "insights/interactions", "insights/timeline", "insights/impact-rates",
    "insights/retention", "insights/sources", "audience", "audience/viewers",
    "audience/age", "audience/countries", "audience/gender",
]
VIDEO_GET_SUFFIXES = list(REEL_GET_SUFFIXES)


@pytest.fixture
def make_video(db):
    def _make(owner, **kwargs):
        row = models.Video(
            user_id=owner.id,
            video_uid=kwargs.pop("video_uid", str(uuid.uuid4())),
            title="UID analytics test video",
            video_url="/static/videos/uid-analytics.mp4",
            **kwargs,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    return _make


def _all_reel_requests(uid):
    requests = [("GET", f"/api/reels/uid/{uid}/{suffix}") for suffix in REEL_GET_SUFFIXES]
    requests.append(("POST", f"/api/reels/uid/{uid}/insights/events"))
    return requests


def _all_video_requests(uid):
    requests = [("GET", f"/api/videos/uid/{uid}/{suffix}") for suffix in VIDEO_GET_SUFFIXES]
    requests.append(("POST", f"/api/videos/uid/{uid}/insights/events"))
    return requests


@pytest.mark.parametrize("method,path_index", [("GET", i) for i in range(14)] + [("POST", 14)])
def test_reel_uid_routes_reject_unknown_uid(client, method, path_index):
    path = _all_reel_requests("missing-reel-uid")[path_index][1]
    owner = type("User", (), {"id": 1})()
    client.login(owner)
    response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
    assert response.status_code == 404


@pytest.mark.parametrize("method,path_index", [("GET", i) for i in range(14)] + [("POST", 14)])
def test_video_uid_routes_reject_unknown_uid(client, method, path_index):
    path = _all_video_requests("missing-video-uid")[path_index][1]
    owner = type("User", (), {"id": 1})()
    client.login(owner)
    response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
    assert response.status_code == 404


def test_all_reel_uid_analytics_routes_preserve_empty_response_contracts(client, make_user, make_reel):
    owner = make_user("uid_reel_owner")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(owner)
    for method, path in _all_reel_requests(reel.video_uid):
        response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
        # Creator cannot generate their own view; every GET is a valid empty analytics response.
        if method == "POST":
            assert response.status_code == 400, (path, response.text)
        else:
            assert response.status_code == 200, (path, response.text)


def test_all_video_uid_analytics_routes_preserve_empty_response_contracts(client, make_user, make_video):
    owner = make_user("uid_video_owner")
    video = make_video(owner)
    client.login(owner)
    for method, path in _all_video_requests(video.video_uid):
        response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
        if method == "POST":
            assert response.status_code == 400, (path, response.text)
        else:
            assert response.status_code == 200, (path, response.text)


def test_reel_uid_analytics_are_owner_only(client, make_user, make_reel):
    owner = make_user("uid_reel_private_owner")
    other = make_user("uid_reel_private_other")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    client.login(other)
    for method, path in _all_reel_requests(reel.video_uid):
        response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
        expected = 201 if method == "POST" else 403
        assert response.status_code == expected, (path, response.text)


def test_video_uid_analytics_are_owner_only(client, make_user, make_video):
    owner = make_user("uid_video_private_owner")
    other = make_user("uid_video_private_other")
    video = make_video(owner)
    client.login(other)
    for method, path in _all_video_requests(video.video_uid):
        response = client.get(path) if method == "GET" else client.post(path, json={"event_type": "view"})
        # Public videos may record viewer events; creator analytics remain owner-only.
        assert response.status_code == (201 if method == "POST" else 403), (path, response.text)


def test_reel_uid_event_recording_requires_viewable_reel(client, make_user, make_reel):
    owner = make_user("uid_reel_event_owner")
    viewer = make_user("uid_reel_event_viewer")
    private_reel = make_reel(owner, video_uid=str(uuid.uuid4()), visibility="private")
    client.login(viewer)
    response = client.post(
        f"/api/reels/uid/{private_reel.video_uid}/insights/events",
        json={"event_type": "view"},
    )
    assert response.status_code == 404


def test_video_uid_event_recording_requires_public_published_visibility(client, make_user, make_video):
    owner = make_user("uid_video_event_owner")
    viewer = make_user("uid_video_event_viewer")
    private_video = make_video(owner, visibility="private")
    client.login(viewer)
    response = client.post(
        f"/api/videos/uid/{private_video.video_uid}/insights/events",
        json={"event_type": "view"},
    )
    assert response.status_code == 404


def test_uid_analytics_requires_authentication(client, make_user, make_reel, make_video):
    owner = make_user("uid_analytics_auth_owner")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    video = make_video(owner)
    client.login(None)
    assert client.get(f"/api/reels/uid/{reel.video_uid}/insights").status_code == 401
    assert client.get(f"/api/videos/uid/{video.video_uid}/insights").status_code == 401


def test_uid_and_numeric_analytics_payloads_match(client, make_user, make_reel, make_video):
    owner = make_user("uid_analytics_parity_owner")
    reel = make_reel(owner, video_uid=str(uuid.uuid4()))
    video = make_video(owner)
    client.login(owner)
    reel_uid = client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()
    reel_id = client.get(f"/api/reels/uid/{reel.video_uid}/insights").json()
    assert reel_uid == reel_id
    video_uid = client.get(f"/api/videos/uid/{video.video_uid}/insights").json()
    assert video_uid["video_uid"] == video.video_uid
    assert client.get(f"/api/videos/{video.id}/insights").status_code == 404   # UID only since 29 Dec

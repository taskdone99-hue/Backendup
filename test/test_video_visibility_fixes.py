"""Regression tests for:
1. Unpublished long-video drafts must never be visible to other users.
2. A rejected re-upload must not reset a draft's upload status.
3. Reel UID lookups say "Reel not found".
4. Every OpenAPI operation id is unique (privacy router was included twice).
"""
import uuid

import pytest

from app import models
from app.routers import upload_lifecycle_routes


def _video(db, owner, *, status="PUBLISHED", visibility="public", title="clip"):
    row = models.Video(
        user_id=owner.id, video_uid=str(uuid.uuid4()), title=title,
        video_url="/static/videos/x.mp4", upload_status=status, visibility=visibility,
        orientation="horizontal", file_size=1, tags=[], tag_user_ids=[],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _uids(client, path):
    r = client.get(path)
    assert r.status_code == 200, r.text
    return {i["video_uid"] for i in r.json()["items"]}


LIST_PATHS = ["/api/videos", "/api/videos/home", "/api/videos/feed", "/api/videos/trending"]


@pytest.mark.parametrize("draft_status", ["PENDING", "UPLOADING", "PROCESSING", "READY", "FAILED"])
def test_unpublished_video_hidden_from_other_users(client, db, make_user, follow, draft_status):
    owner, viewer = make_user("vid_owner"), make_user("vid_viewer")
    follow(viewer, owner)
    draft = _video(db, owner, status=draft_status, title="secret draft")
    live = _video(db, owner, title="live video")

    client.login(viewer)
    for path in LIST_PATHS:
        seen = _uids(client, path)
        assert draft.video_uid not in seen, path
        assert live.video_uid in seen, path
    assert client.get(f"/api/videos/{draft.id}").status_code == 404
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 404
    assert client.post(f"/api/videos/{draft.id}/like").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/like").status_code == 404
    assert client.get(f"/api/videos/{draft.id}/likes").status_code == 404
    assert client.get(f"/api/videos/uid/{draft.video_uid}/likes").status_code == 404
    assert client.post(f"/api/videos/{draft.id}/save").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/save").status_code == 404
    assert db.query(models.VideoLike).filter_by(video_id=draft.id).count() == 0
    assert db.query(models.VideoSavedItem).filter_by(video_id=draft.id).count() == 0

    # the owner still sees and manages their own draft
    client.login(owner)
    assert draft.video_uid in _uids(client, "/api/videos")
    assert draft.video_uid in _uids(client, "/api/videos/mine")
    assert client.get(f"/api/videos/{draft.id}").status_code == 200
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 200


def test_video_becomes_visible_once_published(client, db, make_user):
    owner, viewer = make_user("pub_owner"), make_user("pub_viewer")
    draft = _video(db, owner, status="READY")
    client.login(viewer)
    assert draft.video_uid not in _uids(client, "/api/videos/feed")
    draft.upload_status = "PUBLISHED"
    db.commit()
    assert draft.video_uid in _uids(client, "/api/videos/feed")
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 200
    assert client.post(f"/api/videos/uid/{draft.video_uid}/like").status_code == 200


def test_private_published_video_still_hidden_and_likes_by_id_respect_it(client, db, make_user):
    owner, viewer = make_user("priv_owner"), make_user("priv_viewer")
    private = _video(db, owner, visibility="private")
    client.login(viewer)
    for path in LIST_PATHS:
        assert private.video_uid not in _uids(client, path)
    assert client.get(f"/api/videos/{private.id}").status_code == 404
    # liking by numeric id used to have no visibility check at all
    assert client.post(f"/api/videos/{private.id}/like").status_code == 404
    assert client.get(f"/api/videos/{private.id}/likes").status_code == 404


def test_unlike_and_unsave_still_work_for_cleanup(client, db, make_user):
    owner, viewer = make_user("cl_owner"), make_user("cl_viewer")
    video = _video(db, owner)
    client.login(viewer)
    client.post(f"/api/videos/uid/{video.video_uid}/like")
    client.post(f"/api/videos/uid/{video.video_uid}/save")
    video.upload_status = "PROCESSING"  # e.g. owner re-uploads; viewer can still remove their own like/save
    db.commit()
    assert client.delete(f"/api/videos/{video.id}/like").status_code == 200
    assert client.delete(f"/api/videos/uid/{video.video_uid}/save").status_code == 200


def test_tagged_videos_exclude_unpublished_drafts(client, db, make_user):
    owner, tagged = make_user("tag_owner"), make_user("tag_person")
    draft = _video(db, owner, status="READY", title="tagged draft")
    live = _video(db, owner, title="tagged live")
    for v in (draft, live):
        db.add(models.VideoTag(video_id=v.id, user_id=tagged.id, is_approved=True))
    db.commit()
    other = make_user("tag_viewer")
    client.login(other)
    r = client.get(f"/api/users/{tagged.id}/tagged")
    assert r.status_code == 200, r.text
    ids = [i["video"]["id"] for i in r.json()["items"] if i["content_type"] == "video"]
    assert ids == [live.id]


# ---------------------------------------------------------------- re-upload

@pytest.fixture()
def fake_upload(monkeypatch):
    def _save(file, folder, **kwargs):
        ct = (file.content_type or "").lower()
        return (f"/static/{folder}/f.mp4", "video") if ct.startswith("video/") else (f"/static/{folder}/f.jpg", "image")

    monkeypatch.setattr(upload_lifecycle_routes, "save_upload_file", _save)
    monkeypatch.setattr(upload_lifecycle_routes, "get_video_metadata",
                        lambda url: {"duration_seconds": 3, "width": 854, "height": 480})
    monkeypatch.setattr(upload_lifecycle_routes, "generate_video_thumbnail", lambda *a, **k: None)
    monkeypatch.setattr(upload_lifecycle_routes, "_local_path_from_url", lambda url: None)


def test_rejected_reupload_keeps_previous_status(client, make_user, fake_upload):
    owner = make_user("reup_owner")
    client.login(owner)
    uid = client.post("/api/videos/initiate", data={"title": "draft"}).json()["video_uid"]
    ok = client.put(f"/api/videos/{uid}/upload", files={"file": ("v.mp4", b"x", "video/mp4")})
    assert ok.status_code == 200, ok.text
    before = client.get(f"/api/videos/{uid}/status").json()

    bad = client.put(f"/api/videos/{uid}/upload", files={"file": ("p.png", b"x", "image/png")})
    assert bad.status_code == 400
    after = client.get(f"/api/videos/{uid}/status").json()
    assert (after["upload_status"], after["upload_progress"]) == (before["upload_status"], before["upload_progress"])
    assert after["upload_status"] != "UPLOADING"
    assert client.post(f"/api/videos/{uid}/complete").status_code == 200


def test_rejected_first_upload_returns_to_pending(client, make_user, fake_upload):
    client.login(make_user("first_bad"))
    uid = client.post("/api/videos/initiate", data={"title": "draft"}).json()["video_uid"]
    assert client.put(f"/api/videos/{uid}/upload", files={"file": ("p.png", b"x", "image/png")}).status_code == 400
    assert client.get(f"/api/videos/{uid}/status").json()["upload_status"] == "PENDING"


# ---------------------------------------------------------------- messages / spec

def test_unknown_reel_uid_says_reel_not_found(client, make_user):
    client.login(make_user("reel_msg"))
    for method, path in [("post", "/api/reels/uid/no-such-uid/save"), ("post", "/api/reels/uid/no-such-uid/like")]:
        r = getattr(client, method)(path)
        assert r.status_code == 404
        assert r.json()["message"] == "Reel not found"


def test_openapi_operation_ids_are_unique(client):
    spec = client.get("/openapi.json").json()
    ids = [op.get("operationId") for p in spec["paths"].values() for op in p.values() if isinstance(op, dict)]
    dupes = {i for i in ids if i and ids.count(i) > 1}
    assert not any("privacy" in d for d in dupes), dupes

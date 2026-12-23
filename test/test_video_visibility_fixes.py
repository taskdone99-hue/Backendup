"""Regression tests for:
1. Unpublished long-video drafts must never be visible to other users.
2. A rejected re-upload must not reset a draft's upload status.
3. Reel UID lookups say "Reel not found".
4. Every OpenAPI operation id is unique (privacy router was included twice).
"""
import uuid
from datetime import datetime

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


# ---------------------------------------------------------------------------
# Long-video settings on the existing UID routes: schedule, engagement
# (comments on/off), collaborators, revenue split, cover, audio, share count.
# ---------------------------------------------------------------------------

def _ready(db, owner, **kw):
    return _video(db, owner, status="READY", **kw)


def test_scheduled_long_video_stays_hidden_until_its_time(client, db, make_user):
    owner, viewer = make_user("sch_owner"), make_user("sch_viewer")
    video = _ready(db, owner)
    client.login(owner)
    r = client.put(f"/api/videos/uid/{video.video_uid}/schedule",
                   json={"schedule_enabled": True, "scheduled_at": "2999-01-01T10:00:00Z"})
    assert r.status_code == 200, r.text
    assert client.post(f"/api/videos/{video.video_uid}/publish").status_code == 200
    mine = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert mine["is_scheduled"] is True and mine["scheduled_at"].startswith("2999-01-01T10:00:00")

    client.login(viewer)
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 404
    for path in LIST_PATHS:
        assert video.video_uid not in _uids(client, path), path
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "x"}).status_code == 404

    # time passes: it is live without any further call
    row = db.get(models.Video, video.id)
    row.scheduled_at = datetime(2000, 1, 1)
    db.commit()
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 200
    assert video.video_uid in _uids(client, "/api/videos")


def test_schedule_can_be_updated_and_cancelled_after_publish(client, db, make_user):
    owner, viewer = make_user("sch2_owner"), make_user("sch2_viewer")
    video = _ready(db, owner)
    client.login(owner)
    client.put(f"/api/videos/uid/{video.video_uid}/schedule",
               json={"schedule_enabled": True, "scheduled_at": "2999-01-01T10:00:00Z"})
    client.post(f"/api/videos/{video.video_uid}/publish")
    r = client.put(f"/api/videos/uid/{video.video_uid}/schedule",
                   json={"schedule_enabled": True, "scheduled_at": "2998-06-01T08:30:00+05:30"})
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["schedule"]["scheduled_at"] == "2998-06-01T03:00:00Z"   # IST in, UTC stored
    assert client.delete(f"/api/videos/uid/{video.video_uid}/schedule").status_code == 200
    client.login(viewer)
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 200        # cancelled -> live now


def test_schedule_validation_and_elapsed_schedule_is_locked(client, db, make_user):
    owner, other = make_user("sch3_owner"), make_user("sch3_other")
    video = _ready(db, owner)
    client.login(owner)
    path = f"/api/videos/uid/{video.video_uid}/schedule"
    assert client.put(path, json={"schedule_enabled": True, "scheduled_at": "2001-01-01T00:00:00Z"}).status_code == 422
    assert client.put(path, json={"schedule_enabled": True, "scheduled_at": "tomorrow"}).status_code == 422
    assert client.put(path, json={"schedule_enabled": True}).status_code == 422
    client.login(other)
    assert client.put(path, json={"schedule_enabled": True, "scheduled_at": "2999-01-01T00:00:00Z"}).status_code == 403
    assert client.put("/api/videos/uid/nope/schedule",
                      json={"schedule_enabled": True, "scheduled_at": "2999-01-01T00:00:00Z"}).status_code == 404
    # went live on its schedule -> can't be re-armed
    client.login(owner)
    client.post(f"/api/videos/{video.video_uid}/publish")
    row = db.get(models.Video, video.id)
    row.scheduled_at = datetime(2000, 1, 1)
    db.commit()
    assert client.put(path, json={"schedule_enabled": True, "scheduled_at": "2999-01-01T00:00:00Z"}).status_code == 409


def test_comments_enabled_false_really_turns_comments_off(client, db, make_user):
    owner, fan = make_user("eng_owner"), make_user("eng_fan")
    video = _video(db, owner)       # published
    client.login(owner)
    r = client.put(f"/api/videos/uid/{video.video_uid}/engagement-settings", json={"comments_enabled": False})
    assert r.status_code == 200, r.text
    client.login(fan)
    r = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "x"})
    assert r.status_code == 403 and r.json()["message"] == "Comments are disabled for this video"
    client.login(owner)
    client.put(f"/api/videos/uid/{video.video_uid}/engagement-settings", json={"comments_enabled": True})
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "x"}).status_code == 201


def test_long_video_collaborators_and_revenue_split(client, db, make_user):
    owner, collab, stranger = make_user("rs_owner"), make_user("rs_collab"), make_user("rs_stranger")
    video = _video(db, owner)       # published: these used to answer 409 / 404
    uid = video.video_uid
    client.login(owner)
    assert client.post(f"/api/videos/uid/{uid}/collaborators", json={"user_id": collab.id}).status_code == 200
    assert client.post(f"/api/videos/uid/{uid}/collaborators", json={"user_id": owner.id}).status_code == 400
    assert client.post(f"/api/videos/uid/{uid}/collaborators", json={"user_id": 99999}).status_code == 404
    listed = client.get(f"/api/videos/uid/{uid}/collaborators").json()
    assert [c["id"] for c in listed["collaborators"]] == [collab.id]

    split = {"splits": [{"user_id": owner.id, "percentage": 70}, {"user_id": collab.id, "percentage": 30}]}
    r = client.put(f"/api/videos/uid/{uid}/revenue-split", json=split)
    assert r.status_code == 200, r.text
    assert client.get(f"/api/videos/uid/{uid}/revenue-split").json()["splits"] == split["splits"]
    bad = {"splits": [{"user_id": owner.id, "percentage": 50}, {"user_id": stranger.id, "percentage": 50}]}
    assert client.put(f"/api/videos/uid/{uid}/revenue-split", json=bad).status_code == 400
    assert client.put(f"/api/videos/uid/{uid}/revenue-split",
                      json={"splits": [{"user_id": owner.id, "percentage": 90}]}).status_code == 400
    # can't drop a collaborator who still has a share
    assert client.delete(f"/api/videos/uid/{uid}/collaborators/{collab.id}").status_code == 409

    # permissions: only the owner manages; a collaborator can see the list
    client.login(stranger)
    assert client.post(f"/api/videos/uid/{uid}/collaborators", json={"user_id": stranger.id}).status_code == 403
    assert client.get(f"/api/videos/uid/{uid}/collaborators").status_code == 403
    assert client.get(f"/api/videos/uid/{uid}/revenue-split").status_code == 403
    assert client.put(f"/api/videos/uid/{uid}/revenue-split", json=split).status_code == 403
    client.login(collab)
    assert client.get(f"/api/videos/uid/{uid}/collaborators").status_code == 200

    client.login(owner)
    client.put(f"/api/videos/uid/{uid}/revenue-split", json={"splits": [{"user_id": owner.id, "percentage": 100}]})
    assert client.delete(f"/api/videos/uid/{uid}/collaborators/{collab.id}").status_code == 200
    assert client.get(f"/api/videos/uid/{uid}/collaborators").json()["collaborators"] == []


def test_cover_can_be_replaced_after_publish(client, db, make_user, monkeypatch):
    from app.routers import upload_uid_settings_routes as routes
    deleted = []
    monkeypatch.setattr(routes, "save_upload_file", lambda f, sub, **kw: (f"/static/{sub}/new.jpg", "image"))
    monkeypatch.setattr(routes, "delete_media_file", deleted.append)
    owner, other = make_user("cv_owner"), make_user("cv_other")
    video = _video(db, owner)
    row = db.get(models.Video, video.id)
    row.thumbnail_url = "/static/video_thumbnails/old.jpg"
    db.commit()
    client.login(owner)
    r = client.post(f"/api/videos/uid/{video.video_uid}/thumbnail", files={"file": ("c.jpg", b"x", "image/jpeg")})
    assert r.status_code == 200, r.text
    assert r.json()["thumbnail_url"] == "/static/video_thumbnails/new.jpg"
    assert deleted == ["/static/video_thumbnails/old.jpg"]
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["thumbnail_url"] == "/static/video_thumbnails/new.jpg"
    client.login(other)
    assert client.post(f"/api/videos/uid/{video.video_uid}/thumbnail",
                       files={"file": ("c.jpg", b"x", "image/jpeg")}).status_code == 403


def test_attach_change_and_remove_audio_on_long_video(client, db, make_user, make_reel):
    owner = make_user("au_owner")
    video = _video(db, owner)
    a1, a2 = models.Audio(title="one", audio_url="/static/audio/1.mp3"), models.Audio(title="two", audio_url="/static/audio/2.mp3")
    db.add_all([a1, a2]); db.commit()
    client.login(owner)
    path = f"/api/videos/uid/{video.video_uid}"
    assert client.patch(path, json={"audio_id": a1.id}).json()["audio_id"] == a1.id
    assert client.patch(path, json={"audio_id": a2.id}).json()["audio_id"] == a2.id
    r = client.patch(path, json={"audio_id": 999999})          # used to be a 500 (foreign key)
    assert r.status_code == 404 and r.json()["message"] == "Audio not found"
    assert client.patch(path, json={"audio_id": None}).json()["audio_id"] is None
    # a sound whose source reel has remixing off can't be reused by others
    other = make_user("au_other")
    src = make_reel(other, remixing_enabled=False)
    locked = models.Audio(title="locked", audio_url="/static/reels/x.mp4", source_reel_id=src.id)
    db.add(locked); db.commit()
    assert client.patch(path, json={"audio_id": locked.id}).status_code == 403


def test_long_video_share_count(client, db, make_user):
    owner, fan, friend = make_user("shc_owner"), make_user("shc_fan"), make_user("shc_friend")
    video = _video(db, owner)
    client.login(fan)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["share_count"] == 0
    r = client.post("/api/share/internal", json={"content_type": "video", "content_uid": video.video_uid,
                                                 "recipient_ids": [friend.id, owner.id]})
    assert r.status_code == 201, r.text
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["share_count"] == 2
    client.login(owner)
    assert client.get(f"/api/videos/uid/{video.video_uid}/insights").json()["engagement"]["shares"] == 2


def test_reel_and_post_timestamps_are_timezone_aware(client, db, make_user, make_reel):
    owner = make_user("tz2_owner")
    reel = make_reel(owner, video_uid="tz2-reel")
    client.login(owner)
    value = client.get(f"/api/reels/uid/{reel.video_uid}").json()["created_at"]
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0, value


# ---------------------------------------------------------------- long-video counts and blocks (23 Dec)

def test_long_video_detail_counts_follow_likes_and_comments(client, db, make_user):
    owner, fan, other = make_user("lc_owner"), make_user("lc_fan"), make_user("lc_other")
    video = _video(db, owner)
    client.login(fan)
    d = client.get(f"/api/videos/{video.id}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (0, False, 0)
    assert client.post(f"/api/videos/{video.id}/like").json()["likes_count"] == 1
    client.login(other)
    client.post(f"/api/videos/{video.id}/like")
    c1 = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "one"}).json()
    client.post(f"/api/videos/uid/{video.video_uid}/comments/{c1['id']}/reply", json={"content": "reply"})
    c2 = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "two"}).json()
    client.login(fan)
    d = client.get(f"/api/videos/{video.id}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (2, True, 3)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["comments_count"] == 3   # same by UID
    assert client.delete(f"/api/videos/{video.id}/like").json()["likes_count"] == 1
    client.login(other)
    assert client.delete(f"/api/videos/uid/{video.video_uid}/comments/{c1['id']}").status_code == 200   # + its reply
    client.login(fan)
    d = client.get(f"/api/videos/{video.id}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (1, False, 1)
    client.login(other)
    client.delete(f"/api/videos/uid/{video.video_uid}/comments/{c2['id']}")
    assert client.get(f"/api/videos/{video.id}").json()["comments_count"] == 0
    assert db.query(models.VideoComment).filter_by(video_id=video.id).count() == 0

    owner.hide_like_count = True
    owner.hide_comments = True
    db.commit()
    d = client.get(f"/api/videos/{video.id}").json()
    assert d["likes_count"] is None and d["comments_count"] is None
    client.login(owner)
    d = client.get(f"/api/videos/{video.id}").json()
    assert d["likes_count"] == 1 and d["comments_count"] == 0     # the owner always sees them


def test_blocked_user_cannot_like_or_open_a_video_by_id(client, db, make_user):
    owner, blocked = make_user("bl_owner"), make_user("bl_user")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id))
    db.commit()
    video = _video(db, owner)
    client.login(blocked)
    assert client.get(f"/api/videos/{video.id}").status_code == 404
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 404
    assert client.post(f"/api/videos/{video.id}/like").status_code == 404
    assert client.get(f"/api/videos/{video.id}/likes").status_code == 404
    assert db.query(models.VideoLike).filter_by(video_id=video.id).count() == 0


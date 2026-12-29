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
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 404
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/like").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/like").status_code == 404
    assert client.get(f"/api/videos/uid/{draft.video_uid}/likes").status_code == 404
    assert client.get(f"/api/videos/uid/{draft.video_uid}/likes").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/save").status_code == 404
    assert client.post(f"/api/videos/uid/{draft.video_uid}/save").status_code == 404
    assert db.query(models.VideoLike).filter_by(video_id=draft.id).count() == 0
    assert db.query(models.VideoSavedItem).filter_by(video_id=draft.id).count() == 0

    # the owner still sees and manages their own draft
    client.login(owner)
    assert draft.video_uid in _uids(client, "/api/videos")
    assert draft.video_uid in _uids(client, "/api/videos/mine")
    assert client.get(f"/api/videos/uid/{draft.video_uid}").status_code == 200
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
    assert client.get(f"/api/videos/uid/{private.video_uid}").status_code == 404
    # liking by numeric id used to have no visibility check at all
    assert client.post(f"/api/videos/uid/{private.video_uid}/like").status_code == 404
    assert client.get(f"/api/videos/uid/{private.video_uid}/likes").status_code == 404


def test_unlike_and_unsave_still_work_for_cleanup(client, db, make_user):
    owner, viewer = make_user("cl_owner"), make_user("cl_viewer")
    video = _video(db, owner)
    client.login(viewer)
    client.post(f"/api/videos/uid/{video.video_uid}/like")
    client.post(f"/api/videos/uid/{video.video_uid}/save")
    video.upload_status = "PROCESSING"  # e.g. owner re-uploads; viewer can still remove their own like/save
    db.commit()
    assert client.delete(f"/api/videos/uid/{video.video_uid}/like").status_code == 200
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
    ids = [i["video"]["video_uid"] for i in r.json()["items"] if i["content_type"] == "video"]
    assert ids == [live.video_uid]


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
    d = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (0, False, 0)
    assert client.post(f"/api/videos/uid/{video.video_uid}/like").json()["likes_count"] == 1
    client.login(other)
    client.post(f"/api/videos/uid/{video.video_uid}/like")
    c1 = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "one"}).json()
    client.post(f"/api/videos/uid/{video.video_uid}/comments/{c1['id']}/reply", json={"content": "reply"})
    c2 = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "two"}).json()
    client.login(fan)
    d = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (2, True, 3)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["comments_count"] == 3   # same by UID
    assert client.delete(f"/api/videos/uid/{video.video_uid}/like").json()["likes_count"] == 1
    client.login(other)
    assert client.delete(f"/api/videos/uid/{video.video_uid}/comments/{c1['id']}").status_code == 200   # + its reply
    client.login(fan)
    d = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert (d["likes_count"], d["is_liked"], d["comments_count"]) == (1, False, 1)
    client.login(other)
    client.delete(f"/api/videos/uid/{video.video_uid}/comments/{c2['id']}")
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["comments_count"] == 0
    assert db.query(models.VideoComment).filter_by(video_id=video.id).count() == 0

    owner.hide_like_count = True
    owner.hide_comments = True
    db.commit()
    d = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert d["likes_count"] is None and d["comments_count"] is None
    client.login(owner)
    d = client.get(f"/api/videos/uid/{video.video_uid}").json()
    assert d["likes_count"] == 1 and d["comments_count"] == 0     # the owner always sees them


def test_blocked_user_cannot_like_or_open_a_video_by_id(client, db, make_user):
    owner, blocked = make_user("bl_owner"), make_user("bl_user")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id))
    db.commit()
    video = _video(db, owner)
    client.login(blocked)
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 404
    assert client.get(f"/api/videos/uid/{video.video_uid}").status_code == 404
    assert client.post(f"/api/videos/uid/{video.video_uid}/like").status_code == 404
    assert client.get(f"/api/videos/uid/{video.video_uid}/likes").status_code == 404
    assert db.query(models.VideoLike).filter_by(video_id=video.id).count() == 0



# ------------------------------------------------------------------ long-video views, likes, shares, saves (numeric ids)

def _same(client, db, video, owner, viewer, **want):
    got = {
        "views_count": db.query(models.VideoInsightEvent).filter_by(video_id=video.id, event_type="view").count(),
        "likes_count": db.query(models.VideoLike).filter_by(video_id=video.id).count(),
        "saved_count": db.query(models.VideoSavedItem).filter_by(video_id=video.id).count(),
        "share_count": db.query(models.Share).filter_by(content_type=models.ShareContentType.video, content_id=video.id).count(),
    }
    assert {k: got[k] for k in want} == want, got
    client.login(viewer)
    items = [client.get(f"/api/videos/uid/{video.video_uid}").json()]
    items += [next(i for i in client.get(p).json()["items"] if i["video_uid"] == video.video_uid) for p in ("/api/videos/feed", "/api/videos")]
    client.login(owner)
    items.append(next(i for i in client.get("/api/videos/mine").json()["items"] if i["video_uid"] == video.video_uid))
    for item in items:
        assert {k: item[k] for k in got} == got, item
    client.login(viewer)


def test_long_video_views_count_each_play_but_not_retries_or_the_creator(client, db, make_user):
    owner, viewer, other = make_user("lv_view_owner"), make_user("lv_viewer"), make_user("lv_viewer2")
    video = _video(db, owner)
    path = f"/api/videos/uid/{video.video_uid}/insights/events"
    client.login(viewer)
    r = client.post(path, json={"event_type": "view", "source": "feed"})
    assert r.status_code == 201 and r.json()["recorded"] is True and r.json()["video_uid"] == video.video_uid
    assert "video_id" not in r.json()
    _same(client, db, video, owner, viewer, views_count=1)
    assert client.post(path, json={"event_type": "view"}).status_code == 201          # watching again counts
    _same(client, db, video, owner, viewer, views_count=2)
    client.login(other)
    assert client.post(path, json={"event_type": "view", "client_event_id": "play-1"}).status_code == 201
    retry = client.post(path, json={"event_type": "view", "client_event_id": "play-1"})
    assert retry.status_code == 201 and retry.json()["duplicate"] is True             # a retry is not a view
    assert client.post(path, json={"event_type": "progress", "progress_percent": 40}).status_code == 201
    _same(client, db, video, owner, viewer, views_count=3)
    client.login(owner)
    assert client.post(path, json={"event_type": "view"}).status_code == 400
    client.login(viewer)
    assert client.post(path, json={"event_type": "like"}).status_code == 400
    assert client.post("/api/videos/uid/no-such-video/insights/events", json={"event_type": "view"}).status_code == 404
    draft = _video(db, owner, status="PENDING")
    assert client.post(f"/api/videos/uid/{draft.video_uid}/insights/events", json={"event_type": "view"}).status_code == 404
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=other.id)); db.commit()
    client.login(other)
    assert client.post(path, json={"event_type": "view"}).status_code == 404
    client.login(None)
    assert client.post(path, json={"event_type": "view"}).status_code == 401
    _same(client, db, video, owner, viewer, views_count=3)


def test_long_video_like_unlike_counts_and_permissions(client, db, make_user):
    owner, viewer, other = make_user("lv_like_owner"), make_user("lv_liker"), make_user("lv_liker2")
    video = _video(db, owner)
    path = f"/api/videos/uid/{video.video_uid}/like"
    client.login(viewer)
    for _ in range(2):                                         # liking twice keeps one like
        r = client.post(path)
        assert r.status_code == 200 and r.json() == {"message": "Video liked", "video_uid": video.video_uid, "liked": True, "likes_count": 1}
    assert db.query(models.VideoLike).filter_by(video_id=video.id, user_id=viewer.id).count() == 1
    client.login(other)
    assert client.post(path).json()["likes_count"] == 2
    _same(client, db, video, owner, viewer, likes_count=2)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_liked"] is True
    client.login(other)
    for _ in range(2):                                         # unliking twice never goes below
        r = client.delete(path)
        assert r.status_code == 200 and r.json()["liked"] is False and r.json()["likes_count"] == 1
    _same(client, db, video, owner, viewer, likes_count=1)               # (logs in as viewer again)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_liked"] is True       # viewer still likes it
    client.login(other)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_liked"] is False
    assert client.post("/api/videos/uid/no-such-video/like").status_code == 404
    assert client.delete("/api/videos/uid/no-such-video/like").status_code == 404
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=other.id)); db.commit()
    assert client.post(path).status_code == 404
    client.login(None)
    assert client.post(path).status_code == 401
    _same(client, db, video, owner, viewer, likes_count=1)


def test_long_video_shares_count_every_recipient(client, db, make_user):
    owner, viewer, a, b = make_user("lv_share_owner"), make_user("lv_sharer"), make_user("lv_rcpt_a"), make_user("lv_rcpt_b")
    video = _video(db, owner)
    client.login(viewer)
    body = {"content_type": "video", "content_uid": video.video_uid, "recipient_ids": [a.id]}
    r = client.post("/api/share/internal", json=body)
    assert r.status_code == 201 and len(r.json()["shares"]) == 1, r.text
    share = r.json()["shares"][0]
    assert share["content_uid"] == video.video_uid and "content_id" not in share   # no numeric video id
    assert r.json()["messages"][0]["shared_video_uid"] == video.video_uid
    assert "shared_video_id" not in r.json()["messages"][0]
    assert "video_id" not in r.json()["messages"][0]["shared_video"]
    _same(client, db, video, owner, viewer, share_count=1)
    assert client.post("/api/share/internal", json=body).status_code == 201                 # sharing again counts again
    assert client.post("/api/share/internal", json={**body, "recipient_ids": [a.id, b.id]}).status_code == 201
    _same(client, db, video, owner, viewer, share_count=4)
    assert client.post("/api/share/internal", json={**body, "content_uid": "no-such-video"}).status_code == 404
    assert client.post("/api/share/internal", json={"content_type": "video", "content_uid": video.video_uid}).status_code == 400
    # a numeric content_id is refused for videos, with or without a uid
    no_ids = {"content_type": "video", "content_id": video.id, "recipient_ids": [a.id]}
    r = client.post("/api/share/internal", json=no_ids)
    assert r.status_code == 422 and "UID" in r.json()["message"], r.text
    assert client.post("/api/share/internal", json={**no_ids, "content_uid": video.video_uid}).status_code == 422
    draft = _video(db, owner, status="PENDING")
    assert client.post("/api/share/internal", json={**body, "content_uid": draft.video_uid}).status_code == 404
    db.get(models.Video, video.id).allow_sharing = False; db.commit()
    assert client.post("/api/share/internal", json=body).status_code == 403
    client.login(None)
    assert client.post("/api/share/internal", json=body).status_code == 401
    _same(client, db, video, owner, viewer, share_count=4)


def test_long_video_save_unsave_and_is_saved(client, db, make_user):
    owner, viewer, other = make_user("lv_save_owner"), make_user("lv_saver"), make_user("lv_not_saver")
    video = _video(db, owner)
    path = f"/api/videos/uid/{video.video_uid}/save"
    client.login(viewer)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_saved"] is False
    for _ in range(2):                                          # saving twice keeps one save
        r = client.post(path)
        assert r.status_code == 201 and r.json()["saved"] is True and r.json()["saves_count"] == 1
    _same(client, db, video, owner, viewer, saved_count=1)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_saved"] is True
    assert next(i for i in client.get("/api/videos/feed").json()["items"] if i["video_uid"] == video.video_uid)["is_saved"] is True
    saved = client.get("/api/videos/saved").json()["items"]
    assert [i["video_uid"] for i in saved] == [video.video_uid] and saved[0]["is_saved"] is True
    client.login(other)
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_saved"] is False
    client.login(viewer)
    for _ in range(2):
        r = client.delete(path)
        assert r.status_code == 200 and r.json()["saved"] is False and r.json()["saves_count"] == 0
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["is_saved"] is False
    assert client.get("/api/videos/saved").json()["items"] == []
    _same(client, db, video, owner, viewer, saved_count=0)
    assert client.post("/api/videos/uid/no-such-video/save").status_code == 404
    assert client.delete("/api/videos/uid/no-such-video/save").status_code == 404
    draft = _video(db, owner, status="PENDING")
    assert client.post(f"/api/videos/uid/{draft.video_uid}/save").status_code == 404
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=other.id)); db.commit()
    client.login(other)
    assert client.post(path).status_code == 404
    client.login(None)
    assert client.post(path).status_code == 401


class _MissFirstLookup:
    """Session wrapper: the route's "already liked / saved?" lookup misses once, as when two
    identical requests arrive at the same moment and both pass the check."""
    def __init__(self, session, model):
        self._s, self._model, self._missed = session, model, False

    def query(self, *entities):
        q = self._s.query(*entities)
        if len(entities) == 1 and entities[0] is self._model and not self._missed:
            outer = self

            class _Q:
                def filter_by(self, **kw):
                    inner = q.filter_by(**kw)

                    class _F:
                        def first(self):
                            outer._missed = True
                            return None

                        def __getattr__(self, name):
                            return getattr(inner, name)
                    return _F()

                def __getattr__(self, name):
                    return getattr(q, name)
            return _Q()
        return q

    def __getattr__(self, name):
        return getattr(self._s, name)


@pytest.mark.parametrize("kind", ["like", "save"])
def test_simultaneous_like_or_save_keeps_one_row_and_does_not_500(client, db, make_user, kind):
    from app.database import get_db
    from app.main import app
    owner, viewer = make_user(f"race_{kind}_owner"), make_user(f"race_{kind}_user")
    video = _video(db, owner)
    model = models.VideoLike if kind == "like" else models.VideoSavedItem
    db.add(model(video_id=video.id, user_id=viewer.id)); db.commit()     # the other request already won
    def _racing_db():
        yield _MissFirstLookup(db, model)
    app.dependency_overrides[get_db] = _racing_db
    client.login(viewer)
    r = client.post(f"/api/videos/uid/{video.video_uid}/{kind}")
    assert r.status_code == (200 if kind == "like" else 201), r.text       # was 500 (IntegrityError)
    assert r.json()[("likes_count" if kind == "like" else "saves_count")] == 1
    assert db.query(model).filter_by(video_id=video.id).count() == 1


# ------------------------------------------------------------------ likes list by uid + insights (round 18)

def test_video_likes_list_by_uid_returns_profile_fields_and_follow_state(client, db, make_user, follow):
    import contextlib
    from sqlalchemy import event

    owner, viewer = make_user("vl_owner"), make_user("vl_viewer")
    video = _video(db, owner)
    likers = [make_user(f"vl_liker{i}") for i in range(2)]
    likers[0].full_name, likers[0].avatar_url = "Asha Rao", "/static/avatars/a.jpg"
    likers[1].full_name, likers[1].avatar_url = "", None          # missing profile data
    for u in likers:
        db.add(models.VideoLike(video_id=video.id, user_id=u.id))
    db.commit()
    follow(viewer, likers[0])

    @contextlib.contextmanager
    def count_queries():
        seen = []
        listener = lambda *a, **k: seen.append(a[2])  # noqa: E731
        event.listen(db.get_bind(), "before_cursor_execute", listener)
        try:
            yield seen
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", listener)

    client.login(viewer)
    path = f"/api/videos/uid/{video.video_uid}/likes"
    with count_queries() as few:
        body = client.get(path).json()
    assert (body["video_uid"], body["total"]) == (video.video_uid, 2) and "video_id" not in body
    by_id = {i["user_id"]: i for i in body["items"]}
    assert by_id[likers[0].id] | {"created_at": None} == {
        "user_id": likers[0].id, "username": "vl_liker0", "full_name": "Asha Rao",
        "avatar_url": "/static/avatars/a.jpg", "is_following": True, "is_available": True, "created_at": None}
    assert by_id[likers[1].id]["full_name"] is None and by_id[likers[1].id]["avatar_url"] is None
    assert by_id[likers[1].id]["is_following"] is False and by_id[likers[1].id]["created_at"]
    for i in range(5):
        db.add(models.VideoLike(video_id=video.id, user_id=make_user(f"vl_more{i}").id))
    db.commit()
    with count_queries() as many:
        assert client.get(path).json()["total"] == 7
    assert len(many) == len(few)                                  # no query per liker
    client.login(likers[0])                                      # follow state is the caller's own
    assert all(i["is_following"] is False for i in client.get(path).json()["items"])
    assert client.get("/api/videos/uid/no-such-video/likes").status_code == 404
    draft = _video(db, owner, status="PENDING")
    assert client.get(f"/api/videos/uid/{draft.video_uid}/likes").status_code == 404
    client.login(None)
    assert client.get(path).status_code == 401


def test_video_insights_totals_and_period_use_one_window(client, db, make_user):
    from datetime import datetime, timedelta, timezone

    owner, a, b = make_user("vi_owner"), make_user("vi_a"), make_user("vi_b")
    video = _video(db, owner)
    old = datetime.now(timezone.utc) - timedelta(days=20)
    # old activity (20 days ago)
    db.add_all([models.VideoInsightEvent(video_id=video.id, viewer_id=a.id, event_type="view", created_at=old),
                models.VideoLike(video_id=video.id, user_id=a.id, created_at=old),
                models.VideoSavedItem(video_id=video.id, user_id=a.id, created_at=old),
                models.Share(sender_id=a.id, recipient_id=b.id, content_type=models.ShareContentType.video,
                             content_id=video.id, created_at=old)])
    db.commit()
    client.login(b)                                              # recent activity through the API
    ev = f"/api/videos/uid/{video.video_uid}/insights/events"
    assert client.post(ev, json={"event_type": "view", "client_event_id": "p1", "watched_seconds": 4}).status_code == 201
    assert client.post(ev, json={"event_type": "view", "client_event_id": "p1"}).json()["duplicate"] is True
    assert client.post(f"/api/videos/uid/{video.video_uid}/like").status_code == 200
    assert client.post(f"/api/videos/uid/{video.video_uid}/save").status_code == 201
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "nice"}).status_code == 201
    assert client.post("/api/share/internal", json={"content_type": "video", "content_uid": video.video_uid,
                                                    "recipient_ids": [a.id]}).status_code == 201

    client.login(owner)
    life = client.get(f"/api/videos/uid/{video.video_uid}/insights").json()
    assert (life["views"], life["reach"]) == (2, 2)              # the retried play counted once
    assert life["engagement"] | {"reposts": None} == {"likes": 2, "comments": 1, "shares": 2, "saves": 2, "reposts": None}
    week = client.get(f"/api/videos/uid/{video.video_uid}/insights", params={"period": "7d"}).json()
    assert (week["views"], week["reach"]) == (1, 1)
    # was: likes 2, shares 2, saves 2 (lifetime) next to 7-day views
    assert week["engagement"] | {"reposts": None} == {"likes": 1, "comments": 1, "shares": 1, "saves": 1, "reposts": None}
    assert client.get(f"/api/videos/uid/{video.video_uid}/insights/views").json()["total_views"] == 2
    assert client.get(f"/api/videos/uid/{video.video_uid}").json()["views_count"] == 2   # same number on the video
    client.login(a)
    assert client.get(f"/api/videos/uid/{video.video_uid}/insights").status_code == 403


# ------------------------------------------------------------------ UID-only long-video APIs (29 Dec)

OLD_NUMERIC = [
    ("GET", "/api/videos/{id}"), ("PUT", "/api/videos/{id}"), ("PATCH", "/api/videos/{id}"),
    ("DELETE", "/api/videos/{id}"), ("PUT", "/api/videos/{id}/media"), ("PUT", "/api/videos/{id}/thumbnail"),
    ("GET", "/api/videos/{id}/audience-options"), ("POST", "/api/videos/{id}/like"),
    ("DELETE", "/api/videos/{id}/like"), ("GET", "/api/videos/{id}/likes"), ("POST", "/api/videos/{id}/save"),
    ("DELETE", "/api/videos/{id}/save"), ("GET", "/api/videos/{id}/tags"), ("POST", "/api/videos/{id}/tags"),
    ("DELETE", "/api/videos/{id}/tags/1"), ("POST", "/api/videos/{id}/insights/events"),
    ("GET", "/api/videos/{id}/insights"), ("GET", "/api/videos/{id}/insights/views"),
    ("GET", "/api/videos/{id}/insights/engagement"), ("GET", "/api/videos/{id}/insights/reach"),
    ("GET", "/api/videos/{id}/insights/interactions"), ("GET", "/api/videos/{id}/insights/timeline"),
    ("GET", "/api/videos/{id}/insights/impact-rates"), ("GET", "/api/videos/{id}/insights/retention"),
    ("GET", "/api/videos/{id}/insights/sources"), ("GET", "/api/videos/{id}/audience"),
    ("GET", "/api/videos/{id}/audience/viewers"), ("GET", "/api/videos/{id}/audience/age"),
    ("GET", "/api/videos/{id}/audience/countries"), ("GET", "/api/videos/{id}/audience/gender"),
    ("GET", "/api/videos/{id}/qualities"), ("POST", "/api/videos/{id}/playback/skip"),
    ("GET", "/api/share/videos/{id}/link"), ("GET", "/v/{id}"),
]


@pytest.mark.parametrize("method, path", OLD_NUMERIC)
def test_old_numeric_long_video_endpoints_are_not_accepted(client, db, make_user, method, path):
    owner, fan = make_user("num_owner"), make_user("num_fan")
    video = _video(db, owner)
    likes_before = db.query(models.VideoLike).count()
    for who in (owner, fan, None):
        client.login(who)
        r = client.request(method, path.format(id=video.id), json={"event_type": "view", "user_id": fan.id,
                                                                    "current_position_seconds": 1})
        assert r.status_code in (404, 405), (who, r.status_code, r.text)
    db.expire_all()
    assert db.get(models.Video, video.id) is not None                 # nothing deleted / changed
    assert db.query(models.VideoLike).count() == likes_before


UID_ROUTES = [("GET", ""), ("PATCH", ""), ("DELETE", ""), ("POST", "/like"), ("DELETE", "/like"), ("GET", "/likes"),
              ("POST", "/save"), ("DELETE", "/save"), ("POST", "/insights/events"), ("GET", "/insights"),
              ("GET", "/tags"), ("GET", "/qualities"), ("GET", "/comments"), ("GET", "/audience-options")]


@pytest.mark.parametrize("method, suffix", UID_ROUTES)
def test_uid_routes_reject_unknown_numeric_and_missing_uids_and_need_a_token(client, db, make_user, method, suffix):
    owner, fan = make_user("uidr_owner"), make_user("uidr_fan")
    video = _video(db, owner)
    body = {"event_type": "view"}
    client.login(fan)
    for bad, expected in (("no-such-video", 404), (str(video.id), 422), ("0", 422)):   # a numeric id is never a UID
        r = client.request(method, f"/api/videos/uid/{bad}{suffix}", json=body)
        assert r.status_code == expected, (bad, r.status_code, r.text)
    r = client.request(method, f"/api/videos/uid/{suffix}", json=body)   # missing uid
    assert r.status_code in (404, 405)
    if suffix not in ("/qualities", "/comments"):             # both are public for public videos
        client.login(None)
        assert client.request(method, f"/api/videos/uid/{video.video_uid}{suffix}", json=body).status_code == 401


def _numeric_refs(obj, video_id, path="$"):
    """Every place a response still names the long video by its numeric id."""
    found = []
    if isinstance(obj, dict):
        ctype = obj.get("content_type") or obj.get("target_type") or obj.get("type")
        for k, v in obj.items():
            here = f"{path}.{k}"
            if k in ("video_id", "shared_video_id", "source_video_id") and v is not None:
                found.append(here)
            elif k in ("id", "record_id", "content_id", "target_id") and v == video_id and (
                    "video_uid" in obj or str(ctype).endswith("video")):
                found.append(here)
            found += _numeric_refs(v, video_id, here)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _numeric_refs(v, video_id, f"{path}[{i}]")
    return found


def test_long_video_responses_never_expose_the_numeric_id(client, db, make_user, follow):
    owner, fan, friend = make_user("leak_owner"), make_user("leak_fan"), make_user("leak_friend")
    for _ in range(3):                      # make the id differ from every other id in the test
        _video(db, make_user(f"pad{_}"))
    video = _video(db, owner)
    uid = video.video_uid
    follow(fan, owner)
    client.login(fan)
    responses = [
        client.post(f"/api/videos/uid/{uid}/like"), client.post(f"/api/videos/uid/{uid}/save"),
        client.post(f"/api/videos/uid/{uid}/comments", json={"content": f"hi @{owner.username}"}),
        client.post(f"/api/videos/uid/{uid}/insights/events", json={"event_type": "view"}),
        client.post("/api/share/internal", json={"content_type": "video", "content_uid": uid, "recipient_ids": [friend.id]}),
        client.get(f"/api/share/videos/uid/{uid}/link"),
        client.post("/api/saved", json={"target_type": "video", "target_uid": uid}),
        client.post(f"/api/analytics/content/video/{uid}/interactions", json={"event_type": "view"}),
    ]
    for path in (f"/api/videos/uid/{uid}", "/api/videos/feed", "/api/videos", "/api/videos/home",
                 "/api/videos/trending", "/api/videos/saved", f"/api/videos/uid/{uid}/likes",
                 f"/api/videos/uid/{uid}/comments", f"/api/videos/uid/{uid}/qualities", f"/api/videos/uid/{uid}/tags",
                 "/api/saved", "/api/saved?category=videos", "/api/users/me/interactions"):
        responses.append(client.get(path))
    client.login(owner)
    responses.append(client.post(f"/api/videos/uid/{uid}/tags", json={"user_id": fan.id}))
    for path in ("/api/videos/mine", f"/api/videos/uid/{uid}/insights", f"/api/videos/uid/{uid}/insights/views",
                 f"/api/videos/uid/{uid}/audience/viewers", "/api/notifications", "/api/analytics/content",
                 f"/api/analytics/content/video/{uid}/interactions", f"/api/videos/uid/{uid}/audience-options"):
        responses.append(client.get(path))
    client.login(fan)                                          # tagged by the owner: a video notification
    responses.append(client.get("/api/notifications"))
    conv_id = responses[4].json()["messages"][0]["conversation_id"]    # the chat card the share created
    responses.append(client.get(f"/api/chat/conversations/{conv_id}/messages"))
    assert "shared_video_uid" in responses[-1].text
    for r in responses:
        assert r.status_code < 400, (r.request.url, r.status_code, r.text)
        assert _numeric_refs(r.json(), video.id) == [], (str(r.request.url), _numeric_refs(r.json(), video.id))
    notes = responses[-2].json()["items"]
    video_notes = [n for n in notes if n["target_type"] == "video"]
    assert video_notes and all(n["target_uid"] == uid and "target_id" not in n for n in video_notes)


def test_uid_counts_for_views_likes_saves_and_shares(client, db, make_user):
    owner, a, b = make_user("cnt_owner"), make_user("cnt_a"), make_user("cnt_b")
    video = _video(db, owner)
    uid = video.video_uid
    detail = lambda: client.get(f"/api/videos/uid/{uid}").json()  # noqa: E731
    for who in (a, b, a):
        client.login(who)
        assert client.post(f"/api/videos/uid/{uid}/insights/events", json={"event_type": "view"}).status_code == 201
        assert client.post(f"/api/videos/uid/{uid}/like").json()["video_uid"] == uid
        assert client.post(f"/api/videos/uid/{uid}/save").json()["video_uid"] == uid
    client.login(b)
    d = detail()
    assert (d["views_count"], d["likes_count"], d["saved_count"]) == (3, 2, 2)
    assert db.query(models.VideoLike).filter_by(video_id=video.id).count() == 2
    for _ in range(2):
        r = client.delete(f"/api/videos/uid/{uid}/like")
        assert r.json() == {"message": "Video unliked", "video_uid": uid, "liked": False, "likes_count": 1}
        r = client.delete(f"/api/videos/uid/{uid}/save")
        assert r.json()["saves_count"] == 1 and r.json()["video_uid"] == uid and "video_id" not in r.json()
    assert client.post("/api/share/internal", json={"content_type": "video", "content_uid": uid,
                                                    "recipient_ids": [a.id]}).status_code == 201
    d = detail()
    assert (d["views_count"], d["likes_count"], d["saved_count"], d["share_count"]) == (3, 1, 1, 1)
    assert d["is_liked"] is False and d["is_saved"] is False and "id" not in d

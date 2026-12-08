"""UID-based comments on long-form videos: add, list and photo/GIF media comments."""

import pytest

from app import models
from app.routers import video_engagement_routes


@pytest.fixture(autouse=True)
def _no_disk_writes(monkeypatch):
    monkeypatch.setattr(
        video_engagement_routes, "save_upload_file",
        lambda file, subfolder, **kw: (f"/static/{subfolder}/fake.bin", "image"),
    )


@pytest.fixture()
def make_video(db):
    def _make(owner, uid="vid-uid-1", **kwargs):
        row = models.Video(
            user_id=owner.id, video_uid=uid, title="t", video_url="/static/videos/x.mp4",
            mime_type="video/mp4", duration_seconds=10, file_size=1, **kwargs,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row

    return _make


def test_add_and_list_comments_by_uid(client, make_user, make_video):
    owner, fan = make_user("owner"), make_user("fan")
    video = make_video(owner)

    client.login(fan)
    r = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "  great video  "})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["content"] == "great video"
    assert body["video_uid"] == video.video_uid and body["video_id"] == video.id
    assert body["user"]["username"] == "fan"
    assert body["media_url"] is None and body["media_type"] is None

    client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "second"})

    listed = client.get(f"/api/videos/uid/{video.video_uid}/comments?limit=1")
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert page["total"] == 2 and page["limit"] == 1 and len(page["items"]) == 1
    assert page["items"][0]["content"] == "second"  # newest first, like the id-based list
    assert page["items"][0]["user"]["username"] == "fan"

    # The id-based list sees the very same rows.
    by_id = client.get(f"/api/videos/{video.id}/comments").json()
    assert by_id["total"] == 2


def test_empty_comment_rejected(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "   "}).status_code == 400


def test_media_comment_photo_and_gif(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    client.login(fan)
    url = f"/api/videos/uid/{video.video_uid}/comments/media"

    photo = client.post(url, files={"media": ("a.jpg", b"\xff\xd8\xff", "image/jpeg")}, data={"caption": "nice"})
    assert photo.status_code == 201, photo.text
    assert photo.json()["media_type"] == "photo" and photo.json()["media_url"] and photo.json()["content"] == "nice"

    gif = client.post(url, files={"media": ("a.gif", b"GIF89a", "image/gif")})
    assert gif.status_code == 201 and gif.json()["media_type"] == "gif"

    bad = client.post(url, files={"media": ("a.txt", b"hi", "text/plain")})
    assert bad.status_code == 400

    items = client.get(f"/api/videos/uid/{video.video_uid}/comments").json()["items"]
    assert {i["media_type"] for i in items} == {"photo", "gif"}


def test_media_comment_respects_owner_gif_setting(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    db.add(models.UserCommentSettings(user_id=owner.id, allow_gif_comments=False))
    db.commit()
    client.login(fan)
    r = client.post(
        f"/api/videos/uid/{video.video_uid}/comments/media",
        files={"media": ("a.gif", b"GIF89a", "image/gif")},
    )
    assert r.status_code == 403


def test_comments_disabled(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner, allow_comments=False)
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "hi"}).status_code == 403
    assert client.post(
        f"/api/videos/uid/{video.video_uid}/comments/media",
        files={"media": ("a.jpg", b"x", "image/jpeg")},
    ).status_code == 403


def test_unknown_draft_private_and_blocked_are_404(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    draft = make_video(owner, "draft-uid", upload_status="READY")
    private = make_video(owner, "private-uid", visibility="private")
    public = make_video(owner, "public-uid")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=fan.id))
    db.commit()

    client.login(fan)
    for uid in ("nope", draft.video_uid, private.video_uid, public.video_uid):
        assert client.post(f"/api/videos/uid/{uid}/comments", json={"content": "x"}).status_code == 404, uid
        assert client.get(f"/api/videos/uid/{uid}/comments").status_code == 404, uid

    # The owner can still read their own private video's thread but not comment on a draft.
    client.login(owner)
    assert client.get(f"/api/videos/uid/{private.video_uid}/comments").status_code == 200
    assert client.post(f"/api/videos/uid/{draft.video_uid}/comments", json={"content": "x"}).status_code == 404


def test_hidden_comments_only_owner_reads(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    owner.hide_comments = True
    db.commit()
    video = make_video(owner)
    client.login(fan)
    assert client.get(f"/api/videos/uid/{video.video_uid}/comments").status_code == 403
    client.login(owner)
    assert client.get(f"/api/videos/uid/{video.video_uid}/comments").status_code == 200


def test_restricted_commenter_hidden_from_others(client, db, make_user, make_video):
    owner, troll, other = make_user(), make_user(), make_user()
    video = make_video(owner)
    db.add(models.UserRestrict(restricter_id=owner.id, restricted_id=troll.id))
    db.commit()
    url = f"/api/videos/uid/{video.video_uid}/comments"

    client.login(troll)
    assert client.post(url, json={"content": "meh"}).status_code == 201
    assert client.get(url).json()["total"] == 1  # the restricted user still sees their own comment
    client.login(other)
    assert client.get(url).json()["total"] == 0
    client.login(owner)
    assert client.get(url).json()["total"] == 1


# ---------------------------------------------------------------- numeric routes: same access rules

def test_numeric_video_comment_routes_respect_visibility_and_settings(client, db, make_user, make_video):
    owner, other, pest = make_user("nv_owner"), make_user("nv_other"), make_user("nv_pest")
    private = make_video(owner, uid="nv-private", visibility="private")
    public = make_video(owner, uid="nv-public")
    client.login(other)
    assert client.post(f"/api/videos/{private.id}/comments", json={"content": "sneaky"}).status_code == 404
    assert client.get(f"/api/videos/{private.id}/comments").status_code == 404
    r = client.post(f"/api/videos/{public.id}/comments", json={"content": "nice"})
    assert r.status_code == 201
    assert client.get(f"/api/videos/{public.id}/comments").json()["total"] == 1

    db.add(models.UserCommentBlock(owner_id=owner.id, blocked_user_id=pest.id)); db.commit()
    client.login(pest)
    assert client.post(f"/api/videos/{public.id}/comments", json={"content": "x"}).status_code == 403

    # Hidden Words apply to video comments too
    db.add(models.UserHiddenWord(user_id=owner.id, word="scam"))
    db.add(models.UserCommentSettings(user_id=owner.id, manual_filter_enabled=True)); db.commit()
    client.login(other)
    client.post(f"/api/videos/uid/{public.video_uid}/comments", json={"content": "total SCAM"})
    assert client.get(f"/api/videos/uid/{public.video_uid}/comments").json()["total"] == 2   # author sees it
    client.login(owner)
    assert client.get(f"/api/videos/{public.id}/comments").json()["total"] == 1

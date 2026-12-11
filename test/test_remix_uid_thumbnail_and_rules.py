"""Remix fixes:
1. a remix reel gets its own video_uid and a thumbnail (uploaded > FFmpeg
   frame > original's thumbnail) and can be opened by that UID;
2. remixing_enabled=false blocks other users from remixing the reel or
   reusing its sound (reel remix, long-video audio remix, new reel with
   audio_id); the owner still can;
3. numeric /api/videos/{id}/audio-remix and /remixes respect long-video
   visibility like the UID routes."""
import uuid

import pytest

from app import models
from app.routers import content_routes


@pytest.fixture()
def fake_media(monkeypatch):
    saved = []

    def _save(file, subfolder, **kw):
        ct = (file.content_type or "").lower()
        url = f"/static/{subfolder}/{uuid.uuid4().hex}"
        saved.append(url)
        return (url + ".mp4", "video") if ct.startswith("video/") else (url + ".jpg", "image")

    monkeypatch.setattr(content_routes, "save_upload_file", _save)
    monkeypatch.setattr(content_routes, "get_video_duration", lambda url: 3.0)
    monkeypatch.setattr(content_routes, "delete_media_file", lambda url: None)
    monkeypatch.setattr(content_routes, "generate_video_thumbnail", lambda url: "/static/thumbnails/gen.jpg")
    return saved


def _reel(make_reel, owner, **kw):
    return make_reel(owner, video_uid=str(uuid.uuid4()), thumbnail_url="/static/thumbnails/orig.jpg", **kw)


def _remix(client, uid, path="reels", **files):
    files = {"file": ("r.mp4", b"x", "video/mp4"), **files}
    return client.post(f"/api/{path}/uid/{uid}/audio-remix", data={"caption": "take", "title": "My remix"}, files=files)


def _long_video(db, owner, status="PUBLISHED", visibility="public"):
    v = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="clip",
                     video_url="/static/videos/x.mp4", upload_status=status, visibility=visibility,
                     orientation="horizontal", file_size=1, tags=[], tag_user_ids=[])
    db.add(v); db.commit(); db.refresh(v)
    return v


# ---------------------------------------------------------------- 1. UID + thumbnail

def test_remix_gets_new_uid_and_generated_thumbnail(client, make_user, make_reel, fake_media):
    creator, fan = make_user("ru_creator"), make_user("ru_fan")
    original = _reel(make_reel, creator)
    client.login(fan)
    r = _remix(client, original.video_uid)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["video_uid"] and body["video_uid"] != original.video_uid
    uuid.UUID(body["video_uid"])
    assert body["thumbnail_url"] == "/static/thumbnails/gen.jpg"

    # a second remix gets a different UID
    other = _remix(client, original.video_uid).json()["video_uid"]
    assert other != body["video_uid"]

    # the remix opens by its own UID
    got = client.get(f"/api/reels/uid/{body['video_uid']}")
    assert got.status_code == 200, got.text


def test_remix_uses_uploaded_thumbnail(client, make_user, make_reel, fake_media):
    creator, fan = make_user("rt_creator"), make_user("rt_fan")
    original = _reel(make_reel, creator)
    client.login(fan)
    r = _remix(client, original.video_uid, thumbnail=("t.jpg", b"img", "image/jpeg"))
    assert r.status_code == 201
    assert r.json()["thumbnail_url"].startswith("/static/thumbnails/") and r.json()["thumbnail_url"] != "/static/thumbnails/gen.jpg"

    bad = _remix(client, original.video_uid, thumbnail=("t.mp4", b"vid", "video/mp4"))
    assert bad.status_code == 400


def test_remix_falls_back_to_original_thumbnail(client, make_user, make_reel, fake_media, monkeypatch):
    monkeypatch.setattr(content_routes, "generate_video_thumbnail", lambda url: None)  # no ffmpeg
    creator, fan = make_user("rf_creator"), make_user("rf_fan")
    original = _reel(make_reel, creator)
    client.login(fan)
    r = _remix(client, original.video_uid)
    assert r.json()["thumbnail_url"] == "/static/thumbnails/orig.jpg"


def test_numeric_and_video_path_remix_also_get_uid(client, make_user, make_reel, fake_media):
    creator, fan = make_user("rn_creator"), make_user("rn_fan")
    original = _reel(make_reel, creator)
    client.login(fan)
    r1 = client.post(f"/api/reels/{original.id}/audio-remix", data={"title": "My remix"}, files={"file": ("r.mp4", b"x", "video/mp4")})
    r2 = _remix(client, original.video_uid, path="videos")
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["video_uid"] and r2.json()["video_uid"]
    assert r1.json()["thumbnail_url"] and r2.json()["thumbnail_url"]


# ---------------------------------------------------------------- 2. remixing_enabled

def test_remixing_disabled_blocks_others_but_not_owner(client, make_user, make_reel, fake_media):
    creator, fan = make_user("rd_creator"), make_user("rd_fan")
    original = _reel(make_reel, creator, remixing_enabled=False)
    client.login(fan)
    for r in (_remix(client, original.video_uid),
              _remix(client, original.video_uid, path="videos"),
              client.post(f"/api/reels/{original.id}/audio-remix", data={"title": "My remix"}, files={"file": ("r.mp4", b"x", "video/mp4")})):
        assert r.status_code == 403, r.text
        assert "Remixing is disabled" in r.text
    client.login(creator)
    assert _remix(client, original.video_uid).status_code == 201


def test_turning_remixing_off_blocks_reuse_of_its_sound(client, db, make_user, make_reel, fake_media):
    creator, fan = make_user("rs_creator"), make_user("rs_fan")
    original = _reel(make_reel, creator)
    client.login(fan)
    first = _remix(client, original.video_uid).json()  # creates the reel's audio
    db.expire_all()
    audio_id = db.get(models.Reel, original.id).audio_id
    assert audio_id

    db.get(models.Reel, original.id).remixing_enabled = False
    db.commit()

    # remixing the earlier remix can't get around it (same sound)
    assert _remix(client, first["video_uid"]).status_code == 403
    # nor using the sound on a long video
    video = _long_video(db, make_user("rs_vowner"))
    r = client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": audio_id})
    assert r.status_code == 403
    r = client.post(f"/api/videos/{video.id}/audio-remix", json={"audio_id": audio_id})
    assert r.status_code == 403
    # nor creating a new reel with that audio_id
    r = client.post("/api/reels", data={"audio_id": str(audio_id), "title": "Reuse"}, files={"file": ("r.mp4", b"x", "video/mp4")})
    assert r.status_code == 403, r.text

    # library sounds (not from a reel) are unaffected
    lib = models.Audio(title="lib", audio_url=f"/static/audio/{uuid.uuid4().hex}.mp3")
    db.add(lib); db.commit()
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": lib.id}).status_code == 201


# ---------------------------------------------------------------- 3. numeric visibility

@pytest.mark.parametrize("status,visibility", [("PUBLISHED", "private"), ("PROCESSING", "public")])
def test_numeric_long_video_remix_respects_visibility(client, db, make_user, status, visibility):
    owner, fan = make_user("nv_owner"), make_user("nv_fan")
    video = _long_video(db, owner, status=status, visibility=visibility)
    lib = models.Audio(title="lib", audio_url=f"/static/audio/{uuid.uuid4().hex}.mp3")
    db.add(lib); db.commit()
    client.login(fan)
    assert client.post(f"/api/videos/{video.id}/audio-remix", json={"audio_id": lib.id}).status_code == 404
    assert client.get(f"/api/videos/{video.id}/remixes").status_code == 404
    client.login(owner)
    assert client.post(f"/api/videos/{video.id}/audio-remix", json={"audio_id": lib.id}).status_code == 201
    assert client.get(f"/api/videos/{video.id}/remixes").json()["total"] == 1


def test_get_reel_by_uid_respects_privacy(client, make_user, make_reel):
    creator = make_user("gu_creator", is_private=True)
    stranger = make_user("gu_stranger")
    reel = _reel(make_reel, creator)
    client.login(creator)
    assert client.get(f"/api/reels/uid/{reel.video_uid}").json()["id"] == reel.id
    client.login(stranger)
    assert client.get(f"/api/reels/uid/{reel.video_uid}").status_code in (403, 404)
    assert client.get(f"/api/reels/uid/{uuid.uuid4()}").status_code == 404

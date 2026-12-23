"""POST /api/videos/uid/{video_uid}/audio-remix and GET .../remixes now work for
long videos by UID, while a reel's video_uid keeps the old reel-remix behaviour."""
import uuid

import pytest

from app import models
from app.routers import content_routes


def _video(db, owner, *, status="PUBLISHED", visibility="public"):
    row = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="clip",
                       video_url="/static/videos/x.mp4", upload_status=status, visibility=visibility,
                       orientation="horizontal", file_size=1, tags=[], tag_user_ids=[])
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _audio(db):
    a = models.Audio(title="Summer beat", audio_url=f"/static/audio/{uuid.uuid4().hex}.mp3")
    db.add(a)
    db.commit()
    db.refresh(a)
    return a


def test_long_video_remix_by_uid_create_replace_and_list(client, db, make_user):
    owner, fan = make_user("vr_owner"), make_user("vr_fan")
    video, a1, a2 = _video(db, owner), _audio(db), _audio(db)
    client.login(fan)
    r = client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": a1.id})
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["video_id"], body["video_uid"], body["user_id"], body["audio_id"]) == (video.id, video.video_uid, fan.id, a1.id)

    again = client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": a2.id})
    assert again.status_code == 201 and again.json()["id"] == body["id"] and again.json()["audio_id"] == a2.id

    listing = client.get(f"/api/videos/uid/{video.video_uid}/remixes")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1 and listing.json()["items"][0]["audio_id"] == a2.id
    # same data as the numeric route
    assert client.get(f"/api/videos/uid/{video.video_uid}/remixes").json()["total"] == 1


@pytest.mark.parametrize("payload", [{}, {"audio_id": 0}, {"audio_id": "5"}, {"audio_id": True}, None])
def test_long_video_remix_validates_audio_id(client, db, make_user, payload):
    owner = make_user("vr_val")
    video = _video(db, owner)
    client.login(owner)
    kw = {"json": payload} if payload is not None else {"content": b"not json", "headers": {"Content-Type": "application/json"}}
    r = client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", **kw)
    assert r.status_code == 400 and "audio_id" in r.json()["message"]


def test_long_video_remix_unknown_audio_and_uid(client, db, make_user):
    owner = make_user("vr_unknown")
    video = _video(db, owner)
    client.login(owner)
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": 999999}).status_code == 404
    for r in (client.post("/api/videos/uid/no-such-uid/audio-remix", json={"audio_id": 1}),
              client.get("/api/videos/uid/no-such-uid/remixes")):
        assert r.status_code == 404 and r.json()["message"] == "Video not found"


@pytest.mark.parametrize("status, visibility", [("READY", "public"), ("PUBLISHED", "private")])
def test_long_video_remix_respects_visibility(client, db, make_user, status, visibility):
    owner, other = make_user("vr_priv_owner"), make_user("vr_priv_other")
    video, audio = _video(db, owner, status=status, visibility=visibility), _audio(db)
    client.login(other)
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": audio.id}).status_code == 404
    assert client.get(f"/api/videos/uid/{video.video_uid}/remixes").status_code == 404
    assert db.query(models.VideoAudioRemix).filter_by(video_id=video.id).count() == 0
    client.login(owner)  # the owner still can
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": audio.id}).status_code == 201
    assert client.get(f"/api/videos/uid/{video.video_uid}/remixes").json()["total"] == 1


def test_reel_uid_on_video_path_keeps_old_reel_remix_behaviour(client, make_user, make_reel, monkeypatch):
    monkeypatch.setattr(content_routes, "save_upload_file", lambda *a, **k: ("/static/reels/remix.mp4", "video"))
    monkeypatch.setattr(content_routes, "get_video_duration", lambda url: 3.0)
    creator, remixer = make_user("rr_creator"), make_user("rr_remixer")
    reel = make_reel(creator, video_uid=str(uuid.uuid4()))
    client.login(remixer)
    r = client.post(f"/api/videos/uid/{reel.video_uid}/audio-remix", data={"title": "Test title", "caption": "my take"},
                    files={"file": ("r.mp4", b"x", "video/mp4")})
    assert r.status_code == 201, r.text
    assert r.json()["remixed_from_id"] == reel.id and r.json()["caption"] == "my take"
    listing = client.get(f"/api/videos/uid/{reel.video_uid}/remixes").json()
    assert listing["total"] == 1 and listing["items"][0]["remixed_from_id"] == reel.id
    # same as the reel route
    assert client.get(f"/api/reels/uid/{reel.video_uid}/remixes").json()["total"] == 1
    missing = client.post(f"/api/videos/uid/{reel.video_uid}/audio-remix", data={"title": "Test title", "caption": "no file"})
    assert missing.status_code == 400


# ---------------------------------------------------------------------------
# Complete reel remix flow with real media (FFmpeg probes run for real):
# pick a sound -> reel uses it -> someone remixes that reel -> DB row and
# API responses carry the original, the sound and the camera settings.
# ---------------------------------------------------------------------------

def test_reel_remix_complete_flow_real_media(client, db, make_user, monkeypatch, tmp_path):
    import shutil
    import sys
    from pathlib import Path

    for name, module in list(sys.modules.items()):
        if name.startswith("app") and hasattr(module, "STATIC_ROOT"):
            monkeypatch.setattr(module, "STATIC_ROOT", tmp_path)
    media = Path(__file__).parent / "sweep_media"
    for sub in ("reels", "audio", "thumbnails"):
        (tmp_path / sub).mkdir()
    shutil.copy(media / "audio.m4a", tmp_path / "audio" / "song.m4a")
    shutil.copy(media / "clip.mp4", tmp_path / "reels" / "orig.mp4")

    creator, fan = make_user("rf_creator"), make_user("rf_fan")
    sound = models.Audio(title="Song", audio_url="/static/audio/song.m4a")
    db.add(sound); db.commit()
    original = models.Reel(user_id=creator.id, video_url="/static/reels/orig.mp4", title="Orig",
                           video_uid=str(uuid.uuid4()), audio_id=sound.id)
    db.add(original); db.commit()

    client.login(fan)
    info = client.get(f"/api/reels/uid/{original.video_uid}/remix-info")
    assert info.status_code == 200, info.text
    assert info.json()["can_remix"] is True and info.json()["audio_id"] == sound.id
    r = client.post(
        f"/api/reels/uid/{original.video_uid}/audio-remix",
        data={"title": "My remix", "caption": "take 1", "layout": "top_bottom", "speed": "2",
              "filter": "warm", "audio_start_seconds": "0.5", "seconds": "1"},
        files={"file": ("remix.mp4", (media / "clip.mp4").read_bytes(), "video/mp4")},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["remixed_from_id"] == original.id and body["remix_of"]["video_uid"] == original.video_uid
    assert body["audio"]["id"] == sound.id and body["video_uid"] and body["video_uid"] != original.video_uid
    assert (body["remix_layout"], body["remix_speed"], body["remix_filter"], body["audio_start_seconds"]) == \
        ("top_bottom", 2.0, "warm", 0.5)

    row = db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one()
    assert (row.user_id, row.remixed_from_id, row.audio_id, row.remix_seconds) == (fan.id, original.id, sound.id, 1.0)
    assert row.duration_seconds and row.thumbnail_url                  # probed + frame grabbed
    assert db.get(models.Audio, sound.id).duration_seconds              # track length filled in

    listed = client.get(f"/api/reels/uid/{original.video_uid}/remixes").json()
    assert [i["video_uid"] for i in listed["items"]] == [body["video_uid"]]
    assert client.get(f"/api/audio/{sound.id}/reels").json()["total"] == 2

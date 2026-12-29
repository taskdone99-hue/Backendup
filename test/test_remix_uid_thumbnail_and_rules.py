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
    r1 = client.post(f"/api/reels/uid/{original.video_uid}/audio-remix", data={"title": "My remix"}, files={"file": ("r.mp4", b"x", "video/mp4")})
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
              client.post(f"/api/reels/uid/{original.video_uid}/audio-remix", data={"title": "My remix"}, files={"file": ("r.mp4", b"x", "video/mp4")})):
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
    r = client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": audio_id})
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
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": lib.id}).status_code == 404
    assert client.get(f"/api/videos/uid/{video.video_uid}/remixes").status_code == 404
    client.login(owner)
    assert client.post(f"/api/videos/uid/{video.video_uid}/audio-remix", json={"audio_id": lib.id}).status_code == 201
    assert client.get(f"/api/videos/uid/{video.video_uid}/remixes").json()["total"] == 1


def test_get_reel_by_uid_respects_privacy(client, make_user, make_reel):
    creator = make_user("gu_creator", is_private=True)
    stranger = make_user("gu_stranger")
    reel = _reel(make_reel, creator)
    client.login(creator)
    assert client.get(f"/api/reels/uid/{reel.video_uid}").json()["video_uid"] == reel.video_uid
    client.login(stranger)
    assert client.get(f"/api/reels/uid/{reel.video_uid}").status_code in (403, 404)
    assert client.get(f"/api/reels/uid/{uuid.uuid4()}").status_code == 404


# ------------------------------------------- Remix screen fields end to end
# Original reel is 20s long, so its sound is a 20s track (track limit 20).
# The fake upload probes every clip as 3.0s.

def _publish(client, uid, path="reels", thumbnail=None, **form):
    data = {"title": "My remix", "caption": "take", **{k: str(v) for k, v in form.items()}}
    files = {"file": ("r.mp4", b"x", "video/mp4")}
    if thumbnail:
        files["thumbnail"] = thumbnail
    return client.post(f"/api/{path}/uid/{uid}/audio-remix", data=data, files=files)


SCREEN_FIELDS = dict(speed=2, seconds=3, max_duration_seconds=30,
                     filter="warm", audio_start_seconds=5, caption="side by side")


def test_remix_screen_fields_saved_and_returned(client, make_user, make_reel, fake_media):
    creator, fan = make_user("rs_creator"), make_user("rs_fan")
    original = _reel(make_reel, creator, duration_seconds=20)
    client.login(fan)
    r = _publish(client, original.video_uid, thumbnail=("t.jpg", b"img", "image/jpeg"), **SCREEN_FIELDS)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["remix_speed"], body["remix_filter"]) == (2.0, "warm") and "remix_layout" not in body
    assert (body["remix_seconds"], body["remix_max_duration_seconds"]) == (3.0, 30)
    assert body["audio_start_seconds"] == 5.0 and body["caption"] == "side by side"
    assert body["thumbnail_url"].startswith("/static/thumbnails/") and body["thumbnail_url"] != "/static/thumbnails/gen.jpg"

    # same values on the reel detail, the remixes list and the remix preview
    remix_uid = body["video_uid"]
    assert client.get(f"/api/reels/uid/{remix_uid}").json()["remix_max_duration_seconds"] == 30
    listed = client.get(f"/api/reels/uid/{original.video_uid}/remixes").json()["items"]
    assert [(i["remix_seconds"], i["remix_max_duration_seconds"]) for i in listed] == [(3.0, 30)]
    settings = client.get(f"/api/reels/uid/{remix_uid}/remix-info").json()["remix_settings"]
    assert settings == {"speed": 2.0, "seconds": 3.0, "max_duration_seconds": 30,
                        "filter": "warm", "audio_start_seconds": 5.0,
                        "thumbnail_url": body["thumbnail_url"], "caption": "side by side"}


def test_remix_screen_defaults(client, make_user, make_reel, fake_media):
    original = _reel(make_reel, make_user("rd_creator"), duration_seconds=20)
    client.login(make_user("rd_fan"))
    body = _publish(client, original.video_uid).json()
    assert (body["remix_speed"], body["remix_filter"]) == (1.0, "natural") and "remix_layout" not in body
    assert body["remix_seconds"] == 3.0                 # the clip's own length
    assert body["remix_max_duration_seconds"] == 20     # the track limit
    assert body["audio_start_seconds"] == 0.0


def test_remix_preview_options(client, make_user, make_reel, fake_media):
    original = _reel(make_reel, make_user("rp_creator2"), duration_seconds=20)
    client.login(make_user("rp_fan2"))
    info = client.get(f"/api/reels/uid/{original.video_uid}/remix-info").json()
    opts = info["remix_options"]
    assert opts["max_duration_seconds"] == 20 and opts["track_duration_seconds"] == 20
    assert (opts["default_speed"], opts["default_filter"]) == (1.0, "natural")
    assert "layouts" not in opts and "default_layout" not in opts
    assert info["remix_settings"] is None


@pytest.mark.parametrize("form, msg", [
    ({"seconds": 0}, "seconds must be greater than 0"),
    ({"seconds": 25}, "max_duration_seconds"),                       # > track limit 20
    ({"seconds": 18, "audio_start_seconds": 5, "max_duration_seconds": 30}, "after audio_start_seconds"),
    ({"max_duration_seconds": 0}, "max_duration_seconds"),
    ({"max_duration_seconds": 601}, "max_duration_seconds"),
    ({"max_duration_seconds": 1}, "max_duration_seconds is 1"),      # 3s clip
])
def test_remix_screen_field_validation(client, make_user, make_reel, fake_media, db, form, msg):
    original = _reel(make_reel, make_user("rv_creator"), duration_seconds=20)
    client.login(make_user("rv_fan"))
    before = db.query(models.Reel).count()
    r = _publish(client, original.video_uid, **form)
    assert r.status_code == 400, r.text
    assert msg in r.json()["message"]
    assert db.query(models.Reel).count() == before      # nothing published


def test_remix_screen_fields_on_legacy_video_uid_alias(client, make_user, make_reel, fake_media):
    original = _reel(make_reel, make_user("ra_creator"), duration_seconds=20)
    client.login(make_user("ra_fan"))
    r = _publish(client, original.video_uid, path="videos", seconds=2.5, max_duration_seconds=15)
    assert r.status_code == 201, r.text
    assert (r.json()["remix_seconds"], r.json()["remix_max_duration_seconds"]) == (2.5, 15)


def test_remix_editing(client, make_user, make_reel, fake_media):
    creator, fan, other = make_user("re_creator"), make_user("re_fan"), make_user("re_other")
    original = _reel(make_reel, creator, duration_seconds=20)
    client.login(fan)
    remix_uid = _publish(client, original.video_uid, **SCREEN_FIELDS).json()["video_uid"]
    url = f"/api/reels/uid/{remix_uid}/metadata"

    r = client.put(url, json={"speed": 0.5, "filter": "neon", "seconds": 3,
                              "max_duration_seconds": 15, "caption": "edited"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["remix_speed"], body["remix_filter"]) == (0.5, "neon")
    assert (body["remix_seconds"], body["remix_max_duration_seconds"]) == (3.0, 15)
    assert body["audio_start_seconds"] == 5.0 and body["caption"] == "edited"   # untouched field kept

    for value in ("side_by_side", "pip"):                    # remix layouts were removed
        bad = client.put(url, json={"layout": value})
        assert bad.status_code == 400 and bad.json()["message"] == "layout is not supported: remix layouts were removed"
    assert client.put(url, json={"max_duration_seconds": 1}).status_code == 400   # clip is 3s
    assert client.put(url, json={"seconds": -1}).status_code == 400
    client.login(other)
    assert client.put(url, json={"speed": 2}).status_code == 403
    client.login(creator)   # an ordinary reel: remix keys ignored, as before
    r = client.put(f"/api/reels/uid/{original.video_uid}/metadata", json={"layout": "pip", "caption": "orig"})
    assert r.status_code == 200, r.text
    assert "remix_layout" not in r.json() and r.json()["caption"] == "orig"



@pytest.mark.parametrize("form, msg", [
    ({"seconds": "nan"}, "seconds must be greater than 0"),
    ({"seconds": "inf"}, "seconds must be greater than 0"),
    ({"audio_start_seconds": "nan"}, "audio_start_seconds must be a number"),
    ({"audio_start_seconds": "inf"}, "audio_start_seconds must be a number"),
])
def test_remix_screen_rejects_non_finite_numbers(client, make_user, make_reel, fake_media, db, form, msg):
    """NaN / infinity used to slip past every comparison (and crash the
    response): they must be a clean 400 and publish nothing."""
    original = _reel(make_reel, make_user("rn_creator"), duration_seconds=20)
    client.login(make_user("rn_fan"))
    before = db.query(models.Reel).count()
    for path in ("reels", "videos"):        # main route + legacy alias
        r = _publish(client, original.video_uid, path=path, **form)
        assert r.status_code == 400, (path, r.text)
        assert msg in r.json()["message"], path
    assert db.query(models.Reel).count() == before


def test_remix_legacy_alias_rejects_infinite_max_duration(client, make_user, make_reel, fake_media):
    original = _reel(make_reel, make_user("ri_creator"), duration_seconds=20)
    client.login(make_user("ri_fan"))
    r = _publish(client, original.video_uid, path="videos", max_duration_seconds="inf")
    assert r.status_code == 400 and "whole number" in r.json()["message"]


# ------------------------------------------- remix_service timing rules (unit)

@pytest.mark.parametrize("track, expected", [
    (20, 20), (20.7, 20), (0.4, 1), ("20", 20),                    # rounded down, at least 1
    (None, 90), (0, 90), (-5, 90), (float("nan"), 90), (float("inf"), 90), ("abc", 90),  # unusable -> default
])
def test_track_max_seconds(track, expected):
    from app.services.remix_service import track_max_seconds
    assert track_max_seconds(track) == expected


@pytest.mark.parametrize("seconds, max_d, track, start, expected", [
    (None, None, 20, 0.0, (None, 20)),          # defaults to the track limit
    (3, 30, 20, 5.0, (3.0, 30)),                # max saved as sent, even above the track
    (15, 30, 20, 5.0, (15.0, 30)),              # start + seconds == track
    (16, 30, 20, 5.0, (16.0, 30)),              # +1s tolerance
    (80, None, None, 0.0, (80.0, 90)),          # unknown track -> 90s rules
    (10, None, "oops", 0.0, (10.0, 90)),        # invalid track handled safely
])
def test_validate_remix_timing_accepts(seconds, max_d, track, start, expected):
    from app.services.remix_service import validate_remix_timing
    assert validate_remix_timing(seconds, max_d, track, start) == expected


@pytest.mark.parametrize("seconds, max_d, track, start, msg", [
    (16.01, 30, 20, 5.0, "after audio_start_seconds"),   # start + seconds > track + 1s
    (25, None, 20, 0.0, "max_duration_seconds (20)"),
    (0, None, 20, 0.0, "greater than 0"),
    (float("nan"), None, 20, 0.0, "greater than 0"),
    (None, 0, 20, 0.0, "1 to 600"),
    (None, 601, 20, 0.0, "1 to 600"),
    (None, 1.5, 20, 0.0, "whole number"),
    (None, float("inf"), 20, 0.0, "whole number"),
    (92, 600, None, 0.0, "after audio_start_seconds"),   # unknown track: 90s (+1s)
])
def test_validate_remix_timing_rejects(seconds, max_d, track, start, msg):
    from fastapi import HTTPException
    from app.services.remix_service import validate_remix_timing
    with pytest.raises(HTTPException) as err:
        validate_remix_timing(seconds, max_d, track, start)
    assert err.value.status_code == 400 and msg in err.value.detail
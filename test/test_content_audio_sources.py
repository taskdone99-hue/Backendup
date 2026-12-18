"""Audio sources for long videos, reels and their remixes:
library audio ids, original video audio (extracted with FFmpeg) and voice
recordings (upload / record, attach, replace, remove, preview).

Real media is generated with FFmpeg once per session, so extraction and
duration checks run for real (skipped when FFmpeg isn't installed)."""
import io
import shutil
import subprocess
import uuid

import pytest

from app import models
from app.services import content_audio_service as cas
from app.services.media_service import STATIC_ROOT

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="FFmpeg is required for audio extraction tests")

WATCHED_DIRS = ("reels", "videos", "audio_voice", "audio_original", "thumbnails")


# ---------------------------------------------------------------- media fixtures

def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("audio_media")
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=96x64:rate=10", "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "2", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(d / "with_audio.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=96x64:rate=10", "-t", "2", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-an", str(d / "silent.mp4"))
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=330", "-t", "3", "-c:a", "aac", str(d / "voice.m4a"))
    return {name: (d / name).read_bytes() for name in ("with_audio.mp4", "silent.mp4", "voice.m4a")}


@pytest.fixture(autouse=True)
def _clean_static_files():
    """Remove every file a test wrote under the media folders it touches."""
    before = {sub: set((STATIC_ROOT / sub).glob("*")) if (STATIC_ROOT / sub).exists() else set()
              for sub in WATCHED_DIRS}
    yield
    for sub, old in before.items():
        folder = STATIC_ROOT / sub
        if folder.exists():
            for path in set(folder.glob("*")) - old:
                path.unlink(missing_ok=True)


def _store(data: bytes, folder: str, ext: str = ".mp4") -> str:
    target = STATIC_ROOT / folder
    target.mkdir(parents=True, exist_ok=True)
    name = f"test_{uuid.uuid4().hex}{ext}"
    (target / name).write_bytes(data)
    return f"/static/{folder}/{name}"


@pytest.fixture()
def reel_with_audio(db, media):
    def _make(owner, **kw):
        reel = models.Reel(user_id=owner.id, video_uid=str(uuid.uuid4()), title="Beach day",
                           video_url=_store(media[kw.pop("file", "with_audio.mp4")], "reels"),
                           duration_seconds=kw.pop("duration_seconds", 2.0), **kw)
        db.add(reel)
        db.commit()
        db.refresh(reel)
        return reel
    return _make


@pytest.fixture()
def long_video(db, media):
    def _make(owner, *, file="with_audio.mp4", **kw):
        row = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="Long one",
                           video_url=_store(media[file], "videos"), upload_status="PUBLISHED",
                           visibility=kw.pop("visibility", "public"), orientation="horizontal",
                           file_size=1, tags=[], tag_user_ids=[], duration_seconds=2.0, **kw)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    return _make


@pytest.fixture()
def library_audio(db, media):
    def _make(owner=None, **kw):
        a = models.Audio(title=kw.pop("title", "Summer beat"), audio_url=_store(media["voice.m4a"], "audio_voice", ".m4a"),
                         source_type="library", created_by_user_id=owner.id if owner else None,
                         duration_seconds=kw.pop("duration_seconds", 3), **kw)
        db.add(a)
        db.commit()
        db.refresh(a)
        return a
    return _make


def _voice(client, media, title="my voice"):
    r = client.post("/api/audio/voice", files={"file": ("voice.m4a", io.BytesIO(media["voice.m4a"]), "audio/mp4")},
                    data={"title": title})
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- voice recordings

def test_voice_upload_is_private_with_waveform(client, make_user, media):
    me, other = make_user("vo_me"), make_user("vo_other")
    client.login(me)
    body = _voice(client, media)
    assert body["audio_source"] == "voice" and body["owner"]["id"] == me.id
    assert body["duration_seconds"] == 3 and len(body["waveform"]) == 48
    assert client.get(f"/api/audio/{body['id']}").status_code == 200

    client.login(other)  # unused voice recording of someone else: invisible
    assert client.get(f"/api/audio/{body['id']}").status_code == 404
    assert client.post(f"/api/audio/{body['id']}/save").status_code == 404


@pytest.mark.parametrize("name,data,ctype", [
    ("a.png", b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png"),
    ("a.txt", b"hello", "text/plain"),
    ("a.mp4", b"0" * 64, "video/mp4"),
])
def test_voice_upload_rejects_non_audio(client, make_user, name, data, ctype):
    client.login(make_user("vo_bad"))
    r = client.post("/api/audio/voice", files={"file": (name, io.BytesIO(data), ctype)})
    assert r.status_code == 400


def test_voice_upload_requires_login(client, media):
    r = client.post("/api/audio/voice", files={"file": ("v.m4a", io.BytesIO(media["voice.m4a"]), "audio/mp4")})
    assert r.status_code == 401


def test_delete_voice_recording_rules(client, make_user, media, reel_with_audio, db):
    me, other = make_user("vd_me"), make_user("vd_other")
    client.login(me)
    voice = _voice(client, media)
    reel = reel_with_audio(me)
    assert client.put(f"/api/reels/uid/{reel.video_uid}/audio",
                      json={"audio_source": "voice", "audio_id": voice["id"]}).status_code == 200
    assert client.delete(f"/api/audio/{voice['id']}").status_code == 409  # in use

    client.login(other)  # now public (on a public reel) but still not theirs
    assert client.delete(f"/api/audio/{voice['id']}").status_code == 403

    client.login(me)
    assert client.delete(f"/api/reels/uid/{reel.video_uid}/audio").status_code == 200
    r = client.delete(f"/api/audio/{voice['id']}")
    assert r.status_code == 200
    assert db.get(models.Audio, voice["id"]) is None


def test_library_sound_cannot_be_deleted_as_voice(client, make_user, library_audio):
    me = make_user("vd_lib")
    lib = library_audio(me)
    client.login(me)
    assert client.delete(f"/api/audio/{lib.id}").status_code == 400


# ---------------------------------------------------------------- original audio extraction

def test_extract_reel_original_audio_is_real_and_idempotent(client, make_user, reel_with_audio):
    owner, fan = make_user("ex_owner"), make_user("ex_fan")
    reel = reel_with_audio(owner)
    client.login(fan)
    r = client.post("/api/audio/extract", json={"content_type": "reel", "uid": reel.video_uid})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["audio_source"] == "original" and body["is_original"] is True
    assert body["owner"]["id"] == owner.id and body["source_reel_uid"] == reel.video_uid
    assert body["audio_url"].startswith("/static/audio_original/") and body["audio_url"].endswith(".m4a")
    assert cas.has_audio_stream(body["audio_url"]) is True
    assert len(body["waveform"]) == 48

    again = client.post("/api/audio/extract", json={"content_type": "reel", "uid": reel.video_uid})
    assert again.status_code == 201 and again.json()["id"] == body["id"]


def test_extract_fails_cleanly_without_audio_track(client, make_user, reel_with_audio, db):
    owner = make_user("ex_silent")
    reel = reel_with_audio(owner, file="silent.mp4")
    client.login(owner)
    r = client.post("/api/audio/extract", json={"content_type": "reel", "uid": reel.video_uid})
    assert r.status_code == 422 and "no audio track" in r.json()["message"]
    assert db.query(models.Audio).count() == 0


def test_extract_respects_remixing_and_visibility(client, make_user, reel_with_audio, long_video):
    owner, fan = make_user("ex_rules_owner"), make_user("ex_rules_fan")
    locked = reel_with_audio(owner, remixing_enabled=False)
    private_video = long_video(owner, visibility="private")
    client.login(fan)
    assert client.post("/api/audio/extract", json={"content_type": "reel", "uid": locked.video_uid}).status_code == 403
    assert client.post("/api/audio/extract", json={"content_type": "video", "uid": private_video.video_uid}).status_code == 404
    assert client.post("/api/audio/extract", json={"content_type": "reel", "uid": "missing"}).status_code == 404
    assert client.post("/api/audio/extract", json={"content_type": "post", "uid": "x"}).status_code == 400
    client.login(owner)  # the owner always can
    assert client.post("/api/audio/extract", json={"content_type": "reel", "uid": locked.video_uid}).status_code == 201


def test_extract_long_video_and_delete_clears_back_reference(client, make_user, long_video, db):
    owner = make_user("ex_lv")
    video = long_video(owner)
    client.login(owner)
    r = client.post("/api/audio/extract", json={"content_type": "video", "uid": video.video_uid})
    assert r.status_code == 201 and r.json()["source_video_uid"] == video.video_uid
    audio_id = r.json()["id"]
    assert client.delete(f"/api/videos/{video.id}").status_code == 200
    db.expire_all()
    assert db.get(models.Audio, audio_id).source_video_id is None


# ---------------------------------------------------------------- attach / replace / remove / preview

@pytest.mark.parametrize("kind", ["reel", "video"])
def test_attach_replace_remove_and_preview(client, make_user, media, reel_with_audio, long_video, library_audio, kind, db):
    owner, viewer = make_user(f"at_{kind}_owner"), make_user(f"at_{kind}_viewer")
    row = reel_with_audio(owner) if kind == "reel" else long_video(owner)
    base = f"/api/{'reels' if kind == 'reel' else 'videos'}/uid/{row.video_uid}/audio"
    lib = library_audio()
    client.login(owner)

    r = client.get(base)
    assert r.status_code == 200 and r.json()["audio_source"] == "none" and r.json()["preview"] is None

    r = client.put(base, json={"audio_source": "library", "audio_id": lib.id, "audio_start_seconds": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["audio_source"] == "library" and body["audio_id"] == lib.id
    assert body["preview"]["start_seconds"] == 1 and body["preview"]["duration_seconds"] == 2
    assert len(body["preview"]["waveform"]) == 48

    voice = _voice(client, media)
    r = client.put(base, json={"audio_source": "voice", "audio_id": voice["id"]})
    assert r.status_code == 200 and r.json()["audio_source"] == "voice" and r.json()["audio_start_seconds"] is None

    r = client.put(base, json={"audio_source": "original"})
    assert r.status_code == 200 and r.json()["audio_source"] == "original"
    assert r.json()["audio"]["owner"]["id"] == owner.id

    # anyone who can see the upload can preview its sound
    client.login(viewer)
    assert client.get(base).json()["audio_source"] == "original"

    client.login(owner)
    r = client.delete(base)
    assert r.status_code == 200 and r.json()["audio_source"] == "none" and r.json()["audio_id"] is None

    # detail endpoints expose the source too (additive field)
    client.put(base, json={"audio_source": "library", "audio_id": lib.id})
    if kind == "reel":
        detail = client.get(f"/api/reels/uid/{row.video_uid}").json()
        assert detail["audio_source"] == "library" and detail["audio"]["audio_source"] == "library"
    else:
        detail = client.get(f"/api/videos/{row.id}").json()
        assert detail["audio_source"] == "library" and detail["audio"]["id"] == lib.id


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_record_voice_and_attach_in_one_call(client, make_user, media, reel_with_audio, long_video, kind):
    owner = make_user(f"rv_{kind}")
    row = reel_with_audio(owner) if kind == "reel" else long_video(owner)
    base = f"/api/{'reels' if kind == 'reel' else 'videos'}/uid/{row.video_uid}/audio/voice"
    client.login(owner)
    r = client.post(base, files={"voice_file": ("rec.m4a", io.BytesIO(media["voice.m4a"]), "audio/mp4")},
                    data={"audio_start_seconds": "0.5"})
    assert r.status_code == 201, r.text
    assert r.json()["audio_source"] == "voice" and r.json()["audio_start_seconds"] == 0.5
    bad = client.post(base, files={"voice_file": ("rec.m4a", io.BytesIO(media["voice.m4a"]), "audio/mp4")},
                      data={"audio_start_seconds": "99"})
    assert bad.status_code == 400


def test_attach_permissions_and_validation(client, make_user, media, reel_with_audio, library_audio):
    owner, other = make_user("ap_owner"), make_user("ap_other")
    reel = reel_with_audio(owner)
    base = f"/api/reels/uid/{reel.video_uid}/audio"
    lib = library_audio()

    client.login(other)
    their_voice = _voice(client, media)
    assert client.put(base, json={"audio_source": "library", "audio_id": lib.id}).status_code == 403

    client.login(owner)
    cases = [
        ({"audio_source": "library"}, 400),                                   # audio_id missing
        ({"audio_source": "library", "audio_id": 999999}, 404),
        ({"audio_source": "karaoke", "audio_id": lib.id}, 400),
        ({"audio_source": "library", "audio_id": their_voice["id"]}, 400),    # voice sent as library
        ({"audio_source": "voice", "audio_id": lib.id}, 400),                 # library sent as voice
        ({"audio_source": "voice", "audio_id": their_voice["id"]}, 403),      # someone else's private voice
        ({"audio_source": "original", "audio_id": lib.id}, 400),
        ({"audio_source": "library", "audio_id": lib.id, "audio_start_seconds": 3}, 400),  # == track length
        ({"audio_source": "library", "audio_id": lib.id, "audio_start_seconds": -1}, 400),
    ]
    for payload, expected in cases:
        r = client.put(base, json=payload)
        assert r.status_code == expected, (payload, r.text)
    assert client.put("/api/reels/uid/missing/audio", json={"audio_source": "library", "audio_id": lib.id}).status_code == 404

    client.login(None)
    assert client.put(base, json={"audio_source": "library", "audio_id": lib.id}).status_code == 401


def test_voice_becomes_usable_once_public(client, make_user, media, reel_with_audio):
    owner, fan = make_user("vp_owner"), make_user("vp_fan")
    reel, fan_reel = reel_with_audio(owner), reel_with_audio(fan)
    client.login(owner)
    voice = _voice(client, media)
    client.put(f"/api/reels/uid/{reel.video_uid}/audio", json={"audio_source": "voice", "audio_id": voice["id"]})

    client.login(fan)
    assert client.get(f"/api/audio/{voice['id']}").status_code == 200
    r = client.put(f"/api/reels/uid/{fan_reel.video_uid}/audio", json={"audio_source": "voice", "audio_id": voice["id"]})
    assert r.status_code == 200 and r.json()["audio"]["owner"]["id"] == owner.id  # credited to its owner


def test_original_from_another_reel(client, make_user, reel_with_audio):
    owner, fan = make_user("oa_owner"), make_user("oa_fan")
    source, mine = reel_with_audio(owner), reel_with_audio(fan)
    locked = reel_with_audio(owner, remixing_enabled=False)
    client.login(fan)
    base = f"/api/reels/uid/{mine.video_uid}/audio"
    r = client.put(base, json={"audio_source": "original", "source_content_type": "reel", "source_uid": source.video_uid})
    assert r.status_code == 200 and r.json()["audio"]["source_reel_uid"] == source.video_uid
    assert r.json()["audio"]["owner"]["id"] == owner.id
    assert client.put(base, json={"audio_source": "original", "source_content_type": "reel",
                                  "source_uid": locked.video_uid}).status_code == 403
    assert client.put(base, json={"audio_source": "original", "source_content_type": "reel"}).status_code == 400


def test_private_long_video_audio_hidden_from_others(client, make_user, long_video):
    owner, other = make_user("pv_owner"), make_user("pv_other")
    video = long_video(owner, visibility="private")
    client.login(other)
    assert client.get(f"/api/videos/uid/{video.video_uid}/audio").status_code == 404
    client.login(owner)
    assert client.get(f"/api/videos/uid/{video.video_uid}/audio").status_code == 200


def test_create_reel_with_someone_elses_private_voice_is_refused(client, make_user, media):
    owner, other = make_user("cr_owner"), make_user("cr_other")
    client.login(other)
    voice = _voice(client, media)
    client.login(owner)
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(media["with_audio.mp4"]), "video/mp4")},
                    data={"title": "t", "audio_id": str(voice["id"])})
    assert r.status_code == 403


# ---------------------------------------------------------------- reel remix

def _remix(client, reel, media, **data):
    files = {"file": ("clip.mp4", io.BytesIO(media["with_audio.mp4"]), "video/mp4")}
    voice = data.pop("voice_file", None)
    if voice is not None:
        files["voice_file"] = ("v.m4a", io.BytesIO(voice), "audio/mp4")
    return client.post(f"/api/reels/uid/{reel.video_uid}/audio-remix", files=files, data={"title": "My remix", **data})


def test_reel_remix_default_uses_original_audio_and_credits_creator(client, make_user, media, reel_with_audio, db):
    owner, fan = make_user("rr_owner"), make_user("rr_fan")
    original = reel_with_audio(owner, duration_seconds=5.0)
    client.login(fan)
    r = _remix(client, original, media)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["remix_of"]["id"] == original.id and body["remix_of"]["user"]["id"] == owner.id
    assert body["audio_source"] == "original"
    db.refresh(original)
    assert body["audio"]["id"] == original.audio_id
    # the soundtrack was really extracted (not the video file reused)
    assert body["audio"]["audio_url"].startswith("/static/audio_original/")


def test_reel_remix_with_library_audio(client, make_user, media, reel_with_audio, library_audio, db):
    owner, fan = make_user("rl_owner"), make_user("rl_fan")
    original = reel_with_audio(owner, duration_seconds=5.0)
    lib = library_audio(duration_seconds=10)
    client.login(fan)
    r = _remix(client, original, media, audio_source="library", audio_id=str(lib.id))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["audio"]["id"] == lib.id and body["audio_source"] == "library"
    assert body["remix_of"]["id"] == original.id  # attribution kept
    db.refresh(original)
    assert original.audio_id is None  # original reel untouched


def test_reel_remix_with_uploaded_voice(client, make_user, media, reel_with_audio, db):
    owner, fan = make_user("rv_owner"), make_user("rv_fan")
    original = reel_with_audio(owner, duration_seconds=5.0)
    client.login(fan)
    r = _remix(client, original, media, audio_source="voice", voice_file=media["voice.m4a"])
    assert r.status_code == 201, r.text
    audio = db.get(models.Audio, r.json()["audio"]["id"])
    assert audio.audio_source == "voice" and audio.created_by_user_id == fan.id
    assert r.json()["remix_of"]["user"]["id"] == owner.id


def test_reel_remix_audio_source_validation(client, make_user, media, reel_with_audio, library_audio, db):
    owner, fan = make_user("rx_owner"), make_user("rx_fan")
    original = reel_with_audio(owner, duration_seconds=5.0)
    lib = library_audio()
    client.login(fan)
    assert _remix(client, original, media, audio_source="karaoke").status_code == 400
    assert _remix(client, original, media, audio_source="original", audio_id=str(lib.id)).status_code == 400
    assert _remix(client, original, media, audio_source="library").status_code == 400
    assert _remix(client, original, media, audio_source="library", voice_file=media["voice.m4a"]).status_code == 400
    # a voice clip sent with a remix that fails validation is not left behind
    voices_before = db.query(models.Audio).filter(models.Audio.source_type == "voice").count()
    bad = _remix(client, original, media, audio_source="voice", voice_file=media["voice.m4a"], layout="diagonal")
    assert bad.status_code == 400
    db.expire_all()
    assert db.query(models.Audio).filter(models.Audio.source_type == "voice").count() == voices_before
    # remixing disabled still wins, whatever the audio
    locked = reel_with_audio(owner, remixing_enabled=False)
    assert _remix(client, locked, media, audio_source="library", audio_id=str(lib.id)).status_code == 403


def test_legacy_video_uid_alias_for_reel_remix_accepts_audio_source(client, make_user, media, reel_with_audio, library_audio):
    owner, fan = make_user("la_owner"), make_user("la_fan")
    original = reel_with_audio(owner, duration_seconds=5.0)
    lib = library_audio(duration_seconds=10)
    client.login(fan)
    r = client.post(f"/api/videos/uid/{original.video_uid}/audio-remix",
                    files={"file": ("c.mp4", io.BytesIO(media["with_audio.mp4"]), "video/mp4")},
                    data={"title": "alias", "audio_source": "library", "audio_id": str(lib.id)})
    assert r.status_code == 201, r.text
    assert r.json()["audio"]["id"] == lib.id and r.json()["remix_of"]["id"] == original.id


# ---------------------------------------------------------------- long video remix

def test_long_video_remix_all_three_sources(client, make_user, media, long_video, library_audio, db):
    owner, fan = make_user("lv_owner"), make_user("lv_fan")
    video = long_video(owner)
    lib = library_audio()
    url = f"/api/videos/uid/{video.video_uid}/audio-remix"
    client.login(fan)

    r = client.post(url, json={"audio_id": lib.id})  # legacy contract
    assert r.status_code == 201 and r.json()["audio_source"] == "library"
    assert r.json()["original"]["user"]["id"] == owner.id

    r = client.post(url, json={"audio_source": "original"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["audio_source"] == "original" and body["audio"]["source_video_uid"] == video.video_uid
    assert body["audio"]["owner"]["id"] == owner.id  # creator credited for their sound
    assert body["original"]["video_uid"] == video.video_uid

    voice = _voice(client, media)
    r = client.post(url, json={"audio_source": "voice", "audio_id": voice["id"], "audio_start_seconds": 1})
    assert r.status_code == 201 and r.json()["audio_source"] == "voice" and r.json()["audio_start_seconds"] == 1

    r = client.post(url, files={"voice_file": ("v.m4a", io.BytesIO(media["voice.m4a"]), "audio/mp4")},
                    data={"audio_source": "voice"})
    assert r.status_code == 201, r.text
    assert r.json()["audio"]["audio_source"] == "voice" and r.json()["audio"]["owner"]["id"] == fan.id

    listing = client.get(f"/api/videos/uid/{video.video_uid}/remixes").json()
    assert listing["total"] == 1 and listing["items"][0]["audio_source"] == "voice"


def test_long_video_remix_source_validation(client, make_user, media, long_video, library_audio):
    owner, fan, third = make_user("lx_owner"), make_user("lx_fan"), make_user("lx_third")
    video, silent = long_video(owner), long_video(owner, file="silent.mp4")
    lib = library_audio()
    client.login(third)
    third_voice = _voice(client, media)
    client.login(fan)
    url = f"/api/videos/uid/{video.video_uid}/audio-remix"
    assert client.post(url, json={"audio_source": "karaoke", "audio_id": lib.id}).status_code == 400
    assert client.post(url, json={"audio_source": "original", "audio_id": lib.id}).status_code == 400
    assert client.post(url, json={"audio_source": "voice"}).status_code == 400
    assert client.post(url, json={"audio_source": "voice", "audio_id": third_voice["id"]}).status_code == 403
    assert client.post(url, json={"audio_source": "library", "audio_id": lib.id, "audio_start_seconds": 50}).status_code == 400
    assert client.post(f"/api/videos/uid/{silent.video_uid}/audio-remix", json={"audio_source": "original"}).status_code == 422

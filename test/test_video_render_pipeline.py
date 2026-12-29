"""Editor settings + selected audio are persisted AND rendered into the file.

Every render here runs real FFmpeg and the output is inspected with FFprobe /
FFmpeg: duration (trim + speed), dimensions (crop / remix canvas), colour
(filters), and which tones are audible (original audio 440 Hz, library or
voice audio 880 Hz) using a Goertzel detector on decoded PCM — no mocked
success responses."""
import io
import math
import shutil
import subprocess
from array import array
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app import models
from app.services import media_jobs, media_service, video_quality_service as vqs
from app.services import video_render_service as vr

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="FFmpeg/FFprobe required")

ORIGINAL_HZ, TRACK_HZ = 440, 880
ASYNC = {"Prefer": "respond-async"}


# ---------------------------------------------------------------- media helpers

def _ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def src(tmp_path_factory):
    d = tmp_path_factory.mktemp("render_src")
    # colourful test pattern + 440 Hz tone, 6 s; portrait (reel) and landscape (long video)
    _ff("-f", "lavfi", "-i", "testsrc=size=320x568:rate=25", "-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}",
        "-t", "6", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
        str(d / "portrait.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc=size=640x360:rate=25", "-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}",
        "-t", "6", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
        str(d / "landscape.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc=size=320x568:rate=25", "-t", "4", "-pix_fmt", "yuv420p",
        "-c:v", "libx264", "-preset", "ultrafast", "-an", str(d / "silent.mp4"))
    _ff("-f", "lavfi", "-i", f"sine=frequency={TRACK_HZ}", "-t", "12", "-c:a", "aac", str(d / "track.m4a"))
    return {p.name: p.read_bytes() for p in d.iterdir()}


@pytest.fixture()
def media_root(tmp_path, monkeypatch):
    root = tmp_path / "static"
    root.mkdir()
    import sys
    for name, module in list(sys.modules.items()):   # every module that copied STATIC_ROOT
        if name.startswith("app") and hasattr(module, "STATIC_ROOT"):
            monkeypatch.setattr(module, "STATIC_ROOT", root)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "0")
    return root


def _store(root: Path, data: bytes, folder: str, name: str) -> str:
    (root / folder).mkdir(parents=True, exist_ok=True)
    (root / folder / name).write_bytes(data)
    return f"/static/{folder}/{name}"


def _path(url: str) -> Path:
    return media_service._local_path_from_url(url)


def _tone_power(url: str, hz: int) -> float:
    """Goertzel power of `hz` in the file's decoded audio (0 when silent / absent)."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(_path(url)), "-map", "0:a:0", "-ac", "1", "-ar", "8000",
                          "-f", "s16le", "pipe:1"], capture_output=True)
    if out.returncode != 0 or not out.stdout:
        return 0.0
    samples = array("h")
    samples.frombytes(out.stdout[: len(out.stdout) // 2 * 2])
    coeff = 2 * math.cos(2 * math.pi * hz / 8000)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coeff * s1 - s2, s1
    return (s1 * s1 + s2 * s2 - coeff * s1 * s2) / max(1, len(samples)) ** 2


def _audible(url: str) -> set[int]:
    powers = {hz: _tone_power(url, hz) for hz in (ORIGINAL_HZ, TRACK_HZ)}
    peak = max(powers.values()) or 1
    return {hz for hz, p in powers.items() if p > 0.05 * peak and p > 1}


def _frame_saturation(url: str, at: float = 0.5) -> float:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("HSV").resize((32, 32))
    sats = [p[1] for p in img.getdata()]
    return sum(sats) / len(sats)


def _is_grey(url: str) -> bool:
    """bw filter applied: far less colour than the (very colourful) test pattern."""
    return _frame_saturation(url) < 30


def _probe(url: str) -> dict:
    info = vr.probe(_path(url))
    assert info is not None, url
    return info


@pytest.fixture()
def library_track(db, media_root, src):
    def _make(source_type="library", owner=None):
        a = models.Audio(title="Track", audio_url=_store(media_root, src["track.m4a"], "audio", f"{source_type}_{__import__('uuid').uuid4().hex}.m4a"),
                         source_type=source_type, duration_seconds=12,
                         created_by_user_id=owner.id if owner else None)
        db.add(a)
        db.commit()
        db.refresh(a)
        return a
    return _make


@pytest.fixture()
def run_jobs(db):
    factory = sessionmaker(bind=db.get_bind())

    def _run():
        n = media_jobs.run_pending(factory)
        db.expire_all()
        return n
    return _run


def _reel_form(src, name="portrait.mp4", **data):
    return {"files": {"file": ("clip.mp4", io.BytesIO(src[name]), "video/mp4")}, "data": {"title": "Edited", **data}}


EDITS = '{"trim": {"start": 1, "end": 5}, "filters": [{"name": "bw", "intensity": 1}], ' \
        '"texts": [{"id": "t1", "text": "Hello, [world]: 100%", "x": 0.5, "y": 0.2, "color": "#ffcc00", "bold": true}]}'


# ---------------------------------------------------------------- persistence

def test_reel_editor_settings_and_audio_are_persisted(client, make_user, media_root, src, library_track, db):
    me = make_user("persist_me")
    track = library_track()
    client.login(me)
    r = client.post("/api/reels", **_reel_form(src, editor_state=EDITS, filter_id="warm", playback_speed="2",
                                               audio_id=str(track.id), audio_start_seconds="1.5",
                                               recording_duration_seconds="6"))
    assert r.status_code == 201, r.text
    body = r.json()
    reel = db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one()
    assert reel.audio_id == track.id and reel.audio_start_seconds == 1.5       # decimals accepted now
    assert reel.editor_state["trim"] == {"start": 1, "end": 5}
    assert reel.editor_state["filter_id"] == "warm" and reel.editor_state["playback_speed"] == 2
    assert reel.editor_state["texts"][0]["text"] == "Hello, [world]: 100%"
    assert body["editor_state"] == reel.editor_state and body["audio"]["id"] == track.id


def test_long_video_settings_are_persisted(client, make_user, media_root, src, library_track, db):
    me = make_user("persist_lv")
    track = library_track()
    client.login(me)
    r = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                    data={"title": "LV", "editor_state": '{"crop": {"x": 0.25, "y": 0, "width": 0.5, "height": 1}}',
                          "filter_id": "bw", "playback_speed": "1.5", "audio_id": str(track.id),
                          "audio_start_seconds": "2.5"})
    assert r.status_code == 201, r.text
    row = db.query(models.Video).filter_by(video_uid=r.json()["video_uid"]).one()
    assert (row.filter_id, row.playback_speed, row.audio_id, row.audio_start_seconds) == ("bw", 1.5, track.id, 2.5)
    assert row.editor_state == {"crop": {"x": 0.25, "y": 0, "width": 0.5, "height": 1}}


@pytest.mark.parametrize("data,msg", [
    ({"playback_speed": "5"}, "playback_speed"),
    ({"editor_state": "{not json"}, "editor_state"),
    ({"editor_state": "[1, 2]"}, "editor_state"),
    ({"audio_start_seconds": "1"}, "requires audio_id"),
])
def test_invalid_editor_values_are_rejected_before_upload(client, make_user, media_root, src, data, msg):
    client.login(make_user("inv_editor"))
    r = client.post("/api/reels", **_reel_form(src, **data))
    assert r.status_code == 400 and msg in r.json()["message"]
    assert not list((media_root / "reels").glob("*")) if (media_root / "reels").exists() else True


# ---------------------------------------------------------------- settings -> FFmpeg command

def test_every_setting_reaches_the_ffmpeg_command(db, make_user, media_root, src, library_track, tmp_path):
    me = make_user("cmd_me")
    track = library_track()
    url = _store(media_root, src["portrait.mp4"], "reels", "in.mp4")
    reel = models.Reel(user_id=me.id, video_url=url, audio_id=track.id, audio_start_seconds=2,
                       editor_state={"trim": {"start": 1, "end": 5}, "crop": {"x": 0.1, "y": 0.1, "width": 0.8, "height": 0.8},
                                     "zoom": 1.25, "rotation": 90, "filters": [{"name": "warm", "intensity": 0.5}],
                                     "effects": {"vignette": True, "blur": 2}, "playback_speed": 2,
                                     "texts": [{"text": "Hi", "x": 0.5, "y": 0.5}],
                                     "audio": {"volume": 0.8, "original_volume": 0.4}})
    db.add(reel)
    db.commit()
    settings = vr.collect_settings(db, "reel", reel)
    plan = vr.build_plan(settings, _path(url), tmp_path / "out.mp4", tmp_path)
    graph = plan.command[plan.command.index("-filter_complex") + 1]
    for piece in ("trim=start=1.000:end=5.000", "crop=iw*0.80000", "scale=iw*1.2500", "transpose=1",
                  "colorbalance=", "vignette=", "gblur=sigma=2.00", "setpts=PTS/2.0000", "drawtext=",
                  "atempo=2.0000", "volume=0.400", "volume=0.800", "atrim=start=2.000", "amix=inputs=2"):
        assert piece in graph, piece
    assert str(_path(track.audio_url)) in plan.command
    assert plan.duration == pytest.approx(2.0) and plan.expects_audio


def test_unsupported_and_malformed_values_are_reported_not_dropped(db, make_user, media_root, src, tmp_path):
    me = make_user("skip_me")
    url = _store(media_root, src["portrait.mp4"], "reels", "in.mp4")
    reel = models.Reel(user_id=me.id, video_url=url, editor_state={
        "trim": {"start": 4, "end": 2}, "zoom": "big", "filters": [{"name": "bw"}],
        "effects": {"glow": True}, "stickers": [{"kind": "hologram", "value": "x"}, {"kind": "sticker", "sticker_id": 999999}], "crop": {"x": 0.9, "y": 0, "width": 0.5, "height": 1}})
    db.add(reel)
    db.commit()
    result = vr.apply_to_row(db, reel)
    skipped = " | ".join(result["skipped"])
    for word in ("trim: end", "zoom", "glow", "hologram", "999999", "crop"):
        assert word in skipped, word
    assert "filter bw" in result["applied"]


def test_unknown_filter_fails_the_render_instead_of_being_skipped(db, make_user, media_root, src):
    """A colour filter the renderer can't apply used to be skipped, so the reel
    was published without it (app: "edits not applied: filter 'cool' ...")."""
    me = make_user("skip_filter")
    url = _store(media_root, src["portrait.mp4"], "reels", "in.mp4")
    reel = models.Reel(user_id=me.id, video_url=url, editor_state={"filters": [{"name": "unicorn"}, {"name": "bw"}]})
    db.add(reel)
    db.commit()
    with pytest.raises(vr.RenderError, match="filter 'unicorn' is not supported"):
        vr.apply_to_row(db, reel)
    assert reel.video_url == url                                          # still the original upload
    assert not [p for p in (media_root / "reels").iterdir() if p.name.startswith("r_")]   # no rendered file
    assert vr.unsupported_filters(reel.editor_state) == ["unicorn"]


def test_effects_listed_under_filters_are_rendered_not_rejected(db, make_user, media_root, src):
    """The app can send effects (grain / blur / vignette / sharpen) inside
    `filters`: they used to be skipped; now they are drawn by the effect chain."""
    me = make_user("grain_filter")
    url = _store(media_root, src["portrait.mp4"], "reels", "in.mp4")
    state = {"filters": [{"name": "warm", "intensity": 0.6}, {"name": "grain", "intensity": 0.2}]}
    assert vr.unsupported_filters(state) == []
    reel = models.Reel(user_id=me.id, video_url=url, editor_state=state)
    db.add(reel)
    db.commit()
    result = vr.apply_to_row(db, reel)
    assert {"filter warm", "filter grain"} <= set(result["applied"]) and not result["skipped"]
    assert _probe(reel.video_url)["has_video"]


# ---------------------------------------------------------------- reels: real renders

def test_reel_render_applies_trim_speed_filter_text_and_library_audio(client, make_user, media_root, src, library_track, db):
    me = make_user("render_reel")
    track = library_track()
    client.login(me)
    edits = EDITS.replace('"trim"', '"audio": {"original_volume": 0}, "trim"')
    r = client.post("/api/reels", **_reel_form(src, editor_state=edits, playback_speed="2",
                                               audio_id=str(track.id), audio_start_seconds="2"))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["video_url"].startswith("/static/reels/r_")             # the rendered file is published
    info = _probe(body["video_url"])
    assert info["duration"] == pytest.approx(2.0, abs=0.25)              # (5 - 1) / 2
    assert info["has_audio"] and _audible(body["video_url"]) == {TRACK_HZ}  # library track, original muted
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one().id, kind="render").one()
    assert job.status == "completed" and _path(job.source_url).is_file()  # original kept for re-renders
    assert any("text" in a for a in job.result["applied"]) and job.result["skipped"] == []
    assert _frame_saturation(job.source_url) > 100 and _is_grey(body["video_url"])  # bw filter applied
    api = client.get(f"/api/media/jobs/{job.upload_id}").json()             # visible to the app
    assert api["render"]["applied"] == job.result["applied"] and api["render"]["original_url"] == job.source_url


def test_original_audio_is_preserved_and_mixed_with_voice(client, make_user, media_root, src, library_track, db):
    me = make_user("mix_reel")
    voice = library_track("voice", owner=me)
    client.login(me)
    r = client.post("/api/reels", **_reel_form(src, audio_id=str(voice.id)))
    assert r.status_code == 201, r.text
    assert _audible(r.json()["video_url"]) == {ORIGINAL_HZ, TRACK_HZ}   # both, default volumes 1.0
    assert _probe(r.json()["video_url"])["duration"] == pytest.approx(6.0, abs=0.3)


def test_selected_audio_on_a_silent_video(client, make_user, media_root, src, library_track):
    me = make_user("silent_reel")
    track = library_track()
    client.login(me)
    r = client.post("/api/reels", **_reel_form(src, "silent.mp4", audio_id=str(track.id)))
    assert r.status_code == 201
    info = _probe(r.json()["video_url"])
    assert info["has_audio"] and info["duration"] == pytest.approx(4.0, abs=0.3)
    assert _audible(r.json()["video_url"]) == {TRACK_HZ}


def test_no_edits_means_no_render(client, make_user, media_root, src, db):
    client.login(make_user("plain_reel"))
    r = client.post("/api/reels", **_reel_form(src))
    assert r.status_code == 201 and not Path(r.json()["video_url"]).name.startswith("r_")
    assert db.query(models.MediaProcessingJob).filter_by(kind="render").count() == 0


def test_client_rendered_flag_skips_server_render(client, make_user, media_root, src):
    client.login(make_user("client_rendered"))
    r = client.post("/api/reels", **_reel_form(src, editor_state='{"client_rendered": true, "trim": {"start": 1, "end": 2}}'))
    assert r.status_code == 201 and _probe(r.json()["video_url"])["duration"] == pytest.approx(6.0, abs=0.3)


def test_async_reel_create_renders_in_the_media_job(client, make_user, media_root, src, library_track, run_jobs, db):
    me = make_user("async_reel")
    track = library_track()
    client.login(me)
    r = client.post("/api/reels", headers=ASYNC, **_reel_form(src, editor_state=EDITS, audio_id=str(track.id)))
    assert r.status_code == 202, r.text
    reel_id = db.query(models.Reel).filter_by(video_uid=r.json()["reel"]["video_uid"]).one().id
    assert run_jobs() == 1
    reel = db.get(models.Reel, reel_id)
    job = media_jobs.latest_job_for(db, "reel", reel_id)
    assert job.status == "completed" and job.result["render"] is True and reel.upload_status == "PUBLISHED"
    assert reel.video_url == job.result["video_url"] and reel.video_url != job.source_url
    assert _probe(reel.video_url)["duration"] == pytest.approx(4.0, abs=0.3)
    assert _audible(reel.video_url) == {ORIGINAL_HZ, TRACK_HZ}


# ---------------------------------------------------------------- long videos

def test_long_video_render_crop_filter_speed_and_voice(client, make_user, media_root, src, library_track):
    me = make_user("render_lv")
    voice = library_track("voice", owner=me)
    client.login(me)
    r = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                    data={"title": "LV", "editor_state": '{"crop": {"x": 0, "y": 0, "width": 0.75, "height": 1}}',
                          "filter_id": "bw", "playback_speed": "1.5", "audio_id": str(voice.id),
                          "audio_start_seconds": "1"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["width"], body["height"]) == (480, 360)
    assert body["duration_seconds"] == pytest.approx(4.0, abs=0.3)      # 6 / 1.5
    assert body["audio_source"] == "voice" and _audible(body["video_url"]) == {ORIGINAL_HZ, TRACK_HZ}
    assert _is_grey(body["video_url"])


def test_long_video_own_original_audio_is_not_doubled(client, make_user, media_root, src, db):
    me = make_user("orig_lv")
    client.login(me)
    r = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                    data={"title": "LV"})
    uid = r.json()["video_uid"]
    r = client.put(f"/api/videos/uid/{uid}/audio", json={"audio_source": "original"})
    assert r.status_code == 200, r.text
    row = db.query(models.Video).filter_by(video_uid=uid).one()
    assert _audible(row.video_url) == {ORIGINAL_HZ}  # its own soundtrack: kept, not mixed twice


def test_published_long_video_edit_rerenders(client, make_user, media_root, src, library_track, db):
    me = make_user("edit_lv")
    track = library_track()
    client.login(me)
    vid = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                      data={"title": "LV"}).json()
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"editor_state": {"trim": {"start": 0, "end": 3}},
                                                                   "audio_id": track.id})
    assert r.status_code == 200, r.text
    assert r.json()["duration_seconds"] == pytest.approx(3.0, abs=0.3) and r.json()["video_url"] != vid["video_url"]
    assert _audible(r.json()["video_url"]) == {ORIGINAL_HZ, TRACK_HZ}
    # a second edit re-renders from the ORIGINAL upload, not from the last render
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"editor_state": {"trim": {"start": 1, "end": 5}}})
    assert r.json()["duration_seconds"] == pytest.approx(4.0, abs=0.3)
    # removing the sound and the edits plays the original upload again
    r = client.delete(f"/api/videos/uid/{vid['video_uid']}/audio")
    assert r.status_code == 200 and r.json()["render"]["render"] == "completed"
    client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"editor_state": None})
    db.expire_all()
    assert db.query(models.Video).filter_by(video_uid=vid["video_uid"]).one().video_url == vid["video_url"]   # original upload restored
    assert _audible(vid["video_url"]) == {ORIGINAL_HZ}


# ---------------------------------------------------------------- upload lifecycle

@pytest.mark.parametrize("kind", ["reels", "videos"])
def test_lifecycle_publish_renders_final_settings(client, make_user, media_root, src, library_track, db, kind):
    me = make_user(f"life_{kind}")
    track = library_track()
    client.login(me)
    init = client.post(f"/api/{kind}/initiate", data={"title": "Lifecycle"}).json()
    uid = init["reel_uid" if kind == "reels" else "video_uid"]
    clip = src["portrait.mp4" if kind == "reels" else "landscape.mp4"]
    assert client.put(f"/api/{kind}/{uid}/upload", files={"file": ("c.mp4", io.BytesIO(clip), "video/mp4")}).status_code == 200
    base = f"/api/{kind}/{uid}" if kind == "reels" else f"/api/videos/uid/{uid}"
    assert client.put(f"{base}/editor-state", json={"editor_state": {"trim": {"start": 1, "end": 4},
                                                                     "filters": [{"name": "bw"}]}}).status_code == 200
    audio_base = f"/api/reels/uid/{uid}" if kind == "reels" else f"/api/videos/uid/{uid}"
    r = client.put(f"{audio_base}/audio", json={"audio_source": "library", "audio_id": track.id})
    assert r.status_code == 200 and "render" not in r.json()          # pending upload: rendered on publish
    assert client.post(f"/api/{kind}/{uid}/complete").status_code == 200
    r = client.post(f"/api/{kind}/{uid}/publish")
    assert r.status_code == 200, r.text
    assert r.json()["upload_status"] == "PUBLISHED" and "trim 1-4s" in r.json()["render"]["applied"]
    model = models.Reel if kind == "reels" else models.Video
    row = db.query(model).filter_by(video_uid=uid).one()
    assert _probe(row.video_url)["duration"] == pytest.approx(3.0, abs=0.3)
    assert _audible(row.video_url) == {ORIGINAL_HZ, TRACK_HZ} and _is_grey(row.video_url)


# ---------------------------------------------------------------- remix

@pytest.fixture()
def original_reel(db, make_user, media_root, src):
    owner = make_user("remix_owner")
    reel = models.Reel(user_id=owner.id, video_uid=f"orig-{id(owner)}", title="Original",
                       video_url=_store(media_root, src["landscape.mp4"], "reels", "orig.mp4"), duration_seconds=6.0)
    db.add(reel)
    db.commit()
    db.refresh(reel)
    return reel


def _remix(client, reel, src, **data):
    return client.post(f"/api/reels/uid/{reel.video_uid}/audio-remix",
                       files={"file": ("me.mp4", io.BytesIO(src["silent.mp4"]), "video/mp4")},
                       data={"title": "Remix", **data})


def test_remix_is_the_remixers_clip_without_a_layout(client, make_user, original_reel, src, tmp_path):
    """Remix layouts were removed: the published remix is the remixer's own
    clip (its size and length) with the original creator's sound; the
    original reel is not composed into the picture."""
    client.login(make_user("remixer_plain"))
    r = _remix(client, original_reel, src)
    assert r.status_code == 201, r.text
    own = tmp_path / "own.mp4"
    own.write_bytes(src["silent.mp4"])
    clip = vr.probe(own)
    info = _probe(r.json()["video_url"])
    assert (info["width"], info["height"]) == (clip["width"], clip["height"])   # not the 720x1280 layout canvas
    assert info["duration"] == pytest.approx(clip["duration"], abs=0.4)          # no original segment added
    assert info["has_audio"] and ORIGINAL_HZ in _audible(r.json()["video_url"])  # the original creator's sound
    assert r.json()["remix_of"]["video_uid"] == original_reel.video_uid and "remix_layout" not in r.json()
    bad = _remix(client, original_reel, src, layout="top_bottom")
    assert bad.status_code == 400 and bad.json()["message"] == "layout is not supported: remix layouts were removed"


def test_remix_with_library_audio_speed_and_filter(client, make_user, original_reel, src, library_track, db):
    track = library_track()
    client.login(make_user("remixer_lib"))
    r = _remix(client, original_reel, src, audio_source="library", audio_id=str(track.id),
               speed="2", filter="neon")
    assert r.status_code == 201, r.text
    info = _probe(r.json()["video_url"])
    assert info["duration"] == pytest.approx(2.0, abs=0.3)              # 4 s clip at 2x
    assert _audible(r.json()["video_url"]) == {TRACK_HZ}
    job = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id, kind="render").one()
    assert {"filter neon", "speed x2"} <= set(job.result["applied"])
    assert not any("layout" in a for a in job.result["applied"])


# ---------------------------------------------------------------- failures

def _broken_ffmpeg(monkeypatch):
    real = vr.build_plan

    def broken(*a, **kw):
        plan = real(*a, **kw)
        i = plan.command.index("-filter_complex")
        plan.command[i + 1] = plan.command[i + 1] + ",this_filter_does_not_exist"
        return plan
    monkeypatch.setattr(vr, "build_plan", broken)


def test_sync_render_failure_creates_nothing(client, make_user, media_root, src, db, monkeypatch, caplog):
    _broken_ffmpeg(monkeypatch)
    client.login(make_user("fail_sync"))
    r = client.post("/api/reels", **_reel_form(src, editor_state=EDITS))
    assert r.status_code == 422 and "could not be rendered" in r.json()["message"]
    assert "FFmpeg failed" in r.json()["message"]
    assert db.query(models.Reel).count() == 0
    assert not [p for p in media_root.rglob("*") if p.is_file()]          # no orphan files
    assert "FFmpeg render failed" in caplog.text                         # full stderr is logged


def test_async_render_failure_marks_job_failed_and_keeps_original(client, make_user, media_root, src, run_jobs, db, monkeypatch):
    _broken_ffmpeg(monkeypatch)
    client.login(make_user("fail_async"))
    r = client.post("/api/reels", headers=ASYNC, **_reel_form(src, editor_state=EDITS))
    reel_id = db.query(models.Reel).filter_by(video_uid=r.json()["reel"]["video_uid"]).one().id
    run_jobs()
    job = media_jobs.latest_job_for(db, "reel", reel_id)
    reel = db.get(models.Reel, reel_id)
    assert job.status == "failed" and job.error.startswith("Rendering failed: FFmpeg failed")
    assert reel.upload_status == "FAILED" and _path(job.source_url).is_file()  # retry possible
    monkeypatch.undo()
    monkeypatch.setattr(media_service, "STATIC_ROOT", media_root)
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "0")
    assert client.post(f"/api/media/jobs/{job.upload_id}/retry").status_code in (200, 202)
    run_jobs()
    db.expire_all()
    assert db.get(models.Reel, reel_id).upload_status == "PUBLISHED"


def test_publish_render_failure_is_reported(client, make_user, media_root, src, db, monkeypatch):
    client.login(make_user("fail_publish"))
    uid = client.post("/api/reels/initiate", data={"title": "x"}).json()["reel_uid"]
    client.put(f"/api/reels/{uid}/upload", files={"file": ("c.mp4", io.BytesIO(src["portrait.mp4"]), "video/mp4")})
    client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": {"trim": {"start": 0, "end": 2}}})
    client.post(f"/api/reels/{uid}/complete")
    _broken_ffmpeg(monkeypatch)
    r = client.post(f"/api/reels/{uid}/publish")
    assert r.status_code == 422 and "FFmpeg failed" in r.json()["message"]
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert row.upload_status == "FAILED"
    assert db.query(models.MediaProcessingJob).filter_by(target_id=row.id, kind="render", status="failed").count() == 1


def test_edit_render_failure_keeps_published_file(client, make_user, media_root, src, library_track, db, monkeypatch):
    me = make_user("fail_edit")
    track = library_track()
    client.login(me)
    reel = client.post("/api/reels", **_reel_form(src)).json()
    _broken_ffmpeg(monkeypatch)
    r = client.put(f"/api/reels/uid/{reel['video_uid']}/audio", json={"audio_source": "library", "audio_id": track.id})
    assert r.status_code == 422 and r.json()["message"].startswith("Saved, but the video could not be rendered")
    row = db.query(models.Reel).filter_by(video_uid=reel["video_uid"]).one()
    assert row.video_url == reel["video_url"] and row.upload_status == "PUBLISHED" and row.audio_id == track.id


def test_missing_audio_file_fails_clearly(client, make_user, media_root, src, library_track):
    me = make_user("missing_audio")
    track = library_track()
    _path(track.audio_url).unlink()
    client.login(me)
    r = client.post("/api/reels", **_reel_form(src, audio_id=str(track.id)))
    assert r.status_code == 422 and "audio file is missing" in r.json()["message"]


# ---------------------------------------------------------------- stickers, timed text, volume

def _pixel(url: str, at: float, fx: float, fy: float) -> tuple:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB")
    return img.getpixel((int(img.width * fx), int(img.height * fy)))


def _has_colour(url: str, at: float, fx: float, fy: float, test, radius: float = 0.08) -> bool:
    """Any pixel matching `test` in a box around (fx, fy)."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB")
    x0, x1 = int(img.width * (fx - radius)), int(img.width * (fx + radius))
    y0, y1 = int(img.height * (fy - radius)), int(img.height * (fy + radius))
    return any(test(*img.getpixel((x, y))) for x in range(x0, x1, 2) for y in range(y0, y1, 2))


@pytest.fixture()
def black_clip(tmp_path_factory):
    d = tmp_path_factory.mktemp("black")
    _ff("-f", "lavfi", "-i", "color=black:size=320x568:rate=25", "-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}",
        "-t", "4", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest",
        str(d / "black.mp4"))
    return (d / "black.mp4").read_bytes()


def _sticker(db, media_root, owner, *, colour=(0, 0, 255, 255), visibility="private", approval="pending"):
    (media_root / "stickers").mkdir(exist_ok=True)
    name = f"st_{__import__('uuid').uuid4().hex}.png"
    Image.new("RGBA", (64, 64), colour).save(media_root / "stickers" / name)
    row = models.Sticker(owner_id=owner.id, name="blue", sticker_url=f"/static/stickers/{name}",
                         mime_type="image/png", visibility=visibility, approval_status=approval)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_emoji_and_library_stickers_and_timed_text_are_drawn(client, make_user, media_root, black_clip, db):
    me, other = make_user("st_me"), make_user("st_other")
    mine = _sticker(db, media_root, me)
    theirs_private = _sticker(db, media_root, other, colour=(0, 255, 0, 255))
    client.login(me)
    state = {"stickers": [{"id": "s1", "kind": "emoji", "value": "🔥", "x": 0.25, "y": 0.25, "size": 0.3},
                          {"id": "s2", "kind": "sticker", "sticker_id": mine.id, "x": 0.75, "y": 0.75, "size": 0.25},
                          {"id": "s3", "kind": "sticker", "sticker_id": theirs_private.id, "x": 0.25, "y": 0.75}],
             "texts": [{"text": "Later", "x": 0.5, "y": 0.5, "color": "#ffffff", "background": "#ff0000",
                        "start": 2, "end": 4}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "Stickers", "editor_state": __import__("json").dumps(state)})
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    assert _has_colour(url, 1, 0.25, 0.25, lambda r, g, b: r > 200 and 80 < g and b < 120)  # the fire emoji
    assert _pixel(url, 1, 0.75, 0.75)[2] > 200                             # your library sticker (blue)
    assert max(_pixel(url, 1, 0.25, 0.75)) < 40                            # someone else's private one: not drawn
    assert max(_pixel(url, 1, 0.5, 0.5)) < 40 and _pixel(url, 3, 0.5, 0.5)[0] > 150  # text from 2 s on
    job = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id, kind="render").one()
    assert "2 sticker(s)" in job.result["applied"]
    assert any("not found or not available" in s for s in job.result["skipped"])


def test_audio_volume_and_original_volume_change_the_mix(client, make_user, media_root, src, library_track):
    me = make_user("vol_me")
    track = library_track()
    client.login(me)

    def render(volumes):
        r = client.post("/api/reels", **_reel_form(src, audio_id=str(track.id),
                                                   editor_state=__import__("json").dumps({"audio": volumes})))
        assert r.status_code == 201, r.text
        url = r.json()["video_url"]
        return _tone_power(url, ORIGINAL_HZ), _tone_power(url, TRACK_HZ)

    orig_full, track_full = render({"volume": 1, "original_volume": 1})
    orig_low, track_low = render({"volume": 0.25, "original_volume": 0.5})
    assert track_low / track_full == pytest.approx(0.25 ** 2, rel=0.35)   # power ~ volume squared
    assert orig_low / orig_full == pytest.approx(0.5 ** 2, rel=0.35)
    assert render({"mute_original": True})[0] < orig_full * 0.001


# ---------------------------------------------------------------- reel drafts

def test_draft_keeps_edits_and_audio_and_renders_on_publish(client, make_user, media_root, src, library_track, db):
    me = make_user("draft_me")
    track = library_track()
    client.login(me)
    r = client.post("/api/videos/drafts/upload", files={"file": ("d.mp4", io.BytesIO(src["portrait.mp4"]), "video/mp4")},
                    data={"title": "Draft", "editor_state": '{"trim": {"start": 1, "end": 5}}', "filter_id": "bw",
                          "playback_speed": "2", "audio_id": str(track.id), "audio_start_seconds": "1.5"})
    assert r.status_code == 201, r.text
    draft = r.json()
    assert draft["audio_id"] == track.id and draft["audio_start_seconds"] == 1.5
    assert draft["editor_state"] == {"trim": {"start": 1, "end": 5}, "filter_id": "bw", "playback_speed": 2}
    # editing the draft keeps the sound unless it's changed
    r = client.put(f"/api/videos/drafts/{draft['id']}", json={"editor_state": {"trim": {"start": 0, "end": 4},
                                                                              "filter_id": "bw", "playback_speed": 2}})
    assert r.json()["audio_id"] == track.id and r.json()["audio_start_seconds"] == 1.5
    listed = client.get("/api/videos/drafts").json()
    assert listed[0]["audio_id"] == track.id
    raw_file = draft["video_url"]

    r = client.post(f"/api/videos/drafts/{draft['id']}/publish")
    assert r.status_code == 201, r.text
    reel = r.json()["reel"]
    assert reel["audio"]["id"] == track.id and reel["audio_source"] == "library"
    assert reel["video_url"] != raw_file and Path(reel["video_url"]).name.startswith("r_")
    assert _probe(reel["video_url"])["duration"] == pytest.approx(2.0, abs=0.3)   # 4 s at 2x
    assert _audible(reel["video_url"]) == {ORIGINAL_HZ, TRACK_HZ} and _is_grey(reel["video_url"])
    row = db.query(models.Reel).filter_by(video_uid=reel["video_uid"]).one()
    assert row.audio_start_seconds == 1.5 and row.editor_state["trim"] == {"start": 0, "end": 4}


@pytest.mark.parametrize("data,status", [
    ({"audio_start_seconds": "1"}, 400),                  # offset without a sound
    ({"audio_id": "999999"}, 404),
    ({"playback_speed": "7"}, 400),
])
def test_draft_audio_validation(client, make_user, media_root, src, data, status):
    client.login(make_user("draft_bad"))
    r = client.post("/api/videos/drafts/upload", files={"file": ("d.mp4", io.BytesIO(src["portrait.mp4"]), "video/mp4")},
                    data={"title": "x", **data})
    assert r.status_code == status


def test_draft_publish_render_failure_keeps_the_draft(client, make_user, media_root, src, db, monkeypatch):
    client.login(make_user("draft_fail"))
    draft = client.post("/api/videos/drafts/upload", files={"file": ("d.mp4", io.BytesIO(src["portrait.mp4"]), "video/mp4")},
                        data={"title": "x", "editor_state": '{"trim": {"start": 0, "end": 2}}'}).json()
    _broken_ffmpeg(monkeypatch)
    r = client.post(f"/api/videos/drafts/{draft['id']}/publish")
    assert r.status_code == 422 and "FFmpeg failed" in r.json()["message"]
    assert db.get(models.ReelDraft, draft["id"]) is not None and db.query(models.Reel).count() == 0


# ---------------------------------------------------------------- other edit paths

def test_reel_metadata_route_rerenders(client, make_user, media_root, src, db):
    client.login(make_user("meta_me"))
    reel = client.post("/api/reels", **_reel_form(src)).json()
    r = client.put(f"/api/videos/uid/{reel['video_uid']}/metadata", json={"editor_state": {"trim": {"start": 0, "end": 2.5}}})
    assert r.status_code == 200
    assert _probe(r.json()["video_url"])["duration"] == pytest.approx(2.5, abs=0.3)
    r = client.put(f"/api/videos/uid/{reel['video_uid']}/metadata", json={"editor_state": {"trim": {"start": 0, "end": 1.5}}})
    assert _probe(r.json()["video_url"])["duration"] == pytest.approx(1.5, abs=0.3)


def test_edits_always_start_from_the_original_even_after_a_failed_render(client, make_user, media_root, src, db, monkeypatch):
    client.login(make_user("orig_me"))
    vid = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                      data={"title": "LV", "playback_speed": "2"}).json()
    assert vid["duration_seconds"] == pytest.approx(3.0, abs=0.3)             # 6 s at 2x
    real = vr.build_plan
    _broken_ffmpeg(monkeypatch)
    assert client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"title": "x", "playback_speed": 1.5}).status_code == 422
    monkeypatch.setattr(vr, "build_plan", real)
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"playback_speed": 1.0,
                                                                   "editor_state": {"trim": {"start": 0, "end": 4}}})
    assert r.status_code == 200
    assert r.json()["duration_seconds"] == pytest.approx(4.0, abs=0.3)       # from the 6 s original, not the 3 s render


def test_replacing_long_video_media_reapplies_saved_edits(client, make_user, media_root, src, library_track, db, tmp_path):
    me = make_user("replace_me")
    track = library_track()
    client.login(me)
    vid = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                      data={"title": "LV", "editor_state": '{"trim": {"start": 0, "end": 3}}', "audio_id": str(track.id)}).json()
    first_original = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Video.id).filter_by(video_uid=vid["video_uid"]).scalar(), kind="render").one().source_url
    _ff("-f", "lavfi", "-i", "testsrc=size=480x270:rate=25", "-t", "5", "-pix_fmt", "yuv420p", "-c:v", "libx264",
        "-preset", "ultrafast", "-an", str(tmp_path / "new.mp4"))
    r = client.put(f"/api/videos/uid/{vid['video_uid']}/media", files={"file": ("n.mp4", (tmp_path / "new.mp4").read_bytes(), "video/mp4")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["width"], body["height"]) == (480, 270) and body["duration_seconds"] == pytest.approx(3.0, abs=0.3)
    assert _audible(body["video_url"]) == {TRACK_HZ}                            # new silent clip + the saved sound
    assert not _path(first_original).exists()                                   # old original cleaned up
    # the next edit renders from the replacement, not the first upload
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"editor_state": {"trim": {"start": 0, "end": 4}}})
    assert r.json()["duration_seconds"] == pytest.approx(4.0, abs=0.3) and r.json()["width"] == 480


def test_voice_used_by_a_draft_cannot_be_deleted(client, make_user, media_root, src, library_track):
    me = make_user("draft_voice")
    voice = library_track("voice", owner=me)
    client.login(me)
    draft = client.post("/api/videos/drafts/upload", files={"file": ("d.mp4", io.BytesIO(src["portrait.mp4"]), "video/mp4")},
                        data={"title": "x", "audio_id": str(voice.id)}).json()
    assert client.delete(f"/api/audio/{voice.id}").status_code == 409
    client.put(f"/api/videos/drafts/{draft['id']}", json={"audio_id": None})
    assert client.get("/api/videos/drafts").json()[0]["audio_id"] is None
    assert client.delete(f"/api/audio/{voice.id}").status_code == 200



# ---------------------------------------------------------------- playback speed sent inside effects (staging report)

def test_playback_speed_inside_effects_is_applied(client, make_user, media_root, src, db):
    client.login(make_user("fx_speed"))
    state = {"trim": {"start": 0, "end": 4}, "effects": {"playback_speed": 2, "vignette": True}}
    r = client.post("/api/reels", **_reel_form(src, editor_state=__import__("json").dumps(state)))
    assert r.status_code == 201, r.text
    job = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id, kind="render").one()
    assert "speed x2" in job.result["applied"] and "effect vignette" in job.result["applied"]
    assert not any("playback_speed" in s for s in job.result["skipped"])     # the staging warning is gone
    info = _probe(r.json()["video_url"])
    assert info["duration"] == pytest.approx(2.0, abs=0.25)                     # 4 s at 2x
    assert _audible(r.json()["video_url"]) == {ORIGINAL_HZ}                    # original audio kept, re-timed


@pytest.mark.parametrize("speed,expected", [(0.5, 8.0), (1.5, 4.0 / 1.5), (4, 1.0)])
def test_effects_speed_range_and_duration_metadata(client, make_user, media_root, src, speed, expected):
    client.login(make_user(f"fx_range_{str(speed).replace('.', '_')}"))
    vid = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                      data={"title": "LV", "editor_state": __import__("json").dumps(
                          {"trim": {"start": 0, "end": 4}, "effects": {"playback_speed": speed}})})
    assert vid.status_code == 201, vid.text
    body = vid.json()
    assert _probe(body["video_url"])["duration"] == pytest.approx(expected, abs=0.3)
    assert body["duration_seconds"] == pytest.approx(_probe(body["video_url"])["duration"], abs=0.05)  # metadata = file


def test_out_of_range_speed_and_unknown_keys_are_reported(client, make_user, media_root, src, db):
    client.login(make_user("fx_bad"))
    state = {"effects": {"playback_speed": 9}, "trim": {"start": 0, "end": 3}, "stickerz": [], "voiceover": {"x": 1}}
    r = client.post("/api/reels", **_reel_form(src, editor_state=__import__("json").dumps(state)))
    job = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id, kind="render").one()
    assert any("effects.playback_speed: 9 is outside" in s for s in job.result["skipped"])
    assert job.result["ignored"] == ["stickerz", "voiceover"]
    assert _probe(r.json()["video_url"])["duration"] == pytest.approx(3.0, abs=0.3)  # trim still applied
    api = client.get(f"/api/media/jobs/{job.upload_id}").json()
    assert api["render"]["ignored"] == ["stickerz", "voiceover"]


def test_effects_mute_removes_original_audio_but_keeps_music(client, make_user, media_root, src, library_track):
    track = library_track()
    client.login(make_user("fx_mute"))
    r = client.post("/api/reels", **_reel_form(src, audio_id=str(track.id), editor_state=__import__("json").dumps(
        {"effects": {"playback_speed": 2, "mute": True}})))
    assert r.status_code == 201
    assert _audible(r.json()["video_url"]) == {TRACK_HZ}
    assert _probe(r.json()["video_url"])["duration"] == pytest.approx(3.0, abs=0.3)


# ---------------------------------------------------------------- emoji font

def test_emoji_font_check_and_clear_skip_when_missing(client, make_user, media_root, black_clip, db, monkeypatch, tmp_path):
    env = vr.environment_report()
    # whichever colour font this machine has (seguiemj.ttf on Windows, NotoColorEmoji.ttf on Linux);
    # emoji_font_ok means a test emoji was actually drawn in colour, not just that a file exists
    assert env["emoji_font"] is not None and env["emoji_font_ok"] is True, env["problems"]
    missing = str(tmp_path / "missing.ttf")
    monkeypatch.setenv("RENDER_EMOJI_FONT", missing)
    monkeypatch.setattr(vr, "emoji_font_candidates", lambda: ())
    report = vr.environment_report()
    assert report["emoji_font"] is None and any(f"{missing} does not exist" in p for p in report["problems"])
    client.login(make_user("emoji_missing"))
    state = {"stickers": [{"kind": "emoji", "value": "🔥", "x": 0.5, "y": 0.5}], "trim": {"start": 0, "end": 2}}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    job = db.query(models.MediaProcessingJob).filter_by(target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id, kind="render").one()
    assert "stickers[0]: no emoji font on the server (set RENDER_EMOJI_FONT)" in job.result["skipped"]
    assert r.json()["editor_state"]["stickers"][0]["value"] == "🔥"        # the sticker itself is kept for re-render


def test_emoji_sticker_position_size_and_rotation(client, make_user, media_root, black_clip):
    client.login(make_user("emoji_pos"))
    state = {"stickers": [{"kind": "emoji", "value": "😀", "x": 0.7, "y": 0.3, "size": 0.4, "rotation": 45}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    url = r.json()["video_url"]
    yellow = lambda r_, g, b: r_ > 180 and g > 140 and b < 100  # noqa: E731
    assert _has_colour(url, 1, 0.7, 0.3, yellow)
    assert not _has_colour(url, 1, 0.25, 0.75, yellow)                          # nowhere else


# ---------------------------------------------------------------- voice-over, end to end on a published video

def _rms(url: str, start: float, end: float) -> float:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-to", str(end), "-i", str(_path(url)),
                          "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"], capture_output=True)
    a = array("h"); a.frombytes(out.stdout[: len(out.stdout) // 2 * 2])
    return math.sqrt(sum(x * x for x in a) / max(1, len(a)))


def test_voice_over_full_workflow_on_a_published_video(client, make_user, media_root, src, tmp_path, db):
    me = make_user("vo_flow")
    client.login(me)
    # voice-over that is silent for 1 s, then speaks (to check synchronisation)
    _ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-f", "lavfi", "-i", f"sine=frequency={TRACK_HZ}",
        "-filter_complex", "[0:a]atrim=0:1[s];[1:a]atrim=0:9[t];[s][t]concat=n=2:v=0:a=1", "-c:a", "aac",
        str(tmp_path / "vo.m4a"))
    vid = client.post("/api/videos", files={"file": ("v.mp4", io.BytesIO(src["landscape.mp4"]), "video/mp4")},
                      data={"title": "VO"}).json()
    voice = client.post("/api/audio/voice", files={"file": ("vo.m4a", (tmp_path / "vo.m4a").read_bytes(), "audio/mp4")},
                        data={"title": "My voice-over"})
    assert voice.status_code == 201 and voice.json()["audio_source"] == "voice"
    voice = voice.json()
    assert db.get(models.Audio, voice["id"]).duration_seconds == 10                  # metadata saved

    r = client.put(f"/api/videos/uid/{vid['video_uid']}/audio",
                   json={"audio_source": "voice", "audio_id": voice["id"], "audio_start_seconds": 0})
    assert r.status_code == 200 and r.json()["render"]["render"] == "completed"
    url = r.json()["render"]["video_url"]
    info = _probe(url)
    assert info["has_audio"] and info["duration"] == pytest.approx(6.0, abs=0.3)
    assert _audible(url) == {ORIGINAL_HZ, TRACK_HZ}
    # synchronisation: voice silent in the first second, present after it
    assert _tone_power_window(url, 0.1, 0.9, TRACK_HZ) < 0.02 * _tone_power_window(url, 1.5, 2.5, TRACK_HZ)
    # the published URL is the latest render and the detail endpoint agrees
    assert client.get(f"/api/videos/uid/{vid['video_uid']}").json()["video_url"] == url

    # trim + speed together with the voice-over: picture/original re-timed, voice keeps its pitch
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}",
                     json={"editor_state": {"trim": {"start": 0, "end": 4}, "effects": {"playback_speed": 2},
                                            "audio": {"volume": 0.5}}})
    assert r.status_code == 200
    url2 = r.json()["video_url"]
    assert url2 != url and not _path(url).exists()                                  # old render removed
    assert _probe(url2)["duration"] == pytest.approx(2.0, abs=0.25)
    assert _audible(url2) == {ORIGINAL_HZ, TRACK_HZ}                               # voice NOT lost after an edit
    assert r.json()["duration_seconds"] == pytest.approx(_probe(url2)["duration"], abs=0.05)

    # a non-render update (title) keeps the rendered file and its audio
    r = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"title": "Renamed"})
    assert r.json()["video_url"] == url2 and _audible(url2) == {ORIGINAL_HZ, TRACK_HZ}
    # the voice volume setting is applied (0.5 -> about a quarter of the power)
    half_volume_power = _tone_power(url2, TRACK_HZ)
    r_full = client.patch(f"/api/videos/uid/{vid['video_uid']}", json={"editor_state": {"trim": {"start": 0, "end": 4},
                                                                        "effects": {"playback_speed": 2}}}).json()
    assert not _path(url2).exists()                                             # superseded render cleaned up
    ratio = half_volume_power / _tone_power(r_full["video_url"], TRACK_HZ)
    assert ratio == pytest.approx(0.25, rel=0.35)


def _tone_power_window(url: str, start: float, end: float, hz: int) -> float:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-to", str(end), "-i", str(_path(url)),
                          "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"], capture_output=True)
    samples = array("h"); samples.frombytes(out.stdout[: len(out.stdout) // 2 * 2])
    coeff = 2 * math.cos(2 * math.pi * hz / 8000); s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coeff * s1 - s2, s1
    return (s1 * s1 + s2 * s2 - coeff * s1 * s2) / max(1, len(samples)) ** 2


# ---------------------------------------------------------------- filtergraph paths (Windows + Linux)

@pytest.mark.parametrize("path, windows, expected", [
    # Windows: separators become "/", the drive colon is escaped for both unescaping levels
    (r"C:\Users\JOHN~1\AppData\Local\Temp\render_ab\text0.txt", True,
     r"C\\:/Users/JOHN~1/AppData/Local/Temp/render_ab/text0.txt"),
    (r"C:\Users\O'Neil Smith\Temp\font.ttf", True, r"C\\:/Users/O\\\'Neil Smith/Temp/font.ttf"),
    (r"D:/media/render_x/sticker0.png", True, r"D\\:/media/render_x/sticker0.png"),
    (r"\\fileserver\share\render\text0.txt", True, r"//fileserver/share/render/text0.txt"),
    # Linux: unchanged when plain, graph specials and colons escaped otherwise
    ("/tmp/render_ab/text0.txt", False, "/tmp/render_ab/text0.txt"),
    ("/tmp/a,b[1];c:d/t.txt", False, r"/tmp/a\,b\[1\]\;c\\:d/t.txt"),
    ("/tmp/back\\slash/t.txt", False, r"/tmp/back\\\\slash/t.txt"),
])
def test_escape_path_windows_and_linux(path, windows, expected):
    assert vr._escape_path(path, windows=windows) == expected


@pytest.mark.parametrize("path, windows", [
    ("text0.txt", True), (r"C:relative\text0.txt", True), ("/tmp/x.txt", True),
    ("rel/text0.txt", False), (r"C:\Temp\x.txt", False),
    ("/tmp/line\nbreak.txt", False), ("C:\\Temp\\nul\x00.txt", True), ("", False),
])
def test_escape_path_still_rejects_unusable_paths(path, windows):
    with pytest.raises(vr.RenderError):
        vr._escape_path(path, windows=windows)
    with pytest.raises(vr.RenderError):
        vr._input_path(path, windows=windows)


def test_input_paths_are_validated_but_not_escaped():
    assert vr._input_path(r"C:\Users\A B\Temp\sticker0.png", windows=True) == r"C:\Users\A B\Temp\sticker0.png"
    assert vr._input_path("/tmp/a,b:c/sticker0.png", windows=False) == "/tmp/a,b:c/sticker0.png"


def _awkward_temp_dir(tmp_path: Path) -> Path:
    # characters FFmpeg's filtergraph treats specially; ":" can't be in a Windows folder name,
    # there the drive letter's colon is already in every path
    name = "we ird [dir], it's; ok" + ("" if __import__("os").name == "nt" else " a:b")
    d = tmp_path / name
    d.mkdir()
    return d


def test_text_and_stickers_render_from_a_temp_dir_with_special_characters(
        client, make_user, media_root, black_clip, tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(_awkward_temp_dir(tmp_path)))
    red = tmp_path / "red.png"
    Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(red)
    client.login(make_user("awkward_dir"))
    state = {"texts": [{"text": "HELLO", "x": 0.5, "y": 0.2, "size": 0.12, "color": "#00ff00"}],
             "stickers": [{"kind": "image", "url": _store(media_root, red.read_bytes(), "stickers", "red.png"),
                           "x": 0.5, "y": 0.75, "size": 0.3}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    assert _has_colour(url, 1, 0.5, 0.2, lambda r_, g, b: g > 180 and r_ < 100 and b < 100)   # green text
    assert _has_colour(url, 1, 0.5, 0.75, lambda r_, g, b: r_ > 180 and g < 80 and b < 80)    # red sticker


def test_build_plan_escapes_text_and_font_paths(db, make_user, media_root, src, tmp_path):
    work = _awkward_temp_dir(tmp_path)
    url = _store(media_root, src["portrait.mp4"], "reels", "p.mp4")
    row = models.Reel(user_id=make_user("plan_paths").id, video_url=url,
                      editor_state={"texts": [{"text": "Hi"}]})
    settings = vr.collect_settings(db, "reel", row)
    if vr.find_font() is None:
        pytest.skip("no text font on this machine")
    plan = vr.build_plan(settings, _path(url), tmp_path / "out.mp4", work)
    graph = plan.command[plan.command.index("-filter_complex") + 1]
    assert f"textfile={vr._escape_path(str(work / 'text0.txt'))}:" in graph
    font = next(work.glob("font.*"))
    assert f"fontfile={vr._escape_path(str(font))}:" in graph


# ---------------------------------------------------------------- colour emoji fonts (Segoe UI Emoji style COLR + Noto)

def _colr_emoji_font(path: Path) -> Path:
    """A small COLR/CPAL colour font, the same table format as Windows' Segoe UI
    Emoji (seguiemj.ttf): 😀 = yellow face + dark eyes, 🔥 = orange flame."""
    fb_mod = pytest.importorskip("fontTools.fontBuilder")
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.ttLib.tables import otTables  # noqa: F401  (registers COLR/CPAL builders)
    from fontTools.colorLib.builder import buildCOLR, buildCPAL

    def rect(x0, y0, x1, y1):
        pen = TTGlyphPen(None)
        pen.moveTo((x0, y0)); pen.lineTo((x0, y1)); pen.lineTo((x1, y1)); pen.lineTo((x1, y0)); pen.closePath()
        return pen.glyph()

    def eyes():
        pen = TTGlyphPen(None)
        for x0 in (300, 600):
            pen.moveTo((x0, 550)); pen.lineTo((x0, 750)); pen.lineTo((x0 + 100, 750)); pen.lineTo((x0 + 100, 550))
            pen.closePath()
        return pen.glyph()

    order = [".notdef", "grin", "face", "eyes", "fire", "flame"]
    fb = fb_mod.FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap({0x1F600: "grin", 0x1F525: "fire"})
    fb.setupGlyf({".notdef": rect(0, 0, 10, 10), "grin": rect(0, 0, 10, 10), "face": rect(50, 0, 950, 900),
                  "eyes": eyes(), "fire": rect(0, 0, 10, 10), "flame": rect(150, 0, 850, 900)})
    fb.setupHorizontalMetrics({g: (1000, 0) for g in order})
    fb.setupHorizontalHeader(ascent=900, descent=-100)
    fb.setupNameTable({"familyName": "Test Colour Emoji", "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=900, sTypoDescender=-100, usWinAscent=900, usWinDescent=100)
    fb.setupPost()
    fb.font["CPAL"] = buildCPAL([[(1.0, 0.8, 0.1, 1.0), (0.25, 0.15, 0.05, 1.0), (1.0, 0.45, 0.0, 1.0)]])
    fb.font["COLR"] = buildCOLR({"grin": [("face", 0), ("eyes", 1)], "fire": [("flame", 2)]}, version=0)
    fb.save(str(path))
    return path


def test_seguiemj_in_the_windows_fonts_folder_is_found_and_draws_colour(monkeypatch, tmp_path):
    fonts = tmp_path / "Windows" / "Fonts"
    fonts.mkdir(parents=True)
    _colr_emoji_font(fonts / "seguiemj.ttf")
    monkeypatch.delenv("RENDER_EMOJI_FONT", raising=False)
    monkeypatch.setattr(vr, "EMOJI_FONT_CANDIDATES", ())
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("WINDIR", str(tmp_path / "Windows"))
    assert vr.find_emoji_font() == str(fonts / "seguiemj.ttf")
    report = vr.environment_report()
    assert report["emoji_font_ok"] is True, report["problems"]


def test_colr_emoji_font_renders_in_colour_into_the_video(client, make_user, media_root, black_clip, monkeypatch, tmp_path):
    monkeypatch.setenv("RENDER_EMOJI_FONT", str(_colr_emoji_font(tmp_path / "seguiemj.ttf")))
    client.login(make_user("colr_emoji"))
    state = {"stickers": [{"kind": "emoji", "value": "😀", "x": 0.3, "y": 0.6, "size": 0.4}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    yellow = lambda r_, g, b: r_ > 180 and g > 140 and b < 100  # noqa: E731
    assert _has_colour(url, 1, 0.3, 0.6, yellow)
    assert not _has_colour(url, 1, 0.75, 0.2, yellow)


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows only: the real Segoe UI Emoji font")
def test_real_segoe_ui_emoji_on_windows(monkeypatch):
    monkeypatch.delenv("RENDER_EMOJI_FONT", raising=False)
    font = vr.find_emoji_font()
    assert font is not None and Path(font).name.lower() == "seguiemj.ttf"
    out = Path(__import__("tempfile").mkdtemp()) / "e.png"
    assert vr._sticker_png({"kind": "emoji", "value": "😀"}, 128, out, [], "emoji")
    with Image.open(out) as img:
        pixels = [p for p in img.convert("RGBA").getdata() if p[3] > 200]
    assert any(r_ > 180 and g > 140 and b < 100 for r_, g, b, _ in pixels)   # a yellow face, not a black outline


# ---------------------------------------------------------------- text background box (any font)

def _text_fonts():
    found = [c for c in vr.font_candidates() if Path(c).is_file()]
    return found[:4] or [None]


@pytest.mark.parametrize("font", _text_fonts(), ids=lambda f: Path(f).name if f else "no-font")
def test_text_background_box_is_solid_and_timed(client, make_user, media_root, black_clip, monkeypatch, font):
    if font is None:
        pytest.skip("no text font on this machine")
    monkeypatch.setenv("RENDER_FONT_FILE", font)
    client.login(make_user("text_box"))
    state = {"texts": [{"text": "Later", "x": 0.5, "y": 0.5, "color": "#ffffff", "background": "#ff0000",
                        "start": 2, "end": 4}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", "3", "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB")
    cx, cy = img.width // 2, img.height // 2
    centre_row = [img.getpixel((x, cy)) for x in range(cx - 20, cx + 21)]
    # every pixel across the text is the red box or the white glyphs, never a dark outline
    assert min(p[0] for p in centre_row) > 150, centre_row
    assert any(p[1] < 80 for p in centre_row) and any(p[1] > 200 for p in centre_row)   # red box + white text
    assert max(_pixel(url, 1, 0.5, 0.5)) < 40                                            # not shown before 2 s


def test_text_background_opacity_is_applied(client, make_user, media_root, black_clip, db):
    client.login(make_user("text_box_half"))
    state = {"texts": [{"text": "__", "x": 0.5, "y": 0.5, "background": "#ff0000", "background_opacity": 0.5}]}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "x", "editor_state": __import__("json").dumps(state)})
    assert r.status_code == 201, r.text
    if vr.find_font() is None:
        pytest.skip("no text font on this machine")
    url = r.json()["video_url"]
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", "1", "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB")
    column = [img.getpixel((img.width // 2, y)) for y in range(img.height // 2 - 30, img.height // 2 + 31)]
    box = [p for p in column if p[1] < 30 and p[0] > 40]          # pure box pixels, not white glyph / its anti-aliasing
    assert len(box) >= 10, column
    reds = sorted(p[0] for p in box)
    assert reds[-1] < 170, reds                         # never full red: the opacity is applied everywhere
    assert 110 < reds[len(reds) // 2] < 145, reds       # typical box pixel = 50% of #ff0000 over black


# ---------------------------------------------------------------- Windows font folders

def test_windows_font_folder_from_systemroot_and_localappdata(monkeypatch, tmp_path):
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Win"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    dirs = vr._windows_font_dirs()
    assert tmp_path / "Win" / "Fonts" in dirs
    assert tmp_path / "Local" / "Microsoft" / "Windows" / "Fonts" in dirs
    assert str(tmp_path / "Win" / "Fonts" / "seguiemj.ttf") in vr.emoji_font_candidates()
    assert str(tmp_path / "Win" / "Fonts" / "arial.ttf") in vr.font_candidates()


def test_render_emoji_font_env_comes_first(monkeypatch, tmp_path):
    custom = _colr_emoji_font(tmp_path / "custom.ttf")
    monkeypatch.setenv("RENDER_EMOJI_FONT", str(custom))
    assert vr.find_emoji_font() == str(custom)


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows only: C:\\Windows\\Fonts fallback")
def test_windows_fonts_found_without_windir(monkeypatch):
    monkeypatch.delenv("RENDER_EMOJI_FONT", raising=False)
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.delenv("SystemRoot", raising=False)
    assert Path(vr.find_emoji_font()).resolve() == Path(r"C:\Windows\Fonts\seguiemj.ttf").resolve()
    report = vr.environment_report()
    assert report["emoji_font_ok"] is True, report["problems"]          # really draws colour, not just found


# ---------------------------------------------------------------- mobile editor payload (videos / overlays)
#
# Six steps: 1 trim, 2 fit + rotate, 3 zoom, 4 position, 5 filter, 6 text +
# stickers. The source is four solid quadrants, so where each colour ends up
# proves the geometry: red top-left, green top-right, blue bottom-left,
# white bottom-right. After 2 s all four change to grey (trim check).

import json as _json

RED, GREEN, BLUE, WHITE, GREY, BLACK = "red", "green", "blue", "white", "grey", "black"


@pytest.fixture(scope="module")
def quads(tmp_path_factory):
    d = tmp_path_factory.mktemp("quads")

    def make(name, w, h, *extra):
        hw, hh = w // 2, h // 2
        _ff("-f", "lavfi", "-i",
            f"color=0x808080:s={w}x{h}:r=30,"
            f"drawbox=0:0:{hw}:{hh}:0xE00000:fill:enable='lt(t,2)',drawbox={hw}:0:{hw}:{hh}:0x00B000:fill:enable='lt(t,2)',"
            f"drawbox=0:{hh}:{hw}:{hh}:0x0000E0:fill:enable='lt(t,2)',drawbox={hw}:{hh}:{hw}:{hh}:0xF0F0F0:fill:enable='lt(t,2)'",
            "-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}", "-t", "4", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
            "-crf", "10", "-c:a", "aac", "-shortest", str(d / name))
    make("p.mp4", 360, 640)
    make("l.mp4", 640, 360)
    _ff("-display_rotation", "-90", "-i", str(d / "l.mp4"), "-c", "copy", str(d / "phone.mp4"))   # portrait by rotation flag
    _ff("-i", str(d / "p.mp4"), "-vf", "hue=s=0", "-c:a", "copy", str(d / "grey.mp4"))
    return {p.name: p.read_bytes() for p in d.iterdir()}


def _name(rgb) -> str:
    r, g, b = rgb[:3]
    if max(rgb) < 30:
        return BLACK
    if min(rgb) > 200:
        return WHITE
    if max(rgb) - min(rgb) < 25:
        return GREY
    return {r: RED, g: GREEN, b: BLUE}[max(r, g, b)]


def _frame(url: str, at: float = 0.5):
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    return Image.open(io.BytesIO(out.stdout)).convert("RGB")


def _at(img, fx, fy) -> str:
    return _name(img.getpixel((min(img.width - 1, int(img.width * fx)), min(img.height - 1, int(img.height * fy)))))


KINDS = {"reel": ("/api/reels", "p.mp4", (1080, 1920)), "video": ("/api/videos", "l.mp4", (1920, 1080))}


def _publish(client, quads, kind, state, name=None, **data):
    url, default, _ = KINDS[kind]
    return client.post(url, files={"file": ("v.mp4", io.BytesIO(quads[name or default]), "video/mp4")},
                       data={"title": "E", "editor_state": _json.dumps(state), **data})


def _rendered(client, quads, kind, state, name=None, **data):
    r = _publish(client, quads, kind, state, name, **data)
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    info = _probe(url)
    assert (info["width"], info["height"]) == KINDS[kind][2]
    return url


CORNERS = [(0.1, 0.1), (0.9, 0.1), (0.1, 0.9), (0.9, 0.9)]


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step1_trim(client, make_user, media_root, quads, kind):
    client.login(make_user())
    url = _rendered(client, quads, kind, {"videos": [{"trimStart": 1.5, "trimEnd": 3, "originalDuration": 4, "zoom": 1}]})
    assert _probe(url)["duration"] == pytest.approx(1.5, abs=0.1)
    assert _at(_frame(url, 0.2), .1, .1) == RED and _at(_frame(url, 0.9), .1, .1) == GREY   # source 1.7 s, 2.4 s
    assert _audible(url) == {ORIGINAL_HZ}


@pytest.mark.parametrize("kind", ["reel", "video"])
@pytest.mark.parametrize("rotation,corners", [
    (90, [BLUE, RED, WHITE, GREEN]), (180, [WHITE, BLUE, GREEN, RED]), (270, [GREEN, WHITE, RED, BLUE]),
])
def test_mobile_step2_quarter_turns(client, make_user, media_root, quads, kind, rotation, corners):
    client.login(make_user())
    url = _rendered(client, quads, kind, {"videos": [{"rotation": rotation, "zoom": 1}]})
    img = _frame(url)
    assert [_at(img, *c) for c in CORNERS] == corners


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step2_rotation_plus_fractional_angle(client, make_user, media_root, quads, kind):
    """rotation + angle = 100.5°. Measured on the red / green border."""
    client.login(make_user())
    url = _rendered(client, quads, kind, {"videos": [{"rotation": 90, "angle": 10.5, "zoom": 0.6}]})
    img = _frame(url)
    W, H = img.size
    total = math.radians(100.5)
    # from the centre, "up" in the source points along (sin, -cos); red is on its left, green on its right
    d = 0.12 * min(W, H)
    up = (math.sin(total), -math.cos(total))
    side = (math.cos(total), math.sin(total))
    for sign, colour in ((-1, RED), (1, GREEN)):
        x, y = W / 2 + up[0] * d + sign * side[0] * d * .15, H / 2 + up[1] * d + sign * side[1] * d * .15
        assert _name(img.getpixel((round(x), round(y)))) == colour
    assert _at(img, .01, .01) == BLACK


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step3_zoom(client, make_user, media_root, quads, kind):
    client.login(make_user())
    full = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 1, "trimStart": 0.1, "trimEnd": 2}]}))
    assert [_at(full, x, y) for x, y in ((.005, .005), (.995, .005), (.005, .995), (.995, .995))] == [RED, GREEN, BLUE, WHITE]
    half = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 0.5}]}))
    assert [_at(half, *c) for c in ((.23, .5), (.27, .3), (.73, .7), (.77, .5), (.5, .23), (.5, .77))] == \
        [BLACK, RED, WHITE, BLACK, BLACK, BLACK]


def test_mobile_step3_zoom_1_fills_the_canvas_and_no_zoom_shows_the_whole_video(client, make_user, media_root, quads):
    """A landscape clip in a portrait reel (POST /api/videos takes horizontal files only)."""
    client.login(make_user())
    kind, other = "reel", "l.mp4"
    filled = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 1}]}, other))
    assert [_at(filled, *c) for c in CORNERS] == [RED, GREEN, BLUE, WHITE]
    whole = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": None, "trimStart": 0, "trimEnd": 2}]}, other))
    assert [_at(whole, *c) for c in CORNERS] == [BLACK] * 4 and _at(whole, .1, .45) == RED and _at(whole, .9, .55) == WHITE


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step4_pan_uses_panx_pany_and_ignores_zoomx_zoomy(client, make_user, media_root, quads, kind):
    client.login(make_user())
    img = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 2, "panX": 0.25, "panY": -0.1, "zoomX": 400, "zoomY": -900}]}))
    # the four-colour centre is now at (0.75, 0.4)
    assert [_at(img, *c) for c in ((.73, .38), (.77, .38), (.73, .42), (.77, .42))] == [RED, GREEN, BLUE, WHITE]


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step5_filter_id_2_colours_the_video_not_the_borders(client, make_user, media_root, quads, kind):
    client.login(make_user())
    plain = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 0.5, "trimStart": 2.2, "trimEnd": 3.5, "filter": "original"}]}))
    warm = _frame(_rendered(client, quads, kind, {"videos": [{"zoom": 0.5, "trimStart": 2.2, "trimEnd": 3.5, "filter": 2}]}))
    r, g, b = plain.getpixel((plain.width // 2, plain.height // 2))
    assert abs(r - b) < 6
    r, g, b = warm.getpixel((warm.width // 2, warm.height // 2))
    assert r - b > 12, (r, g, b)
    assert max(warm.getpixel((5, 5))) < 12


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_filter_named_twice_is_drawn_once(client, make_user, media_root, quads, kind):
    client.login(make_user())
    state = {"videos": [{"zoom": 1, "trimStart": 2.2, "trimEnd": 3.5, "filter": 2}]}
    once = _frame(_rendered(client, quads, kind, state)).getpixel((100, 100))
    twice = _frame(_rendered(client, quads, kind, {**state, "filter_id": 2, "filters": [{"name": "warm"}]}, filter_id="2")).getpixel((100, 100))
    assert all(abs(a - b) <= 2 for a, b in zip(once, twice))


def _overlay(kind="text", **kw):
    return {"id": "1", "kind": kind, "text": "■■■" if kind == "text" else "🔥", "x": .5, "y": .5, "scale": 1, "rotation": 0,
            "color": "#FFFF00", "font": "modernBold", "effect": "none", "bg": "solid", "align": "center", "start": 0, "end": None, **kw}


def _yellow(r, g, b):
    return r > 180 and g > 180 and b < 90


def _boxes(img, test):
    pts = [(x, y) for x in range(0, img.width, 4) for y in range(0, img.height, 4) if test(*img.getpixel((x, y)))]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys)) if pts else None


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_step6_layers_do_not_move_with_the_video(client, make_user, media_root, quads, kind):
    """Same text over an untouched and over a zoomed, rotated, panned, filtered video: same pixels covered."""
    client.login(make_user())
    layers = {"overlays": {"items": [_overlay(text="Hello world", y=.2, x=.4)]}}
    a = _boxes(_frame(_rendered(client, quads, kind, {"videos": [{"zoom": 1}], **layers})), _yellow)
    b = _boxes(_frame(_rendered(client, quads, kind, {"videos": [{"zoom": .7, "rotation": 90, "angle": 20.5, "panX": .1, "filter": 11}], **layers})), _yellow)
    assert a and b and all(abs(p - q) <= 8 for p, q in zip(a, b)), (a, b)
    W, H = KINDS[kind][2]
    assert (a[0] + a[2]) / 2 == pytest.approx(.4 * W, abs=12) and (a[1] + a[3]) / 2 == pytest.approx(.2 * H, abs=12)


def test_mobile_text_scale_rotation_opacity_and_colour(client, make_user, media_root, black_clip):
    client.login(make_user())

    def draw(**kw):
        r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                        data={"title": "T", "editor_state": _json.dumps({"videos": [{"zoom": 1}], "overlays": {"items": [_overlay(text="Hello world", **kw)]}})})
        assert r.status_code == 201, r.text
        return _frame(r.json()["video_url"])

    base = _boxes(draw(), _yellow)
    big = _boxes(draw(scale=1.5), _yellow)
    width = lambda box: box[2] - box[0]                                         # noqa: E731
    height = lambda box: box[3] - box[1]                                        # noqa: E731
    assert width(big) / width(base) == pytest.approx(1.5, rel=.12)
    turned = _boxes(draw(rotation=90), _yellow)
    assert height(turned) == pytest.approx(width(base), abs=16) and width(turned) == pytest.approx(height(base), abs=16)
    x, y = base[0] + 12, (base[1] + base[3]) // 2
    r, g, b = draw(opacity=.5).getpixel((x, y))
    assert 100 < r < 155 and 100 < g < 155 and b < 40
    r, g, b = draw(color="#00A0FF").getpixel((x, y))
    assert r < 60 and 130 < g < 190 and b > 200


def test_mobile_layer_timing_and_several_layers(client, make_user, media_root, black_clip):
    client.login(make_user())
    items = [_overlay(text="one", y=.2, start=0, end=1), _overlay(text="two", y=.5, start=2, end=None), _overlay("sticker", y=.8, scale=1.5, start=1, end=3)]
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")},
                    data={"title": "T", "editor_state": _json.dumps({"videos": [{"zoom": 1}], "meta": {"overlays": {"items": items}}})})
    url = r.json()["video_url"]
    fire = lambda r, g, b: r > 200 and g > 60 and b < 120                      # noqa: E731
    seen = [( _has_colour(url, t, .5, .2, _yellow), _has_colour(url, t, .5, .5, _yellow), _has_colour(url, t, .5, .8, fire)) for t in (.5, 1.5, 2.5, 3.5)]
    assert seen == [(True, False, False), (False, False, True), (False, True, True), (False, True, False)]


def test_mobile_image_sticker_from_the_library(client, make_user, media_root, black_clip, db):
    me = make_user()
    mine = _sticker(db, media_root, me)
    client.login(me)
    state = {"videos": [{"zoom": 1}], "overlays": {"items": [
        {"kind": "image", "sticker_id": mine.id, "x": .7, "y": .3, "scale": 1, "opacity": .5}, {"kind": "image", "sticker_id": 987654, "x": .2, "y": .2}]}}
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(black_clip), "video/mp4")}, data={"title": "T", "editor_state": _json.dumps(state)})
    assert r.status_code == 201, r.text
    assert 100 < _frame(r.json()["video_url"]).getpixel((int(1080 * .7), int(1920 * .3)))[2] < 155
    job = vr.last_render_job(db, "reel", db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id)
    assert any("987654" in s or "not found" in s for s in job.result["skipped"])


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_everything_together_with_audio_in_sync(client, make_user, media_root, quads, kind, db, library_track):
    client.login(make_user())
    state = {"videos": [{"trimStart": 0.5, "trimEnd": 3.5, "rotation": 180, "angle": 0, "zoom": 1.5, "panX": .1, "panY": .1, "filter": 2, "speed": 1.5}],
             "overlays": {"items": [_overlay(text="All", y=.1, start=1.5, end=None), _overlay("sticker", x=.2, y=.9)]}}
    url = _rendered(client, quads, kind, state)
    assert _probe(url)["duration"] == pytest.approx(2.0, abs=.12)
    streams = _json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "json", str(_path(url))],
                                         capture_output=True, text=True).stdout)["streams"]
    lengths = {s["codec_type"]: float(s["duration"]) for s in streams}
    assert abs(lengths["video"] - lengths["audio"]) < .1
    img = _frame(url, .4)                                    # source 0.5 + 0.6 s; centre now at (0.6, 0.6)
    assert [_at(img, *c) for c in ((.55, .55), (.65, .55), (.55, .65), (.65, .65))] == [WHITE, BLUE, GREEN, RED]
    assert not _has_colour(url, .8, .5, .1, _yellow) and _has_colour(url, 1.3, .5, .1, _yellow)   # editor 1.5 s = 1.0 s at x1.5


def test_mobile_phone_rotation_flag_is_not_applied_twice(client, make_user, media_root, quads):
    client.login(make_user())
    img = _frame(_rendered(client, quads, "reel", {"videos": [{"zoom": 1, "filter": "original", "trimStart": 0, "trimEnd": 1.5}]}, "phone.mp4"))
    assert [_at(img, *c) for c in CORNERS] == [BLUE, RED, WHITE, GREEN]          # the landscape file turned 90° clockwise, once


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_several_clips_each_keep_their_own_edits(client, make_user, media_root, quads, kind, db):
    client.login(make_user())
    url, name, size = KINDS[kind]
    state = {"videos": [{"trimStart": 0, "trimEnd": 1, "zoom": 1}, {"trimStart": .5, "trimEnd": 1.5, "rotation": 180, "zoom": 1, "filter": 11},
                        {"trimStart": 2.5, "trimEnd": 3.5, "zoom": .5}],
             "overlays": {"items": [_overlay(text="late", y=.3, start=2.2, end=None)]}}
    r = client.post(url, files=[("clips", (f"{i}.mp4", io.BytesIO(quads[name]), "video/mp4")) for i in range(3)],
                    data={"title": "M", "editor_state": _json.dumps(state)})
    assert r.status_code == 201, r.text
    out = r.json()["video_url"]
    assert _probe(out)["duration"] == pytest.approx(3, abs=.15) and _audible(out) == {ORIGINAL_HZ}
    first, second, third = _frame(out, .5), _frame(out, 1.5), _frame(out, 2.7)
    assert [_at(first, *c) for c in CORNERS] == [RED, GREEN, BLUE, WHITE]
    assert _at(second, .1, .1) == WHITE and _at(second, .9, .9) == GREY          # turned 180°, black and white
    assert _at(third, .1, .1) == BLACK and _at(third, .5, .6) == GREY
    assert not _has_colour(out, 1.8, .5, .3, _yellow) and _has_colour(out, 2.7, .5, .3, _yellow)
    # a later edit without the server's `clips` list still knows where each clip lies
    model = models.Reel if kind == "reel" else models.Video
    row = db.query(model).filter_by(video_uid=r.json()["video_uid"]).one()
    state["videos"][0]["rotation"] = 180
    e = client.put(f"/api/videos/uid/{row.video_uid}" + ("/metadata" if kind == "reel" else ""), json={"editor_state": state})
    assert e.status_code == 200, e.text
    db.expire_all()
    again = db.get(model, row.id).video_url
    assert _at(_frame(again, .5), .1, .1) == WHITE and _at(_frame(again, 1.5), .1, .1) == WHITE
    assert _probe(again)["duration"] == pytest.approx(3, abs=.15)


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_edits_survive_publishing_and_are_not_applied_twice(client, make_user, media_root, quads, kind, db):
    client.login(make_user())
    state = {"videos": [{"zoom": 2, "panX": .25, "panY": 0, "rotation": 90, "trimStart": 0, "trimEnd": 1.5}], "overlays": {"items": [_overlay(y=.2)]}}
    r = _publish(client, quads, kind, state)
    uid = r.json()["video_uid"]
    assert r.json()["editor_state"]["videos"] == state["videos"] and r.json()["editor_state"]["overlays"] == state["overlays"]
    model = models.Reel if kind == "reel" else models.Video
    row = db.query(model).filter_by(video_uid=uid).one()
    before = _frame(row.video_url)
    vr.refresh_after_edit(db, row)                     # same edits again: same picture, from the original
    db.commit()
    after = _frame(row.video_url)
    assert [_at(before, x, y) for x in (.2, .7, .8) for y in (.3, .7)] == [_at(after, x, y) for x in (.2, .7, .8) for y in (.3, .7)]


@pytest.mark.parametrize("bad,msg", [
    ({"trimStart": 3, "trimEnd": 1}, "trimEnd"), ({"zoom": 99}, "zoom"), ({"panX": "left"}, "panX"), ({"angle": "x"}, "angle"), ({"filter": 77}, "filter"),
])
@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_bad_values_are_400_and_create_nothing(client, make_user, media_root, quads, kind, db, bad, msg):
    client.login(make_user())
    r = _publish(client, quads, kind, {"videos": [bad]})
    assert r.status_code == 400 and msg.lower() in r.text.lower(), r.text
    assert db.query(models.Reel).count() == 0 and db.query(models.Video).count() == 0


def test_mobile_neutral_payload_and_client_rendered_file_are_not_reencoded(client, make_user, media_root, quads, db):
    client.login(make_user())
    r = _publish(client, quads, "reel", {"videos": [{"trimStart": 0, "trimEnd": 0, "zoom": 1, "rotation": 0, "angle": 0, "filter": "original"}], "overlays": {"items": []}})
    assert (_probe(r.json()["video_url"])["width"], db.query(models.MediaProcessingJob).filter_by(kind="render").count()) == (360, 0)
    r = _publish(client, quads, "reel", {"client_rendered": True, "videos": [{"rotation": 90}]})
    assert _probe(r.json()["video_url"])["width"] == 360


def test_mobile_voice_mutes_original_and_starts_late(client, make_user, media_root, quads, library_track):
    me = make_user()
    client.login(me)
    voice = library_track("voice", me)
    voice_state = {"videos": [{"zoom": 1}], "overlays": {"items": [], "voice": {"uri": "file:///phone/v.m4a", "start": 2, "duration": 2, "muteOriginal": True}}}
    url = _rendered(client, quads, "reel", voice_state, audio_id=str(voice.id))
    assert _audible(url) == {TRACK_HZ}
    assert _rms(url, .3, 1.7) < 50 < _rms(url, 2.3, 3.7)


MOBILE_180 = {"videos": [{"trimStart": 0, "trimEnd": 1.5, "rotation": 180, "zoom": 1}], "overlays": {"items": [_overlay(y=.3)]}}


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_edits_through_the_upload_lifecycle(client, make_user, media_root, quads, kind, db):
    """initiate -> upload -> editor-state -> complete -> publish"""
    client.login(make_user())
    kinds, name = f"{kind}s", KINDS[kind][1]
    init = client.post(f"/api/{kinds}/initiate", data={"title": "Lifecycle"}).json()
    uid = init["reel_uid" if kind == "reel" else "video_uid"]
    assert client.put(f"/api/{kinds}/{uid}/upload", files={"file": ("c.mp4", io.BytesIO(quads[name]), "video/mp4")}).status_code == 200
    base = f"/api/reels/{uid}" if kind == "reel" else f"/api/videos/uid/{uid}"
    assert client.put(f"{base}/editor-state", json={"editor_state": MOBILE_180}).status_code == 200
    assert client.post(f"/api/{kinds}/{uid}/complete").status_code == 200
    r = client.post(f"/api/{kinds}/{uid}/publish")
    assert r.status_code == 200, r.text
    db.expire_all()
    row = db.query(models.Reel if kind == "reel" else models.Video).one()
    img = _frame(row.video_url)
    assert img.size == KINDS[kind][2] and [_at(img, *c) for c in CORNERS] == [WHITE, BLUE, GREEN, RED]
    assert row.editor_state["overlays"] == MOBILE_180["overlays"] and row.editor_state["videos"] == MOBILE_180["videos"]


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_mobile_edits_through_an_async_upload(client, make_user, media_root, quads, kind, db, run_jobs):
    client.login(make_user())
    url, name, size = KINDS[kind]
    r = client.post(url, headers=ASYNC, files={"file": ("v.mp4", io.BytesIO(quads[name]), "video/mp4")},
                    data={"title": "A", "editor_state": _json.dumps(MOBILE_180)})
    assert r.status_code in (201, 202), r.text
    run_jobs()
    row = db.query(models.Reel if kind == "reel" else models.Video).one()
    img = _frame(row.video_url)
    assert row.upload_status == "PUBLISHED" and img.size == size and [_at(img, *c) for c in CORNERS] == [WHITE, BLUE, GREEN, RED]


def test_mobile_edits_through_a_reel_draft(client, make_user, media_root, quads):
    client.login(make_user())
    draft = client.post("/api/videos/drafts/upload", files={"file": ("d.mp4", io.BytesIO(quads["p.mp4"]), "video/mp4")},
                        data={"title": "Draft", "editor_state": _json.dumps(MOBILE_180)}).json()
    r = client.post(f"/api/videos/drafts/{draft['id']}/publish")
    assert r.status_code == 201, r.text
    img = _frame(r.json()["reel"]["video_url"])
    assert img.size == (1080, 1920) and [_at(img, *c) for c in CORNERS] == [WHITE, BLUE, GREEN, RED]

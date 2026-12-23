"""Editor filters (GET /api/filters, numeric filter_id) and the multi-clip
editor (POST /api/reels and POST /api/videos with `clips`).

Everything runs real FFmpeg; results are checked on the produced files:
frame colours (filters), duration and size (trim / join), and which audio is
audible in each clip's part of the result (Goertzel tone detector)."""
import io
import json
import math
import shutil
import subprocess
from array import array

import pytest
from PIL import Image

from app import models
from app.services import editor_filters
from app.services import video_render_service as vr
from test_video_render_pipeline import (  # noqa: F401  (fixtures)
    ASYNC, ORIGINAL_HZ, TRACK_HZ, _audible, _ff, _path, _probe, _store, _tone_power, media_root, run_jobs,
)

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                reason="FFmpeg/FFprobe required")


# ---------------------------------------------------------------- media

@pytest.fixture(scope="module")
def clipsrc(tmp_path_factory):
    d = tmp_path_factory.mktemp("clip_src")

    def make(name, video, seconds, audio=True):
        args = ["-f", "lavfi", "-i", f"{video}:rate=25"]
        if audio:
            args += ["-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}"]
        args += ["-t", str(seconds), "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast"]
        args += (["-c:a", "aac", "-shortest"] if audio else ["-an"])
        _ff(*args, str(d / name))

    make("a.mp4", "testsrc=size=320x568", 3)                # portrait, 440 Hz
    make("b.mp4", "testsrc=size=640x360", 3)                # landscape, 440 Hz (different size)
    make("c.mp4", "testsrc=size=320x568", 2, audio=False)   # no audio track
    make("gray.mp4", "color=c=gray:size=320x568", 2)        # neutral grey: warm/cool shift is measurable
    make("dull.mp4", "color=c=0x8a7a7a:size=320x568", 2)    # low saturation: neon raises it
    make("dull_land.mp4", "color=c=0x8a7a7a:size=640x360", 2)
    make("land1.mp4", "testsrc=size=640x360", 2)
    make("land2.mp4", "testsrc=size=640x360", 2)
    (d / "note.txt").write_bytes(b"not a video")
    return {p.name: p.read_bytes() for p in d.iterdir()}


def _rgb(url: str, at: float = 0.5) -> tuple[float, float, float]:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB").resize((32, 32))
    px = list(img.getdata())
    return tuple(sum(p[i] for p in px) / len(px) for i in range(3))


def _sat(url: str, at: float = 0.5) -> float:
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("HSV").resize((32, 32))
    return sum(p[1] for p in img.getdata()) / 1024


def _tone_window(url: str, start: float, end: float) -> float:
    """Goertzel power of the 440 Hz tone inside [start, end] of the file."""
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(end - start), "-i", str(_path(url)),
                          "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"], capture_output=True)
    if out.returncode != 0 or not out.stdout:
        return 0.0
    samples = array("h")
    samples.frombytes(out.stdout[: len(out.stdout) // 2 * 2])
    coeff = 2 * math.cos(2 * math.pi * ORIGINAL_HZ / 8000)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coeff * s1 - s2, s1
    return (s1 * s1 + s2 * s2 - coeff * s1 * s2) / max(1, len(samples)) ** 2


def _f(src, name, as_name=None, ctype="video/mp4"):
    return (as_name or name, io.BytesIO(src[name]), ctype)


def _clips(src, *names):
    return [("clips", _f(src, n)) for n in names]


def _reel(client, files, **data):
    return client.post("/api/reels", files=files, data={"title": "Clips", **data})


def _static_files(root, folder):
    d = root / folder
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


# ================================================================ GET /api/filters

def test_filters_lists_snap_items_unchanged_and_numeric_editor_filters(client):
    body = client.get("/api/filters").json()
    assert [i["id"] for i in body["items"]] == ["none", "grayscale", "sepia", "dog_ears", "flower_crown",
                                                 "sparkles", "vintage_film", "neon_glow"]          # Snap list as before
    assert set(body["items"][0]) == {"id", "name", "thumbnail_url", "category"}
    editor = body["editor_filters"]
    ids = [f["id"] for f in editor]
    assert all(isinstance(i, int) for i in ids) and len(set(ids)) == len(ids)
    by_name = {f["name"]: f for f in editor}
    assert [by_name[n]["id"] for n in ("Natural", "Warm", "Neon", "Raw")] == [1, 2, 3, 4]
    for f in editor:
        assert set(f) == {"id", "name", "type", "description", "preview", "ffmpeg"}
        assert f["preview"] == {"image_url": f"/api/filters/{f['id']}/preview", "css_filter": f["preview"]["css_filter"]}
        assert f["ffmpeg"]["filter"] == editor_filters.BY_ID[f["id"]].chain(1.0)    # what the renderer applies
    assert by_name["Natural"]["ffmpeg"]["filter"] == by_name["Raw"]["ffmpeg"]["filter"] == ""
    assert "colorbalance" in by_name["Warm"]["ffmpeg"]["filter"] and "saturation" in by_name["Neon"]["ffmpeg"]["filter"]
    assert client.get("/api/filters").json() == body                                   # no auth needed, stable


def test_filter_preview_is_rendered_with_the_filter(client, media_root):
    natural = client.get("/api/filters/1/preview")
    warm = client.get("/api/filters/2/preview")
    bw = client.get("/api/filters/11/preview")
    for r in (natural, warm, bw):
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    rgb = {k: Image.open(io.BytesIO(r.content)).convert("RGB").resize((16, 16)) for k, r in
           {"n": natural, "w": warm, "bw": bw}.items()}
    mean = {k: [sum(p[i] for p in im.getdata()) / 256 for i in range(3)] for k, im in rgb.items()}
    assert mean["w"][0] - mean["w"][2] > mean["n"][0] - mean["n"][2] + 15        # warmer: red up, blue down
    sat = Image.open(io.BytesIO(bw.content)).convert("HSV").resize((16, 16))
    assert sum(p[1] for p in sat.getdata()) / 256 < 10                            # black & white
    assert client.get("/api/filters/1/preview").content == natural.content        # cached file
    assert client.get("/api/filters/999/preview").status_code == 404
    assert client.get("/api/filters/warm/preview").status_code in (400, 422)       # numeric ids only


# ================================================================ filter_id on reels / videos

@pytest.mark.parametrize("value", ["999", "0", "unicorn", "2; rm -rf /", "-3"])
def test_reel_with_invalid_filter_id_is_400_and_creates_nothing(client, make_user, db, media_root, clipsrc, value):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")}, data={"title": "x", "filter_id": value})
    assert r.status_code == 400, r.text
    assert "filter_id" in r.json()["message"]
    assert db.query(models.Reel).count() == 0 and _static_files(media_root, "reels") == []


def test_reel_numeric_warm_filter_is_rendered(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")}, data={"title": "Warm", "filter_id": "2"})
    assert r.status_code == 201, r.text
    reel = db.get(models.Reel, r.json()["id"])
    assert reel.editor_state["filter_id"] == "2"                                    # stored as sent
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=reel.id, kind="render").one()
    assert "filter warm" in job.result["applied"]
    src_r, src_g, src_b = _rgb(job.source_url)
    out_r, out_g, out_b = _rgb(reel.video_url)
    assert (out_r - out_b) > (src_r - src_b) + 15                                   # visibly warmer
    assert _tone_power(reel.video_url, ORIGINAL_HZ) > 1                             # audio kept


@pytest.mark.parametrize("fid,sign", [("2", 1), ("5", -1)])
def test_warm_and_cool_shift_midtones(client, make_user, db, media_root, clipsrc, fid, sign):
    """Regression: Warm/Cool used shadow-only colorbalance (rs/bs), which left
    normally exposed (mid-grey) footage unchanged."""
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")}, data={"title": "T", "filter_id": fid})
    assert r.status_code == 201, r.text
    reel = db.get(models.Reel, r.json()["id"])
    red, _, blue = _rgb(reel.video_url)
    assert sign * (red - blue) > 15


@pytest.mark.parametrize("fid,key", [("1", "natural"), ("4", "raw")])
def test_natural_and_raw_leave_colours_unchanged(client, make_user, db, media_root, clipsrc, fid, key):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "dull.mp4")}, data={"title": "N", "filter_id": fid})
    assert r.status_code == 201, r.text
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=r.json()["id"]).first()
    if job is not None:     # nothing to render at all is also fine
        assert f"filter {key} (no-op)" in job.result["applied"]
    reel = db.get(models.Reel, r.json()["id"])
    src = job.source_url if job else reel.video_url
    assert all(abs(a - b) < 4 for a, b in zip(_rgb(src), _rgb(reel.video_url)))


def test_long_video_neon_filter_and_patch_to_black_and_white(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files={"file": _f(clipsrc, "dull_land.mp4")},
                    data={"title": "Neon", "filter_id": "3"})
    assert r.status_code == 201, r.text
    vid = r.json()
    row = db.get(models.Video, vid["id"])
    assert row.filter_id == "3"
    job = db.query(models.MediaProcessingJob).filter_by(target_type="video", target_id=row.id, kind="render").one()
    assert "filter neon" in job.result["applied"]
    assert _sat(row.video_url) > _sat(job.source_url) + 20                         # more saturated

    bad = client.patch(f"/api/videos/{row.id}", json={"filter_id": 999})
    assert bad.status_code == 400 and "filter_id" in bad.json()["message"]
    db.refresh(row)
    assert row.filter_id == "3"                                                     # unchanged
    ok = client.patch(f"/api/videos/{row.id}", json={"filter_id": 11})            # JSON number works
    assert ok.status_code == 200, ok.text
    db.refresh(row)
    assert row.filter_id == "11" and _sat(row.video_url) < 10                      # re-rendered black & white
    assert client.patch(f"/api/videos/uid/{row.video_uid}", json={"filter_id": "abc"}).status_code == 400


def test_video_create_invalid_filter_id_is_400(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files={"file": _f(clipsrc, "land1.mp4")}, data={"title": "x", "filter_id": "77"})
    assert r.status_code == 400 and db.query(models.Video).count() == 0
    assert _static_files(media_root, "videos") == []


def test_reel_draft_rejects_unknown_filter_id(client, make_user, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reel-tools/drafts/upload", files={"file": _f(clipsrc, "gray.mp4")},
                    data={"title": "d", "filter_id": "555"})
    if r.status_code == 404:   # the drafts router lives under /api/videos in this app
        r = client.post("/api/videos/drafts/upload", files={"file": _f(clipsrc, "gray.mp4")},
                        data={"title": "d", "filter_id": "555"})
    assert r.status_code == 400, r.text


def test_editor_state_filters_accept_numeric_ids(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "a.mp4")},
                    data={"title": "S", "editor_state": json.dumps({"filters": [{"id": 11, "intensity": 1}]})})
    assert r.status_code == 201, r.text
    reel = db.get(models.Reel, r.json()["id"])
    assert _sat(reel.video_url) < 10


def test_legacy_filter_names_still_work(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "a.mp4")}, data={"title": "L", "filter_id": "bw"})
    assert r.status_code == 201 and _sat(db.get(models.Reel, r.json()["id"]).video_url) < 10


# ================================================================ multi-clip reels

def test_reel_from_three_clips_trim_filter_and_audio_per_clip(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    settings = [{"start": 0.5, "end": 2.5},                                   # 2.0 s, colour, its 440 Hz audio
                {"start": 0, "end": 1.5, "filter_id": 11, "keep_audio": False},  # 1.5 s, b&w, silenced
                {"end": 1.0}]                                                   # 1.0 s, has no audio track
    r = _reel(client, _clips(clipsrc, "a.mp4", "b.mp4", "c.mp4"), clip_settings=json.dumps(settings))
    assert r.status_code == 201, r.text
    body = r.json()
    reel = db.get(models.Reel, body["id"])
    info = _probe(reel.video_url)
    assert abs(info["duration"] - 4.5) < 0.3                                   # 2.0 + 1.5 + 1.0
    assert (info["width"], info["height"]) == (320, 568) and info["has_audio"]  # first clip's frame size
    assert abs(reel.duration_seconds - 4.5) < 0.3 and reel.upload_status == "PUBLISHED"
    assert body["thumbnail_url"]

    clips = reel.editor_state["clips"]
    assert [(c["offset"], c["duration"], c["filter"], c["audio_kept"]) for c in clips] == [
        (0.0, 2.0, None, True), (2.0, 1.5, "bw", False), (3.5, 1.0, None, False)]
    assert _sat(reel.video_url, 1.0) > 60 and _sat(reel.video_url, 2.7) < 10  # filter only on clip 2
    loud = _tone_window(reel.video_url, 0.2, 1.8)
    assert loud > 1                                                             # clip 1 audio preserved
    assert _tone_window(reel.video_url, 2.2, 3.3) < loud * 0.01                # clip 2 muted
    assert _tone_window(reel.video_url, 3.7, 4.4) < loud * 0.01                # clip 3 silent
    assert [n for n in _static_files(media_root, "reels") if not n.startswith(("c_", "r_"))] == []  # clip uploads removed


def test_clips_then_global_filter_and_trim_from_editor_state(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = _reel(client, _clips(clipsrc, "a.mp4", "c.mp4"), filter_id="11",
              editor_state=json.dumps({"trim": {"start": 1, "end": 4}}))
    assert r.status_code == 201, r.text
    reel = db.get(models.Reel, r.json()["id"])
    assert abs(_probe(reel.video_url)["duration"] - 3.0) < 0.3                 # 3 s + 2 s joined, then trimmed 1..4
    assert _sat(reel.video_url, 0.5) < 10 and _sat(reel.video_url, 2.5) < 10   # global filter on everything
    assert _tone_window(reel.video_url, 0.2, 1.8) > 1                          # first clip's audio survives the render
    assert len(reel.editor_state["clips"]) == 2 and reel.editor_state["trim"] == {"start": 1, "end": 4}


def test_clips_async_upload_processes_and_publishes(client, make_user, db, media_root, clipsrc, run_jobs):
    client.login(make_user())
    r = client.post("/api/reels", files=_clips(clipsrc, "a.mp4", "a.mp4"), data={"title": "Async"}, headers=ASYNC)
    assert r.status_code == 202, r.text
    rid = r.json()["reel"]["id"]
    assert db.get(models.Reel, rid).upload_status == "PROCESSING"
    run_jobs()
    reel = db.get(models.Reel, rid)
    assert reel.upload_status == "PUBLISHED" and abs(reel.duration_seconds - 6.0) < 0.3
    assert reel.thumbnail_url and _probe(reel.video_url)["has_audio"]


@pytest.mark.parametrize("files,settings,needle", [
    (["a.mp4"], None, "between 2 and 10"),
    (["a.mp4"] * 11, None, "between 2 and 10"),
    (["a.mp4", "c.mp4"], "[{}]", "2 clips"),
    (["a.mp4", "c.mp4"], "not json", "JSON array"),
    (["a.mp4", "c.mp4"], '{"start": 1}', "JSON array"),
    (["a.mp4", "c.mp4"], '[{"start": 2, "end": 1}, {}]', "clip_settings[0]: end must be"),
    (["a.mp4", "c.mp4"], '[{"speed": 2}, {}]', "unknown field"),
    (["a.mp4", "c.mp4"], '[{"filter_id": 999}, {}]', "filter_id"),
    (["a.mp4", "c.mp4"], '[{"keep_audio": "no"}, {}]', "keep_audio"),
    (["a.mp4", "c.mp4"], '[{"start": -1}, {}]', "between 0 and 3600"),
    (["a.mp4", "c.mp4"], '[{}, {"end": 9}]', "clips[1]: end (9s) is past the end"),  # c.mp4 is 2 s (checked after probing)
    (["a.mp4", "c.mp4"], '[{"start": 2.95}, {}]', "past the end"),
])
def test_invalid_clips_are_400_and_leave_nothing(client, make_user, db, media_root, clipsrc, files, settings, needle):
    client.login(make_user())
    data = {"clip_settings": settings} if settings is not None else {}
    r = _reel(client, _clips(clipsrc, *files), **data)
    assert r.status_code == 400, r.text
    assert needle in r.json()["message"]
    assert db.query(models.Reel).count() == 0 and _static_files(media_root, "reels") == []


def test_clip_that_is_not_a_video_is_rejected(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = _reel(client, [("clips", _f(clipsrc, "a.mp4")), ("clips", _f(clipsrc, "note.txt", "n.txt", "text/plain"))])
    assert r.status_code == 400 and r.json()["message"].startswith("clips[1]: Unsupported file type")
    assert db.query(models.Reel).count() == 0 and _static_files(media_root, "reels") == []


def test_file_and_clips_together_or_neither_is_400(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    both = _reel(client, [("file", _f(clipsrc, "a.mp4"))] + _clips(clipsrc, "a.mp4", "c.mp4"))
    assert both.status_code == 400 and "not both" in both.json()["message"]
    neither = client.post("/api/reels", data={"title": "x"})
    assert neither.status_code == 400 and "file is required" in neither.json()["message"]
    stray = _reel(client, [("file", _f(clipsrc, "a.mp4"))], clip_settings="[{}, {}]")
    assert stray.status_code == 400 and "clip_settings" in stray.json()["message"]
    assert db.query(models.Reel).count() == 0


def test_single_file_reel_is_unchanged(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "a.mp4")}, data={"title": "Single"})
    assert r.status_code == 201, r.text
    reel = db.get(models.Reel, r.json()["id"])
    assert "clips" not in (reel.editor_state or {}) and abs(reel.duration_seconds - 3.0) < 0.3


# ================================================================ multi-clip long videos

def test_long_video_from_two_clips(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files=_clips(clipsrc, "land1.mp4", "land2.mp4"),
                    data={"title": "Joined", "clip_settings": json.dumps([{"filter_id": 2}, {"keep_audio": False}])})
    assert r.status_code == 201, r.text
    row = db.get(models.Video, r.json()["id"])
    info = _probe(row.video_url)
    assert abs(info["duration"] - 4.0) < 0.3 and (row.width, row.height) == (640, 360)
    assert row.orientation == "horizontal" and row.upload_status == "PUBLISHED" and row.thumbnail_url
    assert row.mime_type == "video/mp4" and abs(row.duration_seconds - 4.0) < 0.3
    assert [c["filter"] for c in row.editor_state["clips"]] == ["warm", None]
    assert _tone_window(row.video_url, 0.2, 1.8) > 1
    assert _tone_window(row.video_url, 2.2, 3.8) < _tone_window(row.video_url, 0.2, 1.8) * 0.01


def test_long_video_clips_must_join_to_a_horizontal_video(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files=_clips(clipsrc, "a.mp4", "land1.mp4"), data={"title": "Portrait first"})
    assert r.status_code in (400, 422), r.text                                  # existing horizontal rule
    assert db.query(models.Video).count() == 0 and _static_files(media_root, "videos") == []


# ================================================================ filters on every real creation path (23 Dec)
#
# On main the renderer knew filters by name only: a numeric filter_id (what
# GET /api/filters returns and the app sends) was skipped ("filter '2' is not
# supported by the server renderer") and the video was published unfiltered.
# These render real files and look at the pixels of the published output.

def _gray(tmp_path, seconds=6, hz=ORIGINAL_HZ) -> bytes:
    out = tmp_path / "gray_long.mp4"
    _ff("-f", "lavfi", "-i", f"color=c=gray:size=320x568:rate=25", "-f", "lavfi", "-i", f"sine=frequency={hz}",
        "-t", str(seconds), "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(out))
    return out.read_bytes()


def test_every_catalog_filter_id_reaches_the_ffmpeg_filtergraph(clipsrc, tmp_path):
    """Each id the app can pick resolves to its catalog chain in the actual
    FFmpeg command, and is never skipped."""
    from types import SimpleNamespace
    source = tmp_path / "in.mp4"
    source.write_bytes(clipsrc["dull.mp4"])
    for entry in editor_filters.FILTERS:
        row = SimpleNamespace(id=1, user_id=1, editor_state={"filter_id": str(entry.id)}, filter_id=None, audio_id=None,
                              playback_speed=None, remix_filter=None, remix_speed=None, remixed_from_id=None,
                              audio_start_seconds=None)
        settings = vr.collect_settings(None, "reel", row)
        plan = vr.build_plan(settings, source, tmp_path / "out.mp4", tmp_path)
        assert not [x for x in plan.skipped if "not supported" in x], (entry.id, plan.skipped)
        chain = entry.chain(1.0)
        if chain:
            assert chain in " ".join(plan.command), entry.name
            assert f"filter {entry.key}" in plan.applied
        else:
            assert f"filter {entry.key} (no-op)" in plan.applied     # natural / raw: colours unchanged by design


def test_upload_lifecycle_publish_applies_the_numeric_filter(client, make_user, db, media_root, clipsrc):
    client.login(make_user("fx_life"))
    out = {}
    for fid in (1, 3):
        init = client.post("/api/reels/initiate", data={"title": f"Life {fid}"}).json()
        uid = init["reel_uid"]
        assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "dull.mp4")}).status_code == 200
        assert client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": {"filter_id": fid}}).status_code == 200
        assert client.post(f"/api/reels/{uid}/complete").status_code == 200
        r = client.post(f"/api/reels/{uid}/publish")
        assert r.status_code == 200, r.text
        assert r.json()["render"]["skipped"] == []
        row = db.query(models.Reel).filter_by(video_uid=uid).one()
        out[fid] = _sat(row.video_url)
        assert _probe(row.video_url)["has_audio"]
    assert out[3] > out[1] + 15                                      # neon is visibly more saturated


@pytest.mark.parametrize("state", [{"filter": 2}, {"filters": [2]}, {"filter_id": "2"}, {"filter": {"id": 2}}])
def test_filter_id_forms_in_editor_state_are_rendered(client, make_user, db, media_root, clipsrc, state):
    client.login(make_user("fx_forms"))
    r = _reel(client, {"file": _f(clipsrc, "gray.mp4")}, editor_state=json.dumps(state))
    assert r.status_code == 201, r.text
    rgb = _rgb(r.json()["video_url"])
    assert rgb[0] - rgb[2] > 15, (state, rgb)                         # warm: red up, blue down


def test_filter_together_with_trim_speed_sound_and_size(client, make_user, db, media_root, tmp_path):
    me = make_user("fx_combo")
    _ff("-f", "lavfi", "-i", f"sine=frequency={TRACK_HZ}", "-t", "12", "-c:a", "aac", str(tmp_path / "t.m4a"))
    track = models.Audio(title="Track", audio_url=_store(media_root, (tmp_path / "t.m4a").read_bytes(), "audio", "fx_track.m4a"),
                         source_type="library", duration_seconds=12)
    db.add(track)
    db.commit()
    client.login(me)
    r = client.post("/api/reels", files={"file": ("c.mp4", io.BytesIO(_gray(tmp_path)), "video/mp4")},
                    data={"title": "Combo", "filter_id": "2", "playback_speed": "2", "audio_id": str(track.id),
                          "editor_state": json.dumps({"trim": {"start": 1, "end": 5}})})
    assert r.status_code == 201, r.text
    url = r.json()["video_url"]
    info = _probe(url)
    assert info["duration"] == pytest.approx(2.0, abs=0.2)            # (5 - 1) s at 2x
    assert (info["width"], info["height"]) == (320, 568) and info["has_audio"]
    assert TRACK_HZ in _audible(url)                                   # the chosen sound is in the file
    rgb = _rgb(url)
    assert rgb[0] - rgb[2] > 15                                        # ... and so is the filter


def test_remix_filter_by_name_or_id_is_applied_to_the_remixers_clip(client, make_user, db, media_root, clipsrc):
    client.login(make_user("fx_orig"))
    original = _reel(client, {"file": _f(clipsrc, "gray.mp4")}).json()
    client.login(make_user("fx_remixer"))
    tint = {}
    for value, stored in (("natural", "natural"), ("warm", "warm"), ("2", "warm"), ("4", "raw")):
        r = client.post(f"/api/reels/uid/{original['video_uid']}/audio-remix", files={"file": _f(clipsrc, "gray.mp4")},
                        data={"title": f"Remix {value}", "filter": value, "layout": "sequence"})
        assert r.status_code == 201, r.text
        row = db.get(models.Reel, r.json()["id"])
        assert row.remix_filter == stored
        dur = _probe(row.video_url)["duration"]
        rgb = _rgb(row.video_url, at=round(dur - 0.5, 2))             # the remixer's clip plays last
        tint[value] = rgb[0] - rgb[2]
    assert abs(tint["natural"]) < 4 and abs(tint["4"]) < 4
    assert tint["warm"] > 15 and tint["2"] > 15
    for bad in ("bw", "17", "sparkle"):
        r = client.post(f"/api/reels/uid/{original['video_uid']}/audio-remix", files={"file": _f(clipsrc, "gray.mp4")},
                        data={"title": "x", "filter": bad})
        assert r.status_code == 400 and "filter must be one of" in r.json()["message"]

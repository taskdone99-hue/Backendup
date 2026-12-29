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
    for colour in ("red", "green", "blue"):                 # solid colours: clip order is visible in the result
        make(f"{colour}.mp4", f"color=c={colour}:size=320x568", 2)
    # four colours: top-left red, top-right lime, bottom-left blue, bottom-right yellow
    for name, (w, h) in (("quad.mp4", (320, 568)), ("quad_land.mp4", (640, 360))):
        graph = (f"color=c=red:size={w}x{h}:rate=25,drawbox=x={w // 2}:y=0:w={w // 2}:h={h // 2}:color=lime:t=fill,"
                 f"drawbox=x=0:y={h // 2}:w={w // 2}:h={h // 2}:color=blue:t=fill,"
                 f"drawbox=x={w // 2}:y={h // 2}:w={w // 2}:h={h // 2}:color=yellow:t=fill")
        _ff("-f", "lavfi", "-i", graph, "-f", "lavfi", "-i", f"sine=frequency={ORIGINAL_HZ}", "-t", "2",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(d / name))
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
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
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
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    red, _, blue = _rgb(reel.video_url)
    assert sign * (red - blue) > 15


@pytest.mark.parametrize("fid,key", [("1", "natural"), ("4", "raw")])
def test_natural_and_raw_leave_colours_unchanged(client, make_user, db, media_root, clipsrc, fid, key):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "dull.mp4")}, data={"title": "N", "filter_id": fid})
    assert r.status_code == 201, r.text
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().id).first()
    if job is not None:     # nothing to render at all is also fine
        assert f"filter {key} (no-op)" in job.result["applied"]
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    src = job.source_url if job else reel.video_url
    assert all(abs(a - b) < 4 for a, b in zip(_rgb(src), _rgb(reel.video_url)))


def test_long_video_neon_filter_and_patch_to_black_and_white(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files={"file": _f(clipsrc, "dull_land.mp4")},
                    data={"title": "Neon", "filter_id": "3"})
    assert r.status_code == 201, r.text
    vid = r.json()
    row = db.query(models.Video).filter_by(video_uid=vid["video_uid"]).one()
    assert row.filter_id == "3"
    job = db.query(models.MediaProcessingJob).filter_by(target_type="video", target_id=row.id, kind="render").one()
    assert "filter neon" in job.result["applied"]
    assert _sat(row.video_url) > _sat(job.source_url) + 20                         # more saturated

    bad = client.patch(f"/api/videos/uid/{row.video_uid}", json={"filter_id": 999})
    assert bad.status_code == 400 and "filter_id" in bad.json()["message"]
    db.refresh(row)
    assert row.filter_id == "3"                                                     # unchanged
    ok = client.patch(f"/api/videos/uid/{row.video_uid}", json={"filter_id": 11})            # JSON number works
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
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert _sat(reel.video_url) < 10


def test_legacy_filter_names_still_work(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "a.mp4")}, data={"title": "L", "filter_id": "bw"})
    assert r.status_code == 201 and _sat(db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().video_url) < 10


# ================================================================ multi-clip reels

def test_reel_from_three_clips_trim_filter_and_audio_per_clip(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    settings = [{"start": 0.5, "end": 2.5},                                   # 2.0 s, colour, its 440 Hz audio
                {"start": 0, "end": 1.5, "filter_id": 11, "keep_audio": False},  # 1.5 s, b&w, silenced
                {"end": 1.0}]                                                   # 1.0 s, has no audio track
    r = _reel(client, _clips(clipsrc, "a.mp4", "b.mp4", "c.mp4"), clip_settings=json.dumps(settings))
    assert r.status_code == 201, r.text
    body = r.json()
    reel = db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one()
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
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert abs(_probe(reel.video_url)["duration"] - 3.0) < 0.3                 # 3 s + 2 s joined, then trimmed 1..4
    assert _sat(reel.video_url, 0.5) < 10 and _sat(reel.video_url, 2.5) < 10   # global filter on everything
    assert _tone_window(reel.video_url, 0.2, 1.8) > 1                          # first clip's audio survives the render
    assert len(reel.editor_state["clips"]) == 2 and reel.editor_state["trim"] == {"start": 1, "end": 4}


def test_clips_async_upload_processes_and_publishes(client, make_user, db, media_root, clipsrc, run_jobs):
    client.login(make_user())
    r = client.post("/api/reels", files=_clips(clipsrc, "a.mp4", "a.mp4"), data={"title": "Async"}, headers=ASYNC)
    assert r.status_code == 202, r.text
    rid = db.query(models.Reel).filter_by(video_uid=r.json()["reel"]["video_uid"]).one().id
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
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert "clips" not in (reel.editor_state or {}) and abs(reel.duration_seconds - 3.0) < 0.3


# ================================================================ multi-clip long videos

def test_long_video_from_two_clips(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/videos", files=_clips(clipsrc, "land1.mp4", "land2.mp4"),
                    data={"title": "Joined", "clip_settings": json.dumps([{"filter_id": 2}, {"keep_audio": False}])})
    assert r.status_code == 201, r.text
    row = db.query(models.Video).filter_by(video_uid=r.json()["video_uid"]).one()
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
                        data={"title": f"Remix {value}", "filter": value})
        assert r.status_code == 201, r.text
        row = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
        assert row.remix_filter == stored
        dur = _probe(row.video_url)["duration"]
        rgb = _rgb(row.video_url, at=round(dur - 0.5, 2))             # the remix is the remixer's clip
        tint[value] = rgb[0] - rgb[2]
    assert abs(tint["natural"]) < 4 and abs(tint["4"]) < 4
    assert tint["warm"] > 15 and tint["2"] > 15
    for bad in ("bw", "17", "sparkle"):
        r = client.post(f"/api/reels/uid/{original['video_uid']}/audio-remix", files={"file": _f(clipsrc, "gray.mp4")},
                        data={"title": "x", "filter": bad})
        assert r.status_code == 400 and "filter must be one of" in r.json()["message"]


# ================================================================ Cool filter (23 Dec screenshot)
# "edits not applied: filter 'cool' is not supported by the server renderer":
# Cool was missing from the catalog, so the renderer skipped it and the reel
# was published unfiltered. Cool is id 5; unknown filters are no longer skipped.

def _cool_shift(url, at=0.5):
    red, _, blue = _rgb(url, at)
    return blue - red


def test_cool_is_in_the_catalog_by_id_name_and_alias(client):
    for value in (5, "5", "cool", "Cool", "cold"):
        entry = editor_filters.lookup(value)
        assert entry is not None and (entry.id, entry.key) == (5, "cool"), value
    assert editor_filters.require_valid("cool") == 5
    assert "colorbalance=" in editor_filters.chain("cool")
    listed = {f["id"]: f for f in client.get("/api/filters").json()["editor_filters"]} \
        if "editor_filters" in client.get("/api/filters").json() else None
    catalog = {item.id: item for item in editor_filters.list_filters()}
    assert catalog[5].name == "Cool" and catalog[5].ffmpeg.supports_intensity
    assert listed is None or listed[5]["name"] == "Cool"


@pytest.mark.parametrize("state,form", [
    ({"filters": [{"name": "cool"}]}, {}),                 # how the app sends it (editor_state)
    ({"filter": "Cool"}, {}),
    ({"filters": [{"filter_id": 5, "intensity": 1}]}, {}),
    (None, {"filter_id": "5"}),                             # numeric form field
    (None, {"filter_id": "cool"}),
])
def test_reel_create_applies_cool(client, make_user, db, media_root, clipsrc, state, form):
    client.login(make_user())
    data = {"title": "Cool", **form}
    if state is not None:
        data["editor_state"] = json.dumps(state)
    r = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")}, data=data)
    assert r.status_code == 201, r.text
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert reel.video_url.startswith("/static/reels/r_")                    # the rendered file is published
    assert _cool_shift(reel.video_url) > 15                                 # visibly bluer than the grey source
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=reel.id, kind="render").one()
    assert job.status == "completed" and "filter cool" in job.result["applied"] and job.result["skipped"] == []


def test_cool_intensity_scales_the_effect(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    shifts = {}
    for intensity in (0.5, 1.0):
        state = {"filters": [{"name": "cool", "intensity": intensity}]}
        r = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")},
                        data={"title": "Cool", "editor_state": json.dumps(state)})
        assert r.status_code == 201, r.text
        shifts[intensity] = _cool_shift(db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().video_url)
    assert 4 < shifts[0.5] < shifts[1.0] - 4


def test_cool_survives_the_upload_lifecycle_publish_and_editor_state_updates(client, make_user, db, media_root, clipsrc):
    """The app's flow: initiate -> upload -> editor-state -> complete -> publish."""
    client.login(make_user("cool_life"))
    uid = client.post("/api/reels/initiate", data={"title": "Cool life"}).json()["reel_uid"]
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "gray.mp4")}).status_code == 200
    saved = client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": {"filters": [{"name": "cool"}]}})
    assert saved.status_code == 200, saved.text
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    r = client.post(f"/api/reels/{uid}/publish")
    assert r.status_code == 200, r.text
    render = r.json()["render"]
    assert render["skipped"] == [] and "filter cool" in render["applied"]     # no "edits not applied" warning
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert row.upload_status == "PUBLISHED" and _cool_shift(row.video_url) > 15
    info = _probe(row.video_url)
    assert info["has_video"] and info["has_audio"] and abs(info["duration"] - 2.0) < 0.3
    original = vr.original_source(db, row)

    # editor-state update on the published reel (PUT /api/reels/uid/{uid}/metadata)
    # re-renders it from the original upload
    warm = client.put(f"/api/reels/uid/{uid}/metadata", json={"editor_state": {"filter": "neon"}})
    assert warm.status_code == 200, warm.text
    db.refresh(row)
    assert abs(_cool_shift(row.video_url)) < 6                              # neon on grey: no longer cool
    back = client.put(f"/api/reels/uid/{uid}/metadata", json={"editor_state": {"filter_id": 5}})
    assert back.status_code == 200, back.text
    db.refresh(row)
    assert _cool_shift(row.video_url) > 15 and vr.original_source(db, row) == original
    bad = client.put(f"/api/reels/uid/{uid}/metadata", json={"editor_state": {"filter": "sparkle"}})
    assert bad.status_code == 400 and "Unknown editor filter" in bad.json()["message"]
    db.refresh(row)
    assert row.editor_state == {"filter_id": 5}                             # unchanged


@pytest.mark.parametrize("state", [{"filters": [{"name": "sparkle"}]}, {"filter": "unicorn"}, {"filter_id": 999},
                                   {"filter": {"id": 77}}])
def test_unknown_filters_are_rejected_not_skipped(client, make_user, db, media_root, clipsrc, state):
    client.login(make_user())
    create = client.post("/api/reels", files={"file": _f(clipsrc, "gray.mp4")},
                         data={"title": "x", "editor_state": json.dumps(state)})
    assert create.status_code == 400 and "Unknown editor filter" in create.json()["message"], create.text
    assert db.query(models.Reel).count() == 0 and _static_files(media_root, "reels") == []   # nothing saved

    uid = client.post("/api/reels/initiate", data={"title": "life"}).json()["reel_uid"]
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "gray.mp4")}).status_code == 200
    put = client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": state})
    assert put.status_code == 400 and "Unknown editor filter" in put.json()["message"]
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert not row.editor_state                                              # not saved


def test_publish_with_a_saved_unknown_filter_fails_instead_of_publishing(client, make_user, db, media_root, clipsrc):
    """A state saved before this check (or written directly) can't publish an
    unfiltered reel with a success message any more."""
    client.login(make_user())
    uid = client.post("/api/reels/initiate", data={"title": "old"}).json()["reel_uid"]
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "gray.mp4")}).status_code == 200
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    row.editor_state = {"filters": [{"name": "sparkle"}]}
    db.commit()
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    r = client.post(f"/api/reels/{uid}/publish")
    assert r.status_code == 422 and "filter 'sparkle' is not supported" in r.json()["message"], r.text
    db.refresh(row)
    assert row.upload_status != "PUBLISHED"


# ================================================================ multi-clip in the upload lifecycle
# "Your reel has 3 clips. The server can't join clips yet, so only clip 1 will
# be posted": PUT /api/reels/{reel_uid}/upload (the app's flow) took one file.

def _dominant(url, at):
    rgb = _rgb(url, at)
    return ("red", "green", "blue")[rgb.index(max(rgb))]


def _life(client, title="Clips"):
    return client.post("/api/reels/initiate", data={"title": title}).json()["reel_uid"]


def test_lifecycle_three_clips_join_in_order_and_publish_with_cool(client, make_user, db, media_root, clipsrc):
    client.login(make_user("clip_life"))
    uid = _life(client)
    settings = [{"start": 0.5, "end": 2.0},                                  # 1.5 s, its audio
                {"end": 1.0, "keep_audio": False},                          # 1.0 s, silenced
                {"start": 0.25, "filter_id": 11}]                           # 1.75 s, black & white
    up = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "blue.mp4", "red.mp4", "green.mp4"),
                    data={"clip_settings": json.dumps(settings)})
    assert up.status_code == 200, up.text
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    joined = row.video_url
    assert up.json()["video_url"] == joined and abs(row.duration_seconds - 4.25) < 0.3
    assert [(c["offset"], c["duration"], c["filter"], c["audio_kept"]) for c in row.editor_state["clips"]] == [
        (0.0, 1.5, None, True), (1.5, 1.0, None, False), (2.5, 1.75, "bw", True)]
    assert [_dominant(joined, t) for t in (0.7, 2.0)] == ["blue", "red"] and _sat(joined, 3.3) < 10   # order kept

    state = {**row.editor_state, "filters": [{"name": "cool"}]}
    assert client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": state}).status_code == 200
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    pub = client.post(f"/api/reels/{uid}/publish")
    assert pub.status_code == 200, pub.text
    assert pub.json()["render"]["skipped"] == [] and "filter cool" in pub.json()["render"]["applied"]
    db.refresh(row)
    info = _probe(row.video_url)
    assert row.upload_status == "PUBLISHED" and row.video_url != joined
    assert abs(info["duration"] - 4.25) < 0.3 and (info["width"], info["height"]) == (320, 568)
    assert info["has_video"] and info["has_audio"]
    assert [_dominant(row.video_url, t) for t in (0.7, 2.0)] == ["blue", "red"]    # still in order after publish
    loud = _tone_window(row.video_url, 0.1, 1.4)
    assert loud > 1 and _tone_window(row.video_url, 1.6, 2.4) < loud * 0.01         # clip 2 silenced
    assert _tone_window(row.video_url, 2.7, 4.1) > 1                                # clip 3 audio kept
    # the 3 clip uploads are deleted; the joined file stays as the original (for re-renders)
    assert vr.original_source(db, row) == joined
    assert sorted(_static_files(media_root, "reels")) == sorted([_path(joined).name, _path(row.video_url).name])


def test_lifecycle_two_clips_async_upload(client, make_user, db, media_root, clipsrc, run_jobs):
    client.login(make_user())
    uid = _life(client)
    r = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "red.mp4", "green.mp4"), headers=ASYNC)
    assert r.status_code == 202, r.text
    run_jobs()
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    assert client.post(f"/api/reels/{uid}/publish").status_code == 200
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert row.upload_status == "PUBLISHED" and abs(_probe(row.video_url)["duration"] - 4.0) < 0.3
    assert [_dominant(row.video_url, t) for t in (1.0, 3.0)] == ["red", "green"]
    assert len(row.editor_state["clips"]) == 2


@pytest.mark.parametrize("files,settings,needle", [
    (["red.mp4"], None, "between 2 and 10"),
    (["red.mp4", "green.mp4"], "[{}]", "2 clips"),
    (["red.mp4", "green.mp4"], '[{"filter_id": "sparkle"}, {}]', "Unknown editor filter"),
    (["red.mp4", "green.mp4"], '[{}, {"end": 9}]', "past the end"),
])
def test_lifecycle_invalid_clips_keep_the_previous_upload(client, make_user, db, media_root, clipsrc,
                                                          files, settings, needle):
    client.login(make_user())
    uid = _life(client)
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "gray.mp4")}).status_code == 200
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    before = (row.video_url, row.upload_status, row.duration_seconds)
    present = _static_files(media_root, "reels")
    data = {"clip_settings": settings} if settings is not None else {}
    r = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, *files), data=data)
    assert r.status_code == 400 and needle in r.json()["message"], r.text
    db.refresh(row)
    assert (row.video_url, row.upload_status, row.duration_seconds) == before
    assert _static_files(media_root, "reels") == present and _path(row.video_url).is_file()


def test_lifecycle_clip_that_is_not_a_video_and_file_plus_clips(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    uid = _life(client)
    bad = client.put(f"/api/reels/{uid}/upload",
                     files=[("clips", _f(clipsrc, "red.mp4")), ("clips", _f(clipsrc, "note.txt", "n.txt", "text/plain"))])
    assert bad.status_code == 400 and bad.json()["message"].startswith("clips[1]: Unsupported file type")
    both = client.put(f"/api/reels/{uid}/upload", files=[("file", _f(clipsrc, "red.mp4"))] + _clips(clipsrc, "red.mp4", "blue.mp4"))
    assert both.status_code == 400 and "not both" in both.json()["message"]
    neither = client.put(f"/api/reels/{uid}/upload")
    assert neither.status_code == 400 and "file is required" in neither.json()["message"]
    assert _static_files(media_root, "reels") == []
    assert db.query(models.Reel).filter_by(video_uid=uid).one().video_url in (None, "")


def test_lifecycle_ffmpeg_join_failure_cleans_up_and_keeps_published_media(client, make_user, db, media_root,
                                                                           clipsrc, monkeypatch):
    from app.services import clip_service

    client.login(make_user())
    published = client.post("/api/reels", files={"file": _f(clipsrc, "blue.mp4")}, data={"title": "Live"})
    assert published.status_code == 201
    live_file = _path(db.query(models.Reel).filter_by(video_uid=published.json()["video_uid"]).one().video_url)
    uid = _life(client)
    real_run = clip_service._run

    def broken_join(command, *, detail):
        if detail == "Could not join video clips":                 # a real FFmpeg failure at the join step
            command = command[:-1] + ["-c:v", "no_such_codec", command[-1]]
        return real_run(command, detail=detail)

    monkeypatch.setattr(clip_service, "_run", broken_join)
    present = _static_files(media_root, "reels")
    r = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "red.mp4", "green.mp4"))
    assert r.status_code == 400 and r.json()["message"].startswith("Could not join video clips"), r.text
    assert _static_files(media_root, "reels") == present                    # clips + partial output removed
    assert live_file.is_file()                                              # published media untouched
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert not row.video_url and row.upload_status != "PROCESSING"


def test_lifecycle_single_file_after_clips_drops_the_clip_list(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    uid = _life(client)
    assert client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "red.mp4", "green.mp4")).status_code == 200
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "gray.mp4")}).status_code == 200
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert "clips" not in (row.editor_state or {}) and abs(row.duration_seconds - 2.0) < 0.3
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    assert client.post(f"/api/reels/{uid}/publish").status_code == 200


# ================================================================ 28 Dec: zoom / position / rotation / crop
# The app warned "zoom, position and rotation aren't supported on reels with
# several clips": clip_settings refused those keys, editor_state had no
# position, and malformed edits were only "skipped" while the reel published.

QUAD = {"red": (255, 0, 0), "lime": (0, 255, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0)}


def _region(url, at, x0, y0, x1, y1):
    from PIL import Image
    out = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(_path(url)), "-frames:v", "1",
                          "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True)
    img = Image.open(io.BytesIO(out.stdout)).convert("RGB")
    w, h = img.size
    px = list(img.crop((int(x0 * w), int(y0 * h), int(x1 * w), int(y1 * h))).resize((8, 8)).getdata())
    return tuple(sum(p[i] for p in px) / len(px) for i in range(3))


def _is(colour, rgb, tol=70):
    return all(abs(a - b) <= tol for a, b in zip(rgb, QUAD[colour]))


def _fills(url, colour, at=1.0):
    return all(_is(colour, _region(url, at, *box)) for box in
               ((0.05, 0.05, 0.45, 0.45), (0.55, 0.05, 0.95, 0.45), (0.05, 0.55, 0.45, 0.95), (0.55, 0.55, 0.95, 0.95)))


@pytest.mark.parametrize("state,expect", [
    ({"zoom": 2, "position": {"x": 0.25, "y": 0.25}}, "red"),
    ({"zoom": 2, "position": {"x": 0.75, "y": 0.75}}, "yellow"),
    ({"zoom": 2, "position": {"x": 0.9, "y": 0.1}}, "lime"),           # clamped to the frame edge
    ({"crop": {"x": 0, "y": 0.5, "width": 0.5, "height": 0.5}}, "blue"),
])
def test_zoom_position_and_crop_are_rendered(client, make_user, db, media_root, clipsrc, state, expect):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "quad.mp4")},
                    data={"title": "t", "editor_state": json.dumps(state)})
    assert r.status_code == 201, r.text
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert _fills(reel.video_url, expect) and reel.editor_state == state


def test_rotation_turns_the_frame(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "quad.mp4")},
                    data={"title": "t", "editor_state": json.dumps({"rotation": 90})})
    assert r.status_code == 201, r.text
    url = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one().video_url
    info = _probe(url)
    assert (info["width"], info["height"]) == (568, 320)                     # portrait -> landscape
    assert _is("blue", _region(url, 1.0, 0.05, 0.05, 0.45, 0.45))           # clockwise: bottom-left -> top-left
    assert _is("red", _region(url, 1.0, 0.55, 0.05, 0.95, 0.45))            # top-left -> top-right


@pytest.mark.parametrize("state,needle", [
    ({"zoom": "big"}, "zoom"), ({"zoom": 9}, "zoom"), ({"zoom": True}, "zoom"),
    ({"position": {"x": 0.2, "y": 0.5}}, "needs zoom"), ({"zoom": 2, "position": {"x": 1.4, "y": 0.5}}, "position.x"),
    ({"position": [0.2, 0.5]}, "position"), ({"rotation": "left"}, "rotation"),
    ({"crop": {"x": 0.8, "y": 0, "width": 0.5, "height": 1}}, "crop"), ({"crop": {"x": 0}}, "crop"),
    ({"trim": {"start": 3, "end": 1}}, "trim"), ({"effects": {"glow": True}}, "glow"),
    ({"texts": [{"text": " "}]}, "texts"), ({"audio": {"volume": 7}}, "audio.volume"), ({"playback_speed": 9}, "playback_speed"),
])
def test_edits_that_cant_be_applied_are_400_and_save_nothing(client, make_user, db, media_root, clipsrc, state, needle):
    client.login(make_user())
    r = client.post("/api/reels", files={"file": _f(clipsrc, "quad.mp4")}, data={"title": "t", "editor_state": json.dumps(state)})
    assert r.status_code == 400 and needle in r.json()["message"], r.text
    assert db.query(models.Reel).count() == 0 and _static_files(media_root, "reels") == []
    v = client.post("/api/videos", files={"file": _f(clipsrc, "quad_land.mp4")}, data={"title": "t", "editor_state": json.dumps(state)})
    assert v.status_code == 400 and db.query(models.Video).count() == 0

    uid = _life(client)
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "quad.mp4")}).status_code == 200
    ok = {"zoom": 2, "position": {"x": 0.25, "y": 0.75}}
    assert client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": ok}).status_code == 200
    bad = client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": state})
    assert bad.status_code == 400 and needle in bad.json()["message"]
    assert db.query(models.Reel).filter_by(video_uid=uid).one().editor_state == ok      # previous state kept


def test_edits_survive_fetch_complete_publish_and_rerender(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    uid = _life(client)
    assert client.put(f"/api/reels/{uid}/upload", files={"file": _f(clipsrc, "quad.mp4")}).status_code == 200
    state = {"zoom": 2, "position": {"x": 0.25, "y": 0.75}, "filters": [{"name": "cool"}]}
    assert client.put(f"/api/reels/{uid}/editor-state", json={"editor_state": state}).status_code == 200
    assert client.get(f"/api/reels/{uid}/editor-state").json()["editor_state"] == state
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    pub = client.post(f"/api/reels/{uid}/publish")
    assert pub.status_code == 200 and pub.json()["render"]["skipped"] == []
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert row.editor_state == state and _fills(row.video_url, "blue")
    assert "zoom x2 at (0.25, 0.75)" in pub.json()["render"]["applied"]
    r = client.put(f"/api/reels/uid/{uid}/metadata", json={"editor_state": {"zoom": 2, "position": {"x": 0.75, "y": 0.25}}})
    assert r.status_code == 200
    db.refresh(row)
    assert _fills(row.video_url, "lime")                                     # re-rendered from the original upload


def test_multi_clip_reel_applies_zoom_position_rotation_and_crop_per_clip(client, make_user, db, media_root, clipsrc):
    client.login(make_user())
    uid = _life(client)
    settings = [{"zoom": 2, "position": {"x": 0.25, "y": 0.25}},              # red quadrant
                {"rotation": 180, "keep_audio": False},                       # upside down: yellow top-left
                {"crop": {"x": 0.5, "y": 0.5, "width": 0.5, "height": 0.5}}]  # yellow quadrant
    r = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "quad.mp4", "quad.mp4", "quad.mp4"),
                   data={"clip_settings": json.dumps(settings)})
    assert r.status_code == 200, r.text
    row = db.query(models.Reel).filter_by(video_uid=uid).one()
    url = row.video_url
    assert _fills(url, "red", 1.0)
    assert _is("yellow", _region(url, 3.0, 0.05, 0.05, 0.45, 0.45)) and _is("red", _region(url, 3.0, 0.55, 0.55, 0.95, 0.95))
    assert _fills(url, "yellow", 5.0)
    assert [(c["zoom"], c["position"], c["rotation"], c["crop"]) for c in row.editor_state["clips"]] == [
        (2.0, [0.25, 0.25], None, None), (None, None, 180.0, None), (None, None, None, [0.5, 0.5, 0.5, 0.5])]
    assert abs(_probe(url)["duration"] - 6.0) < 0.3
    assert client.post(f"/api/reels/{uid}/complete").status_code == 200
    assert client.post(f"/api/reels/{uid}/publish").status_code == 200


@pytest.mark.parametrize("settings,needle", [
    ([{"zoom": "x"}, {}], "clip_settings[0].zoom"), ([{}, {"position": {"x": 0.1, "y": 0.5}}], "needs zoom"),
    ([{"rotation": 400}, {}], "clip_settings[0].rotation"), ([{"crop": {"x": 0.9, "y": 0, "width": 0.5, "height": 1}}, {}], "crop"),
    ([{"shake": 1}, {}], "unknown field"),
])
def test_invalid_per_clip_transforms_are_400(client, make_user, db, media_root, clipsrc, settings, needle):
    client.login(make_user())
    uid = _life(client)
    r = client.put(f"/api/reels/{uid}/upload", files=_clips(clipsrc, "quad.mp4", "quad.mp4"),
                   data={"clip_settings": json.dumps(settings)})
    assert r.status_code == 400 and needle in r.json()["message"], r.text
    assert _static_files(media_root, "reels") == []
    assert not db.query(models.Reel).filter_by(video_uid=uid).one().video_url


def test_long_video_lifecycle_upload_joins_clips(client, make_user, db, media_root, clipsrc):
    """PUT /api/videos/{video_uid}/upload took one file only (clips: 422, and
    the first version of this fix answered 500 reading file.content_type)."""
    client.login(make_user())
    uid = client.post("/api/videos/initiate", data={"title": "Two clips"}).json()["video_uid"]
    r = client.put(f"/api/videos/{uid}/upload", files=_clips(clipsrc, "quad_land.mp4", "land1.mp4"),
                   data={"clip_settings": json.dumps([{"zoom": 2, "position": {"x": 0.75, "y": 0.75}}, {"filter_id": 5}])})
    assert r.status_code == 200, r.text
    row = db.query(models.Video).filter_by(video_uid=uid).one()
    assert row.mime_type == "video/mp4" and abs(row.duration_seconds - 4.0) < 0.3
    assert _fills(row.video_url, "yellow", 1.0) and len(row.editor_state["clips"]) == 2
    assert client.post(f"/api/videos/{uid}/complete").status_code == 200
    assert client.post(f"/api/videos/{uid}/publish").status_code == 200
    portrait = client.post("/api/videos/initiate", data={"title": "Portrait"}).json()["video_uid"]
    bad = client.put(f"/api/videos/{portrait}/upload", files=_clips(clipsrc, "quad_land.mp4", "quad.mp4"))
    assert bad.status_code == 400 and "horizontal" in bad.json()["message"]

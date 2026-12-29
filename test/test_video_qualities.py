"""GET quality APIs for Reels and long Videos — real FFmpeg renditions."""

import subprocess
from pathlib import Path

import pytest

from app import models
from app.services import media_service, video_quality_service as vqs


def _make_clip(path: Path, width: int, height: int, seconds: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate=15:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(path)],
        check=True, capture_output=True,
    )


@pytest.fixture()
def static_root(tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    monkeypatch.setattr(vqs, "STATIC_ROOT", tmp_path)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    return tmp_path


def _probe(path: Path):
    return vqs.probe_dimensions(path)


def test_reel_qualities_generated_without_upscaling(client, make_user, make_reel, static_root):
    owner, viewer = make_user("owner"), make_user("viewer")
    # 368x640 portrait reel: short side 368 -> 144p, 240p, 360p only.
    _make_clip(static_root / "reels" / "src.mp4", 368, 640)
    reel = make_reel(owner, video_url="/static/reels/src.mp4", video_uid="reel-q-1")
    client.login(viewer)

    first = client.get(f"/api/reels/uid/{reel.video_uid}/qualities")
    assert first.status_code == 200, first.text
    body = first.json()
    # Nothing is returned as playable before FFmpeg has produced it.
    assert body["qualities"] == [] and body["status"] == "processing"
    assert body["processing_qualities"] == ["144p", "240p", "360p"]
    assert body["unavailable_qualities"] == ["480p", "720p"]
    assert body["source"]["quality"] == "368p"

    # BackgroundTasks have run by now (TestClient runs them before returning).
    ready = client.get(f"/api/reels/uid/reel-q-1/qualities").json()
    assert ready["status"] == "ready"
    assert ready["available_qualities"] == ["144p", "240p", "360p"]
    assert ready["max_quality"] == "360p"
    for q in ready["qualities"]:
        target = int(q["quality"][:-1])
        assert f"/variants/reels/{reel.video_uid}/" in q["url"]      # the URL never shows the numeric id
        file = static_root / q["url"].split("/static/", 1)[1]
        assert file.is_file() and file.stat().st_size == q["file_size"] > 0
        w, h = _probe(file)
        assert (w, h) == (q["width"], q["height"])
        assert min(w, h) == target and h > w  # portrait preserved
        assert w % 2 == 0 and h % 2 == 0
        assert q["mime_type"] == "video/mp4"

    one = client.get(f"/api/reels/uid/{reel.video_uid}/qualities?quality=240p")
    assert one.status_code == 200 and one.json()["quality"] == "240p"
    assert client.get(f"/api/reels/uid/{reel.video_uid}/qualities?quality=720p").status_code == 404
    assert client.get(f"/api/reels/uid/{reel.video_uid}/qualities?quality=1080p").status_code == 400


def test_video_qualities_landscape(client, db, make_user, static_root):
    owner = make_user("owner")
    _make_clip(static_root / "videos" / "long.mp4", 854, 480)
    video = models.Video(user_id=owner.id, video_uid="vid-q-1", title="t",
                         video_url="/static/videos/long.mp4", file_size=1)
    db.add(video)
    db.commit()
    client.login(owner)
    assert client.get(f"/api/videos/uid/{video.video_uid}/qualities").json()["processing_qualities"] == [
        "144p", "240p", "360p", "480p"]
    body = client.get("/api/videos/uid/vid-q-1/qualities").json()
    assert body["available_qualities"] == ["144p", "240p", "360p", "480p"]
    assert body["unavailable_qualities"] == ["720p"]
    q480 = next(q for q in body["qualities"] if q["quality"] == "480p")
    assert (q480["width"], q480["height"]) == (854, 480)
    # Rows are reused, not regenerated.
    assert db.query(models.MediaVariant).filter_by(content_type="video", content_id=video.id).count() == 4


def test_720p_source_gets_full_ladder(client, db, make_user, static_root):
    owner = make_user("o")
    _make_clip(static_root / "videos" / "hd.mp4", 1280, 720, seconds=0.5)
    video = models.Video(user_id=owner.id, video_uid="vid-hd", video_url="/static/videos/hd.mp4", file_size=1)
    db.add(video)
    db.commit()
    client.login(owner)
    client.get("/api/videos/uid/vid-hd/qualities")
    body = client.get("/api/videos/uid/vid-hd/qualities").json()
    assert body["available_qualities"] == ["144p", "240p", "360p", "480p", "720p"]
    assert body["unavailable_qualities"] == []


def test_no_fake_urls_for_remote_or_missing_source(client, db, make_user, make_reel, static_root):
    owner = make_user("o")
    client.login(owner)
    remote = make_reel(owner, video_url="https://cdn.example.com/r.mp4")
    body = client.get(f"/api/reels/uid/{remote.video_uid}/qualities").json()
    assert body["status"] == "unavailable" and body["qualities"] == []
    assert body["unavailable_qualities"] == vqs.SUPPORTED_QUALITIES and body["reason"]
    missing = make_reel(owner, video_url="/static/reels/missing.mp4")
    assert client.get(f"/api/reels/uid/{missing.video_uid}/qualities").json()["qualities"] == []
    assert db.query(models.MediaVariant).count() == 0


def test_tiny_source_offers_nothing_and_failed_jobs_are_hidden(client, db, make_user, make_reel, static_root, monkeypatch):
    owner = make_user("o")
    client.login(owner)
    _make_clip(static_root / "reels" / "tiny.mp4", 128, 96, seconds=0.5)
    tiny = make_reel(owner, video_url="/static/reels/tiny.mp4")
    body = client.get(f"/api/reels/uid/{tiny.video_uid}/qualities").json()
    assert body["qualities"] == [] and body["unavailable_qualities"] == vqs.SUPPORTED_QUALITIES

    _make_clip(static_root / "reels" / "ok.mp4", 320, 240, seconds=0.5)
    reel = make_reel(owner, video_url="/static/reels/ok.mp4")
    def boom(*a, **k):
        raise RuntimeError("encoder exploded")
    monkeypatch.setattr(vqs, "transcode", boom)
    client.get(f"/api/reels/uid/{reel.video_uid}/qualities")
    body = client.get(f"/api/reels/uid/{reel.video_uid}/qualities").json()
    assert body["qualities"] == [] and body["failed_qualities"] == ["144p", "240p"]
    assert body["status"] == "failed"


def test_visibility_rules(client, db, make_user, make_reel, static_root):
    owner, stranger = make_user("o"), make_user("s")
    video = models.Video(user_id=owner.id, video_uid="priv", visibility="private",
                         video_url="/static/videos/x.mp4", file_size=1)
    db.add(video)
    db.commit()
    client.login(stranger)
    assert client.get("/api/videos/uid/priv/qualities").status_code == 404
    assert client.get("/api/videos/999/qualities").status_code == 404
    assert client.get("/api/reels/999/qualities").status_code == 404


# ==========================================================================
# 10-second skip (double-tap) for long videos
# ==========================================================================
import uuid as _uuid


def _long_video(db, owner, duration=600.0, visibility="public", url="/static/videos/long.mp4"):
    video = models.Video(user_id=owner.id, video_uid=str(_uuid.uuid4()), title="Long video", video_url=url,
                         upload_status="PUBLISHED", visibility=visibility, orientation="horizontal", file_size=1,
                         duration_seconds=duration, tags=[], tag_user_ids=[])
    db.add(video); db.commit()
    return video


def _skip(client, video, **body):
    return client.post(f"/api/videos/uid/{video.video_uid}/playback/skip", json=body)


@pytest.mark.parametrize("body,expected", [
    ({"current_position_seconds": 100, "direction": "forward"}, 110),
    ({"current_position_seconds": 100, "side": "right"}, 110),
    ({"current_position_seconds": 100, "direction": "backward"}, 90),
    ({"current_position_seconds": 100, "side": "left"}, 90),
    ({"current_position_seconds": 12.345, "direction": "forward"}, 22.345),
])
def test_skip_forward_and_backward(client, db, make_user, body, expected):
    video = _long_video(db, make_user(f"sk_{len(str(body))}_{expected}".replace(".", "")))
    r = _skip(client, video, **body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["position_seconds"] == expected and out["skip_seconds"] == 10
    assert abs(out["skipped_seconds"]) == 10 and out["clamped"] is False
    assert out["direction"] == ("forward" if expected > body["current_position_seconds"] else "backward")
    assert out["side"] == ("right" if out["direction"] == "forward" else "left")
    assert out["duration_seconds"] == 600 and out["remaining_seconds"] == round(600 - expected, 3)


@pytest.mark.parametrize("current,direction,position,moved,at_start,at_end", [
    (595, "forward", 600, 5, False, True),        # near the end: only 5 s left
    (600, "forward", 600, 0, False, True),        # already at the end
    (600.4, "forward", 600, 0, False, True),      # player reported just past the end
    (4, "backward", 0, -4, True, False),          # near the start
    (0, "backward", 0, 0, True, False),           # already at 0
    (10, "backward", 0, -10, True, False),        # exactly to 0, full skip
    (590, "forward", 600, 10, False, True),       # exactly to the end, full skip
])
def test_skip_boundaries(client, db, make_user, current, direction, position, moved, at_start, at_end):
    video = _long_video(db, make_user(f"sb_{direction}_{str(current).replace('.', '_')}"))
    out = _skip(client, video, current_position_seconds=current, direction=direction).json()
    assert out["position_seconds"] == position and out["skipped_seconds"] == moved
    assert out["at_start"] is at_start and out["at_end"] is at_end
    assert out["clamped"] is (abs(moved) < 10)
    assert 0 <= out["position_seconds"] <= out["duration_seconds"]


def test_skip_short_video_and_repeated_taps(client, db, make_user):
    video = _long_video(db, make_user("sk_short"), duration=7.5)
    out = _skip(client, video, current_position_seconds=3, direction="forward").json()
    assert out["position_seconds"] == 7.5 and out["skipped_seconds"] == 4.5
    out = _skip(client, video, current_position_seconds=3, direction="backward").json()
    assert out["position_seconds"] == 0 and out["skipped_seconds"] == -3
    # consecutive double-taps: feed each new position back in
    long = _long_video(db, make_user("sk_repeat"))
    position = 0.0
    for _ in range(3):
        position = _skip(client, long, current_position_seconds=position, side="right").json()["position_seconds"]
    assert position == 30


@pytest.mark.parametrize("body,fragment", [
    ({"current_position_seconds": -1, "direction": "forward"}, "greater than or equal to 0"),
    ({"current_position_seconds": 700, "direction": "forward"}, "past the end"),
    ({"current_position_seconds": 10}, "direction"),
    ({"current_position_seconds": 10, "direction": "sideways"}, "'forward' or 'backward'"),
    ({"current_position_seconds": 10, "side": "middle"}, "'right' or 'left'"),
    ({"current_position_seconds": 10, "side": "right", "direction": "backward"}, "means forward"),
    ({"direction": "forward"}, "Field required"),
    ({"current_position_seconds": "abc", "direction": "forward"}, "valid number"),
    ({"current_position_seconds": 10, "direction": "forward", "quality": "999p"}, "quality"),
])
def test_skip_validation(client, db, make_user, body, fragment):
    video = _long_video(db, make_user(f"sv_{abs(hash(str(body))) % 10**8}"))
    r = _skip(client, video, **body)
    assert r.status_code == 400 and fragment in r.json()["message"], r.text


def test_skip_access_and_unknown_duration(client, db, make_user):
    owner, other = make_user("sa_owner"), make_user("sa_other")
    private = _long_video(db, owner, visibility="private")
    client.login(other)
    assert _skip(client, private, current_position_seconds=0, direction="forward").status_code == 404
    client.login(owner)
    assert _skip(client, private, current_position_seconds=0, direction="forward").json()["position_seconds"] == 10
    client.login(None)                                              # logged out: public videos only
    public = _long_video(db, owner)
    assert _skip(client, public, current_position_seconds=0, direction="forward").status_code == 200
    r = client.post("/api/videos/uid/no-such-video/playback/skip", json={"current_position_seconds": 0, "direction": "forward"})
    assert r.status_code == 404
    r = client.post(f"/api/videos/uid/{public.video_uid}/playback/skip", json={"current_position_seconds": 50, "side": "left"})
    assert r.status_code == 200 and r.json()["position_seconds"] == 40              # numeric id route
    unknown = _long_video(db, owner, duration=None)
    r = _skip(client, unknown, current_position_seconds=0, direction="forward")
    assert r.status_code == 409 and "duration" in r.json()["message"]


def test_skip_keeps_the_quality_being_played(client, db, make_user):
    video = _long_video(db, make_user("sq_owner"))
    db.add(models.MediaVariant(content_type="video", content_id=video.id, quality="720p", status="ready",
                               source_url=video.video_url, url="/static/variants/v_720p.mp4", width=1280, height=720))
    db.add(models.MediaVariant(content_type="video", content_id=video.id, quality="360p", status="processing",
                               source_url=video.video_url))
    db.add(models.MediaVariant(content_type="video", content_id=video.id, quality="480p", status="ready",
                               source_url="/static/videos/old-source.mp4", url="/static/variants/old_480p.mp4"))
    db.commit()
    out = _skip(client, video, current_position_seconds=60, direction="forward", quality="720p").json()
    assert out["position_seconds"] == 70
    assert out["playback"] == {"quality": "720p", "url": "/static/variants/v_720p.mp4", "width": 1280, "height": 720}
    out = _skip(client, video, current_position_seconds=60, direction="forward", quality="original").json()
    assert out["playback"]["url"] == video.video_url
    assert _skip(client, video, current_position_seconds=60, direction="forward", quality="auto").json()["playback"] is None
    r = _skip(client, video, current_position_seconds=60, direction="forward", quality="360p")
    assert r.status_code == 404 and "still being generated" in r.json()["message"]
    r = _skip(client, video, current_position_seconds=60, direction="forward", quality="1080p")   # not on the ladder
    assert r.status_code == 400 and "quality must be" in r.json()["message"]
    r = _skip(client, video, current_position_seconds=60, direction="forward", quality="480p")   # stale rendition
    assert r.status_code == 404
    # the skip never queues a transcode
    assert db.query(models.MediaVariant).filter_by(content_type="video", content_id=video.id).count() == 3

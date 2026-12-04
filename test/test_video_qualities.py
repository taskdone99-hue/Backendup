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

    first = client.get(f"/api/reels/{reel.id}/qualities")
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
        file = static_root / q["url"].split("/static/", 1)[1]
        assert file.is_file() and file.stat().st_size == q["file_size"] > 0
        w, h = _probe(file)
        assert (w, h) == (q["width"], q["height"])
        assert min(w, h) == target and h > w  # portrait preserved
        assert w % 2 == 0 and h % 2 == 0
        assert q["mime_type"] == "video/mp4"

    one = client.get(f"/api/reels/{reel.id}/qualities?quality=240p")
    assert one.status_code == 200 and one.json()["quality"] == "240p"
    assert client.get(f"/api/reels/{reel.id}/qualities?quality=720p").status_code == 404
    assert client.get(f"/api/reels/{reel.id}/qualities?quality=1080p").status_code == 400


def test_video_qualities_landscape(client, db, make_user, static_root):
    owner = make_user("owner")
    _make_clip(static_root / "videos" / "long.mp4", 854, 480)
    video = models.Video(user_id=owner.id, video_uid="vid-q-1", title="t",
                         video_url="/static/videos/long.mp4", file_size=1)
    db.add(video)
    db.commit()
    client.login(owner)
    assert client.get(f"/api/videos/{video.id}/qualities").json()["processing_qualities"] == [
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
    body = client.get(f"/api/reels/{remote.id}/qualities").json()
    assert body["status"] == "unavailable" and body["qualities"] == []
    assert body["unavailable_qualities"] == vqs.SUPPORTED_QUALITIES and body["reason"]
    missing = make_reel(owner, video_url="/static/reels/missing.mp4")
    assert client.get(f"/api/reels/{missing.id}/qualities").json()["qualities"] == []
    assert db.query(models.MediaVariant).count() == 0


def test_tiny_source_offers_nothing_and_failed_jobs_are_hidden(client, db, make_user, make_reel, static_root, monkeypatch):
    owner = make_user("o")
    client.login(owner)
    _make_clip(static_root / "reels" / "tiny.mp4", 128, 96, seconds=0.5)
    tiny = make_reel(owner, video_url="/static/reels/tiny.mp4")
    body = client.get(f"/api/reels/{tiny.id}/qualities").json()
    assert body["qualities"] == [] and body["unavailable_qualities"] == vqs.SUPPORTED_QUALITIES

    _make_clip(static_root / "reels" / "ok.mp4", 320, 240, seconds=0.5)
    reel = make_reel(owner, video_url="/static/reels/ok.mp4")
    def boom(*a, **k):
        raise RuntimeError("encoder exploded")
    monkeypatch.setattr(vqs, "transcode", boom)
    client.get(f"/api/reels/{reel.id}/qualities")
    body = client.get(f"/api/reels/{reel.id}/qualities").json()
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

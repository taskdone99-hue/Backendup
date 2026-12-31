"""Async media processing: 202 uploads, job status, retries, cleanup,
chunked uploads, and the background worker."""

import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models
from app.services import media_jobs, media_service, video_quality_service as vqs

ASYNC = {"Prefer": "respond-async"}


def _clip(path: Path, w: int, h: int, seconds: float = 1.0) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=15:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
        check=True, capture_output=True)
    return path.read_bytes()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("clips")
    return {
        "landscape": _clip(d / "l.mp4", 320, 180),
        "portrait": _clip(d / "p.mp4", 180, 320),
    }


@pytest.fixture()
def media_root(tmp_path, monkeypatch):
    root = tmp_path / "static"
    root.mkdir()
    monkeypatch.setattr(media_service, "STATIC_ROOT", root)
    monkeypatch.setattr(vqs, "STATIC_ROOT", root)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "0")
    return root


@pytest.fixture()
def run_jobs(db):
    """Process due jobs exactly like a worker thread would."""
    factory = sessionmaker(bind=db.get_bind())

    def _run():
        n = media_jobs.run_pending(factory)
        db.expire_all()
        return n
    return _run


def _file(url: str, root: Path) -> Path:
    return root / url.split("/static/", 1)[1]


def test_reel_async_upload_returns_202_then_publishes(client, db, make_user, clips, media_root, run_jobs):
    owner, viewer = make_user("owner"), make_user("viewer")
    client.login(owner)
    r = client.post("/api/reels", files={"file": ("r.mp4", clips["portrait"], "video/mp4")},
                    data={"title": "Test title", "caption": "hello"}, headers=ASYNC)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "queued" and body["progress"] == 0
    assert body["upload_status"] == "PROCESSING" and body["content_type"] == "reel"
    assert r.headers["location"] == f"/api/media/jobs/{body['upload_id']}"
    assert body["reel"]["caption"] == "hello" and body["reel"]["thumbnail_url"] is None
    assert body["media"]["video_url"] and _file(body["media"]["video_url"], media_root).is_file()
    reel_uid = body["reel"]["video_uid"]
    assert body["content_uid"] == reel_uid and "record_id" not in body
    reel_id = db.query(models.Reel).filter_by(video_uid=reel_uid).one().id

    # Hidden from other people while processing.
    client.login(viewer)
    assert client.get(f"/api/reels/uid/{reel_uid}").status_code == 404

    assert run_jobs() == 1
    client.login(owner)
    status = client.get(f"/api/media/jobs/{body['upload_id']}").json()
    assert status["status"] == "completed" and status["progress"] == 100
    assert status["upload_status"] == "PUBLISHED" and status["attempts"] == 1
    assert status["media"]["duration_seconds"] == pytest.approx(1.0, abs=0.2)
    assert _file(status["media"]["thumbnail_url"], media_root).is_file()

    client.login(viewer)
    reel = client.get(f"/api/reels/uid/{reel_uid}").json()
    assert reel["thumbnail_url"] == status["media"]["thumbnail_url"]


def test_sync_default_is_unchanged(client, make_user, clips, media_root):
    client.login(make_user("u"))
    r = client.post("/api/reels", files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"})
    assert r.status_code == 201
    assert r.json()["thumbnail_url"] is not None


def test_env_flag_makes_async_the_default(client, make_user, clips, media_root, monkeypatch):
    monkeypatch.setenv("MEDIA_ASYNC_PROCESSING", "1")
    client.login(make_user("u"))
    assert client.post("/api/reels", files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"}).status_code == 202
    assert client.post("/api/reels?processing=sync",
                       files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"}).status_code == 201


def test_custom_thumbnail_is_kept(client, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    r = client.post("/api/reels", headers=ASYNC, files={
        "file": ("r.mp4", clips["portrait"], "video/mp4"),
        "thumbnail": ("t.png", b"\x89PNG\r\n\x1a\nxx", "image/png")}, data={"title": "Test title"})
    custom = r.json()["media"]["thumbnail_url"]
    assert custom and "/thumbnails/" in custom
    run_jobs()
    assert client.get(f"/api/media/jobs/{r.json()['upload_id']}").json()["media"]["thumbnail_url"] == custom


def test_long_video_async_valid_and_invalid(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    ok = client.post("/api/videos", headers=ASYNC, data={"title": "t"},
                     files={"file": ("v.mp4", clips["landscape"], "video/mp4")})
    bad = client.post("/api/videos", headers=ASYNC, data={"title": "t"},
                      files={"file": ("v.mp4", clips["portrait"], "video/mp4")})
    assert ok.status_code == bad.status_code == 202
    assert ok.json()["video"]["upload_status"] == "PROCESSING"
    bad_file = _file(bad.json()["media"]["video_url"], media_root)
    assert run_jobs() == 2

    good = client.get(f"/api/media/jobs/{ok.json()['upload_id']}").json()
    assert good["status"] == "completed" and good["upload_status"] == "PUBLISHED"
    assert (good["media"]["width"], good["media"]["height"]) == (320, 180)
    assert "record_id" not in ok.json()                          # long videos: UID only
    video = db.query(models.Video).filter_by(video_uid=ok.json()["content_uid"]).one()
    assert video.orientation == "horizontal" and video.aspect_ratio == "320:180" and video.file_size > 0

    failed = client.get(f"/api/media/jobs/{bad.json()['upload_id']}").json()
    assert failed["status"] == "failed" and failed["upload_status"] == "FAILED"
    assert "horizontal" in failed["error"] and failed["attempts"] == 1  # permanent: no retries
    assert not bad_file.exists()  # cleaned up at once
    # retry is refused: the file is gone
    assert client.post(f"/api/media/jobs/{bad.json()['upload_id']}/retry").status_code == 409


def test_transient_failures_retry_with_backoff_then_manual_retry(client, db, make_user, clips, media_root,
                                                                 run_jobs, monkeypatch):
    client.login(make_user("u"))
    r = client.post("/api/reels", headers=ASYNC, files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"})
    upload_id = r.json()["upload_id"]
    real = media_service.generate_video_thumbnail
    monkeypatch.setattr(media_service, "generate_video_thumbnail", lambda *a, **k: (_ for _ in ()).throw(OSError("disk hiccup")))

    def make_due():
        job = db.query(models.MediaProcessingJob).filter_by(upload_id=upload_id).one()
        job.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    run_jobs()
    job = db.query(models.MediaProcessingJob).filter_by(upload_id=upload_id).one()
    assert job.status == "queued" and job.attempts == 1 and "disk hiccup" in job.error
    assert job.next_attempt_at is not None
    assert run_jobs() == 0  # not due yet (backoff)
    make_due(); run_jobs()
    make_due(); run_jobs()
    status = client.get(f"/api/media/jobs/{upload_id}").json()
    assert status["status"] == "failed" and status["attempts"] == 3 and status["upload_status"] == "FAILED"
    assert _file(status["media"]["video_url"], media_root).is_file()  # kept for retry

    monkeypatch.setattr(media_service, "generate_video_thumbnail", real)
    rr = client.post(f"/api/media/jobs/{upload_id}/retry")
    assert rr.status_code == 202 and rr.json()["status"] == "queued"
    assert client.post(f"/api/media/jobs/{upload_id}/retry").status_code == 409  # not failed
    run_jobs()
    done = client.get(f"/api/media/jobs/{upload_id}").json()
    assert done["status"] == "completed" and done["upload_status"] == "PUBLISHED"


def test_stale_jobs_are_requeued_and_old_failures_cleaned(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    r = client.post("/api/reels", headers=ASYNC, files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"})
    job = db.query(models.MediaProcessingJob).filter_by(upload_id=r.json()["upload_id"]).one()
    job.status, job.attempts = "processing", 1
    job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.commit()
    assert media_jobs.recover_stale(db) == 1
    db.refresh(job)
    assert job.status == "queued"
    run_jobs()
    db.refresh(job)
    assert job.status == "completed"

    # A long-failed job's original is purged, abandoned chunk parts too.
    r2 = client.post("/api/reels", headers=ASYNC, files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"})
    j2 = db.query(models.MediaProcessingJob).filter_by(upload_id=r2.json()["upload_id"]).one()
    reel = db.query(models.Reel).get(j2.target_id)
    j2.status, reel.upload_status = "failed", "FAILED"
    j2.completed_at = datetime.now(timezone.utc) - timedelta(days=2)
    db.commit()
    part = media_jobs.chunk_dir() / "reel-old.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"x")
    os.utime(part, (time.time() - 3 * 86400,) * 2)
    assert media_jobs.cleanup(db)["removed_files"] == 2
    assert not _file(j2.source_url, media_root).exists() and not part.exists()
    assert _file(job.source_url, media_root).exists()  # healthy upload untouched


def test_deleted_reel_while_queued_fails_cleanly(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    r = client.post("/api/reels", headers=ASYNC, files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"})
    reel = db.query(models.Reel).filter_by(video_uid=r.json()["content_uid"]).one()
    db.delete(reel)
    db.commit()
    run_jobs()
    job = db.query(models.MediaProcessingJob).filter_by(upload_id=r.json()["upload_id"]).one()
    assert job.status == "failed" and "deleted" in job.error
    assert not _file(job.source_url, media_root).exists()


def test_lifecycle_async_upload_complete_gate(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    uid = client.post("/api/videos/initiate", data={"title": "x"}).json()["video_uid"]
    r = client.put(f"/api/videos/{uid}/upload?processing=async",
                   files={"file": ("v.mp4", clips["landscape"], "video/mp4")})
    assert r.status_code == 202, r.text
    assert r.json()["video_uid"] == uid and r.json()["upload_status"] == "PROCESSING"
    assert client.post(f"/api/videos/{uid}/complete").status_code == 409  # still processing
    st = client.get(f"/api/videos/{uid}/status").json()
    assert st["processing"]["status"] == "queued"
    run_jobs()
    st = client.get(f"/api/videos/{uid}/status").json()
    assert st["processing"]["status"] == "completed" and st["thumbnail_url"]
    assert st["upload_status"] == "PROCESSING"  # lifecycle semantics unchanged
    assert client.post(f"/api/videos/{uid}/complete").json()["upload_status"] == "READY"
    assert client.post(f"/api/videos/{uid}/publish").status_code == 200


def test_reupload_supersedes_queued_job(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    first = client.put(f"/api/reels/{uid}/upload", headers=ASYNC,
                       files={"file": ("a.mp4", clips["portrait"], "video/mp4")}).json()
    second = client.put(f"/api/reels/{uid}/upload", headers=ASYNC,
                        files={"file": ("b.mp4", clips["portrait"], "video/mp4")}).json()
    assert not _file(first["media"]["video_url"], media_root).exists()  # replaced file removed
    run_jobs()
    j1 = db.query(models.MediaProcessingJob).filter_by(upload_id=first["upload_id"]).one()
    j2 = db.query(models.MediaProcessingJob).filter_by(upload_id=second["upload_id"]).one()
    assert j1.status == "failed" and j2.status == "completed"
    reel = db.query(models.Reel).get(j2.target_id)
    assert reel.video_url == second["media"]["video_url"] and reel.upload_status != "FAILED"


def test_chunked_upload_resumable(client, db, make_user, clips, media_root, run_jobs):
    client.login(make_user("u"))
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    data = clips["portrait"]
    total = len(data)
    a, b = total // 3, 2 * total // 3
    url = f"/api/reels/{uid}/upload/chunk"
    h = lambda s, e: {"Content-Range": f"bytes {s}-{e}/{total}", "X-Upload-Content-Type": "video/mp4",
                      "X-File-Name": "clip.mp4", "Content-Type": "application/octet-stream"}

    r1 = client.put(url, content=data[:a], headers=h(0, a - 1))
    assert r1.status_code == 200 and r1.json()["received_bytes"] == a
    assert r1.json()["upload_status"] == "UPLOADING"
    # partial file lives outside the public static folder
    assert not list(media_root.rglob("*.part"))
    # wrong offset -> 409 telling where to resume
    bad = client.put(url, content=data[b:], headers=h(b, total - 1))
    assert bad.status_code == 409 and bad.json()["received_bytes"] == a
    # body shorter than Content-Range -> rejected and rolled back
    short = client.put(url, content=data[a:a + 10], headers=h(a, b - 1))
    assert short.status_code == 400
    assert client.get(url).json()["received_bytes"] == a

    assert client.put(url, content=data[a:b], headers=h(a, b - 1)).status_code == 200
    final = client.put(url, content=data[b:], headers=h(b, total - 1))
    assert final.status_code == 202, final.text
    body = final.json()
    assert body["received_bytes"] == total and body["status"] == "queued"
    assert _file(body["video_url"], media_root).read_bytes() == data
    run_jobs()
    st = client.get(f"/api/reels/{uid}/status").json()
    assert st["processing"]["status"] == "completed" and st["thumbnail_url"]


def test_chunked_upload_validation(client, make_user, media_root):
    owner, other = make_user("o"), make_user("x")
    client.login(owner)
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    url = f"/api/reels/{uid}/upload/chunk"
    assert client.put(url, content=b"x", headers={"Content-Range": "nonsense"}).status_code == 400
    too_big = media_service.MAX_VIDEO_BYTES + 1
    assert client.put(url, content=b"x", headers={"Content-Range": f"bytes 0-0/{too_big}"}).status_code == 400
    assert client.put(url, content=b"x", headers={"Content-Range": "bytes 0-0/10",
                                                   "X-Upload-Content-Type": "image/png"}).status_code == 400
    client.login(other)
    assert client.put(url, content=b"x", headers={"Content-Range": "bytes 0-0/10"}).status_code == 403


def test_job_status_is_owner_only(client, make_user, clips, media_root):
    owner, other = make_user("o"), make_user("x")
    client.login(owner)
    upload_id = client.post("/api/reels", headers=ASYNC,
                            files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Test title"}).json()["upload_id"]
    client.login(other)
    assert client.get(f"/api/media/jobs/{upload_id}").status_code == 404
    assert client.post(f"/api/media/jobs/{upload_id}/retry").status_code == 404
    assert client.get("/api/media/jobs/nope").status_code == 404


def test_qualities_are_pregenerated_after_processing(client, make_user, clips, media_root, run_jobs, monkeypatch):
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "1")
    client.login(make_user("u"))
    r = client.post("/api/videos", headers=ASYNC, data={"title": "t"},
                    files={"file": ("v.mp4", clips["landscape"], "video/mp4")})
    run_jobs()
    st = client.get(f"/api/media/jobs/{r.json()['upload_id']}").json()
    assert [q["quality"] for q in st["media"]["qualities"]] == ["144p"]  # 180p source: no upscaling
    q = client.get(f"/api/videos/uid/{r.json()['content_uid']}/qualities").json()
    assert q["available_qualities"] == ["144p"] and q["status"] == "ready"


def test_worker_thread_processes_jobs(tmp_path, clips, media_root):
    """End to end with the real worker threads on their own engine."""
    engine = create_engine(f"sqlite:///{tmp_path / 'w.db'}", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    s = Session()
    user = models.User(username="w", phone="+15550000001", hashed_password="x", is_active=True) \
        if hasattr(models.User, "phone") else models.User(username="w")
    s.add(user); s.commit()
    (media_root / "reels").mkdir()
    (media_root / "reels" / "w.mp4").write_bytes(clips["portrait"])
    reel = models.Reel(user_id=user.id, video_url="/static/reels/w.mp4", upload_status="PROCESSING", video_uid="w-1")
    s.add(reel); s.commit()
    job = media_jobs.enqueue(s, user_id=user.id, target_type="reel", target_id=reel.id,
                             kind="reel_create", source_url=reel.video_url)
    worker = media_jobs.MediaWorker(Session, threads=2)
    worker.start()
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            s.expire_all()
            if s.get(models.MediaProcessingJob, job.id).status == "completed":
                break
            time.sleep(0.1)
    finally:
        worker.stop()
    s.expire_all()
    assert s.get(models.MediaProcessingJob, job.id).status == "completed"
    assert s.get(models.Reel, reel.id).upload_status == "PUBLISHED"
    s.close()


def test_lifecycle_retry_reprocesses_a_failed_job_once(client, db, make_user, clips, media_root, run_jobs):
    """POST /api/reels/{uid}/retry on a FAILED upload whose file is still stored
    re-queues its processing job (no re-upload), then a second retry is a 409."""
    client.login(make_user("u"))
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    up = client.put(f"/api/reels/{uid}/upload", headers=ASYNC,
                    files={"file": ("a.mp4", clips["portrait"], "video/mp4")}).json()
    job = db.query(models.MediaProcessingJob).filter_by(upload_id=up["upload_id"]).one()
    job.status, job.error = "failed", "ffmpeg crashed"          # a transient failure
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    reel.upload_status = "FAILED"
    db.commit()

    r = client.post(f"/api/reels/{uid}/retry")
    assert r.status_code == 200, r.text
    assert r.json()["upload_status"] == "PROCESSING"
    db.expire_all()
    assert db.query(models.MediaProcessingJob).filter_by(upload_id=up["upload_id"]).one().status == "queued"
    assert client.post(f"/api/reels/{uid}/retry").status_code == 409   # no double retry
    run_jobs()
    st = client.get(f"/api/reels/{uid}/status").json()
    assert st["processing"]["status"] == "completed" and st["upload_status"] == "PROCESSING"
    assert client.post(f"/api/reels/{uid}/complete").json()["upload_status"] == "READY"


# ---------------------------------------------------------------- 21 Dec: reel upload + processing lifecycle

@pytest.fixture(scope="module")
def long_clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("long_clips")
    big = d / "big.mp4"
    subprocess.run(  # 6 s at a constant 30 Mbit/s: ~22 MB, like a phone recording
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=6",
         "-f", "lavfi", "-i", "sine=duration=6", "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "30M",
         "-minrate", "30M", "-maxrate", "30M", "-bufsize", "30M", "-x264-params", "nal-hrd=cbr",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(big)], check=True, capture_output=True)
    return {"12s": _clip(d / "twelve.mp4", 360, 640, seconds=12), "big": big.read_bytes()}


def _lifecycle(client, data: bytes, ctype="video/mp4", headers=None):
    uid = client.post("/api/reels/initiate", data={"title": "Long one"}).json()["reel_uid"]
    r = client.put(f"/api/reels/{uid}/upload", files={"file": ("clip.mp4", data, ctype)}, headers=headers or {})
    return uid, r


def test_reel_upload_longer_than_5_seconds(client, db, make_user, long_clips, media_root, tmp_path):
    client.login(make_user("long"))
    uid, r = _lifecycle(client, long_clips["12s"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reel_uid"] == uid and body["upload_status"] == "PROCESSING" and body["upload_progress"] == 100
    assert body["thumbnail_url"] and _file(body["thumbnail_url"], media_root).stat().st_size > 0
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert abs(reel.duration_seconds - 12) < 0.3
    # Only re-packed so phones can start it at once: the picture and sound are untouched.
    sent, stored = tmp_path / "sent.mp4", _file(reel.video_url, media_root)
    sent.write_bytes(long_clips["12s"])
    streams = [subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-map", "0", "-c", "copy", "-f", "streamhash", "-"],
                              capture_output=True, check=True).stdout for p in (sent, stored)]
    assert streams[0] and streams[0] == streams[1]
    assert media_service.playback_problem(reel.video_url) is None
    assert client.post(f"/api/reels/{uid}/complete").json()["upload_status"] == "READY"
    assert client.post(f"/api/reels/{uid}/publish").json()["upload_status"] == "PUBLISHED"
    assert client.get(f"/api/reels/uid/{uid}").status_code == 200


def test_reel_upload_large_video(client, db, make_user, long_clips, media_root):
    assert len(long_clips["big"]) > 15 * 1024 * 1024
    client.login(make_user("big"))
    uid, r = _lifecycle(client, long_clips["big"])
    assert r.status_code == 200, r.text
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert _file(reel.video_url, media_root).stat().st_size == len(long_clips["big"])
    assert abs(reel.duration_seconds - 6) < 0.3


@pytest.mark.parametrize("label", ["video/3gpp", "application/octet-stream", "video/*", "video/mp4; codecs=avc1"])
def test_android_video_labels_are_accepted_when_the_file_is_a_video(client, db, make_user, clips, media_root, label):
    client.login(make_user("android"))
    uid, r = _lifecycle(client, clips["portrait"], ctype=label)
    assert r.status_code == 200, r.text
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert reel.video_url.endswith(".mp4") and reel.duration_seconds


@pytest.mark.parametrize("data, label", [(b"%PDF-1.4 not a video" * 50, "application/octet-stream"),
                                         (b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x00" * 500, "application/octet-stream"),
                                         (b"plain text, no container" * 20, "video/3gpp")],
                         ids=["pdf", "m4a_audio", "text"])
def test_non_video_files_with_android_labels_are_still_rejected(client, db, make_user, media_root, data, label):
    client.login(make_user("android_bad"))
    uid, r = _lifecycle(client, data, ctype=label)
    assert r.status_code == 400
    assert db.query(models.Reel).filter_by(video_uid=uid).one().video_url is None


def test_lifecycle_processing_success_reports_thumbnail_duration_and_size(client, db, make_user, long_clips, media_root, run_jobs):
    client.login(make_user("life_ok"))
    uid, r = _lifecycle(client, long_clips["12s"], headers=ASYNC)
    assert r.status_code == 202
    body = r.json()
    assert body["reel_uid"] == uid and body["upload_status"] == "PROCESSING" and body["status"] == "queued"
    assert body["media"]["thumbnail_url"] is None and body["media"]["qualities_status"] == "pending"
    assert client.post(f"/api/reels/{uid}/complete").status_code == 409          # not before processing ends
    run_jobs()
    job = client.get(body["status_url"]).json()
    assert job["status"] == "completed" and job["content_uid"] == uid and job["upload_status"] == "PROCESSING"
    m = job["media"]
    assert m["thumbnail_url"] and _file(m["thumbnail_url"], media_root).read_bytes()[:3] == b"\xff\xd8\xff"   # JPEG
    assert abs(m["duration_seconds"] - 12) < 0.3
    assert (m["width"], m["height"]) == (360, 640)                                # reels too, not null
    assert m["qualities_status"] == "on_demand"                                   # pre-generation off here
    assert client.post(f"/api/reels/{uid}/complete").json()["upload_status"] == "READY"
    assert client.post(f"/api/reels/{uid}/publish").json()["upload_status"] == "PUBLISHED"
    assert client.get(f"/api/reels/uid/{uid}").json()["thumbnail_url"] == m["thumbnail_url"]


def test_lifecycle_processing_reports_quality_variants(client, db, make_user, clips, media_root, run_jobs, monkeypatch):
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "1")
    client.login(make_user("life_q"))
    uid, r = _lifecycle(client, clips["portrait"], headers=ASYNC)
    run_jobs()
    m = client.get(r.json()["status_url"]).json()["media"]
    assert [q["quality"] for q in m["qualities"]] == ["144p"] and m["qualities_status"] == "ready"
    assert _file(m["qualities"][0]["url"], media_root).stat().st_size > 0


def test_lifecycle_processing_failure(client, db, make_user, media_root, run_jobs):
    client.login(make_user("life_bad"))
    broken = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 4096   # looks like MP4, isn't playable
    uid, r = _lifecycle(client, broken, headers=ASYNC)
    assert r.status_code == 202
    run_jobs()
    job = client.get(r.json()["status_url"]).json()
    assert job["status"] == "failed" and "metadata" in job["error"]
    assert job["upload_status"] == "FAILED" and job["media"]["qualities_status"] == "pending"
    status_body = client.get(f"/api/reels/{uid}/status").json()
    assert status_body["upload_status"] == "FAILED" and status_body["processing"]["error"]
    assert client.post(f"/api/reels/{uid}/publish").status_code == 409


def test_renditions_do_not_block_the_upload_workers(db, make_user, clips, media_root, monkeypatch):
    """In a worker thread, transcoding goes to the rendition thread: the job is
    finished (and the next upload can start) while renditions still run."""
    import threading
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "1")
    owner = make_user("worker_q")
    (media_root / "reels").mkdir(exist_ok=True)
    (media_root / "reels" / "q.mp4").write_bytes(clips["portrait"])
    reel = models.Reel(user_id=owner.id, video_url="/static/reels/q.mp4", upload_status="PROCESSING", video_uid="wq-1")
    db.add(reel); db.commit()
    media_jobs.enqueue(db, user_id=owner.id, target_type="reel", target_id=reel.id,
                       kind="lifecycle_upload", source_url=reel.video_url)
    release, seen = threading.Event(), {}

    def slow_generate(*args):
        seen["thread"] = threading.current_thread().name
        release.wait(10)
    monkeypatch.setattr(vqs, "generate_variants", slow_generate)
    factory = sessionmaker(bind=db.get_bind())
    media_jobs._worker_ctx.active = True
    try:
        t0 = time.time()
        assert media_jobs.run_pending(factory, limit=1) == 1
        took = time.time() - t0
    finally:
        media_jobs._worker_ctx.active = False
    db.expire_all()
    job = db.query(models.MediaProcessingJob).filter_by(target_id=reel.id).one()
    assert job.status == "completed" and took < 5            # not waiting for the renditions
    for _ in range(50):
        if "thread" in seen:
            break
        time.sleep(0.1)
    release.set()
    assert seen["thread"].startswith("media-quality")


def test_existing_one_call_reel_upload_still_works(client, db, make_user, clips, media_root):
    client.login(make_user("compat_reel"))
    r = client.post("/api/reels", files={"file": ("r.mp4", clips["portrait"], "video/mp4")}, data={"title": "Old way"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["upload_status"] == "PUBLISHED" and body["video_uid"] and body["thumbnail_url"]
    sync = client.post("/api/reels/initiate").json()["reel_uid"]
    keys = set(client.put(f"/api/reels/{sync}/upload", files={"file": ("r.mp4", clips["portrait"], "video/mp4")}).json())
    assert keys == {"message", "reel_uid", "upload_status", "upload_progress", "video_url", "thumbnail_url"}


def test_existing_video_upload_still_works(client, db, make_user, clips, media_root):
    client.login(make_user("compat_video"))
    uid = client.post("/api/videos/initiate", data={"title": "Old video"}).json()["video_uid"]
    r = client.put(f"/api/videos/{uid}/upload", files={"file": ("v.mp4", clips["landscape"], "video/mp4")})
    assert r.status_code == 200
    assert set(r.json()) == {"message", "video_uid", "upload_status", "upload_progress", "video_url", "thumbnail_url"}
    row = db.query(models.Video).filter_by(video_uid=uid).one()
    assert (row.width, row.height, row.orientation) == (320, 180, "horizontal")
    assert client.post(f"/api/videos/{uid}/complete").json()["upload_status"] == "READY"
    assert client.post(f"/api/videos/{uid}/publish").json()["upload_status"] == "PUBLISHED"


# ---------------------------------------------------------------- background uploads: /api/uploads
#
# A local S3 server (moto) receives real PUTs to the signed URLs, exactly as
# the app sends them.

import io
import uuid

import boto3
import requests
from PIL import Image

from app.services import moderation_service, notification_service

MB = 1024 * 1024


@pytest.fixture(scope="module")
def s3_server():
    from moto.server import ThreadedMotoServer
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture()
def space(s3_server, monkeypatch, media_root):
    bucket = f"raw-{uuid.uuid4().hex[:10]}"
    for name, value in {"S3_ENDPOINT_URL": s3_server, "S3_REGION": "us-east-1", "S3_BUCKET": bucket, "S3_ACCESS_KEY_ID": "test",
                        "S3_SECRET_ACCESS_KEY": "test-secret", "S3_ADDRESSING_STYLE": "path", "NO_PROXY": "127.0.0.1"}.items():
        monkeypatch.setenv(name, value)
    client, _ = media_service.raw_storage()
    client.create_bucket(Bucket=bucket)

    class Space:
        def keys(self):
            return [o["Key"] for o in client.list_objects_v2(Bucket=bucket).get("Contents", [])]

        def unfinished(self):
            return client.list_multipart_uploads(Bucket=bucket).get("Uploads") or []
    return Space()


@pytest.fixture()
def notes(monkeypatch):
    """Everything sent over the notifications WebSocket and as push."""
    sent = {"ws": [], "push": []}

    class Manager:
        async def send_to_user(self, user_id, payload):
            sent["ws"].append((user_id, payload))
    monkeypatch.setattr(notification_service, "notification_manager", Manager())
    monkeypatch.setattr("app.ws_manager.notification_manager", Manager())
    monkeypatch.setattr(notification_service, "send_push", lambda tokens, **kw: sent["push"].append(kw))
    return sent


def _jpeg(color=(200, 30, 30), size=(320, 240), **kw) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG", **kw)
    return out.getvalue()


def _spec(data: bytes, name="photo.jpg", mime="image/jpeg", **kw):
    return {"file_name": name, "mime_type": mime, "size_bytes": len(data), **kw}


def _start(client, content_type, specs, metadata=None, cid=None):
    return client.post("/api/uploads", json={"clientUploadId": cid or f"app-{uuid.uuid4()}", "content_type": content_type,
                                             "files": specs, "metadata": metadata or {}})


def _send(client, upload_id, file_id, data, only=None):
    r = client.post(f"/api/uploads/{upload_id}/parts", json={"file_id": file_id})
    assert r.status_code == 200, r.text
    for p in r.json()["parts"]:
        if only is None or p["part_number"] in only:
            put = requests.put(p["url"], data=data[p["offset"]:p["offset"] + p["size_bytes"]])
            assert put.status_code == 200, put.text


def _upload(client, content_type, blobs, metadata=None):
    """blobs: [(bytes, name, mime, extra)] -> body of POST .../complete"""
    r = _start(client, content_type, [_spec(b, n, m, **x) for b, n, m, x in blobs], metadata)
    assert r.status_code == 201, r.text
    body = r.json()
    for f, blob in zip(body["files"], blobs):
        _send(client, body["upload_id"], f["file_id"], blob[0])
    done = client.post(f"/api/uploads/{body['upload_id']}/complete")
    assert done.status_code == 202, done.text
    assert done.json()["status"] == "UPLOADED"
    return body["upload_id"]


def _status(client, upload_id):
    r = client.get(f"/api/uploads/{upload_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _mp4(data, name="clip.mp4", mime="video/mp4", **x):
    return data, name, mime, x


def _jpg(data=None, name="photo.jpg", **x):
    return data or _jpeg(), name, "image/jpeg", x


@pytest.fixture()
def me(client, make_user):
    user = make_user("uploader")
    client.login(user)
    return user


def test_upload_needs_configured_storage(client, me, monkeypatch):
    monkeypatch.delenv("S3_BUCKET", raising=False)
    r = _start(client, "post", [_spec(_jpeg())])
    assert r.status_code == 503 and "not configured" in r.json()["message"]


def test_client_upload_id_prevents_duplicates(client, me, make_user, space, db):
    data, cid = _jpeg(), "app-duplicate-1"
    first = _start(client, "post", [_spec(data)], {"caption": "hi"}, cid)
    again = _start(client, "post", [_spec(data)], {"caption": "hi"}, cid)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["upload_id"] == again.json()["upload_id"] and db.query(models.UploadSession).count() == 1
    assert first.json()["status"] == "CREATED" and first.json()["client_upload_id"] == cid
    assert _start(client, "post", [_spec(data)], {"caption": "other"}, cid).status_code == 409
    client.login(make_user("someone_else"))                      # ids are per user
    assert _start(client, "post", [_spec(data)], {"caption": "hi"}, cid).status_code == 201


def test_carousel_post_from_background_upload(client, me, space, run_jobs, clips, db, notes, media_root):
    blobs = [_jpg(_jpeg((250, 0, 0)), "a.jpg"), _mp4(clips["portrait"], "b.mp4"), _jpg(_jpeg((0, 0, 250)), "c.jpg")]
    uid = _upload(client, "post", blobs, {"caption": "Goa #beach", "media_captions": ["one", "two"], "location_name": "Goa"})
    assert db.query(models.Post).count() == 0                    # nothing is visible before processing
    run_jobs()
    body = _status(client, uid)
    assert (body["status"], body["upload_progress"], body["processing_progress"], body["error"]) == ("READY", 100, 100, None)
    post = client.get(f"/api/posts/{body['content']['id']}").json()
    assert post["caption"] == "Goa #beach" and "beach" in post["hashtags"]
    assert [(m["media_type"], m["caption"]) for m in post["media"]] == [("image", "one"), ("video", "two"), ("image", None)]
    with Image.open(_file(post["media"][2]["media_url"], media_root)) as img:
        assert img.convert("RGB").getpixel((5, 5))[2] > 200      # order kept
    assert [p["upload"]["status"] for _, p in notes["ws"] if p["type"] == "upload_status"] == ["UPLOADING", "UPLOADED", "PROCESSING", "READY"]
    note = db.query(models.Notification).filter_by(user_id=me.id).one()
    assert note.message == "Your post is live" and (note.target_type, note.target_id) == ("post", body["content"]["id"])


@pytest.mark.parametrize("kind,clip", [("reel", "portrait"), ("video", "landscape")])
def test_reel_and_long_video_with_cover_and_editor_state(client, me, space, run_jobs, clips, db, media_root, monkeypatch, kind, clip):
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "1")
    state = {"videos": [{"trimStart": 0, "trimEnd": 0.6, "zoom": 1, "rotation": 180, "filter": 2}]}
    uid = _upload(client, kind, [_mp4(clips[clip]), _jpg(_jpeg((0, 200, 0)), "cover.jpg", role="cover")],
                  {"title": "Trip", "editor_state": state})
    run_jobs()
    body = _status(client, uid)
    assert body["status"] == "READY", body
    content_uid = body["content"]["uid"]
    row = db.query(models.Reel if kind == "reel" else models.Video).filter_by(video_uid=content_uid).one()
    assert row.upload_status == "PUBLISHED" and "id" not in body["content"]
    size = vqs.probe_dimensions(_file(row.video_url, media_root))
    assert size == ((1080, 1920) if kind == "reel" else (1920, 1080))                 # editor edits were drawn
    assert row.duration_seconds == pytest.approx(0.6, abs=0.15)
    with Image.open(_file(row.thumbnail_url, media_root)) as img:
        assert img.convert("RGB").getpixel((5, 5))[1] > 170                             # the uploaded cover
    assert body["media"]["video_url"] == row.video_url and [q["quality"] for q in body["media"]["qualities"]]
    assert client.get(f"/api/{kind}s/uid/{content_uid}").status_code == 200


def test_story_expires_24_hours_after_publishing(client, me, space, run_jobs, db):
    uid = _upload(client, "story", [_jpg()], {"caption": "now", "close_friends_only": True})
    row = db.query(models.UploadSession).one()
    row.created_at = datetime.now(timezone.utc) - timedelta(hours=20)                   # a slow upload doesn't shorten the story
    db.commit()
    run_jobs()
    body = _status(client, uid)
    story = db.get(models.Story, body["content"]["id"])
    left = story.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert body["status"] == "READY" and timedelta(hours=23, minutes=58) < left <= timedelta(hours=24)
    assert story.visibility == models.StoryVisibility.close_friends


@pytest.fixture(scope="module")
def big_video(tmp_path_factory):
    path = tmp_path_factory.mktemp("big") / "big.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30,noise=alls=60:allf=t", "-t", "2", "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "2", "-pix_fmt", "yuv420p", str(path)], check=True)
    data = path.read_bytes()
    assert 11 * MB < len(data) < 60 * MB, len(data)
    return data


def test_resume_missing_parts_and_url_refresh(client, me, space, run_jobs, big_video, monkeypatch):
    monkeypatch.setattr(media_jobs, "UPLOAD_PART_BYTES", 5 * MB)
    body = _start(client, "video", [_spec(big_video, "v.mp4", "video/mp4")], {"title": "Big"}).json()
    uid, count = body["upload_id"], body["files"][0]["part_count"]
    assert count == -(-len(big_video) // (5 * MB)) >= 3
    _send(client, uid, None, big_video, only={1, 3} if count > 3 else {1})
    state = _status(client, uid)                                                       # app restarted: ask what's missing
    f = state["files"][0]
    assert state["status"] == "UPLOADING" and 0 < state["upload_progress"] < 100
    assert 2 in f["missing_parts"] and 1 in f["uploaded_parts"] and f["uploaded_bytes"] == 5 * MB * len(f["uploaded_parts"])
    early = client.post(f"/api/uploads/{uid}/complete")
    assert early.status_code == 409 and early.json()["missing"][0]["missing_parts"] == f["missing_parts"]
    one = client.post(f"/api/uploads/{uid}/parts", json={"part_numbers": [2]}).json()["parts"]    # refresh one URL
    assert [p["part_number"] for p in one] == [2] and one[0]["size_bytes"] == 5 * MB
    requests.put(one[0]["url"], data=b"too short")                                     # a broken part stays missing
    assert 2 in _status(client, uid)["files"][0]["missing_parts"]
    rest = client.post(f"/api/uploads/{uid}/parts").json()
    assert [p["part_number"] for p in rest["parts"]] == f["missing_parts"]
    _send(client, uid, None, big_video)
    assert _status(client, uid)["upload_progress"] == 100
    assert client.post(f"/api/uploads/{uid}/complete").status_code == 202
    run_jobs()
    assert _status(client, uid)["status"] == "READY"


def test_complete_twice_publishes_once(client, me, space, run_jobs, db):
    uid = _upload(client, "post", [_jpg()])
    assert client.post(f"/api/uploads/{uid}/complete").json()["status"] == "UPLOADED"
    assert db.query(models.MediaProcessingJob).filter_by(kind="upload_session").count() == 1
    run_jobs()
    assert client.post(f"/api/uploads/{uid}/complete").json()["status"] == "READY"
    run_jobs()
    assert db.query(models.Post).count() == 1


def test_worker_restart_after_publishing_does_not_publish_twice(client, me, space, run_jobs, db, clips):
    ids = [_upload(client, "post", [_jpg()]), _upload(client, "reel", [_mp4(clips["portrait"])], {"title": "R"})]
    run_jobs()
    for row in db.query(models.UploadSession):                                         # as if it died before saving READY
        row.status = "PROCESSING"
    for job in db.query(models.MediaProcessingJob).filter_by(kind="upload_session"):
        job.status, job.next_attempt_at = "queued", None
    db.commit()
    run_jobs()
    assert [_status(client, i)["status"] for i in ids] == ["READY", "READY"]
    assert db.query(models.Post).count() == 1 and db.query(models.Reel).count() == 1


@pytest.mark.parametrize("kind,blob,meta,code", [
    ("post", (b"\xff\xd8\xff" + b"0" * 500, "x.jpg", "image/jpeg", {}), {}, "INVALID_MEDIA"),
    ("reel", (b"not a video at all" * 40, "x.mp4", "video/mp4", {}), {"title": "t"}, "INVALID_MEDIA"),
    ("video", "portrait", {"title": "t"}, "VIDEO_NOT_HORIZONTAL"),
])
def test_bad_files_are_rejected_and_notified(client, me, space, run_jobs, clips, db, notes, kind, blob, meta, code):
    db.add(models.DeviceToken(user_id=me.id, token="tok"))
    db.commit()
    uid = _upload(client, kind, [_mp4(clips[blob]) if isinstance(blob, str) else blob], meta)
    run_jobs()
    body = _status(client, uid)
    assert body["status"] == "REJECTED" and body["error"]["code"] == code and body["error"]["can_retry"] is False
    assert body["content"] is None and db.query(models.Post).count() + db.query(models.Reel).count() + db.query(models.Video).count() == 0
    assert "wasn't published" in db.query(models.Notification).filter_by(user_id=me.id).one().message
    assert notes["push"][-1]["data"]["upload_status"] == "REJECTED" and notes["push"][-1]["data"]["upload_id"] == uid
    assert client.post(f"/api/uploads/{uid}/retry").status_code == 409


def test_moderation_provider_can_reject(client, me, space, run_jobs, db, monkeypatch):
    seen = []
    monkeypatch.setattr(moderation_service, "media_moderation_provider", lambda path, kind: seen.append(kind) or "Not allowed here")
    uid = _upload(client, "story", [_jpg()])
    run_jobs()
    assert _status(client, uid)["error"] == {"code": "MODERATION", "message": "Not allowed here", "can_retry": False}
    assert seen == ["image"] and db.query(models.Story).count() == 0


def test_temporary_error_retries_then_fails_then_user_retries(client, me, space, run_jobs, db, monkeypatch, notes):
    uid = _upload(client, "post", [_jpg()])
    real = media_service.compress_image
    monkeypatch.setattr(media_service, "compress_image", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    for attempt in range(3):
        run_jobs()
        job = db.query(models.MediaProcessingJob).one()
        if attempt < 2:
            body = _status(client, uid)
            assert (body["status"], body["step"], job.status) == ("PROCESSING", "retrying", "queued")
            job.next_attempt_at = None
            db.commit()
    body = _status(client, uid)
    assert body["status"] == "FAILED" and body["error"]["can_retry"] is True and "disk" not in str(body["error"])
    assert db.query(models.Notification).count() == 1
    monkeypatch.setattr(media_service, "compress_image", real)
    r = client.post(f"/api/uploads/{uid}/retry")
    assert r.status_code == 202 and r.json()["status"] == "UPLOADED"
    run_jobs()
    assert _status(client, uid)["status"] == "READY" and db.query(models.Post).count() == 1


@pytest.mark.parametrize("then", ["retry", "cancel"])
def test_failed_reel_render_can_be_retried_or_cancelled(client, me, space, run_jobs, db, clips, monkeypatch, then):
    from app.services import video_render_service
    real = video_render_service.apply_to_row

    def broken(*a, **k):
        raise video_render_service.RenderError("no font")
    monkeypatch.setattr(video_render_service, "apply_to_row", broken)
    uid = _upload(client, "reel", [_mp4(clips["portrait"])], {"title": "R"})
    run_jobs()
    assert _status(client, uid)["status"] == "FAILED"
    monkeypatch.setattr(video_render_service, "apply_to_row", real)
    if then == "retry":
        assert client.post(f"/api/uploads/{uid}/retry").json()["status"] == "PROCESSING"
        run_jobs()
        assert _status(client, uid)["status"] == "READY" and db.query(models.Reel).one().upload_status == "PUBLISHED"
    else:
        assert client.delete(f"/api/uploads/{uid}").json()["status"] == "CANCELLED"
        assert db.query(models.Reel).count() == 0 and space.keys() == []


def test_cancel_frees_storage_and_stops_the_job(client, me, space, run_jobs, db):
    data = _jpeg()
    a = _start(client, "post", [_spec(data)]).json()
    _send(client, a["upload_id"], None, data)
    assert len(space.unfinished()) == 1
    r = client.delete(f"/api/uploads/{a['upload_id']}")
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED" and space.unfinished() == []
    assert client.delete(f"/api/uploads/{a['upload_id']}").status_code == 200
    assert client.post(f"/api/uploads/{a['upload_id']}/parts").status_code == 409
    assert client.post(f"/api/uploads/{a['upload_id']}/complete").status_code == 409
    b = _upload(client, "post", [_jpg()])
    assert client.delete(f"/api/uploads/{b}").json()["status"] == "CANCELLED" and space.keys() == []
    run_jobs()
    assert _status(client, b)["status"] == "CANCELLED" and db.query(models.Post).count() == 0
    c = _upload(client, "post", [_jpg()])
    run_jobs()
    assert client.delete(f"/api/uploads/{c}").status_code == 409 and db.query(models.Post).count() == 1


def test_cleanup_expires_abandoned_uploads_and_empties_raw_storage(client, me, space, run_jobs, db):
    data = _jpeg()
    old = _start(client, "post", [_spec(data)]).json()["upload_id"]
    _send(client, old, None, data)
    ready = _upload(client, "post", [_jpg()])
    run_jobs()
    fresh = _start(client, "post", [_spec(data)]).json()["upload_id"]
    assert media_jobs.cleanup_uploads(db) == {"expired": 0, "raw_removed": 0} and len(space.keys()) == 1
    get = lambda uid: db.query(models.UploadSession).filter_by(upload_uid=uid).one()   # noqa: E731
    assert timedelta(hours=47) < get(old).expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc) <= timedelta(hours=48)
    get(old).expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    get(ready).finished_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    assert media_jobs.cleanup_uploads(db) == {"expired": 1, "raw_removed": 2}
    assert space.keys() == [] and space.unfinished() == []
    assert [_status(client, u)["status"] for u in (old, ready, fresh)] == ["EXPIRED", "READY", "CREATED"]
    assert client.get(f"/api/posts/{_status(client, ready)['content']['id']}").status_code == 200   # the post itself stays


def test_uploads_are_private_to_their_owner(client, me, make_user, space):
    uid = _start(client, "post", [_spec(_jpeg())]).json()["upload_id"]
    client.login(make_user("nosy"))
    calls = [("get", ""), ("post", "/parts"), ("post", "/complete"), ("post", "/retry"), ("delete", "")]
    assert [getattr(client, m)(f"/api/uploads/{uid}{p}").status_code for m, p in calls] == [404] * 5
    assert client.get("/api/uploads").json()["total"] == 0
    client.login(None)
    assert [getattr(client, m)(f"/api/uploads/{uid}{p}").status_code for m, p in calls] == [401] * 5
    assert client.get("/api/uploads").status_code == 401 and _start(client, "post", [_spec(_jpeg())]).status_code == 401


def test_list_active_uploads(client, me, space, run_jobs):
    done = _upload(client, "post", [_jpg()])
    run_jobs()
    waiting = _start(client, "story", [_spec(_jpeg())]).json()["upload_id"]
    assert [i["upload_id"] for i in client.get("/api/uploads?status=active").json()["items"]] == [waiting]
    assert [i["upload_id"] for i in client.get("/api/uploads?status=READY").json()["items"]] == [done]
    assert client.get("/api/uploads").json()["total"] == 2 and client.get("/api/uploads?status=nope").status_code == 400


@pytest.mark.parametrize("kind,specs,meta,text", [
    ("post", [_spec(b"x" * 10)] * 11, {}, "1 to 10"),
    ("story", [_spec(b"x" * 10)] * 2, {}, "one media file"),
    ("post", [_spec(b"x", size=0)], {}, None),
    ("post", [{**_spec(b"x"), "size_bytes": 51 * MB}], {}, "max 50MB"),
    ("reel", [{**_spec(b"x", "a.mp4", "video/mp4"), "size_bytes": 101 * MB}], {"title": "t"}, "max 100MB"),
    ("video", [{**_spec(b"x", "a.mp4", "video/mp4"), "size_bytes": 501 * MB}], {"title": "t"}, "max 500MB"),
    ("post", [_spec(b"x", "a.html", "text/html")], {}, "Unsupported file type"),
    ("reel", [_spec(b"x")], {"title": "t"}, "must be a video"),
    ("post", [_spec(b"x"), _spec(b"x", role="cover")], {}, "cover"),
    ("reel", [_spec(b"x", "a.mp4", "video/mp4")], {}, "title is required"),
    ("video", [_spec(b"x", "a.mp4", "video/mp4")], {}, "title"),
    ("reel", [_spec(b"x", "a.mp4", "video/mp4")], {"title": "t", "filter_id": 77}, "filter"),
    ("post", [_spec(b"x")], {"captoin": "typo"}, "metadata.captoin"),
    ("post", [_spec(b"x")], {"media_captions": ["a", "b"]}, "media_captions"),
])
def test_wrong_upload_requests_are_refused_before_uploading(client, me, space, db, kind, specs, meta, text):
    specs = [{k: v for k, v in s.items() if k != "size"} | ({"size_bytes": 0} if "size" in s else {}) for s in specs]
    r = _start(client, kind, specs, meta)
    assert r.status_code == 400 and (text is None or text in r.json()["message"]), r.text
    assert db.query(models.UploadSession).count() == 0


def test_too_many_active_uploads(client, me, space, monkeypatch):
    monkeypatch.setattr(media_jobs, "MAX_ACTIVE_UPLOADS", 2)
    assert [_start(client, "post", [_spec(_jpeg())]).status_code for _ in range(3)] == [201, 201, 429]


def test_raw_files_are_private(client, me, space, s3_server):
    body = _start(client, "post", [_spec(_jpeg())]).json()
    url = client.post(f"/api/uploads/{body['upload_id']}/parts").json()["parts"][0]["url"]
    assert "X-Amz-Signature=" in url and "X-Amz-Expires=3600" in url
    assert "test-secret" not in url and "storage_key" not in str(body) and "raw/" not in str(body)


def test_photo_is_turned_upright_resized_and_loses_gps(tmp_path):
    img = Image.new("RGB", (3000, 1000), (255, 0, 0))
    exif = img.getexif()
    exif[0x0112] = 6                                             # turn 90° clockwise
    exif.get_ifd(0x8825)[1] = "N"
    img.save(tmp_path / "p", "JPEG", exif=exif)
    out, mime = media_service.compress_image(tmp_path / "p", "image/jpeg")
    with Image.open(out) as small:
        assert small.size == (720, 2160) and not small.getexif() and mime == "image/jpeg"


@pytest.mark.parametrize("args,codec_changes", [(["-c:v", "libx264", "-pix_fmt", "yuv420p"], False), (["-c:v", "mpeg4"], True),
                                                (["-c:v", "libx264", "-pix_fmt", "yuv444p"], True)])
def test_video_is_converted_only_when_needed(tmp_path, args, codec_changes):
    src = tmp_path / "v.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x180:r=15", "-f", "lavfi", "-i", "sine", "-t", "1", *args,
                    "-c:a", "pcm_s16le", str(src)], check=True)
    out, mime = media_service.compress_video(src, media_service.probe_raw_video(src))
    info = media_service.probe_raw_video(out)
    assert (info["codec"], info["pix_fmt"], info["audio_codec"], info["mp4"], mime) == ("h264", "yuv420p", "aac", True, "video/mp4")
    assert (info["width"], info["height"]) == (320, 180) and info["duration"] == pytest.approx(1, abs=.15)


def test_job_given_to_another_worker_is_not_published_by_the_slow_one(client, me, space, run_jobs, db, monkeypatch):
    uid = _upload(client, "post", [_jpg()])
    real = media_service.compress_image
    factory = sessionmaker(bind=db.get_bind())

    def slow(*args):                                             # meanwhile housekeeping re-queues the job and another worker claims it
        other = factory()
        other.query(models.MediaProcessingJob).update({"attempts": models.MediaProcessingJob.attempts + 1})
        other.commit()
        other.close()
        return real(*args)
    monkeypatch.setattr(media_service, "compress_image", slow)
    run_jobs()
    assert db.query(models.Post).count() == 0 and _status(client, uid)["status"] == "PROCESSING"
    monkeypatch.setattr(media_service, "compress_image", real)
    db.query(models.MediaProcessingJob).update({"status": "queued"})
    db.commit()
    run_jobs()
    assert db.query(models.Post).count() == 1 and _status(client, uid)["status"] == "READY"


# ---------------------------------------------------------------- multi-audio: one video, several languages

import json
import re

from app.services import content_audio_service as cas

KIND_BASE = {"reel": "/api/reels/uid", "video": "/api/videos/uid"}
SECONDS = 6


def _tone(hz: int, seconds: float, ext="mp3") -> bytes:
    codec = {"mp3": ["-c:a", "libmp3lame", "-f", "mp3"], "wav": ["-f", "wav"], "ogg": ["-c:a", "libvorbis", "-f", "ogg"]}[ext]
    return subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={hz}:duration={seconds}", *codec, "-"],
                          capture_output=True, check=True).stdout


@pytest.fixture(scope="module")
def movies(tmp_path_factory):
    d, out = tmp_path_factory.mktemp("movies"), {}
    for kind, size in (("reel", "180x320"), ("video", "320x180")):
        for name, sound in ((kind, True), (f"{kind}_silent", False)):
            cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=s={size}:r=30"]
            cmd += ["-f", "lavfi", "-i", "sine=frequency=300", "-c:a", "aac"] if sound else []
            subprocess.run([*cmd, "-t", str(SECONDS), "-pix_fmt", "yuv420p", "-g", "60", str(d / f"{name}.mp4")], check=True)
            out[name] = (d / f"{name}.mp4").read_bytes()
    return out


@pytest.fixture()
def videos_folder(media_root, monkeypatch):
    from app.routers import long_video_routes
    monkeypatch.setattr(long_video_routes, "STATIC_ROOT", media_root)


@pytest.fixture(params=["reel", "video"])
def film(request, client, db, me, movies, media_root, videos_folder):
    """(kind, base URL, row): a published video whose original language is Telugu."""
    kind = request.param
    r = client.post(f"/api/{kind}s", files={"file": ("m.mp4", movies[kind], "video/mp4")}, data={"title": "Film", "language": "te"})
    assert r.status_code == 201, r.text
    row = db.query(models.Reel if kind == "reel" else models.Video).one()
    return kind, f"{KIND_BASE[kind]}/{row.video_uid}/audio-tracks", row


def _add(client, url, lang, data, name="dub.mp3", mime="audio/mpeg"):
    return client.post(url, data={"language_code": lang}, files={"file": (name, data, mime)})


def _hz(pcm: bytes) -> int:
    import array
    wave = array.array("h", pcm)
    return round(sum(1 for a, b in zip(wave, wave[1:]) if a < 0 <= b) / (len(wave) / 8000))


def _heard(path, language: str) -> int:
    """Frequency a player hears after choosing this language in the playlist."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index:stream_tags=language", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True)
    index = next(s["index"] for s in json.loads(out.stdout)["streams"] if s["tags"]["language"] == language)
    return _hz(subprocess.run(["ffmpeg", "-v", "error", "-ss", "2", "-t", "2", "-i", str(path), "-map", f"0:{index}", "-ac", "1", "-ar", "8000",
                               "-f", "s16le", "-"], capture_output=True, check=True).stdout)


def _duration(path) -> float:
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                                capture_output=True, text=True, check=True).stdout)


def test_language_picker_list(client, me):
    items = {i["language_code"]: i for i in client.get("/api/audio-tracks/languages").json()["languages"]}
    assert items["te"] == {"language_code": "te", "language": "Telugu", "native_name": "తెలుగు"} and items["en"]["native_name"] == "English"
    assert len(items) == len(set(items)) >= 70
    client.login(None)
    assert client.get("/api/audio-tracks/languages").status_code == 401


def test_one_video_with_several_languages_plays_each(client, film, run_jobs, media_root, db, make_user):
    kind, url, row = film
    before = _file(row.video_url, media_root).read_bytes()
    empty = client.get(url).json()
    assert empty["original_language"]["language"] == "Telugu" and (empty["tracks"], empty["hls_url"]) == ([], None)
    en = _add(client, url, "en", _tone(500, SECONDS), "Aaya Sher.mp3")
    assert en.status_code == 202, en.text
    body = en.json()
    assert (body["status"], body["language_code"], body["language"], body["file_name"]) == ("PROCESSING", "en", "English", "Aaya Sher.mp3")
    assert body["size_bytes"] > 1000 and body["audio_url"] is None and body["error"] is None
    assert _add(client, url, "Hindi", _tone(700, SECONDS - 1.5, "wav"), "hi.wav", "audio/x-wav").status_code == 202    # shorter: silence is added
    assert client.get(url).json()["hls_url"] is None                                     # nothing to play yet
    run_jobs()
    data = client.get(url).json()
    assert [(t["language_code"], t["status"]) for t in data["tracks"]] == [("en", "READY"), ("hi", "READY")]
    master = _file(data["hls_url"], media_root)
    assert (_heard(master, "te"), _heard(master, "en"), _heard(master, "hi")) == (
        pytest.approx(300, abs=8), pytest.approx(500, abs=8), pytest.approx(700, abs=8))
    text = master.read_text()
    assert text.count("DEFAULT=YES") == 1 and 'LANGUAGE="te",DEFAULT=YES' in text and re.search(r'CODECS="avc1\.[0-9a-f]{6},mp4a', text)
    for t in data["tracks"]:                                                             # every language as long as the video
        assert _duration(_file(t["audio_url"], media_root)) == pytest.approx(SECONDS, abs=0.1)
        assert _duration(master.parent / t["track_uid"] / "index.m3u8") == pytest.approx(SECONDS, abs=0.1)
    assert _duration(master.parent / "original" / "index.m3u8") == pytest.approx(SECONDS, abs=0.1)
    assert _duration(master.parent / "video" / "index.m3u8") == pytest.approx(SECONDS, abs=0.1)
    db.refresh(row)
    assert _file(row.video_url, media_root).read_bytes() == before and row.upload_status == "PUBLISHED"     # original untouched
    client.login(make_user("a_viewer"))                                                  # viewers: what they need to play, no file details
    seen = client.get(url).json()
    assert seen["hls_url"] == data["hls_url"] and len(seen["tracks"]) == 2 and "file_name" not in seen["tracks"][0]
    assert client.get("/static/" + data["hls_url"].split("/static/", 1)[1]).status_code in (200, 404)


def test_edit_and_remove_tracks(client, film, run_jobs, media_root, db):
    kind, url, row = film
    en = _add(client, url, "en", _tone(500, SECONDS)).json()["track_uid"]
    ta = _add(client, url, "ta", _tone(700, SECONDS)).json()["track_uid"]
    run_jobs()
    first = client.get(url).json()["hls_url"]
    r = client.patch(f"{url}/{en}", json={"language_code": "Kannada"})
    assert r.status_code == 200 and (r.json()["language_code"], r.json()["status"], r.json()["track_uid"]) == ("kn", "READY", en)
    data = client.get(url).json()
    assert data["hls_url"] != first and not _file(first, media_root).exists()
    assert _heard(_file(data["hls_url"], media_root), "kn") == pytest.approx(500, abs=8)  # at once, without processing again
    assert client.patch(f"{url}/{en}", json={"language_code": "ta"}).status_code == 409
    assert client.patch(f"{url}/{en}", json={"language_code": "te"}).status_code == 409
    assert client.patch(f"{url}/{en}", json={"language_code": "klingon"}).status_code == 400
    audio = _file(client.get(url).json()["tracks"][1]["audio_url"], media_root)
    assert client.delete(f"{url}/{ta}").json() == {"message": "Audio track removed", "track_uid": ta}
    data = client.get(url).json()
    master = _file(data["hls_url"], media_root)
    assert [t["track_uid"] for t in data["tracks"]] == [en] and 'LANGUAGE="ta"' not in master.read_text()
    assert not audio.exists() and not (master.parent / ta).exists()
    assert client.delete(f"{url}/{ta}").status_code == 404
    assert client.delete(f"{url}/{en}").status_code == 200
    assert client.get(url).json()["hls_url"] is None and client.get(url).json()["tracks"] == []


def test_original_language_can_change_but_not_clash(client, film, run_jobs, media_root):
    kind, url, row = film
    put = f"/api/reel-tools/uid/{row.video_uid}/language" if kind == "reel" else f"/api/videos/uid/{row.video_uid}/language"
    _add(client, url, "en", _tone(500, SECONDS))
    run_jobs()
    assert client.put(put, json={"language": "en"}).status_code == 409
    assert client.put(put, json={"language": "klingon"}).status_code in (400, 422)
    assert client.put(put, json={"language": "ml"}).status_code == 200                    # also after publishing
    data = client.get(url).json()
    assert data["original_language"]["language_code"] == "ml"
    assert 'LANGUAGE="ml",DEFAULT=YES' in _file(data["hls_url"], media_root).read_text()


def test_bad_tracks_are_refused(client, film, db, media_root, monkeypatch):
    kind, url, row = film
    r = _add(client, url, "en", _tone(500, SECONDS + 5))
    assert r.status_code == 400 and r.json()["code"] == "DURATION_MISMATCH"
    assert r.json()["audio_duration"] == pytest.approx(11, abs=.2) and r.json()["video_duration"] == pytest.approx(6, abs=.1)
    good = _tone(500, SECONDS)
    for args, code in [(("en", b"not audio" * 500), 400), (("en", b""), 400), (("xx", good), 400), (("te", good), 409),
                       (("en", good, "a.jpg", "image/jpeg"), 400), (("en", good, "a.html", "text/html"), 400)]:
        assert _add(client, url, *args).status_code == code, args[0]
    assert client.post(url, data={"language_code": "en"}).status_code == 400
    assert client.post(url, files={"file": ("a.mp3", good, "audio/mpeg")}).status_code == 400
    monkeypatch.setattr(media_service, "MAX_AUDIO_BYTES", 1000)
    assert "too large" in _add(client, url, "en", good).json()["message"]
    monkeypatch.undo()
    monkeypatch.setattr(media_service, "STATIC_ROOT", media_root)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    assert db.query(models.ContentAudioTrack).count() == 0 and list((media_root / cas.LANGUAGE_FOLDER).glob("*")) == []
    assert _add(client, url, "en", good, "a.mp3", "audio/mp3").status_code == 202          # the type some phones send
    assert _add(client, url, "English", good).status_code == 409                           # same language, other spelling


def test_original_language_is_needed_first(client, me, movies, media_root, videos_folder, run_jobs, db):
    r = client.post("/api/videos", files={"file": ("m.mp4", movies["video"], "video/mp4")}, data={"title": "No language"})
    url = f"/api/videos/uid/{r.json()['video_uid']}/audio-tracks"
    assert client.get(url).json()["original_language"] is None
    r = _add(client, url, "en", _tone(500, SECONDS))
    assert r.status_code == 400 and "original video language" in r.json()["message"]
    assert client.post("/api/videos", files={"file": ("m.mp4", movies["video"], "video/mp4")}, data={"title": "x", "language": "klingon"}).status_code == 400


def test_track_permissions(client, film, make_user, db, run_jobs):
    kind, url, row = film
    good = _tone(500, SECONDS)
    uid = _add(client, url, "en", good).json()["track_uid"]
    owner_id = row.user_id
    other = make_user("intruder")
    client.login(other)
    assert client.get(url).json()["tracks"] == []                                        # not ready: the owner's business only
    assert _add(client, url, "hi", good).status_code == 403
    assert client.patch(f"{url}/{uid}", json={"language_code": "hi"}).status_code == 403 and client.delete(f"{url}/{uid}").status_code == 403
    base = KIND_BASE[kind]
    assert client.get(f"{base}/12/audio-tracks").status_code == 422 and client.get(f"{base}/{uuid.uuid4()}/audio-tracks").status_code == 404
    db.add(models.UserBlock(blocker_id=owner_id, blocked_id=other.id))
    db.commit()
    assert client.get(url).status_code == 404
    client.login(None)
    assert [client.get(url).status_code, _add(client, url, "hi", good).status_code, client.delete(f"{url}/{uid}").status_code,
            client.patch(f"{url}/{uid}", json={"language_code": "hi"}).status_code] == [401] * 4


def test_track_belongs_to_one_video_only(client, me, movies, media_root, videos_folder, db):
    urls = []
    for n in range(2):
        r = client.post("/api/videos", files={"file": ("m.mp4", movies["video"], "video/mp4")}, data={"title": f"V{n}", "language": "te"})
        urls.append(f"/api/videos/uid/{r.json()['video_uid']}/audio-tracks")
    uid = _add(client, urls[0], "en", _tone(500, SECONDS)).json()["track_uid"]
    assert client.get(urls[1]).json()["tracks"] == []
    assert client.delete(f"{urls[1]}/{uid}").status_code == 404 and len(client.get(urls[0]).json()["tracks"]) == 1


def test_video_without_sound_gets_a_silent_original(client, me, movies, media_root, run_jobs, db):
    r = client.post("/api/reels", files={"file": ("m.mp4", movies["reel_silent"], "video/mp4")}, data={"title": "Silent", "language": "te"})
    url = f"/api/reels/uid/{r.json()['video_uid']}/audio-tracks"
    _add(client, url, "en", _tone(500, SECONDS, "ogg"), "a.ogg", "audio/ogg")
    run_jobs()
    master = _file(client.get(url).json()["hls_url"], media_root)
    assert _heard(master, "en") == pytest.approx(500, abs=8) and _heard(master, "te") == 0


def test_edited_video_gets_a_new_playlist(client, film, run_jobs, media_root, db, movies):
    kind, url, row = film
    _add(client, url, "en", _tone(500, SECONDS))
    run_jobs()
    old = client.get(url).json()["hls_url"]
    fresh = _file(row.video_url, media_root).with_name("edited.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(_file(row.video_url, media_root)), "-vf", "hflip", "-c:a", "copy", str(fresh)], check=True)
    row.video_url = row.video_url.rsplit("/", 1)[0] + "/edited.mp4"
    db.commit()
    assert client.get(url).json()["hls_url"] is None                                     # never the old picture
    run_jobs()
    new = client.get(url).json()["hls_url"]
    assert new and new != old and not _file(old, media_root).parent.exists()
    assert _heard(_file(new, media_root), "en") == pytest.approx(500, abs=8)
    short = fresh.with_name("short.mp4")                                                  # trimmed: the dub no longer fits
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(fresh), "-t", "3", str(short)], check=True)
    row.video_url = row.video_url.replace("edited", "short")
    db.commit()
    client.get(url)
    run_jobs()
    data = client.get(url).json()
    assert data["hls_url"] is None and data["tracks"][0]["status"] == "FAILED" and data["tracks"][0]["error"]["code"] == "DURATION_MISMATCH"
    assert _add(client, url, "en", _tone(500, 3)).status_code == 202                       # replaces the failed one
    run_jobs()
    assert [t["status"] for t in client.get(url).json()["tracks"]] == ["READY"]


def test_processing_error_keeps_the_video_live(client, film, run_jobs, db, monkeypatch):
    kind, url, row = film
    _add(client, url, "en", _tone(500, SECONDS))
    monkeypatch.setattr(cas, "_segment", lambda *a: (_ for _ in ()).throw(RuntimeError("disk full")))
    for _ in range(3):
        run_jobs()
        db.query(models.MediaProcessingJob).update({"next_attempt_at": None})
        db.commit()
    track = client.get(url).json()["tracks"][0]
    assert track["status"] == "FAILED" and track["error"]["code"] == "PROCESSING_FAILED" and "disk" not in str(track)
    db.refresh(row)
    assert row.upload_status == "PUBLISHED" and row.video_url


def test_deleting_the_video_removes_its_tracks(client, film, run_jobs, db, media_root):
    kind, url, row = film
    _add(client, url, "en", _tone(500, SECONDS))
    run_jobs()
    assert client.delete(url.removesuffix("/audio-tracks")).status_code == 200
    assert db.query(models.ContentAudioTrack).count() == 0
    assert not (media_root / "hls" / f"{kind}s" / row.video_uid).exists() and list((media_root / cas.LANGUAGE_FOLDER).glob("*")) == []


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_video_and_tracks_in_one_background_upload(client, me, space, run_jobs, movies, media_root, db, kind):
    blobs = [_mp4(movies[kind]), (_tone(500, SECONDS), "Aaya Sher.mp3", "audio/mp3", {"role": "audio", "language_code": "en"}),
             (_tone(700, SECONDS), "hi.mp3", "audio/mpeg", {"role": "audio", "language_code": "hi"}),
             (_tone(900, 20), "long.mp3", "audio/mpeg", {"role": "audio", "language_code": "ta"})]
    uid = _upload(client, kind, blobs, {"title": "Dubbed", "language": "te"})
    assert [f.get("language_code") for f in _status(client, uid)["files"]] == [None, "en", "hi", "ta"]
    for _ in range(3):
        run_jobs()
    body = _status(client, uid)
    assert body["status"] == "READY", body
    assert [(t["language_code"], t["status"]) for t in body["audio_tracks"]] == [("en", "READY"), ("hi", "READY"), ("ta", "FAILED")]
    assert body["audio_tracks"][2]["error"]["code"] == "DURATION_MISMATCH"                 # one bad dub doesn't stop the video
    assert [t["track_uid"] for t in body["audio_tracks"]] == [f["file_id"] for f in body["files"][1:]]
    data = client.get(f"{KIND_BASE[kind]}/{body['content']['uid']}/audio-tracks").json()
    assert data["original_language"]["language_code"] == "te" and _heard(_file(data["hls_url"], media_root), "hi") == pytest.approx(700, abs=8)


def test_wrong_audio_in_a_background_upload_is_refused_at_once(client, me, space, movies, db):
    video = _spec(movies["reel"], "v.mp4", "video/mp4")
    def audio(**kw):
        return {"file_name": "a.mp3", "mime_type": "audio/mpeg", "size_bytes": 100, "role": "audio", "language_code": "en", **kw}
    meta = {"title": "t", "language": "te"}
    for kind, files, m, text in [
        ("reel", [video, audio()], {"title": "t"}, "metadata.language"), ("reel", [video, audio(language_code="te")], meta, "original language"),
        ("reel", [video, audio(), audio(language_code="English")], meta, "two English"), ("reel", [video, audio(language_code=None)], meta, "language_code"),
        ("reel", [video, audio(language_code="klingon")], meta, "Unsupported language"), ("reel", [video, audio(mime_type="text/html")], meta, "Unsupported file"),
        ("reel", [video, audio(size_bytes=26 * MB)], meta, "max 25MB"), ("reel", [audio()], meta, "media files"),
        ("post", [_spec(_jpeg()), audio()], {}, "Only a reel or a long video"), ("reel", [{**video, "language_code": "en"}], meta, "metadata.language"),
    ]:
        r = _start(client, kind, files, m)
        assert r.status_code == 400 and text in r.json()["message"], (text, r.text)
    assert db.query(models.UploadSession).count() == 0


# ---------------------------------------------------------------- 31 Dec: "Unable to play video" on Home after posting

import json as _json  # noqa: E402


def _phone_file(path: Path, w: int, h: int, *codec: str, seconds: float = 2) -> Path:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=30:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=duration={seconds}", *codec, "-c:a", "aac", "-shortest", str(path)],
                   check=True, capture_output=True)
    return path


def _index_to_end(src: Path, out: Path) -> Path:
    """Phone cameras write the index (moov) after the video data."""
    data, at, boxes = src.read_bytes(), 0, []
    while at < len(data):
        size = int.from_bytes(data[at:at + 4], "big")
        boxes.append((data[at + 4:at + 8], data[at:at + size]))
        at += size
    moov = bytearray(dict(boxes)[b"moov"])
    pos, length = moov.find(b"stco"), len(moov)
    while pos > 0:
        for k in range(int.from_bytes(moov[pos + 8:pos + 12], "big")):
            o = pos + 12 + 4 * k
            moov[o:o + 4] = (int.from_bytes(moov[o:o + 4], "big") - length).to_bytes(4, "big")
        pos = moov.find(b"stco", pos + 4)
    out.write_bytes(b"".join(d for name, d in boxes if name != b"moov") + bytes(moov))
    return out


@pytest.fixture(scope="module")
def phone(tmp_path_factory):
    """What phones really send: HEVC 10-bit HDR (iPhone), HEVC (Android), 4K, index at the end."""
    d = tmp_path_factory.mktemp("phone")
    hevc = ("-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error", "-tag:v", "hvc1")
    hdr = (*hevc, "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc")
    h264 = ("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-movflags", "+faststart")
    fine = _phone_file(d / "fine.mp4", 180, 320, *h264)
    return {
        "hdr": _phone_file(d / "hdr.mov", 180, 320, *hdr),
        "hevc": _phone_file(d / "hevc.mp4", 180, 320, *hevc, "-pix_fmt", "yuv420p"),
        "wide_hdr": _phone_file(d / "wide.mov", 320, 180, *hdr),
        "wide_4k": _phone_file(d / "wide4k.mp4", 3840, 2160, *h264, seconds=0.5),
        "fine": fine,
        "index_end": _index_to_end(fine, d / "index_end.mp4"),
    }


def _up(path: Path):
    return (path.name, path.read_bytes(), "video/quicktime" if path.suffix == ".mov" else "video/mp4")


def _assert_phones_play(url: str, root: Path, size: tuple[int, int] | None = None):
    path = _file(url, root)
    assert media_service.playback_problem(url) is None
    streams = _json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
                                         capture_output=True, text=True, check=True).stdout)["streams"]
    video = next(s for s in streams if s["codec_type"] == "video")
    assert (video["codec_name"], video["pix_fmt"]) == ("h264", "yuv420p")
    assert [s["codec_name"] for s in streams if s["codec_type"] == "audio"] == ["aac"]
    data = path.read_bytes()
    assert data.find(b"moov") < data.find(b"mdat")
    if size:
        assert (video["width"], video["height"]) == size
    assert not list(path.parent.glob(".playable-*"))        # nothing left behind


def _home(client, kind):
    return {i["reel_uid" if kind == "reel" else "video_uid"]: i for i in client.get(f"/api/{kind}s/home").json()["items"]}


@pytest.mark.parametrize("name", ["hdr", "hevc", "index_end", "fine"])
@pytest.mark.parametrize("path", ["/api/reels", "/api/reel-tools/upload"])
def test_posted_reel_plays_from_home(client, make_user, media_root, phone, name, path):
    client.login(make_user("pl_reel"))
    r = client.post(path, files={"file": _up(phone[name])}, data={"title": "t"})
    assert r.status_code == 201, r.text
    item = _home(client, "reel")[r.json()["video_uid"]]
    assert item["video_url"].endswith(".mp4") and _file(item["thumbnail_url"], media_root).is_file()
    _assert_phones_play(item["video_url"], media_root, (180, 320))
    if name == "fine":      # not touched: no quality loss, no extra waiting
        assert _file(item["video_url"], media_root).read_bytes() == phone["fine"].read_bytes()


@pytest.mark.parametrize("name, size", [("wide_hdr", (320, 180)), ("wide_4k", (1920, 1080))])
def test_posted_long_video_plays_from_home(client, make_user, media_root, phone, name, size, monkeypatch):
    from app.routers import long_video_routes
    monkeypatch.setattr(long_video_routes, "STATIC_ROOT", media_root)
    client.login(make_user("pl_vid"))
    r = client.post("/api/videos", files={"file": _up(phone[name])}, data={"title": "t"})
    assert r.status_code == 201, r.text
    item = _home(client, "video")[r.json()["video_uid"]]
    _assert_phones_play(item["video_url"], media_root, size)
    assert (item["width"], item["height"], item["mime_type"], item["orientation"]) == (*size, "video/mp4", "horizontal")
    assert item["file_size"] == _file(item["video_url"], media_root).stat().st_size


@pytest.mark.parametrize("kind, name", [("reel", "hdr"), ("video", "wide_hdr")])
def test_background_upload_is_in_home_only_when_it_plays(client, make_user, media_root, phone, run_jobs, kind, name):
    client.login(make_user("pl_async"))
    r = client.post(f"/api/{kind}s", files={"file": _up(phone[name])}, data={"title": "t"}, headers=ASYNC)
    assert r.status_code == 202, r.text
    first = r.json()[kind]
    assert first["upload_status"] == "PROCESSING" and first["video_uid"] not in _home(client, kind)
    run_jobs()
    item = _home(client, kind)[first["video_uid"]]
    assert item["upload_status"] == "PUBLISHED"
    assert item["video_url"] == first["video_url"]      # the app may keep the first URL
    _assert_phones_play(item["video_url"], media_root)


@pytest.mark.parametrize("kind, name", [("reel", "hdr"), ("video", "wide_hdr")])
@pytest.mark.parametrize("headers", [{}, ASYNC])
def test_draft_upload_complete_publish_plays_from_home(client, make_user, media_root, phone, run_jobs, kind, name, headers):
    client.login(make_user("pl_life"))
    uid = client.post(f"/api/{kind}s/initiate", data={"title": "t"}).json()
    uid = uid.get("video_uid") or uid["reel_uid"]
    assert uid not in _home(client, kind)               # a draft without a file was shown to its owner
    assert client.put(f"/api/{kind}s/{uid}/upload", files={"file": _up(phone[name])}, headers=headers).status_code in (200, 202)
    assert uid not in _home(client, kind)
    if headers:
        assert client.post(f"/api/{kind}s/{uid}/complete").status_code == 409       # still processing
        run_jobs()
    assert client.post(f"/api/{kind}s/{uid}/publish").status_code == 409            # not READY yet
    done = client.post(f"/api/{kind}s/{uid}/complete").json()
    assert done["upload_status"] == "READY"
    _assert_phones_play(done["video_url"], media_root)                              # READY means it plays
    assert uid not in _home(client, kind)
    assert client.post(f"/api/{kind}s/{uid}/publish").json()["upload_status"] == "PUBLISHED"
    _assert_phones_play(_home(client, kind)[uid]["video_url"], media_root)
    if kind == "video":
        assert uid in {i["video_uid"] for i in client.get("/api/videos/mine").json()["items"]}


def test_complete_refuses_when_the_file_is_gone(client, db, make_user, media_root, phone):
    client.login(make_user("pl_gone"))
    uid = client.post("/api/reels/initiate", data={"title": "t"}).json()
    uid = uid.get("video_uid") or uid["reel_uid"]
    url = client.put(f"/api/reels/{uid}/upload", files={"file": _up(phone["fine"])}).json()["video_url"]
    _file(url, media_root).unlink()
    r = client.post(f"/api/reels/{uid}/complete")
    assert r.status_code == 409 and "missing" in r.json()["message"]


@pytest.mark.parametrize("name", ["hdr", "index_end"])
def test_video_in_a_post_plays_from_home(client, make_user, media_root, phone, name):
    client.login(make_user("pl_post"))
    r = client.post("/api/posts", files={"file": _up(phone[name])}, data={"caption": "t"})
    assert r.status_code == 201, r.text
    item = client.get("/api/posts/feed").json()["items"][0]
    assert item["id"] == r.json()["id"] and item["media"][0]["media_type"] == "video"
    _assert_phones_play(item["media"][0]["media_url"], media_root)
    assert _file(item["media"][0]["thumbnail_url"], media_root).is_file()


def test_story_video_plays(client, make_user, media_root, phone):
    client.login(make_user("pl_story"))
    r = client.post("/api/stories", files={"file": _up(phone["hdr"])})
    assert r.status_code == 201, r.text
    _assert_phones_play(r.json()["media_url"], media_root)


@pytest.mark.parametrize("path, form", [("/api/reels", {"title": "t"}), ("/api/posts", {"caption": "t"})])
def test_cut_off_upload_is_refused_and_not_published(client, db, make_user, media_root, phone, path, form):
    client.login(make_user("pl_cut"))
    data = phone["index_end"].read_bytes()
    r = client.post(path, files={"file": ("v.mp4", data[:len(data) // 2], "video/mp4")}, data=form)
    assert r.status_code == 400 and "incomplete" in r.json()["message"]
    assert db.query(models.Reel).count() == 0 and db.query(models.Post).count() == 0
    assert not [p for p in media_root.rglob("*") if p.is_file()]


def test_a_video_that_cannot_be_converted_is_never_published(client, db, make_user, media_root, phone, run_jobs, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("ffmpeg could not convert the video")
    monkeypatch.setattr(media_service, "compress_video", broken)
    client.login(make_user("pl_fail"))
    assert client.post("/api/reels", files={"file": _up(phone["hdr"])}, data={"title": "t"}).status_code == 422
    assert client.post("/api/posts", files={"file": _up(phone["hdr"])}, data={"caption": "t"}).status_code == 422
    r = client.post("/api/reels", files={"file": _up(phone["hdr"])}, data={"title": "t"}, headers=ASYNC)
    run_jobs()
    assert client.get(f"/api/media/jobs/{r.json()['upload_id']}").json()["status"] == "failed"
    assert _home(client, "reel") == {} and client.get("/api/posts/feed").json()["items"] == []


def test_check_and_fix_videos_published_before(client, db, make_user, media_root, phone, tmp_path, monkeypatch):
    from app import media_worker
    monkeypatch.setattr(media_worker, "ORIGINALS", tmp_path / "originals")
    owner = make_user("pl_old")
    for folder in ("reels", "videos", "posts"):
        (media_root / folder).mkdir()
    for folder, name in (("reels", "hdr"), ("reels", "fine"), ("videos", "wide_hdr"), ("posts", "hevc")):
        (media_root / folder / phone[name].name).write_bytes(phone[name].read_bytes())
    old = models.Reel(user_id=owner.id, video_uid="old", title="t", video_url="/static/reels/hdr.mov")
    db.add_all([old, models.Reel(user_id=owner.id, video_uid="fine", title="t", video_url="/static/reels/fine.mp4"),
                models.Reel(user_id=owner.id, video_uid="gone", title="t", video_url="/static/reels/gone.mp4"),
                models.Video(user_id=owner.id, video_uid="wide", title="t", video_url="/static/videos/wide.mov",
                             mime_type="video/quicktime", file_size=1)])
    post = models.Post(user_id=owner.id, media_url="/static/posts/hevc.mp4", media_type=models.MediaType.video)
    db.add(post); db.flush()
    db.add(models.PostMedia(post_id=post.id, media_url=post.media_url, media_type=models.MediaType.video, position=0))
    db.commit()

    found = media_worker.check_videos(db)                                   # only looks
    assert (found["checked"], found["ok"], found["fixed"]) == (5, 1, 0)
    assert {(k, i) for k, i, _ in found["problems"]} == {("reel", "old"), ("reel", "gone"), ("video", "wide"), ("post", post.id)}
    assert (media_root / "reels/hdr.mov").read_bytes() == phone["hdr"].read_bytes()

    fixed = media_worker.check_videos(db, fix=True)
    assert fixed["fixed"] == 3 and [p[:2] for p in fixed["problems"]] == [("reel", "gone")]
    db.expire_all()
    assert old.video_url == "/static/reels/hdr.mov"                         # same URL, file now plays
    assert media_service.playback_problem(old.video_url) is None
    assert (tmp_path / "originals/hdr.mov").read_bytes() == phone["hdr"].read_bytes()
    assert media_worker.check_videos(db, fix=True)["fixed"] == 0


@pytest.fixture()
def served():
    """The real /static app on a folder with one file."""
    import tempfile
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.main import MediaFiles
    with tempfile.TemporaryDirectory() as folder:
        body = bytes(range(256)) * 4
        Path(folder, "v.mp4").write_bytes(body)
        site = FastAPI()
        site.mount("/static", MediaFiles(directory=folder))
        yield TestClient(site), body


@pytest.mark.parametrize("wanted, status, part, content_range", [
    ("bytes=0-1", 206, slice(0, 2), "bytes 0-1/1024"), ("bytes=100-", 206, slice(100, None), "bytes 100-1023/1024"),
    ("bytes=-10", 206, slice(-10, None), "bytes 1014-1023/1024"), ("bytes=1000-9999", 206, slice(1000, None), "bytes 1000-1023/1024"),
    ("bytes=1024-", 416, slice(0, 0), "bytes */1024"), ("bytes=5-2", 416, slice(0, 0), "bytes */1024"),
    ("bytes=0-1,4-5", 200, slice(None), None), ("bytes=-", 200, slice(None), None), (None, 200, slice(None), None)])
def test_static_files_answer_range_requests(served, wanted, status, part, content_range):
    site, body = served
    r = site.get("/static/v.mp4", headers={"Range": wanted} if wanted else {})
    assert (r.status_code, r.content, r.headers.get("content-range")) == (status, body[part], content_range)
    assert r.headers["accept-ranges"] == "bytes"
    if status == 206:
        assert int(r.headers["content-length"]) == len(r.content) and r.headers["content-type"] == "video/mp4"


def test_static_range_head_if_range_missing_and_not_modified(served):
    site, body = served
    r = site.head("/static/v.mp4", headers={"Range": "bytes=0-9"})
    assert (r.status_code, r.headers["content-length"], r.content) == (206, "10", b"")
    etag = site.get("/static/v.mp4").headers["etag"]
    assert site.get("/static/v.mp4", headers={"Range": "bytes=0-9", "If-Range": etag}).status_code == 206
    assert site.get("/static/v.mp4", headers={"Range": "bytes=0-9", "If-Range": '"old"'}).content == body
    assert site.get("/static/v.mp4", headers={"If-None-Match": etag}).status_code == 304
    assert site.get("/static/none.mp4", headers={"Range": "bytes=0-9"}).status_code == 404

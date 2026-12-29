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


def test_reel_upload_longer_than_5_seconds(client, db, make_user, long_clips, media_root):
    client.login(make_user("long"))
    uid, r = _lifecycle(client, long_clips["12s"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reel_uid"] == uid and body["upload_status"] == "PROCESSING" and body["upload_progress"] == 100
    assert body["thumbnail_url"] and _file(body["thumbnail_url"], media_root).stat().st_size > 0
    reel = db.query(models.Reel).filter_by(video_uid=uid).one()
    assert abs(reel.duration_seconds - 12) < 0.3
    assert _file(reel.video_url, media_root).read_bytes() == long_clips["12s"]      # stored byte-for-byte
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

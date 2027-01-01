"""Three staging reports: an upload that stays at "Preparing post...", a home
feed video that can't be played, and a profile picture that doesn't load."""
import io
import socket
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, create_engine, select
from sqlalchemy.orm import sessionmaker

from app import models
from app.services import media_jobs, media_service

ASYNC = {"Prefer": "respond-async"}


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=180x320:rate=15:duration=1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


@pytest.fixture()
def media_root(tmp_path, monkeypatch):
    root = tmp_path / "static"
    root.mkdir()
    monkeypatch.setattr(media_service, "STATIC_ROOT", root)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "0")
    return root


@pytest.fixture()
def factory(db):
    return sessionmaker(bind=db.get_bind())


def _queue_reel(client, clip) -> str:
    r = client.post("/api/reels", headers=ASYNC, files={"file": ("r.mp4", clip, "video/mp4")}, data={"title": "t"})
    assert r.status_code == 202, r.text
    return r.json()["upload_id"]


# ---- 1. the upload that never ends

def test_job_of_a_stopped_server_is_taken_over_within_minutes(client, db, make_user, clip, media_root, factory):
    client.login(make_user("st_kill"))
    upload_id = _queue_reel(client, clip)
    job_id = media_jobs.claim_next(db)                  # a worker took it...
    job = db.get(models.MediaProcessingJob, job_id)
    job.locked_by, job.locked_at = "other-server:1", datetime.now(timezone.utc) - timedelta(minutes=3)
    db.commit()
    assert media_jobs.recover_stale(db) == 0            # another server's job: it may still be busy
    job.locked_by = f"{socket.gethostname()}:1"         # ...and this server was restarted
    db.commit()
    assert client.get(f"/api/media/jobs/{upload_id}").json()["upload_status"] == "PROCESSING"
    assert media_jobs.recover_stale(db) == 1
    media_jobs.run_pending(factory)
    db.expire_all()
    body = client.get(f"/api/media/jobs/{upload_id}").json()
    assert (body["status"], body["upload_status"]) == ("completed", "PUBLISHED")


def test_a_long_job_is_not_taken_from_a_living_worker(client, db, make_user, clip, media_root, factory, monkeypatch):
    client.login(make_user("st_long"))
    _queue_reel(client, clip)
    seen = {}
    real = media_service.generate_video_thumbnail

    def long_work(*args, **kwargs):
        other = factory()
        try:
            job = other.query(models.MediaProcessingJob).filter_by(status="processing").one()
            job.locked_at = datetime.now(timezone.utc) - timedelta(minutes=50)      # 50 minutes of FFmpeg
            other.commit()
            media_jobs.keep_alive(other)
            seen["taken"] = media_jobs.recover_stale(other)
        finally:
            other.close()
        return real(*args, **kwargs)

    monkeypatch.setattr(media_service, "generate_video_thumbnail", long_work)
    media_jobs.run_pending(factory)
    assert seen == {"taken": 0}
    assert not media_jobs._active                       # finished: no longer kept alive
    db.expire_all()
    assert db.query(models.Reel).one().upload_status == "PUBLISHED"


def _session(db, user, **kwargs):
    row = models.UploadSession(upload_uid="up-1", user_id=user.id, client_upload_id="c-1", content_type="reel",
                               expires_at=datetime.now(timezone.utc) + timedelta(hours=1), **kwargs)
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("job_status, expected", [("completed", "READY"), ("failed", "FAILED")])
def test_upload_follows_its_finished_job(client, db, make_user, make_reel, factory, job_status, expected):
    """The server stopped between finishing the job and updating the upload."""
    user = make_user("st_gap")
    client.login(user)
    reel = make_reel(user)
    row = _session(db, user, status="PROCESSING", step="rendering", content_id=reel.id)
    db.add(models.MediaProcessingJob(upload_id="j-1", user_id=user.id, target_type="reel", target_id=reel.id, kind="reel_create",
                                     source_url=reel.video_url, status=job_status, error="ffmpeg broke" if job_status == "failed" else None))
    db.commit()
    media_jobs.recover_stale(db)
    assert client.get("/api/uploads/up-1").json()["status"] == "PROCESSING"     # it may just be a second behind
    db.query(models.UploadSession).update({"updated_at": datetime.now(timezone.utc) - timedelta(minutes=5)})
    db.commit()
    media_jobs.recover_stale(db)
    media_jobs.run_pending(factory)
    db.refresh(row)
    body = client.get("/api/uploads/up-1").json()
    assert body["status"] == expected
    assert (body["error"] or {}).get("message") == ("ffmpeg broke" if expected == "FAILED" else None)


def test_completed_upload_without_a_job_is_queued_again(db, make_user):
    row = _session(db, make_user("st_nojob"), status="UPLOADED")
    db.query(models.UploadSession).update({"updated_at": datetime.now(timezone.utc) - timedelta(minutes=5)})
    db.commit()
    media_jobs.recover_stale(db)
    media_jobs.recover_stale(db)
    jobs = db.query(models.MediaProcessingJob).filter_by(target_type="upload", target_id=row.id).all()
    assert [j.status for j in jobs] == ["queued"]


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_draft_upload_says_when_processing_is_over(client, make_user, media_root, clip, kind):
    client.login(make_user("st_draft"))
    uid = client.post(f"/api/{kind}s/initiate", data={"title": "t"}).json()[f"{kind}_uid"]
    assert "processing" not in client.get(f"/api/{kind}s/{uid}/status").json()
    client.put(f"/api/{kind}s/{uid}/upload", files={"file": ("v.mp4", clip, "video/mp4")})
    body = client.get(f"/api/{kind}s/{uid}/status").json()
    assert body["upload_status"] == "PROCESSING"            # unchanged: the app calls /complete next
    assert (body["processing"]["status"], body["processing"]["progress"], body["processing"]["error"]) == ("completed", 100, None)


def test_draft_status_ignores_the_failed_job_of_a_replaced_file(client, db, make_user, media_root, clip, factory):
    client.login(make_user("st_replace"))
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    url = f"/api/reels/{uid}/upload"
    client.put(url, files={"file": ("v.mp4", clip, "video/mp4")}, headers=ASYNC)
    job = db.query(models.MediaProcessingJob).one()
    job.status, job.error = "failed", "ffmpeg broke"
    db.commit()
    assert client.get(f"/api/reels/{uid}/status").json()["processing"]["error"] == "ffmpeg broke"
    client.put(url, files={"file": ("v.mp4", clip, "video/mp4")})
    assert client.get(f"/api/reels/{uid}/status").json()["processing"]["status"] == "completed"


# ---- 2. the home feed video that can't be played

@pytest.mark.parametrize("path, feed", [("/api/posts", "/api/posts/feed"), ("/api/reels", "/api/reels/home")])
@pytest.mark.parametrize("headers", [{}, ASYNC])
def test_unplayable_file_never_reaches_the_home_feed(client, make_user, media_root, path, feed, headers):
    client.login(make_user("st_junk"))
    r = client.post(path, files={"file": ("v.mp4", b"this is not a video" * 500, "video/mp4")}, data={"title": "t"}, headers=headers)
    assert r.status_code == 400 and "damaged" in r.json()["message"]
    assert client.get(feed).json()["total"] == 0
    assert not [p for p in media_root.rglob("*") if p.is_file()]


def test_chunked_upload_is_converted_whatever_its_name(client, make_user, media_root, factory, tmp_path):
    path = tmp_path / "hevc.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=180x320:rate=15:duration=1", "-c:v", "libx265",
                    "-preset", "ultrafast", "-x265-params", "log-level=none", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", str(path)], check=True)
    client.login(make_user("st_chunk"))
    uid = client.post("/api/reels/initiate").json()["reel_uid"]
    data = path.read_bytes()
    r = client.put(f"/api/reels/{uid}/upload/chunk", content=data, headers={
        "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}", "X-File-Name": "clip.m4v", "Content-Type": "application/octet-stream"})
    assert r.status_code == 202, r.text
    media_jobs.run_pending(factory)
    client.post(f"/api/reels/{uid}/complete")
    assert client.post(f"/api/reels/{uid}/publish").status_code == 200
    assert media_service.playback_problem(client.get("/api/reels/home").json()["items"][0]["video_url"]) is None


def test_upload_still_works_without_ffmpeg(media_root, monkeypatch, tmp_path):
    (tmp_path / "v.mp4").write_bytes(b"x" * 100)
    monkeypatch.setenv("PATH", "")
    assert media_service.is_unreadable_video(tmp_path / "v.mp4") is False


# ---- 3. the profile picture that doesn't load

def _picture(kind="JPEG") -> bytes:
    out = io.BytesIO()
    Image.effect_noise((300, 300), 60).convert("RGB").save(out, kind)
    return out.getvalue()


def _avatar(client, user, data, mime, name="photo.jpg"):
    return client.post(f"/api/users/{user.id}/avatar", files={"file": (name, data, mime)})


@pytest.mark.parametrize("kind, mime, ext", [
    ("JPEG", "image/jpeg", ".jpg"), ("JPEG", "image/jpg", ".jpg"), ("JPEG", "image/*", ".jpg"),
    ("JPEG", "application/octet-stream", ".jpg"), ("PNG", "image/*", ".png"), ("WEBP", "image/jpeg", ".webp")])
def test_profile_picture_is_stored_as_what_it_is(client, make_user, media_root, kind, mime, ext):
    user = make_user("st_pic")
    client.login(user)
    r = _avatar(client, user, _picture(kind), mime)
    assert r.status_code == 200, r.text
    url = r.json()["avatar_url"]
    assert url.endswith(ext) and client.get(f"/api/users/{user.id}").json()["avatar_url"] == url
    with Image.open(media_root / url.split("/static/")[1]) as image:
        image.load()
        assert image.format == kind


def test_samsung_portrait_photo_is_a_jpeg(client, make_user, media_root):
    user = make_user("st_mpo")
    client.login(user)
    out = io.BytesIO()
    first, second = (Image.effect_noise((200, 200), 60).convert("RGB") for _ in range(2))
    first.save(out, "MPO", save_all=True, append_images=[second])
    r = _avatar(client, user, out.getvalue(), "image/jpeg")
    assert r.status_code == 200 and r.json()["avatar_url"].endswith(".jpg")


@pytest.mark.parametrize("data", [
    b"\0\0\0\x18ftypheic\0\0\0\0mif1heic" + b"\0" * 3000,      # an iPhone / Samsung HEIC named .jpg
    _picture()[:4000], b"not a picture" * 300])
@pytest.mark.parametrize("mime", ["image/jpeg", "image/*"])
def test_broken_profile_picture_is_refused_and_the_old_one_stays(client, make_user, media_root, data, mime):
    user = make_user("st_bad")
    client.login(user)
    old = _avatar(client, user, _picture(), "image/jpeg").json()["avatar_url"]
    assert _avatar(client, user, data, mime).status_code == 400
    assert client.get(f"/api/users/{user.id}").json()["avatar_url"] == old
    assert [p.name for p in (media_root / "avatars").iterdir()] == [old.rsplit("/", 1)[1]]


def test_links_stored_without_a_host_can_be_repaired(tmp_path):
    from app.move_media_base_url import rewrite_base_url
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    table = Table("things", MetaData(), Column("id", Integer, primary_key=True), Column("url", String(500)), Column("data", JSON))
    table.metadata.create_all(engine)
    new = "http://staging.test:8001"
    with engine.begin() as c:
        c.execute(table.insert(), [
            {"id": 1, "url": "/static/avatars/a.jpg", "data": {"url": "/static/reels/a.mp4", "n": 1}},
            {"id": 2, "url": f"{new}/static/avatars/b.jpg", "data": {"note": "see /static/x"}}])
    assert rewrite_base_url(engine, "relative", new) == {"things.url": 1, "things.data": 1}
    assert rewrite_base_url(engine, "relative", new, apply=True) == {"things.url": 1, "things.data": 1}
    with engine.connect() as c:
        rows = list(c.execute(select(table).order_by(table.c.id)))
    assert (rows[0].url, rows[0].data) == (f"{new}/static/avatars/a.jpg", {"url": f"{new}/static/reels/a.mp4", "n": 1})
    assert (rows[1].url, rows[1].data) == (f"{new}/static/avatars/b.jpg", {"note": "see /static/x"})
    assert rewrite_base_url(engine, "relative", new) == {}


def test_group_picture_follows_the_same_rule(client, db, make_user, media_root):
    user = make_user("st_group")
    client.login(user)
    group = models.Conversation(is_group=True, title="g", created_by_id=user.id)
    db.add(group)
    db.flush()
    db.add(models.ConversationParticipant(conversation_id=group.id, user_id=user.id, role="admin"))
    db.commit()
    url = f"/api/chat/conversations/{group.id}/avatar"
    assert client.post(url, files={"file": ("p.jpg", b"not a picture" * 300, "image/jpeg")}).status_code == 400
    assert client.post(url, files={"file": ("p.jpg", _picture(), "image/jpg")}).status_code == 200


# ---- the read-only check for staging

def test_check_uploads_lists_what_is_stuck_or_broken(db, make_user, make_reel, media_root, capsys):
    from app.media_worker import check_uploads
    user = make_user("st_check")
    (media_root / "avatars").mkdir()
    (media_root / "avatars" / "x.jpg").write_bytes(b"nope")
    user.avatar_url = "/static/avatars/x.jpg"
    make_reel(make_user("st_ok"))                        # published: not listed
    stuck = make_reel(user, upload_status="PROCESSING", video_uid="stuck-1")
    stuck.created_at = datetime.now(timezone.utc) - timedelta(hours=3)
    db.commit()
    found = check_uploads(db)
    assert found == {"stuck": [("reel", "stuck-1", "PROCESSING")], "avatars": [(user.id, "not a readable image")], "links": {"(no address)": 3}}
    assert "stuck-1" in capsys.readouterr().out

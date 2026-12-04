"""POST /api/videos/uid/{video_uid}/comments/media — real multipart upload
(no save_upload_file mock), and the schema drift that caused HTTP 500 on
existing databases."""

import io
import subprocess

import pytest
from sqlalchemy import create_engine, inspect, text

from app import models
from app.schema_sync import sync_schema
from app.services import media_service


def _jpeg_bytes() -> bytes:
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=32x32",
         "-frames:v", "1", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
        capture_output=True, check=True,
    )
    return out.stdout


@pytest.fixture()
def tmp_static(tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    return tmp_path


@pytest.fixture()
def video(db, make_user):
    owner = make_user("owner")
    row = models.Video(user_id=owner.id, video_uid="media-vid", title="t",
                       video_url="/static/videos/x.mp4", file_size=1)
    db.add(row)
    db.commit()
    return row


def test_postman_style_form_data_upload_saves_real_file(client, make_user, video, tmp_static):
    fan = make_user("fan")
    client.login(fan)
    r = client.post(
        f"/api/videos/uid/{video.video_uid}/comments/media",
        files={"media": ("photo.jpg", io.BytesIO(_jpeg_bytes()), "image/jpeg")},
        data={"caption": "  love it  "},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["content"] == "love it" and body["media_type"] == "photo"
    assert body["video_uid"] == "media-vid" and body["user"]["username"] == "fan"
    filename = body["media_url"].rsplit("/comments/", 1)[1]
    assert (tmp_static / "comments" / filename).stat().st_size > 0

    # caption is optional
    r2 = client.post(f"/api/videos/uid/{video.video_uid}/comments/media",
                     files={"media": ("p.png", b"\x89PNG\r\n\x1a\nxx", "image/png")})
    assert r2.status_code == 201 and r2.json()["content"] == ""

    listed = client.get(f"/api/videos/uid/{video.video_uid}/comments").json()
    assert listed["total"] == 2


def test_media_comment_errors_are_4xx_not_500(client, make_user, video, tmp_static):
    client.login(make_user("fan"))
    url = f"/api/videos/uid/{video.video_uid}/comments/media"
    assert client.post(url, files={"media": ("a.txt", b"x", "text/plain")}).status_code == 400
    assert client.post(url, files={"media": ("a.jpg", b"", "image/jpeg")}).status_code == 400
    assert client.post(url, data={"caption": "no file"}).status_code == 400
    assert client.post("/api/videos/uid/nope/comments/media",
                       files={"media": ("a.jpg", b"x", "image/jpeg")}).status_code == 404


def test_schema_sync_adds_missing_video_comment_columns(tmp_path):
    """Root cause: an existing `video_comments` table without media_url /
    media_type (create_all never alters tables) made every insert 500."""
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE video_comments (id INTEGER PRIMARY KEY, video_id INT NOT NULL, "
            "user_id INT NOT NULL, content TEXT NOT NULL, created_at DATETIME)"))
        conn.execute(text("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)"))
    applied = sync_schema(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("video_comments")}
    assert {"media_url", "media_type"} <= cols
    assert "shared_video_id" in {c["name"] for c in inspect(engine).get_columns("messages")}
    assert any("media_url" in ddl for ddl in applied)
    assert sync_schema(engine) == []  # idempotent

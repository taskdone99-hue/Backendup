"""Wallpaper hardening: real-content check, safe extensions, DELETE /wallpaper,
size cap and deleted-chat permission. Uses in-memory images (no media fixtures)."""
import io
import struct
import zlib

from PIL import Image

import pytest

from app import models
from app.services import media_service
from test_chat_delete_and_pending import _friends_dm, tmp_media  # noqa: F401


def _png():
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"\x00" + b"\xff\x00\x00" * 2
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(buf, format="JPEG")
    return buf.getvalue()


JPEG = _jpeg()  # a real JPEG: uploads are fully decoded, a bare header is rejected


def _post(client, cid, name, ctype, data):
    return client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": (name, data, ctype)})


@pytest.fixture()
def dm(client, make_user, follow, tmp_media):  # noqa: F811
    return _friends_dm(client, make_user, follow, "wph")


@pytest.mark.parametrize("name,ctype,data", [
    ("x.html", "image/png", b"<script>alert(1)</script>"),
    ("x.svg", "image/png", b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>"),
    ("fake.png", "image/png", b"this is not an image"),
])
def test_non_image_content_is_rejected_and_nothing_stored(client, dm, name, ctype, data):
    a, b, cid = dm
    client.login(a)
    r = _post(client, cid, name, ctype, data)
    assert r.status_code == 400
    assert "not a valid image" in r.json()["message"]
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"


def test_dangerous_filename_extension_is_never_stored(client, dm):
    a, b, cid = dm
    client.login(a)
    r = _post(client, cid, "evil.html", "image/png", _png())
    assert r.status_code == 200
    assert r.json()["url"].endswith(".png")


def test_header_only_png_is_rejected(client, dm):
    a, b, cid = dm
    client.login(a)
    r = _post(client, cid, "fake.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    assert r.status_code == 400 and "not a valid image" in r.json()["message"]


def test_stored_extension_follows_real_content(client, dm):
    a, b, cid = dm
    client.login(a)
    r = _post(client, cid, "a.png", "image/png", JPEG)  # JPEG bytes declared as PNG
    assert r.status_code == 200
    url = r.json()["url"]
    assert url.endswith(".jpg")
    assert media_service._local_path_from_url(url).exists()


def test_wallpaper_size_cap(client, dm):
    a, b, cid = dm
    client.login(a)
    r = _post(client, cid, "big.png", "image/png", _png() + b"0" * (11 * 1024 * 1024))
    assert r.status_code == 400 and "max 10MB" in r.json()["message"]


def test_delete_wallpaper_removes_photo_file_and_keeps_tint(client, dm):
    a, b, cid = dm
    client.login(a)
    assert client.put(f"/api/chat/conversations/{cid}/theme", json={"tint": "pink"}).status_code == 200
    url = _post(client, cid, "w.png", "image/png", _png()).json()["url"]
    path = media_service._local_path_from_url(url)
    assert path.exists()
    r = client.delete(f"/api/chat/conversations/{cid}/wallpaper")
    assert r.status_code == 200 and r.json()["type"] == "default" and r.json()["url"] is None
    assert not path.exists()
    assert client.get(f"/api/chat/conversations/{cid}/theme").json()["tint"]["key"] == "pink"


def test_delete_wallpaper_is_per_user(client, dm):
    a, b, cid = dm
    client.login(a)
    url = _post(client, cid, "w.png", "image/png", _png()).json()["url"]
    client.login(b)
    client.delete(f"/api/chat/conversations/{cid}/wallpaper")
    client.login(a)
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["url"] == url


def test_delete_wallpaper_permissions(client, make_user, dm):
    a, b, cid = dm
    client.login(make_user("wph_outsider"))
    assert client.delete(f"/api/chat/conversations/{cid}/wallpaper").status_code == 403
    client.login(None)
    assert client.delete(f"/api/chat/conversations/{cid}/wallpaper").status_code == 401


def test_user_who_deleted_the_chat_cannot_change_wallpaper(client, db, dm):
    from datetime import datetime, timezone
    a, b, cid = dm
    row = db.query(models.ConversationParticipant).filter_by(conversation_id=cid, user_id=a.id).first()
    row.deleted_at = datetime.now(timezone.utc)
    db.commit()
    client.login(a)
    base = f"/api/chat/conversations/{cid}"
    assert client.put(base + "/wallpaper", json={"preset": "sage"}).status_code == 403
    assert _post(client, cid, "w.png", "image/png", _png()).status_code == 403
    assert client.delete(base + "/wallpaper").status_code == 403
    assert client.get(base + "/wallpaper").status_code == 403
    assert client.put(base + "/theme", json={"tint": "pink"}).status_code == 403


def test_truncated_jpeg_is_rejected(client, dm):
    a, b, cid = dm
    client.login(a)
    # real JPEG signature, then garbage instead of the rest of the image
    response = _post(client, cid, "broken.jpg", "image/jpeg", b"\xff\xd8\xff\xe0" + b"broken")
    assert response.status_code == 400
    assert "not a valid image" in response.json()["message"]


@pytest.mark.parametrize("url", [
    "/static/../../etc/passwd",
    "https://example.test/static/%2e%2e/%2e%2e/etc/passwd",
    "/static/..%2f..%2fetc/passwd",
    "/static/",
])
def test_local_path_rejects_traversal_and_empty_paths(url):
    assert media_service._local_path_from_url(url) is None

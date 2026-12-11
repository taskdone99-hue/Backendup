"""Chat wallpaper / photo: permissions, validation, upload failures, per-user
isolation and cleanup of replaced or reset photo files."""
from pathlib import Path

import pytest

from app.services import media_service
from test_chat_delete_and_pending import _friends_dm, tmp_media  # noqa: F401

MEDIA = Path(__file__).parent / "sweep_media"


def _local(url):
    return media_service._local_path_from_url(url)


def _upload(client, cid, name="image.jpg", ctype="image/jpeg", data=None):
    data = MEDIA.joinpath(name).read_bytes() if data is None else data
    return client.post(f"/api/chat/conversations/{cid}/wallpaper", files={"file": (name, data, ctype)})


@pytest.fixture()
def dm(client, make_user, follow, tmp_media):  # noqa: F811
    a, b, cid = _friends_dm(client, make_user, follow, "wpx")
    return a, b, cid


@pytest.mark.parametrize("method,suffix", [("get", "/wallpaper"), ("put", "/wallpaper"), ("post", "/wallpaper"),
                                           ("get", "/theme"), ("put", "/theme"), ("delete", "/theme")])
def test_outsider_forbidden_and_anonymous_unauthorized(client, make_user, dm, method, suffix):
    a, b, cid = dm
    kw = {"put": {"json": {"preset": "sage"}}, "post": {"files": {"file": ("i.jpg", b"x", "image/jpeg")}}}.get(method, {})
    if suffix == "/theme" and method == "put":
        kw = {"json": {"tint": "pink"}}
    client.login(make_user("wpx_outsider"))
    assert getattr(client, method)(f"/api/chat/conversations/{cid}{suffix}", **kw).status_code == 403
    client.login(None)
    assert getattr(client, method)(f"/api/chat/conversations/{cid}{suffix}", **kw).status_code == 401


def test_presets_require_login(client):
    assert client.get("/api/chat/wallpapers").status_code == 401


def test_unknown_conversation_is_403_not_500(client, dm):
    a, _, _ = dm
    client.login(a)
    assert client.get("/api/chat/conversations/999999/wallpaper").status_code == 403


@pytest.mark.parametrize("body", [{"preset": "neon"}, {"preset": "   "}, {"preset": 5}, {"preset": ["sage"]}])
def test_select_rejects_unknown_presets(client, dm, body):
    a, _, cid = dm
    client.login(a)
    assert client.put(f"/api/chat/conversations/{cid}/wallpaper", json=body).status_code == 400
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"


def test_each_preset_selects_and_empty_body_removes(client, dm):
    a, _, cid = dm
    client.login(a)
    for key in ("aurora", "sage", "mellow", "mist", "sky"):
        r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": key.upper()}).json()
        assert (r["type"], r["preset"], r["preset_name"]) == ("preset", key, key.capitalize())
    r = client.put(f"/api/chat/conversations/{cid}/wallpaper", json={}).json()
    assert r["type"] == "default" and r["message"] == "Wallpaper removed" and r["updated_at"] is None


@pytest.mark.parametrize("name,ctype,data", [
    ("clip.mp4", "video/mp4", None),                 # video not allowed as wallpaper
    ("captions.vtt", "text/vtt", None),
    ("a.txt", "text/plain", b"hello"),
    ("a.pdf", "application/pdf", b"%PDF-1.4"),
    ("a.svg", "image/svg+xml", b"<svg/>"),
])
def test_upload_rejects_non_image_files_and_stores_nothing(client, dm, tmp_media, name, ctype, data):  # noqa: F811
    a, _, cid = dm
    client.login(a)
    assert _upload(client, cid, name, ctype, data).status_code == 400
    assert not list((tmp_media / "static").rglob("*.*")) if (tmp_media / "static").exists() else True
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"


def test_upload_without_file_is_400(client, dm):
    a, _, cid = dm
    client.login(a)
    assert client.post(f"/api/chat/conversations/{cid}/wallpaper").status_code == 400


@pytest.mark.parametrize("name,ctype", [("image.jpg", "image/jpeg"), ("image.png", "image/png")])
def test_upload_real_images_succeed(client, dm, name, ctype):
    a, _, cid = dm
    client.login(a)
    r = _upload(client, cid, name, ctype)
    assert r.status_code == 200, r.text
    assert r.json()["type"] == "photo" and _local(r.json()["url"]).exists()
    assert client.get(f"/api/chat/conversations/{cid}/theme").json()["wallpaper"]["url"] == r.json()["url"]


def test_replacing_photo_deletes_the_previous_file(client, dm):
    a, _, cid = dm
    client.login(a)
    first = _upload(client, cid).json()["url"]
    second = _upload(client, cid, "image.png", "image/png").json()["url"]
    assert first != second
    assert not _local(first).exists() and _local(second).exists()


def test_selecting_preset_keeps_photo_for_reselect_then_reset_deletes_it(client, dm):
    a, _, cid = dm
    client.login(a)
    url = _upload(client, cid).json()["url"]
    client.put(f"/api/chat/conversations/{cid}/wallpaper", json={"preset": "sky"})
    assert _local(url).exists()                                              # still re-selectable
    r = client.put(f"/api/chat/conversations/{cid}/theme", json={"wallpaper": {"type": "photo"}})
    assert r.status_code == 200 and r.json()["wallpaper"]["url"] == url
    reset = client.delete(f"/api/chat/conversations/{cid}/theme")
    assert reset.status_code == 200 and reset.json()["wallpaper"]["type"] == "default"
    assert not _local(url).exists()                                          # no orphan left behind
    assert client.put(f"/api/chat/conversations/{cid}/theme", json={"wallpaper": {"type": "photo"}}).status_code == 400


def test_reset_without_any_settings_is_safe_and_idempotent(client, dm):
    a, _, cid = dm
    client.login(a)
    for _ in range(2):
        r = client.delete(f"/api/chat/conversations/{cid}/theme")
        assert r.status_code == 200 and r.json()["is_default"] is True


def test_photo_is_private_to_each_participant(client, dm):
    a, b, cid = dm
    client.login(a)
    url_a = _upload(client, cid).json()["url"]
    client.login(b)
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["type"] == "default"
    url_b = _upload(client, cid, "image.png", "image/png").json()["url"]
    client.delete(f"/api/chat/conversations/{cid}/theme")                    # B resets
    assert not _local(url_b).exists() and _local(url_a).exists()             # A's photo untouched
    client.login(a)
    assert client.get(f"/api/chat/conversations/{cid}/wallpaper").json()["url"] == url_a


@pytest.mark.parametrize("body", [{}, {"tint": "purple"}, {"theme": "nope"},
                                  {"wallpaper": {"type": "preset", "preset": "x"}},
                                  {"wallpaper": {"type": "preset"}}, {"wallpaper": {"type": "gif"}}])
def test_theme_validation(client, dm, body):
    a, _, cid = dm
    client.login(a)
    assert client.put(f"/api/chat/conversations/{cid}/theme", json=body).status_code == 400


def test_theme_solid_uses_tint_color_and_photo_needs_upload(client, dm):
    a, _, cid = dm
    client.login(a)
    r = client.put(f"/api/chat/conversations/{cid}/theme",
                   json={"tint": "pink", "wallpaper": {"type": "solid"}}).json()
    assert r["wallpaper"]["type"] == "solid" and r["wallpaper"]["solid_color"].startswith("#")
    assert r["tint"]["key"] == "pink" and r["is_default"] is False
    assert client.put(f"/api/chat/conversations/{cid}/theme",
                      json={"wallpaper": {"type": "photo"}}).status_code == 400

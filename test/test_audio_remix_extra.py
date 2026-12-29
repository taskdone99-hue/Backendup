"""Audio / Remix hub: trending visibility + pagination, sound upload validation,
saved list ordering, duplicate saves, detail and reels grid permissions."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import models
from test_chat_delete_and_pending import tmp_media  # noqa: F401  (temp static dir)

MEDIA = Path(__file__).parent / "sweep_media"
BASE = "/api/audio"


@pytest.fixture()
def make_audio(db):
    def _make(title="sound", owner=None):
        a = models.Audio(title=title, audio_url=f"/static/audio/{title}.m4a",
                         duration_seconds=10, created_by_user_id=owner.id if owner else None)
        db.add(a); db.commit(); db.refresh(a)
        return a
    return _make


def reel_with(make_reel, owner, audio, **kw):
    return make_reel(owner, audio_id=audio.id, **kw)


# ------------------------------------------------------------- trending

def test_trending_empty_and_validation(client, make_user):
    client.login(make_user("au_a"))
    assert client.get(f"{BASE}/trending").json() == {"total": 0, "limit": 20, "offset": 0, "items": []}
    for params in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"days": 0}, {"days": 91}):
        assert client.get(f"{BASE}/trending", params=params).status_code == 400, params


def test_trending_ranks_by_usage_and_paginates_without_duplicates(client, make_user, make_audio, make_reel):
    owner, viewer = make_user("au_owner"), make_user("au_viewer")
    sounds = [make_audio(f"s{i}") for i in range(4)]
    for audio, uses in zip(sounds, (1, 3, 2, 1)):
        for _ in range(uses):
            reel_with(make_reel, owner, audio)
    client.login(viewer)
    full = client.get(f"{BASE}/trending").json()
    assert [i["id"] for i in full["items"][:3]] == [sounds[1].id, sounds[2].id, sounds[3].id]  # ties: newest id first
    assert [i["reels_count"] for i in full["items"]] == [3, 2, 1, 1]
    pages = [client.get(f"{BASE}/trending", params={"limit": 3, "offset": o}).json() for o in (0, 3, 9)]
    assert [len(p["items"]) for p in pages] == [3, 1, 0] and all(p["total"] == 4 for p in pages)
    ids = [i["id"] for p in pages for i in p["items"]]
    assert ids == [i["id"] for i in full["items"]] and len(set(ids)) == 4


def test_trending_window_excludes_old_reels(client, db, make_user, make_audio, make_reel):
    owner = make_user("au_win")
    old, fresh = make_audio("old"), make_audio("fresh")
    r = reel_with(make_reel, owner, old)
    r.created_at = datetime.now(timezone.utc) - timedelta(days=30); db.commit()
    reel_with(make_reel, owner, fresh)
    client.login(owner)
    assert [i["id"] for i in client.get(f"{BASE}/trending").json()["items"]] == [fresh.id]
    assert client.get(f"{BASE}/trending", params={"days": 60}).json()["total"] == 2


def test_trending_does_not_count_private_or_blocked_authors(client, db, make_user, make_audio, make_reel):
    public, private, blocked, viewer = (make_user(n) for n in ("au_pub", "au_priv", "au_blk", "au_vw"))
    private.is_private = True
    db.add(models.UserBlock(blocker_id=viewer.id, blocked_id=blocked.id)); db.commit()
    audio = make_audio("shared")
    for who in (public, private, blocked):
        reel_with(make_reel, who, audio)
    client.login(viewer)
    assert client.get(f"{BASE}/trending").json()["items"][0]["reels_count"] == 1
    client.login(public)
    assert client.get(f"{BASE}/trending").json()["items"][0]["reels_count"] >= 1


def test_trending_works_anonymously(client, make_user, make_audio, make_reel):
    audio = make_audio("anon")
    reel_with(make_reel, make_user("au_anon_owner"), audio)
    client.login(None)
    r = client.get(f"{BASE}/trending")
    assert r.status_code == 200 and r.json()["total"] == 1


# ------------------------------------------------------------ upload

def _post_sound(client, name="audio.m4a", ctype="audio/mp4", data=None, **form):
    data = MEDIA.joinpath(name).read_bytes() if data is None else data
    return client.post(BASE, data={"title": "My sound", **form}, files={"file": (name, data, ctype)})


def test_upload_sound_success_requires_login_and_returns_duration(client, make_user, tmp_media):  # noqa: F811
    client.login(None)
    assert _post_sound(client).status_code == 401
    client.login(make_user("au_up"))
    r = _post_sound(client, artist="Me")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["title"] == "My sound" and body["artist"] == "Me" and body["reels_count"] == 0
    assert body["duration_seconds"] and body["duration_seconds"] >= 1


@pytest.mark.parametrize("name,ctype", [("image.jpg", "image/jpeg"), ("image.png", "image/png"),
                                        ("clip.mp4", "video/mp4"), ("captions.vtt", "text/vtt")])
def test_upload_rejects_non_audio_files_and_keeps_nothing(client, make_user, db, tmp_media, name, ctype):  # noqa: F811
    client.login(make_user("au_bad"))
    assert _post_sound(client, name, ctype).status_code == 400
    assert db.query(models.Audio).count() == 0
    static = tmp_media / "static"
    assert not (static.exists() and list(static.rglob("*.*")))     # rejected image was deleted, not orphaned


@pytest.mark.parametrize("form", [{"title": ""}, {"title": "   "}, {"title": "x" * 151}, {"duration_seconds": "0"},
                                  {"duration_seconds": "abc"}, {"artist": "y" * 151}])
def test_upload_validation(client, make_user, tmp_media, form):  # noqa: F811
    client.login(make_user("au_val"))
    data = {"title": "ok", **form}
    r = client.post(BASE, data=data, files={"file": ("audio.m4a", MEDIA.joinpath("audio.m4a").read_bytes(), "audio/mp4")})
    assert r.status_code == 400


def test_upload_requires_title_and_file(client, make_user):
    client.login(make_user("au_miss"))
    assert client.post(BASE, files={"file": ("a.m4a", b"x", "audio/mp4")}).status_code == 400
    assert client.post(BASE, data={"title": "t"}).status_code == 400


# ------------------------------------------------------------- saved

def test_saved_empty_pagination_order_and_duplicates(client, make_user, make_audio):
    me = make_user("au_saver")
    client.login(me)
    assert client.get(f"{BASE}/saved").json() == {"total": 0, "limit": 20, "offset": 0, "items": []}
    sounds = [make_audio(f"sv{i}") for i in range(5)]
    for a in sounds:                                   # all saved inside the same second
        assert client.post(f"{BASE}/{a.id}/save").json() == {"message": "Saved", "is_saved": True}
    again = client.post(f"{BASE}/{sounds[0].id}/save").json()
    assert again == {"message": "Already saved", "is_saved": True}
    assert client.get(f"{BASE}/saved").json()["total"] == 5
    pages = [client.get(f"{BASE}/saved", params={"limit": 2, "offset": o}).json() for o in (0, 2, 4, 6)]
    ids = [i["id"] for p in pages for i in p["items"]]
    assert ids == [a.id for a in reversed(sounds)]     # stable newest-first, no skips or repeats
    assert [len(p["items"]) for p in pages] == [2, 2, 1, 0]


def test_save_and_unsave_permissions_and_not_found(client, make_user, make_audio):
    a, b = make_user("au_s1"), make_user("au_s2")
    audio = make_audio("perm")
    client.login(None)
    assert client.post(f"{BASE}/{audio.id}/save").status_code == 401
    assert client.get(f"{BASE}/saved").status_code == 401
    client.login(a)
    assert client.post(f"{BASE}/999999/save").status_code == 404
    client.post(f"{BASE}/{audio.id}/save")
    client.login(b)
    assert client.get(f"{BASE}/saved").json()["total"] == 0           # saves are per user
    assert client.delete(f"{BASE}/{audio.id}/save").json() == {"message": "Removed", "is_saved": False}
    client.login(a)
    assert client.get(f"{BASE}/saved").json()["total"] == 1           # b's unsave didn't touch a's
    client.delete(f"{BASE}/{audio.id}/save")
    client.delete(f"{BASE}/{audio.id}/save")                          # idempotent
    assert client.get(f"{BASE}/saved").json()["total"] == 0
    assert client.get(f"{BASE}/{audio.id}").json()["is_saved"] is False


def test_concurrent_duplicate_save_does_not_500(client, db, make_user, make_audio, monkeypatch):
    me, audio = make_user("au_race"), make_audio("race")
    client.login(me)
    db.add(models.SavedAudio(user_id=me.id, audio_id=audio.id)); db.commit()
    # simulate the check-then-insert race: the first lookup reports "not saved yet"
    from app.routers import audio_routes
    real = audio_routes.models.SavedAudio
    calls = {"n": 0}
    orig_first = type(db.query(real).filter()).first

    def fake_first(self):
        calls["n"] += 1
        return None if calls["n"] == 2 else orig_first(self)  # 1st = audio lookup, 2nd = "already saved?" check
    monkeypatch.setattr(type(db.query(real).filter()), "first", fake_first)
    r = client.post(f"{BASE}/{audio.id}/save")
    assert r.status_code == 200 and r.json()["is_saved"] is True
    assert db.query(models.SavedAudio).count() == 1


# ----------------------------------------------------- detail + reels grid

def test_detail_not_found_and_public(client, make_audio):
    audio = make_audio("pub")
    client.login(None)
    r = client.get(f"{BASE}/{audio.id}")
    assert r.status_code == 200 and r.json()["can_remix"] is False and r.json()["remix_disabled_reason"] == "login_required"
    assert client.get(f"{BASE}/999999").status_code == 404
    assert client.get(f"{BASE}/999999/reels").status_code == 404


def test_reels_grid_pagination_validation_and_visibility(client, db, make_user, make_audio, make_reel):
    owner, viewer, hidden = make_user("au_g_o"), make_user("au_g_v"), make_user("au_g_h")
    hidden.is_private = True; db.commit()
    audio = make_audio("grid")
    mine = [reel_with(make_reel, owner, audio) for _ in range(3)]
    reel_with(make_reel, hidden, audio)
    client.login(viewer)
    p1 = client.get(f"{BASE}/{audio.id}/reels", params={"limit": 2}).json()
    p2 = client.get(f"{BASE}/{audio.id}/reels", params={"limit": 2, "offset": 2}).json()
    assert p1["total"] == p2["total"] == 3                           # private author's reel excluded
    ids = [i["video_uid"] for i in p1["items"] + p2["items"]]
    assert ids == [r.video_uid for r in reversed(mine)]
    for params in ({"limit": 0}, {"offset": -1}, {"sort": "random"}):
        assert client.get(f"{BASE}/{audio.id}/reels", params=params).status_code == 400
    assert client.get(f"{BASE}/{audio.id}/reels", params={"sort": "popular"}).json()["total"] == 3
    empty = make_audio("nobody")
    assert client.get(f"{BASE}/{empty.id}/reels").json()["items"] == []


# ------------------------------------------------------------- regressions (QA 2026-12-12)

def test_song_search_treats_percent_and_underscore_literally(client, make_user, make_audio):
    client.login(make_user("song_searcher"))
    make_audio("100% Hits"), make_audio("Chill_Vibes"), make_audio("Lofi Beat")
    for q, expected in (("%", ["100% Hits"]), ("_", ["Chill_Vibes"]), ("LOFI", ["Lofi Beat"]), ("zzz", [])):
        body = client.get("/api/search", params={"type": "songs", "q": q}).json()
        assert [i["title"] for i in body["items"]] == expected, q
        assert body["total"] == len(expected), q
    grouped = client.get("/api/search", params={"q": "%"}).json()
    assert [s["title"] for s in grouped["songs"]] == ["100% Hits"]


@pytest.mark.parametrize("url,ok", [
    ("/static/audio/a.m4a", True), ("https://cdn.example.com/a.mp3", True), ("http://x.example/a", True),
    ("javascript:alert(1)", False), ("data:audio/mp3;base64,AAAA", False), ("//evil.example/a.mp3", False),
    ("a.mp3", False), ("   ", False),
])
def test_post_music_audio_url_must_be_playable(client, make_user, make_post, url, ok):
    owner = make_user("music_owner")
    post = make_post(owner)
    client.login(owner)
    r = client.put(f"/api/posts/{post.id}/music", json={"title": "Song", "audio_url": url})
    assert r.status_code == (200 if ok else 400), (url, r.text)
    r = client.put(f"/api/posts/{post.id}", json={"music": {"title": "Song", "audio_url": url}})
    assert (r.status_code < 300) == ok, (url, r.status_code, r.text)

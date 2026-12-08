"""DELETE /api/videos/uid/{uid}/comments/{id} and /api/reels/uid/{uid}/comments/{id}."""

import io

from app import models
from app.services import media_service


def _video(db, owner, uid="vid-del"):
    v = models.Video(user_id=owner.id, video_uid=uid, title="t", video_url="/static/videos/x.mp4", file_size=1)
    db.add(v)
    db.commit()
    return v


def test_video_comment_delete_by_uid_author_owner_and_others(client, db, make_user):
    owner, author, stranger = make_user("owner"), make_user("author"), make_user("stranger")
    _video(db, owner)
    client.login(author)
    c1 = client.post("/api/videos/uid/vid-del/comments", json={"content": "one"}).json()["id"]
    c2 = client.post("/api/videos/uid/vid-del/comments", json={"content": "two"}).json()["id"]

    client.login(stranger)
    assert client.delete(f"/api/videos/uid/vid-del/comments/{c1}").status_code == 403

    client.login(author)  # author deletes own comment
    r = client.delete(f"/api/videos/uid/vid-del/comments/{c1}")
    assert r.status_code == 200 and r.json() == {"message": "Comment deleted", "comment_id": c1, "video_uid": "vid-del"}
    assert client.delete(f"/api/videos/uid/vid-del/comments/{c1}").status_code == 404  # already gone

    client.login(owner)  # video owner moderates someone else's comment
    assert client.delete(f"/api/videos/uid/vid-del/comments/{c2}").status_code == 200
    assert client.get("/api/videos/uid/vid-del/comments").json()["total"] == 0
    assert client.delete("/api/videos/uid/nope/comments/1").status_code == 404


def test_video_comment_delete_must_match_video(client, db, make_user):
    owner, author = make_user("o"), make_user("a")
    _video(db, owner, "v1")
    _video(db, owner, "v2")
    client.login(author)
    cid = client.post("/api/videos/uid/v1/comments", json={"content": "hi"}).json()["id"]
    assert client.delete(f"/api/videos/uid/v2/comments/{cid}").status_code == 404
    assert client.delete(f"/api/videos/uid/v1/comments/{cid}").status_code == 200


def test_deleting_photo_comment_removes_file(client, db, make_user, tmp_path, monkeypatch):
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    owner, author = make_user("o"), make_user("a")
    _video(db, owner)
    client.login(author)
    body = client.post("/api/videos/uid/vid-del/comments/media",
                       files={"media": ("emoji.png", io.BytesIO(b"\x89PNG\r\n\x1a\nxx"), "image/png")},
                       data={"caption": "testing image comment"}).json()
    path = tmp_path / "comments" / body["media_url"].rsplit("/comments/", 1)[1]
    assert path.is_file()
    assert client.delete(f"/api/videos/uid/vid-del/comments/{body['id']}").status_code == 200
    assert not path.exists()


def test_reel_comment_delete_by_uid(client, db, make_user, make_reel):
    owner, author = make_user("o"), make_user("a")
    reel = make_reel(owner, video_uid="reel-del")
    other = make_reel(owner, video_uid="reel-other")
    client.login(author)
    cid = client.post("/api/reels/uid/reel-del/comments", json={"content": "hi"}).json()["id"]
    assert client.delete(f"/api/reels/uid/reel-other/comments/{cid}").status_code == 404
    client.login(owner)
    assert client.delete(f"/api/reels/uid/reel-del/comments/{cid}").status_code == 403  # own comments only
    client.login(author)
    r = client.delete(f"/api/reels/uid/reel-del/comments/{cid}")
    assert r.status_code == 200 and r.json()["message"]
    assert client.get("/api/reels/uid/reel-del/comments").json()["total"] == 0


def test_new_reels_get_a_uid_and_old_ones_are_backfilled(client, db, make_user, tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    from app.schema_sync import sync_schema
    engine = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE reels (id INTEGER PRIMARY KEY, video_uid VARCHAR(36))"))
        c.execute(text("INSERT INTO reels (id, video_uid) VALUES (1, NULL), (2, 'keep-me'), (3, NULL)"))
    applied = sync_schema(engine)
    with engine.connect() as c:
        rows = dict(c.execute(text("SELECT id, video_uid FROM reels")).all())
    assert rows[2] == "keep-me" and rows[1] and rows[3] and rows[1] != rows[3]
    assert any("backfilled" in a for a in applied) and sync_schema(engine) == []

    monkeypatch.setattr("app.routers.content_routes.save_upload_file",
                        lambda f, folder, allow_video=False: ("/static/reels/r.mp4", "video"))
    monkeypatch.setattr("app.routers.content_routes.get_video_duration", lambda url: 3.0)
    monkeypatch.setattr("app.routers.content_routes.generate_video_thumbnail", lambda url, **k: None)
    client.login(make_user("u"))
    r = client.post("/api/reels", files={"file": ("r.mp4", b"x", "video/mp4")}, data={"title": "Test title"})
    assert r.status_code == 201 and len(r.json()["video_uid"]) == 36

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


# ---------------------------------------------------------------- 22 Dec: comment visibility = detail-page visibility

import pytest


def _content(kind, owner, make_post, make_reel):
    if kind == "post":
        p = make_post(owner, post_uid=f"post-{owner.username}")
        return p.id, f"post-{owner.username}"
    r = make_reel(owner, video_uid=f"reel-{owner.username}", upload_status="PUBLISHED")
    return r.id, f"reel-{owner.username}"


def _seed_comment(db, kind, cid, author):
    c = models.Comment(user_id=author.id, content="existing", **{f"{kind}_id": cid})
    db.add(c); db.commit(); db.refresh(c)
    return c.id


def _all_actions(client, kind, cid, uid, comment_id):
    """status codes of every comment action a viewer can try on the content."""
    return {
        "create_id": client.post(f"/api/{kind}s/{cid}/comments", json={"content": "x"}).status_code,
        "create_uid": client.post(f"/api/{kind}s/uid/{uid}/comments", json={"content": "x"}).status_code,
        "create_global": client.post(f"/api/comments/{kind}/uid/{uid}", json={"content": "x"}).status_code,
        "photo": client.post(f"/api/{kind}s/{cid}/comments/media", data={"caption": ""},
                             files={"media": ("a.png", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"0" * 64), "image/png")}).status_code,
        "list_id": client.get(f"/api/{kind}s/{cid}/comments").status_code,
        "list_uid": client.get(f"/api/{kind}s/uid/{uid}/comments").status_code,
        "reply": client.post(f"/api/comments/{comment_id}/reply", json={"content": "x"}).status_code,
        "like": client.post(f"/api/comments/{comment_id}/like").status_code,
        "replies": client.get(f"/api/comments/{comment_id}/replies").status_code,
    }


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_private_account_comments_need_a_follow(client, db, make_user, make_post, make_reel, follow, kind, monkeypatch):
    monkeypatch.setattr(media_service, "save_upload_file", lambda *a, **k: ("/static/comments/x.png", "image"))
    owner, fan, stranger = make_user("p_owner", is_private=True), make_user("p_fan"), make_user("p_stranger")
    follow(fan, owner)
    cid, uid = _content(kind, owner, make_post, make_reel)
    comment_id = _seed_comment(db, kind, cid, fan)
    client.login(stranger)
    got = _all_actions(client, kind, cid, uid, comment_id)
    assert set(got.values()) == {403}, got                                       # nothing leaks or is written
    assert db.query(models.Comment).filter_by(**{f"{kind}_id": cid}).count() == 1
    assert db.query(models.Like).filter_by(target_id=comment_id).count() == 0
    client.login(None)
    assert client.get(f"/api/{kind}s/{cid}/comments").status_code == 403         # anonymous too
    detail = client.get(f"/api/{kind}s/{cid}").status_code
    assert detail == 403                                                         # same rule as the detail page
    client.login(fan)
    got = _all_actions(client, kind, cid, uid, comment_id)
    assert got["create_id"] == got["create_uid"] == got["create_global"] == got["photo"] == got["reply"] == 201, got
    assert got["list_id"] == got["list_uid"] == got["like"] == got["replies"] == 200, got
    client.login(owner)
    assert client.get(f"/api/{kind}s/{cid}/comments").json()["total"] == 5


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_blocked_users_cannot_read_reply_or_like(client, db, make_user, make_post, make_reel, kind, monkeypatch):
    monkeypatch.setattr(media_service, "save_upload_file", lambda *a, **k: ("/static/comments/x.png", "image"))
    owner, blocked, other = make_user("b_owner"), make_user("b_blocked"), make_user("b_other")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id)); db.commit()
    cid, uid = _content(kind, owner, make_post, make_reel)
    comment_id = _seed_comment(db, kind, cid, other)
    client.login(blocked)
    got = _all_actions(client, kind, cid, uid, comment_id)
    assert got["create_id"] == 403 and got["photo"] == 403                       # unchanged responses
    assert got["create_uid"] in (403, 404) and got["create_global"] in (403, 404)
    assert got["list_id"] == got["list_uid"] == got["reply"] == got["like"] == got["replies"] == 404, got
    assert db.query(models.Comment).filter_by(**{f"{kind}_id": cid}).count() == 1
    assert db.query(models.Like).filter_by(target_id=comment_id).count() == 0
    client.login(other)                                                          # everyone else unaffected
    assert client.post(f"/api/comments/{comment_id}/reply", json={"content": "fine"}).status_code == 201


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_public_non_followers_can_comment(client, db, make_user, make_post, make_reel, kind):
    owner, stranger = make_user("o_public"), make_user("o_stranger")
    cid, uid = _content(kind, owner, make_post, make_reel)
    client.login(stranger)
    first = client.post(f"/api/{kind}s/{cid}/comments", json={"content": "hello"})
    assert first.status_code == 201
    assert client.post(f"/api/{kind}s/uid/{uid}/comments", json={"content": "again"}).status_code == 201
    assert client.post(f"/api/comments/{first.json()['id']}/reply", json={"content": "r"}).status_code == 201
    assert client.post(f"/api/comments/{first.json()['id']}/like").json()["likes_count"] == 1
    assert client.get(f"/api/{kind}s/{cid}/comments").json()["total"] == 2


def test_long_video_comments_follow_the_video_visibility(client, db, make_user):
    """Long videos have per-video visibility: a public video of a private account
    is visible (and commentable) like on its detail page; a private video is not."""
    owner, stranger = make_user("v_owner", is_private=True), make_user("v_stranger")
    db.add(models.Video(user_id=owner.id, video_uid="vis-pub", title="t", video_url="/static/videos/x.mp4",
                        upload_status="PUBLISHED", visibility="public"))
    db.add(models.Video(user_id=owner.id, video_uid="vis-priv", title="t", video_url="/static/videos/y.mp4",
                        upload_status="PUBLISHED", visibility="private"))
    db.commit()
    client.login(stranger)
    assert client.post("/api/videos/uid/vis-pub/comments", json={"content": "hi"}).status_code == 201
    assert client.post("/api/videos/uid/vis-priv/comments", json={"content": "hi"}).status_code == 404
    assert client.get("/api/videos/uid/vis-priv/comments").status_code == 404
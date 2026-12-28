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


def _base(kind, cid, uid):
    """Surviving comment routes: posts by numeric id, reels by UID."""
    return f"/api/posts/{cid}/comments" if kind == "post" else f"/api/reels/uid/{uid}/comments"


def _all_actions(client, kind, cid, uid, comment_id):
    """status codes of every comment action a viewer can try on the content."""
    base = _base(kind, cid, uid)
    got = {
        "create": client.post(base, json={"content": "x"}).status_code,
        "photo": client.post(f"{base}/media", data={"caption": ""},
                             files={"media": ("a.png", io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"0" * 64), "image/png")}).status_code,
        "list": client.get(base).status_code,
        "reply": client.post(f"/api/comments/{comment_id}/reply", json={"content": "x"}).status_code,
        "like": client.post(f"/api/comments/{comment_id}/like").status_code,
        "replies": client.get(f"/api/comments/{comment_id}/replies").status_code,
    }
    if kind == "reel":  # the global API covers reels and long videos only
        got["create_global"] = client.post(f"/api/comments/reel/uid/{uid}", json={"content": "x"}).status_code
    return got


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
    assert client.get(_base(kind, cid, uid)).status_code == 403                  # anonymous too
    detail = client.get(f"/api/reels/uid/{uid}" if kind == "reel" else f"/api/{kind}s/{cid}").status_code
    assert detail == 403                                                         # same rule as the detail page
    client.login(fan)
    got = _all_actions(client, kind, cid, uid, comment_id)
    assert got["create"] == got["photo"] == got["reply"] == got.get("create_global", 201) == 201, got
    assert got["list"] == got["like"] == got["replies"] == 200, got
    client.login(owner)
    assert client.get(_base(kind, cid, uid)).json()["total"] == (4 if kind == "reel" else 3)   # top-level only; the reply is not counted


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_blocked_users_cannot_read_reply_or_like(client, db, make_user, make_post, make_reel, kind, monkeypatch):
    monkeypatch.setattr(media_service, "save_upload_file", lambda *a, **k: ("/static/comments/x.png", "image"))
    owner, blocked, other = make_user("b_owner"), make_user("b_blocked"), make_user("b_other")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=blocked.id)); db.commit()
    cid, uid = _content(kind, owner, make_post, make_reel)
    comment_id = _seed_comment(db, kind, cid, other)
    client.login(blocked)
    got = _all_actions(client, kind, cid, uid, comment_id)
    if kind == "post":
        assert got["create"] == 403 and got["photo"] == 403                     # unchanged responses
    else:
        assert got["create"] in (403, 404) and got["photo"] in (403, 404) and got["create_global"] in (403, 404), got
    assert got["list"] == got["reply"] == got["like"] == got["replies"] == 404, got
    assert db.query(models.Comment).filter_by(**{f"{kind}_id": cid}).count() == 1
    assert db.query(models.Like).filter_by(target_id=comment_id).count() == 0
    client.login(other)                                                          # everyone else unaffected
    assert client.post(f"/api/comments/{comment_id}/reply", json={"content": "fine"}).status_code == 201


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_public_non_followers_can_comment(client, db, make_user, make_post, make_reel, kind):
    owner, stranger = make_user("o_public"), make_user("o_stranger")
    cid, uid = _content(kind, owner, make_post, make_reel)
    client.login(stranger)
    first = client.post(_base(kind, cid, uid), json={"content": "hello"})
    assert first.status_code == 201
    assert client.post(_base(kind, cid, uid), json={"content": "again"}).status_code == 201
    assert client.post(f"/api/comments/{first.json()['id']}/reply", json={"content": "r"}).status_code == 201
    assert client.post(f"/api/comments/{first.json()['id']}/like").json()["likes_count"] == 1
    assert client.get(_base(kind, cid, uid)).json()["total"] == 2


def test_removed_comment_routes_are_gone(client, db, make_user, make_post, make_reel):
    """22 Dec: posts comment by numeric id only; reels and long videos by UID only."""
    owner, viewer = make_user("rm_owner"), make_user("rm_viewer")
    post = make_post(owner, post_uid="rm-post")
    reel = make_reel(owner, video_uid="rm-reel")
    video = _video(db, owner, "rm-video")
    client.login(viewer)
    gone = [
        ("post", f"/api/posts/uid/{post.post_uid}/comments"),
        ("get", f"/api/posts/uid/{post.post_uid}/comments"),
        ("post", f"/api/posts/uid/{post.post_uid}/comments/media"),
        ("delete", f"/api/posts/uid/{post.post_uid}/comments/1"),
        ("post", f"/api/reels/{reel.id}/comments"),
        ("get", f"/api/reels/{reel.id}/comments"),
        ("post", f"/api/reels/{reel.id}/comments/media"),
        ("post", f"/api/videos/{video.id}/comments"),
        ("get", f"/api/videos/{video.id}/comments"),
        ("delete", f"/api/videos/{video.id}/comments/1"),
    ]
    for method, url in gone:
        kw = {"json": {"content": "x"}} if method == "post" else {}
        assert getattr(client, method)(url, **kw).status_code in (404, 405), (method, url)
    # the global API no longer takes posts
    assert client.post(f"/api/comments/post/uid/{post.post_uid}", json={"content": "x"}).status_code in (400, 422)
    assert client.get(f"/api/comments/post/uid/{post.post_uid}").status_code in (400, 422)
    assert db.query(models.Comment).count() == 0
    # the surviving routes still work
    assert client.post(f"/api/posts/{post.id}/comments", json={"content": "p"}).status_code == 201
    assert client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "r"}).status_code == 201
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "v"}).status_code == 201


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


# ---------------------------------------------------------------- photo / GIF comment files on reels and posts (23 Dec)

def _gif() -> bytes:
    from PIL import Image
    frames = [Image.new("RGB", (16, 16), c) for c in ((255, 0, 0), (0, 255, 0), (0, 0, 255))]
    out = io.BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    return out.getvalue()


def test_deleting_gif_comments_on_reels_and_posts_removes_their_files(client, db, make_user, make_reel, make_post, tmp_path, monkeypatch):
    from PIL import Image
    monkeypatch.setattr(media_service, "STATIC_ROOT", tmp_path)
    owner, fan, other = make_user("gf_owner"), make_user("gf_fan"), make_user("gf_other")
    reel, post = make_reel(owner), make_post(owner)

    def path_of(body):
        return tmp_path / "comments" / body["media_url"].rsplit("/comments/", 1)[1]

    client.login(fan)
    g = client.post(f"/api/reels/uid/{reel.video_uid}/comments/media", files={"media": ("a.gif", io.BytesIO(_gif()), "image/gif")},
                    data={"caption": "lol"}).json()
    assert g["media_type"] == "gif" and path_of(g).is_file()
    assert Image.open(path_of(g)).n_frames == 3                       # stored animated
    listed = client.get(f"/api/reels/uid/{reel.video_uid}/comments").json()["items"]
    assert [(i["id"], i["media_type"]) for i in listed] == [(g["id"], "gif")]
    # a GIF reply under it: deleting the parent removes both files
    client.login(other)
    reply = client.post(f"/api/comments/{g['id']}/reply", json={"content": "ha"}).json()
    reply_row = db.get(models.Comment, reply["id"])
    reply_file = tmp_path / "comments" / "reply.gif"
    reply_file.parent.mkdir(parents=True, exist_ok=True)
    reply_file.write_bytes(_gif())
    reply_row.media_url, reply_row.media_type = "/static/comments/reply.gif", "gif"
    db.commit()
    assert client.delete(f"/api/comments/{g['id']}").status_code == 403     # not the author
    client.login(fan)
    assert client.delete(f"/api/comments/{g['id']}").status_code == 200
    assert not path_of(g).exists() and not reply_file.exists()
    assert db.query(models.Comment).filter_by(reel_id=reel.id).count() == 0
    assert client.get(f"/api/reels/uid/{reel.video_uid}").json()["comments_count"] == 0

    p = client.post(f"/api/posts/{post.id}/comments/media", files={"media": ("a.gif", io.BytesIO(_gif()), "image/gif")}).json()
    assert path_of(p).is_file()
    assert client.delete(f"/api/comments/post/{post.id}/{p['id']}").status_code == 200    # global API, numeric ids
    assert not path_of(p).exists()



# ---------------------------------------------------------------- 28 Dec: edit post / reel comments
# There was no way to edit a post or reel comment (only add / delete).
# PATCH /api/comments/{comment_id} (numeric id, next to DELETE /api/comments/{comment_id}).

def test_edit_post_and_reel_comments(client, db, make_user, make_post, make_reel, monkeypatch):
    from app.services import comment_automation_service

    calls = []

    async def fake_on_comment_created(db_, comment):
        calls.append(comment.id)

    monkeypatch.setattr(comment_automation_service, "on_comment_created", fake_on_comment_created)
    owner, fan, other = make_user("ce_owner"), make_user("ce_fan"), make_user("ce_other")
    post, reel = make_post(owner), make_reel(owner)
    targets = {"post": (f"/api/posts/{post.id}/comments", f"/api/posts/{post.id}"),
               "reel": (f"/api/reels/uid/{reel.video_uid}/comments", f"/api/reels/uid/{reel.video_uid}")}
    for kind, (add, detail) in targets.items():
        client.login(fan)
        c = client.post(add, json={"content": "first take"}).json()
        assert c["edited_at"] is None
        r = client.patch(f"/api/comments/{c['id']}", json={"content": "  second take  "})
        assert r.status_code == 200, r.text
        assert r.json()["content"] == "second take" and r.json()["edited_at"] and r.json()["id"] == c["id"]
        row = db.get(models.Comment, c["id"])
        db.refresh(row)
        assert row.content == "second take" and row.edited_at is not None
        assert client.get(detail).json()["comments_count"] == 1                # edits never change counts
        assert any(i["content"] == "second take" and i["edited_at"] for i in client.get(add).json()["items"])
        same = client.patch(f"/api/comments/{c['id']}", json={"content": "second take"})
        assert same.status_code == 200 and same.json()["edited_at"] == r.json()["edited_at"]   # no change, no new stamp
        for payload in ({"content": "  "}, {"content": "x" * 2201}, {}):
            assert client.patch(f"/api/comments/{c['id']}", json=payload).status_code == 400
        client.login(owner)                                                   # the content owner can't edit it
        reply = client.post(f"/api/comments/{c['id']}/reply", json={"content": "thanks"}).json()
        r = client.patch(f"/api/comments/{c['id']}", json={"content": "owner edit"})
        assert r.status_code == 403 and r.json()["message"] == "You can only edit your own comments"
        assert client.patch(f"/api/comments/{reply['id']}", json={"content": "thanks a lot"}).json()["parent_id"] == c["id"]
        client.login(other)
        assert client.patch(f"/api/comments/{c['id']}", json={"content": "x"}).status_code == 403
        client.login(None)
        assert client.patch(f"/api/comments/{c['id']}", json={"content": "x"}).status_code == 401
        client.login(fan)
        assert client.patch("/api/comments/99999999", json={"content": "x"}).status_code == 404
        assert client.get(detail).json()["comments_count"] == 2
        db.refresh(row)
        assert row.content == "second take"
    assert len(calls) == 4          # 2 comments + 2 replies; the edits did not re-run Comment-to-DM

    client.login(fan)                                                         # @mention added by an edit notifies once
    c = client.post(targets["post"][0], json={"content": "nice"}).json()
    client.patch(f"/api/comments/{c['id']}", json={"content": f"nice @{other.username}"})
    client.patch(f"/api/comments/{c['id']}", json={"content": f"really nice @{other.username}"})
    assert db.query(models.Notification).filter_by(user_id=other.id, type=models.NotificationType.mention).count() == 1

    reel_comment = client.post(targets["reel"][0], json={"content": "hello"}).json()
    reel.comments_enabled = False
    db.commit()
    r = client.patch(f"/api/comments/{reel_comment['id']}", json={"content": "edited"})
    assert r.status_code == 403 and r.json()["message"] == "Comments are turned off for this reel"
    reel.comments_enabled = True
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=fan.id))
    db.commit()
    assert client.patch(f"/api/comments/{reel_comment['id']}", json={"content": "edited"}).status_code == 404
    assert db.get(models.Comment, reel_comment["id"]).content == "hello"


def test_schema_sync_adds_comment_edited_at():
    from app import schema_sync

    assert ("edited_at", "DATETIME NULL") in schema_sync._REQUIRED_COLUMNS["comments"]
    assert models.Comment.__table__.c.edited_at.nullable

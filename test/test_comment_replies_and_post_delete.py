"""Comment replies (existing APIs) and deleting posts / reels / comments that
have replies.

Regression (23 Dec): DELETE /api/posts/{post_id} answered 500 on MySQL/MariaDB
when a comment on the post had a reply. comments.parent_id is a
self-referencing foreign key without ON DELETE CASCADE; InnoDB checks it row
by row, so one `DELETE FROM comments WHERE post_id = ?` failed with error 1451
as soon as it reached a parent before its reply. SQLite (these tests) checks
foreign keys at the end of each statement, so the old code passed here.

`innodb_fk_order` restores the MySQL rule for the test database: no DELETE
on `comments` may remove a row while a reply to it still exists (including a
reply removed by the same statement). It raises like MySQL would.
"""
import pytest
from sqlalchemy import event

from app import models


class _InnoDBFKViolation(Exception):
    pass


@pytest.fixture()
def innodb_fk_order(db):
    engine = db.get_bind()
    seen = {"deletes": 0}

    def check(conn, cursor, statement, parameters, context, executemany):
        sql = " ".join(statement.split())
        if not sql.upper().startswith("DELETE FROM COMMENTS"):
            return
        seen["deletes"] += 1
        select = "SELECT comments.id FROM comments" + sql[len("DELETE FROM comments"):]
        probe = cursor.connection.cursor()
        try:
            probe.execute(select, parameters)
            ids = [row[0] for row in probe.fetchall()]
            if ids:
                marks = ",".join("?" * len(ids))
                probe.execute(f"SELECT COUNT(*) FROM comments WHERE parent_id IN ({marks})", ids)
                children = probe.fetchone()[0]
                if children:
                    raise _InnoDBFKViolation(
                        f"(1451) Cannot delete or update a parent row: {children} reply row(s) still reference "
                        f"comments {ids} (FOREIGN KEY parent_id REFERENCES comments(id)) — statement: {sql}")
        finally:
            probe.close()

    event.listen(engine, "before_cursor_execute", check)
    yield seen
    event.remove(engine, "before_cursor_execute", check)


def _thread(client, db, make_user, make_post, owner=None):
    """A post with: top-level comment c1 (2 replies, 1 like on c1, 1 like on a
    reply), top-level comment c2 (no replies), 1 like + 1 save on the post."""
    owner = owner or make_user("t_owner")
    fan, other = make_user("t_fan"), make_user("t_other")
    post = make_post(owner)
    client.login(fan)
    c1 = client.post(f"/api/posts/{post.id}/comments", json={"content": "parent"}).json()
    c2 = client.post(f"/api/posts/{post.id}/comments", json={"content": "second"}).json()
    client.login(other)
    r1 = client.post(f"/api/comments/{c1['id']}/reply", json={"content": "reply one"}).json()
    client.login(fan)
    r2 = client.post(f"/api/comments/{c1['id']}/reply", json={"content": "reply two"}).json()
    client.post(f"/api/comments/{c1['id']}/like")
    client.login(other)
    client.post(f"/api/comments/{r2['id']}/like")
    client.post(f"/api/posts/{post.id}/like")
    client.post(f"/api/posts/{post.id}/save")
    return owner, fan, other, post, c1, c2, r1, r2


# ================================================================ DELETE /api/posts/{post_id}

def test_delete_post_with_comments_and_replies(client, db, make_user, make_post, innodb_fk_order):
    owner, fan, other, post, c1, c2, r1, r2 = _thread(client, db, make_user, make_post)
    comment_ids = [c1["id"], c2["id"], r1["id"], r2["id"]]
    client.login(owner)
    r = client.delete(f"/api/posts/{post.id}")
    assert r.status_code == 200, r.text
    assert r.json() == {"message": "Post deleted"}                           # format unchanged
    assert innodb_fk_order["deletes"] >= 2                                    # the MySQL rule was checked
    db.expire_all()
    assert db.get(models.Post, post.id) is None
    assert db.query(models.Comment).filter(models.Comment.id.in_(comment_ids)).count() == 0
    assert db.query(models.Like).filter(models.Like.target_type == models.LikeTargetType.comment,
                                        models.Like.target_id.in_(comment_ids)).count() == 0
    assert db.query(models.Like).filter(models.Like.target_type == models.LikeTargetType.post,
                                        models.Like.target_id == post.id).count() == 0
    assert db.query(models.SavedPost).filter_by(post_id=post.id).count() == 0
    assert client.get(f"/api/posts/{post.id}").status_code == 404
    assert client.get(f"/api/posts/{post.id}/comments").status_code == 404
    assert client.get(f"/api/comments/{c1['id']}/replies").status_code == 404
    assert client.delete(f"/api/posts/{post.id}").status_code == 404


def test_old_single_statement_delete_violates_the_mysql_rule(client, db, make_user, make_post, innodb_fk_order):
    """The checker itself: the statement the old code ran fails like MySQL."""
    _owner, _fan, _other, post, *_ = _thread(client, db, make_user, make_post)
    with pytest.raises(Exception, match="1451"):
        db.query(models.Comment).filter(models.Comment.post_id == post.id).delete(synchronize_session=False)
    db.rollback()


def test_delete_post_without_comments_and_with_top_level_only(client, db, make_user, make_post, innodb_fk_order):
    owner, fan = make_user("p_owner"), make_user("p_fan")
    bare, with_comment = make_post(owner), make_post(owner)
    client.login(fan)
    client.post(f"/api/posts/{with_comment.id}/comments", json={"content": "only top level"})
    client.login(owner)
    assert client.delete(f"/api/posts/{bare.id}").status_code == 200
    assert client.delete(f"/api/posts/{with_comment.id}").status_code == 200
    assert db.query(models.Comment).filter_by(post_id=with_comment.id).count() == 0


def test_delete_post_permissions(client, db, make_user, make_post, innodb_fk_order):
    owner, fan, other, post, c1, *_ = _thread(client, db, make_user, make_post)
    client.login(None)
    assert client.delete(f"/api/posts/{post.id}").status_code == 401
    client.login(fan)                                     # commented on it, but not the owner
    r = client.delete(f"/api/posts/{post.id}")
    assert r.status_code == 403 and r.json()["message"] == "You can only delete your own posts"
    assert client.delete("/api/posts/999999").status_code == 404
    db.expire_all()
    assert db.get(models.Post, post.id) is not None
    assert db.query(models.Comment).filter_by(post_id=post.id).count() == 4    # nothing removed


def test_delete_post_keeps_other_posts_threads(client, db, make_user, make_post, innodb_fk_order):
    owner = make_user("k_owner")
    _o, _f, _x, doomed, *_ = _thread(client, db, make_user, make_post, owner=owner)
    keep = make_post(owner)
    fan2 = make_user("k_fan2")
    client.login(fan2)
    kc = client.post(f"/api/posts/{keep.id}/comments", json={"content": "keep me"}).json()
    kr = client.post(f"/api/comments/{kc['id']}/reply", json={"content": "keep reply"}).json()
    client.login(owner)
    assert client.delete(f"/api/posts/{doomed.id}").status_code == 200
    db.expire_all()
    assert db.get(models.Comment, kc["id"]) is not None and db.get(models.Comment, kr["id"]) is not None
    assert client.get(f"/api/comments/{kc['id']}/replies").json()["total"] == 1


def test_delete_post_that_is_an_audio_source(client, db, make_user, make_post, innodb_fk_order):
    owner = make_user("a_owner")
    post = make_post(owner)
    audio = models.Audio(title="from post", audio_url="/static/audio/a.m4a", source_post_id=post.id,
                         created_by_user_id=owner.id)
    db.add(audio); db.commit()
    client.login(owner)
    assert client.delete(f"/api/posts/{post.id}").status_code == 200
    db.expire_all()
    kept = db.get(models.Audio, audio.id)
    assert kept is not None and kept.source_post_id is None                   # sound kept, reference cleared


# ================================================================ same rule for reels and comments

def test_delete_reel_with_replies_follows_the_mysql_rule(client, db, make_user, make_reel, innodb_fk_order):
    owner, fan = make_user("r_owner"), make_user("r_fan")
    reel = make_reel(owner)
    client.login(fan)
    c = client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "p"}).json()
    client.post(f"/api/comments/{c['id']}/reply", json={"content": "r"})
    client.login(owner)
    assert client.delete(f"/api/reels/uid/{reel.video_uid}").status_code == 200
    assert db.query(models.Comment).filter_by(reel_id=reel.id).count() == 0


def test_delete_parent_comment_removes_replies_and_their_likes(client, db, make_user, make_post, innodb_fk_order):
    owner, fan, other, post, c1, c2, r1, r2 = _thread(client, db, make_user, make_post)
    client.login(fan)
    assert client.delete(f"/api/comments/{c1['id']}").status_code == 200
    db.expire_all()
    for cid in (c1["id"], r1["id"], r2["id"]):
        assert db.get(models.Comment, cid) is None
    assert db.query(models.Like).filter(models.Like.target_type == models.LikeTargetType.comment,
                                        models.Like.target_id.in_([c1["id"], r2["id"]])).count() == 0
    assert client.get(f"/api/posts/{post.id}/comments").json()["total"] == 1     # c2 left
    client.login(owner)
    assert client.delete(f"/api/posts/{post.id}").status_code == 200


# ================================================================ reply APIs (existing)

def test_reply_create_list_and_counts(client, db, make_user, make_post):
    owner, fan, other, post, c1, c2, r1, r2 = _thread(client, db, make_user, make_post)
    assert set(r1) == set(c1)                                                  # same CommentOut shape
    assert (r1["parent_id"], r1["post_id"], r1["reel_uid"]) == (c1["id"], post.id, None)
    assert r1["content"] == "reply one" and r1["replies_count"] == 0
    client.login(None)
    listing = client.get(f"/api/comments/{c1['id']}/replies")
    assert listing.status_code == 200
    body = listing.json()
    assert set(body) == {"total", "limit", "offset", "items"} and body["total"] == 2
    assert [i["id"] for i in body["items"]] == [r1["id"], r2["id"]]           # oldest first
    page = client.get(f"/api/comments/{c1['id']}/replies?limit=1&offset=1").json()
    assert (page["total"], page["limit"], page["offset"], [i["id"] for i in page["items"]]) == (2, 1, 1, [r2["id"]])
    top = client.get(f"/api/posts/{post.id}/comments").json()
    assert top["total"] == 2                                                   # replies are not top-level
    by_id = {i["id"]: i for i in top["items"]}
    assert by_id[c1["id"]]["replies_count"] == 2 and by_id[c2["id"]]["replies_count"] == 0
    assert client.get(f"/api/comments/{c2['id']}/replies").json() == {"total": 0, "limit": 20, "offset": 0, "items": []}


def test_reply_validation_and_authorization(client, db, make_user, make_post):
    owner, fan, other, post, c1, c2, r1, r2 = _thread(client, db, make_user, make_post)
    client.login(None)
    assert client.post(f"/api/comments/{c1['id']}/reply", json={"content": "x"}).status_code == 401
    client.login(fan)
    assert client.post(f"/api/comments/{c1['id']}/reply", json={"content": ""}).status_code == 400
    assert client.post(f"/api/comments/{c1['id']}/reply", json={"content": "x" * 2201}).status_code == 400
    assert client.post(f"/api/comments/{c1['id']}/reply", json={}).status_code == 400
    assert client.post("/api/comments/999999/reply", json={"content": "x"}).status_code == 404
    assert client.get("/api/comments/999999/replies").status_code == 404
    nested = client.post(f"/api/comments/{r1['id']}/reply", json={"content": "deeper"})
    assert nested.status_code == 400 and nested.json()["message"] == "Replies can only be made to top-level comments"
    assert client.get(f"/api/comments/{c1['id']}/replies?limit=0").status_code == 400
    # only the author deletes a reply (post owner included)
    client.login(owner)
    assert client.delete(f"/api/comments/{r1['id']}").status_code == 403
    client.login(other)
    assert client.delete(f"/api/comments/{r1['id']}").status_code == 200
    assert client.get(f"/api/comments/{c1['id']}/replies").json()["total"] == 1
    assert db.query(models.Comment).filter_by(parent_id=c1["id"]).count() == 1


def test_reply_respects_private_account_and_blocks(client, db, make_user, make_post, follow):
    owner, fan, stranger = make_user("pv_owner", is_private=True), make_user("pv_fan"), make_user("pv_stranger")
    follow(fan, owner)
    post = make_post(owner)
    client.login(fan)
    c = client.post(f"/api/posts/{post.id}/comments", json={"content": "fan"}).json()
    assert client.post(f"/api/comments/{c['id']}/reply", json={"content": "ok"}).status_code == 201
    client.login(stranger)
    assert client.post(f"/api/comments/{c['id']}/reply", json={"content": "x"}).status_code == 403
    assert client.get(f"/api/comments/{c['id']}/replies").status_code == 403
    owner.is_private = False; db.commit()
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=stranger.id)); db.commit()
    assert client.post(f"/api/comments/{c['id']}/reply", json={"content": "x"}).status_code in (403, 404)
    assert client.get(f"/api/comments/{c['id']}/replies").status_code == 404
    assert db.query(models.Comment).filter_by(parent_id=c["id"]).count() == 1


def test_reply_like_and_unlike(client, db, make_user, make_post):
    owner, fan, other, post, c1, c2, r1, r2 = _thread(client, db, make_user, make_post)
    client.login(owner)
    liked = client.post(f"/api/comments/{r1['id']}/like").json()
    assert liked["message"] == "Comment liked" and liked["likes_count"] == 1
    assert client.post(f"/api/comments/{r1['id']}/like").json()["likes_count"] == 1      # idempotent
    item = [i for i in client.get(f"/api/comments/{c1['id']}/replies").json()["items"] if i["id"] == r1["id"]][0]
    assert item["likes_count"] == 1 and item["is_liked"] is True
    un = client.delete("/api/likes", params={"target_type": "comment", "target_id": r1["id"]})
    assert un.status_code == 200
    item = [i for i in client.get(f"/api/comments/{c1['id']}/replies").json()["items"] if i["id"] == r1["id"]][0]
    assert item["likes_count"] == 0 and item["is_liked"] is False

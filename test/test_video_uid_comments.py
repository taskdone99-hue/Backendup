"""UID-based comments on long-form videos: add, list and photo/GIF media comments."""

import pytest

from app import models
from app.routers import video_engagement_routes


@pytest.fixture(autouse=True)
def _no_disk_writes(monkeypatch):
    monkeypatch.setattr(
        video_engagement_routes, "save_upload_file",
        lambda file, subfolder, **kw: (f"/static/{subfolder}/fake.bin", "image"),
    )


@pytest.fixture()
def make_video(db):
    def _make(owner, uid="vid-uid-1", **kwargs):
        row = models.Video(
            user_id=owner.id, video_uid=uid, title="t", video_url="/static/videos/x.mp4",
            mime_type="video/mp4", duration_seconds=10, file_size=1, **kwargs,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row

    return _make


def test_add_and_list_comments_by_uid(client, make_user, make_video):
    owner, fan = make_user("owner"), make_user("fan")
    video = make_video(owner)

    client.login(fan)
    r = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "  great video  "})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["content"] == "great video"
    assert body["video_uid"] == video.video_uid and body["video_id"] == video.id
    assert body["user"]["username"] == "fan"
    assert body["media_url"] is None and body["media_type"] is None

    client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "second"})

    listed = client.get(f"/api/videos/uid/{video.video_uid}/comments?limit=1")
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert page["total"] == 2 and page["limit"] == 1 and len(page["items"]) == 1
    assert page["items"][0]["content"] == "second"  # newest first, like the id-based list
    assert page["items"][0]["user"]["username"] == "fan"

    # The id-based comment routes were removed: video comments are UID-only.
    assert client.get(f"/api/videos/{video.id}/comments").status_code == 404
    assert client.post(f"/api/videos/{video.id}/comments", json={"content": "x"}).status_code == 404


def test_empty_comment_rejected(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "   "}).status_code == 400


def test_media_comment_photo_and_gif(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    client.login(fan)
    url = f"/api/videos/uid/{video.video_uid}/comments/media"

    photo = client.post(url, files={"media": ("a.jpg", b"\xff\xd8\xff", "image/jpeg")}, data={"caption": "nice"})
    assert photo.status_code == 201, photo.text
    assert photo.json()["media_type"] == "photo" and photo.json()["media_url"] and photo.json()["content"] == "nice"

    gif = client.post(url, files={"media": ("a.gif", b"GIF89a", "image/gif")})
    assert gif.status_code == 201 and gif.json()["media_type"] == "gif"

    bad = client.post(url, files={"media": ("a.txt", b"hi", "text/plain")})
    assert bad.status_code == 400

    items = client.get(f"/api/videos/uid/{video.video_uid}/comments").json()["items"]
    assert {i["media_type"] for i in items} == {"photo", "gif"}


def test_media_comment_respects_owner_gif_setting(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner)
    db.add(models.UserCommentSettings(user_id=owner.id, allow_gif_comments=False))
    db.commit()
    client.login(fan)
    r = client.post(
        f"/api/videos/uid/{video.video_uid}/comments/media",
        files={"media": ("a.gif", b"GIF89a", "image/gif")},
    )
    assert r.status_code == 403


def test_comments_disabled(client, make_user, make_video):
    owner, fan = make_user(), make_user()
    video = make_video(owner, allow_comments=False)
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "hi"}).status_code == 403
    assert client.post(
        f"/api/videos/uid/{video.video_uid}/comments/media",
        files={"media": ("a.jpg", b"x", "image/jpeg")},
    ).status_code == 403


def test_unknown_draft_private_and_blocked_are_404(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    draft = make_video(owner, "draft-uid", upload_status="READY")
    private = make_video(owner, "private-uid", visibility="private")
    public = make_video(owner, "public-uid")
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=fan.id))
    db.commit()

    client.login(fan)
    for uid in ("nope", draft.video_uid, private.video_uid, public.video_uid):
        assert client.post(f"/api/videos/uid/{uid}/comments", json={"content": "x"}).status_code == 404, uid
        assert client.get(f"/api/videos/uid/{uid}/comments").status_code == 404, uid

    # The owner can still read their own private video's thread but not comment on a draft.
    client.login(owner)
    assert client.get(f"/api/videos/uid/{private.video_uid}/comments").status_code == 200
    assert client.post(f"/api/videos/uid/{draft.video_uid}/comments", json={"content": "x"}).status_code == 404


def test_hidden_comments_only_owner_reads(client, db, make_user, make_video):
    owner, fan = make_user(), make_user()
    owner.hide_comments = True
    db.commit()
    video = make_video(owner)
    client.login(fan)
    assert client.get(f"/api/videos/uid/{video.video_uid}/comments").status_code == 403
    client.login(owner)
    assert client.get(f"/api/videos/uid/{video.video_uid}/comments").status_code == 200


def test_restricted_commenter_hidden_from_others(client, db, make_user, make_video):
    owner, troll, other = make_user(), make_user(), make_user()
    video = make_video(owner)
    db.add(models.UserRestrict(restricter_id=owner.id, restricted_id=troll.id))
    db.commit()
    url = f"/api/videos/uid/{video.video_uid}/comments"

    client.login(troll)
    assert client.post(url, json={"content": "meh"}).status_code == 201
    assert client.get(url).json()["total"] == 1  # the restricted user still sees their own comment
    client.login(other)
    assert client.get(url).json()["total"] == 0
    client.login(owner)
    assert client.get(url).json()["total"] == 1


# ---------------------------------------------------------------- UID routes: access rules

def test_video_comment_routes_respect_visibility_and_settings(client, db, make_user, make_video):
    owner, other, pest = make_user("nv_owner"), make_user("nv_other"), make_user("nv_pest")
    private = make_video(owner, uid="nv-private", visibility="private")
    public = make_video(owner, uid="nv-public")
    client.login(other)
    assert client.post(f"/api/videos/uid/{private.video_uid}/comments", json={"content": "sneaky"}).status_code == 404
    assert client.get(f"/api/videos/uid/{private.video_uid}/comments").status_code == 404
    r = client.post(f"/api/videos/uid/{public.video_uid}/comments", json={"content": "nice"})
    assert r.status_code == 201
    assert client.get(f"/api/videos/uid/{public.video_uid}/comments").json()["total"] == 1

    db.add(models.UserCommentBlock(owner_id=owner.id, blocked_user_id=pest.id)); db.commit()
    client.login(pest)
    assert client.post(f"/api/videos/uid/{public.video_uid}/comments", json={"content": "x"}).status_code == 403

    # Hidden Words apply to video comments too
    db.add(models.UserHiddenWord(user_id=owner.id, word="scam"))
    db.add(models.UserCommentSettings(user_id=owner.id, manual_filter_enabled=True)); db.commit()
    client.login(other)
    client.post(f"/api/videos/uid/{public.video_uid}/comments", json={"content": "total SCAM"})
    assert client.get(f"/api/videos/uid/{public.video_uid}/comments").json()["total"] == 2   # author sees it
    client.login(owner)
    assert client.get(f"/api/videos/uid/{public.video_uid}/comments").json()["total"] == 1


# ---------------------------------------------------------------------------
# Following-only / followers-only comments (owner's allow_comments_from).
# "following" = accounts the OWNER follows; "followers" = accounts that
# follow the owner — same meaning as the owner's mention setting. These used
# to be swapped, so "following" let anyone who followed the creator comment.
# ---------------------------------------------------------------------------

def _audience(db, owner, value):
    db.add(models.UserCommentSettings(user_id=owner.id, allow_comments_from=value))
    db.commit()


def _comment_everywhere(client, db, owner, uid):
    """Status codes of every comment-creating API for one commenter."""
    from app.routers import comment_routes
    reel = models.Reel(user_id=owner.id, video_url="/static/reels/r.mp4", video_uid=f"reel-{uid}")
    post = models.Post(user_id=owner.id, media_url="/static/posts/p.jpg", caption="p", post_uid=f"post-{uid}")
    db.add_all([reel, post]); db.commit()
    img = {"media": ("a.png", b"x", "image/png")}
    return {
        "video_uid": client.post(f"/api/videos/uid/{uid}/comments", json={"content": "a"}).status_code,
        "video_media": client.post(f"/api/videos/uid/{uid}/comments/media", files=img).status_code,
        "global_video": client.post(f"/api/comments/video/uid/{uid}", json={"content": "a"}).status_code,
        "reel_uid": client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "a"}).status_code,
        "post_id": client.post(f"/api/posts/{post.id}/comments", json={"content": "a"}).status_code,
    }


@pytest.fixture()
def _no_media_disk(monkeypatch):
    from app.routers import comment_routes
    monkeypatch.setattr(comment_routes, "save_upload_file",
                        lambda file, subfolder, **kw: (f"/static/{subfolder}/fake.png", "image"))


def test_following_only_rejects_people_who_merely_follow_the_creator(
        client, db, make_user, make_video, follow, _no_media_disk):
    owner, fan = make_user("fo_owner"), make_user("fo_fan")
    make_video(owner, uid="fo-vid")
    _audience(db, owner, "following")
    follow(fan, owner)          # fan follows the creator, creator does not follow fan
    client.login(fan)
    codes = _comment_everywhere(client, db, owner, "fo-vid")
    assert set(codes.values()) == {403}, codes
    r = client.post("/api/videos/uid/fo-vid/comments", json={"content": "a"})
    assert r.json()["message"] == "Only people this creator follows can comment"


def test_following_only_allows_people_the_creator_follows(
        client, db, make_user, make_video, follow, _no_media_disk):
    owner, friend = make_user("fo2_owner"), make_user("fo2_friend")
    make_video(owner, uid="fo2-vid")
    _audience(db, owner, "following")
    follow(owner, friend)       # the creator follows them
    client.login(friend)
    codes = _comment_everywhere(client, db, owner, "fo2-vid")
    assert set(codes.values()) == {201}, codes


def test_following_only_rejects_strangers(client, db, make_user, make_video, _no_media_disk):
    owner, stranger = make_user("fo3_owner"), make_user("fo3_stranger")
    make_video(owner, uid="fo3-vid")
    _audience(db, owner, "following")
    client.login(stranger)
    codes = _comment_everywhere(client, db, owner, "fo3-vid")
    assert set(codes.values()) == {403}, codes


def test_followers_only_allows_followers_and_rejects_others(client, db, make_user, make_video, follow):
    owner, fan, followed = make_user("fl_owner"), make_user("fl_fan"), make_user("fl_followed")
    video = make_video(owner, uid="fl-vid")
    _audience(db, owner, "followers")
    follow(fan, owner)
    follow(owner, followed)     # followed by the creator but not a follower
    client.login(fan)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"}).status_code == 201
    client.login(followed)
    r = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"})
    assert r.status_code == 403 and r.json()["message"] == "Only followers of this creator can comment"


def test_everyone_allows_anyone_who_can_see_the_video(client, db, make_user, make_video):
    owner, stranger = make_user("ev_owner"), make_user("ev_stranger")
    video = make_video(owner, uid="ev-vid")
    _audience(db, owner, "everyone")
    client.login(stranger)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"}).status_code == 201
    private = make_video(owner, uid="ev-private", visibility="private")
    assert client.post(f"/api/videos/uid/{private.video_uid}/comments", json={"content": "a"}).status_code == 404


def test_reply_follows_the_same_rule(client, db, make_user, follow):
    owner, fan, friend = make_user("rp_owner"), make_user("rp_fan"), make_user("rp_friend")
    reel = models.Reel(user_id=owner.id, video_url="/static/reels/r.mp4", video_uid="rp-reel")
    db.add(reel); db.commit()
    parent = models.Comment(reel_id=reel.id, user_id=owner.id, content="top")
    db.add(parent); db.commit()
    _audience(db, owner, "following")
    follow(fan, owner)
    follow(owner, friend)
    client.login(fan)
    assert client.post(f"/api/comments/{parent.id}/reply", json={"content": "r"}).status_code == 403
    client.login(friend)
    assert client.post(f"/api/comments/{parent.id}/reply", json={"content": "r"}).status_code == 201


def test_owner_can_always_comment_and_off_blocks_everyone_else(client, db, make_user, make_video, follow):
    owner, friend = make_user("off_owner"), make_user("off_friend")
    video = make_video(owner, uid="off-vid")
    _audience(db, owner, "off")
    follow(owner, friend)
    client.login(friend)
    r = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"})
    assert r.status_code == 403 and r.json()["message"] == "Comments are turned off for this account"
    client.login(owner)
    assert client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"}).status_code == 201


# ---------------------------------------------------------------------------
# Timestamps are returned timezone-aware (UTC), so clients can show IST.
# ---------------------------------------------------------------------------

def test_comment_and_video_timestamps_are_timezone_aware(client, make_user, make_video):
    from datetime import datetime
    owner, fan = make_user("tz_owner"), make_user("tz_fan")
    video = make_video(owner, uid="tz-vid")
    client.login(fan)
    created = client.post(f"/api/videos/uid/{video.video_uid}/comments", json={"content": "a"}).json()["created_at"]
    listed = client.get(f"/api/videos/uid/{video.video_uid}/comments").json()["items"][0]["created_at"]
    detail = client.get(f"/api/videos/uid/{video.video_uid}").json()["created_at"]
    for value in (created, listed, detail):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        assert parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0, value


# ---------------------------------------------------------------- video_comments.parent_id (23 Dec)
# The reply routes read VideoComment.parent_id; without the model column and
# its schema_sync entry every long-video comment create / list / delete was a
# 500 (AttributeError: 'VideoComment' object has no attribute 'parent_id').

def test_long_video_comment_counts_with_replies_and_deletes(client, db, make_user, make_video):
    owner, fan, other = make_user("pc_owner"), make_user("pc_fan"), make_user("pc_other")
    video = make_video(owner, uid="vid-parent-1")
    base = f"/api/videos/uid/{video.video_uid}/comments"

    def count():
        return client.get(f"/api/videos/uid/{video.video_uid}").json()["comments_count"]

    client.login(fan)
    first = client.post(base, json={"content": "first"})
    assert first.status_code == 201, first.text
    assert first.json()["parent_id"] is None
    second = client.post(base, json={"content": "second"}).json()
    client.login(other)
    reply = client.post(f"{base}/{first.json()['id']}/reply", json={"content": "a reply"})
    assert reply.status_code == 201, reply.text
    assert reply.json()["parent_id"] == first.json()["id"]
    assert db.get(models.VideoComment, reply.json()["id"]).parent_id == first.json()["id"]

    client.login(owner)
    top = client.get(base).json()
    assert top["total"] == 2                                     # replies are not top-level comments
    assert {i["id"]: i["replies_count"] for i in top["items"]} == {first.json()["id"]: 1, second["id"]: 0}
    assert client.get(f"{base}/{first.json()['id']}/replies").json()["total"] == 1
    assert count() == 3

    assert client.delete(f"{base}/{reply.json()['id']}").status_code == 200
    assert count() == 2
    client.login(other)
    client.post(f"{base}/{first.json()['id']}/reply", json={"content": "again"})
    client.login(fan)
    assert client.delete(f"{base}/{first.json()['id']}").status_code == 200   # takes its reply with it
    assert count() == 1
    assert db.query(models.VideoComment).filter_by(video_id=video.id).count() == 1
    assert client.delete(f"{base}/{second['id']}").status_code == 200
    assert count() == 0 and client.get(base).json()["total"] == 0


def test_schema_sync_adds_the_video_comment_parent_column():
    from app import schema_sync

    assert ("parent_id", "INTEGER NULL") in schema_sync._REQUIRED_COLUMNS["video_comments"]
    assert ("video_comments", "ix_video_comments_parent_id", "parent_id") in schema_sync._REQUIRED_INDEXES
    column = models.VideoComment.__table__.c.parent_id
    assert column.nullable and [fk.column.table.name for fk in column.foreign_keys] == ["video_comments"]


# ---------------------------------------------------------------- 24 Dec: edit a comment
def test_edit_long_video_comment(client, db, make_user, make_video):
    owner, fan, other = make_user("ed_owner"), make_user("ed_fan"), make_user("ed_other")
    video = make_video(owner, uid="vid-edit-1")
    second = make_video(owner, uid="vid-edit-2")
    base = f"/api/videos/uid/{video.video_uid}/comments"

    client.login(fan)
    c = client.post(base, json={"content": "first take"}).json()
    assert c["edited_at"] is None                                         # new field, null until edited
    same = client.patch(f"{base}/{c['id']}", json={"content": "first take"})
    assert same.status_code == 200 and same.json()["edited_at"] is None   # no change -> not marked edited
    r = client.patch(f"{base}/{c['id']}", json={"content": "  second take  "})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["content"] == "second take" and body["edited_at"] and body["id"] == c["id"]
    assert body["video_uid"] == video.video_uid and body["user"]["id"] == fan.id and body["replies_count"] == 0
    row = db.get(models.VideoComment, c["id"])
    db.refresh(row)
    assert row.content == "second take" and row.edited_at is not None
    listed = client.get(base).json()["items"][0]
    assert listed["content"] == "second take" and listed["edited_at"]

    for payload in ({"content": "   "}, {"content": "x" * 2201}, {}):
        assert client.patch(f"{base}/{c['id']}", json=payload).status_code == 400
    assert client.patch(f"{base}/999999", json={"content": "x"}).status_code == 404
    assert client.patch(f"/api/videos/uid/{second.video_uid}/comments/{c['id']}", json={"content": "x"}).status_code == 404
    assert client.patch(f"/api/videos/uid/no-such-video/comments/{c['id']}", json={"content": "x"}).status_code == 404

    client.login(owner)                                                   # the video owner can delete, not edit
    reply = client.post(f"{base}/{c['id']}/reply", json={"content": "thanks"}).json()
    r = client.patch(f"{base}/{c['id']}", json={"content": "owner edit"})
    assert r.status_code == 403 and r.json()["message"] == "You can only edit your own comments"
    edited_reply = client.patch(f"{base}/{reply['id']}", json={"content": "thanks a lot"})
    assert edited_reply.status_code == 200 and edited_reply.json()["parent_id"] == c["id"]
    client.login(other)
    assert client.patch(f"{base}/{c['id']}", json={"content": "x"}).status_code == 403
    client.login(None)
    assert client.patch(f"{base}/{c['id']}", json={"content": "x"}).status_code == 401
    client.login(fan)
    assert client.patch(f"{base}/{c['id']}", json={"content": "x"}).json()["replies_count"] == 1

    video.allow_comments = False
    db.commit()
    r = client.patch(f"{base}/{c['id']}", json={"content": "y"})
    assert r.status_code == 403 and r.json()["message"] == "Comments are disabled for this video"
    video.allow_comments = True
    db.add(models.UserBlock(blocker_id=owner.id, blocked_id=fan.id))
    db.commit()
    assert client.patch(f"{base}/{c['id']}", json={"content": "z"}).status_code == 404
    db.refresh(row)
    assert row.content == "x"                                             # nothing changed by the refused edits


def test_schema_sync_adds_video_comment_edited_at():
    from app import schema_sync

    assert ("edited_at", "DATETIME NULL") in schema_sync._REQUIRED_COLUMNS["video_comments"]
    assert models.VideoComment.__table__.c.edited_at.nullable

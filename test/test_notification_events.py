"""Priority 1 and 2 notifications, each triggered through its real endpoint.

FCM IS MOCKED: `fcm` (from test_mentions_extra) replaces only the call to
Google. Messages are built by the real Firebase SDK, but nothing here proves
that a phone received anything."""
import io
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from firebase_admin import exceptions as fb_errors, messaging
from sqlalchemy import create_engine, event as sa_event, text
from sqlalchemy.orm import sessionmaker

from app import models, schema_sync
from app.services import media_jobs, notification_events, notification_service, push_service
from test_media_async_processing import ASYNC, clips, media_root, run_jobs  # noqa: F401
from test_mentions_extra import _dm, _post_story, _say, fcm, phones  # noqa: F401

PREFS = "/api/notifications/preferences"


def notes(db, user, **flt):
    db.expire_all()
    return db.query(models.Notification).filter_by(user_id=user.id, **flt).order_by(models.Notification.id).all()


def only(db, user, event):
    rows = notes(db, user, event=event)
    assert len(rows) == 1, [(n.event, n.message) for n in notes(db, user)]
    return rows[0]


def ok(response, *codes):
    assert response.status_code in (codes or (200, 201)), response.text
    return response.json()


def jpg():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (40, 60), "red").save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture()
def people(phones, follow):
    """owner (two phones), fan (follows owner, one phone), stranger (one phone)."""
    owner, fan, stranger = phones("nv_owner", "android", "ios"), phones("nv_fan", "android"), phones("nv_other", "android")
    follow(fan, owner)
    return owner, fan, stranger


def publish_post(client, who, caption="hello", **form):
    client.login(who)
    return ok(client.post("/api/posts", files={"file": ("p.jpg", jpg(), "image/jpeg")}, data={"caption": caption, **form}))


def group(client, who, *others, title="Goa trip"):
    client.login(who)
    return ok(client.post("/api/chat/conversations", json={"participant_ids": [u.id for u in others], "title": title}))["id"]


def check(db, fcm, *, to, actor, event, type_, message, screen, target=None, devices=None):
    """The saved row, the FCM message on every device, and nobody else told."""
    n = only(db, to, event)
    assert (n.actor_id, n.type.value, n.message, n.is_read) == (actor.id, type_, message, False)
    if target:
        assert (n.target_type, n.target_id) == target
    pushes = [p for p in fcm.to(to) if p["data"]["notification_id"] == str(n.id)]
    want = devices or db.query(models.DeviceToken).filter_by(user_id=to.id).count()
    assert len(pushes) == want and len({p["token"] for p in pushes}) == want
    data = pushes[-1]["data"]
    assert (data["event"], data["actor_id"], data["actor_username"], data["message"], data["screen"]) == (
        event, str(actor.id), actor.username, message, screen)
    assert "actor_avatar" in data and all(isinstance(v, str) for v in data.values())
    others = [r for r in db.query(models.Notification).filter_by(event=event) if r.user_id != to.id]
    assert others == [] and notes(db, actor, event=event) == []
    return n, data


# ---------------------------------------------------------------- follows

def test_new_follower(client, db, fcm, people):
    owner, _fan, stranger = people
    client.login(stranger)
    for _ in range(2):      # the second one is "already following"
        ok(client.post(f"/api/follow/{owner.id}"))
    check(db, fcm, to=owner, actor=stranger, event="new_follower", type_="follow",
          message="nv_other started following you", screen="profile", target=("user", stranger.id))
    ok(client.delete(f"/api/follow/{owner.id}"))
    ok(client.post(f"/api/follow/{owner.id}"))
    assert len(notes(db, owner, event="new_follower")) == 1        # unfollow + follow isn't news
    assert client.post(f"/api/follow/{stranger.id}").status_code == 400
    assert client.post("/api/follow/999999").status_code == 404


def test_follow_request_and_acceptance(client, db, fcm, phones):
    private, asker = phones("nv_private", "ios", is_private=True), phones("nv_asker", "android")
    client.login(asker)
    ok(client.post(f"/api/follow/{private.id}"))
    first, _ = check(db, fcm, to=private, actor=asker, event="follow_request", type_="follow_request",
                     message="nv_asker requested to follow you", screen="follow_requests")
    assert notes(db, private, event="new_follower") == []
    ok(client.delete(f"/api/follow-requests/{first.target_id}"))
    ok(client.post(f"/api/follow/{private.id}"))                  # cancelled and asked again
    again = only(db, private, "follow_request")
    assert db.get(models.FollowRequest, again.target_id) is not None     # opens the request that exists
    client.login(private)
    ok(client.post(f"/api/follow-requests/{again.target_id}/accept"))
    check(db, fcm, to=asker, actor=private, event="follow_accepted", type_="follow",
          message="nv_private accepted your follow request", screen="profile", target=("user", private.id))


# ---------------------------------------------------------------- new posts and reels

def test_new_post_tells_followers_from_the_background_job(client, db, fcm, people, media_root):
    owner, fan, stranger = people
    post = publish_post(client, owner)
    assert notes(db, fan) == [] and fcm.sent == []                # the request only queued it
    fcm.worker()
    n, data = check(db, fcm, to=fan, actor=owner, event="new_post", type_="other",
                    message="nv_owner shared a new post", screen="post_detail", target=("post", post["id"]))
    assert (data["content_type"], data["content_id"]) == ("post", str(post["id"]))
    assert data["content_uid"] == db.get(models.Post, post["id"]).post_uid
    assert notes(db, stranger) == [] and notes(db, owner) == []
    # the same job again (a retry, a second worker) changes nothing
    assert notification_events.run_content_job(db, "post", post["id"]) == 0
    assert len(notes(db, fan)) == 1 and len(fcm.to(fan)) == 1


def test_new_reel_sync_and_async(client, db, fcm, people, clips, media_root, run_jobs):
    owner, fan, stranger = people
    client.login(owner)
    files = {"file": ("r.mp4", clips["portrait"], "video/mp4")}
    reel = ok(client.post("/api/reels", files=files, data={"title": "one"}))
    fcm.worker()
    n, data = check(db, fcm, to=fan, actor=owner, event="new_reel", type_="other",
                    message="nv_owner shared a new reel", screen="reel_detail")
    row = db.get(models.Reel, n.target_id)
    assert data["target_id"] == data["target_uid"] == data["content_uid"] == row.video_uid
    assert str(n.target_id) not in (data["target_id"], data.get("content_id"))      # never the numeric id

    client.login(owner)
    ok(client.post("/api/reels", files=files, headers=ASYNC, data={"title": "two", "caption": "hi @nv_other"}), 202)
    fcm.worker()
    assert len(notes(db, fan)) == 1 and notes(db, stranger) == []      # still processing: nobody is told
    run_jobs(); fcm.worker()
    assert len(notes(db, fan, event="new_reel")) == 2
    only(db, stranger, "reel_mention")


def test_reel_lifecycle_draft_is_silent_until_published(client, db, fcm, people, make_reel):
    owner, fan, stranger = people
    reel = make_reel(owner, upload_status="READY", title="t", caption="with @nv_other")
    client.login(owner)
    ok(client.post(f"/api/reels/uid/{reel.video_uid}/tags", json={"tags": [{"user_id": fan.id}]}))
    ok(client.post(f"/api/reel-tools/uid/{reel.video_uid}/collaborators", json={"user_id": stranger.id}))
    ok(client.post(f"/api/reels/{reel.video_uid}/collaborators", json={"user_id": stranger.id}))    # upload settings
    fcm.worker()
    assert notes(db, fan) == [] and notes(db, stranger) == []
    ok(client.post(f"/api/reels/{reel.video_uid}/publish"))
    fcm.worker()
    assert [n.event for n in notes(db, fan)] == ["reel_tag"]            # named in it: no "new reel" on top
    assert {n.event for n in notes(db, stranger)} == {"reel_mention", "reel_collaborator"}


def test_scheduled_reel_is_announced_at_its_time(client, db, fcm, people, make_reel):
    owner, fan, _ = people
    reel = make_reel(owner, upload_status="PUBLISHED", schedule_enabled=True,
                     scheduled_at=datetime.now(timezone.utc) + timedelta(hours=2))
    notification_events.content_published(db, "reel", reel.id)
    fcm.worker()
    assert notes(db, fan) == []
    job = db.query(models.MediaProcessingJob).filter_by(kind=media_jobs.CONTENT_JOB, target_id=reel.id).one()
    assert job.status == "queued" and job.next_attempt_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) + timedelta(minutes=119)
    reel.scheduled_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    job.next_attempt_at = reel.scheduled_at
    db.commit(); fcm.worker()
    only(db, fan, "new_reel")


@pytest.mark.parametrize("change", ["deleted", "private", "not_published", "close_friends", "muted", "blocked", "posts_off"])
def test_new_reel_reaches_nobody_when(client, db, fcm, people, make_reel, change):
    owner, fan, _ = people
    reel = make_reel(owner, upload_status="PUBLISHED")
    notification_events.content_published(db, "reel", reel.id)
    if change == "deleted":
        db.delete(reel)
    elif change == "private":
        reel.visibility = "private"
    elif change == "not_published":
        reel.upload_status = "FAILED"
    elif change == "close_friends":
        reel.audience = "close_friends"
    elif change == "muted":
        db.add(models.UserMute(muter_id=fan.id, muted_id=owner.id, mute_posts=True))
    elif change == "blocked":
        db.add(models.UserBlock(blocker_id=fan.id, blocked_id=owner.id))
    else:
        client.login(fan); ok(client.put(PREFS, json={"posts_enabled": False}))
    db.commit(); fcm.worker()
    assert notes(db, fan) == [] and fcm.sent == []


def test_fan_out_uses_a_fixed_number_of_queries_and_survives_a_crash(client, db, fcm, make_user, make_post, monkeypatch):
    owner = make_user("nv_star")
    fans = [make_user(f"nv_f{i}") for i in range(45)]
    db.add_all([models.Follow(follower_id=f.id, following_id=owner.id) for f in fans]
               + [models.DeviceToken(user_id=f.id, token=f"tok-{f.id}-a") for f in fans]); db.commit()
    monkeypatch.setattr(notification_service, "STORY_BATCH", 20)
    post = make_post(owner)
    notification_events.content_published(db, "post", post.id)

    real, calls = push_service.prepare_many, []

    def crash_in_batch_two(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("database went away")
        return real(*a, **kw)
    monkeypatch.setattr(push_service, "prepare_many", crash_in_batch_two)
    fcm.worker()
    job = db.query(models.MediaProcessingJob).filter_by(kind=media_jobs.CONTENT_JOB).one()
    assert (job.status, job.attempts) == ("queued", 1) and db.query(models.Notification).count() == 20
    job.next_attempt_at = None; db.commit()

    selects = []
    listener = lambda conn, cur, stmt, *a: selects.append(stmt) if stmt.startswith("SELECT") else None  # noqa: E731
    sa_event.listen(db.get_bind(), "before_cursor_execute", listener)
    fcm.worker()
    sa_event.remove(db.get_bind(), "before_cursor_execute", listener)
    db.expire_all()
    assert db.get(models.MediaProcessingJob, job.id).status == "completed"
    told = [u for (u,) in db.query(models.Notification.user_id)]
    assert sorted(told) == sorted(f.id for f in fans) and len(fcm.sent) == 45       # each exactly once
    assert len(selects) < 60, len(selects)          # not one or more per follower


# ---------------------------------------------------------------- likes, saves, shares

@pytest.mark.parametrize("action,type_,verb,screen", [("like", "like", "liked", None), ("save", "other", "saved", None)])
@pytest.mark.parametrize("kind", ["post", "reel", "video"])
def test_like_and_save(client, db, fcm, people, make_post, make_reel, kind, action, type_, verb, screen):
    owner, fan, _ = people
    if kind == "video":
        row = models.Video(user_id=owner.id, video_uid="nv-video-uid-1", title="v", video_url="/static/v.mp4", file_size=1,
                           upload_status="PUBLISHED", visibility="public", orientation="horizontal", tags=[], tag_user_ids=[])
        db.add(row); db.commit()
    else:
        row = make_post(owner) if kind == "post" else make_reel(owner)
    public_id = row.id if kind == "post" else row.video_uid
    path = "/api/likes" if action == "like" else "/api/saved"
    for who in (owner, fan, fan):       # your own like is silent, a repeated one too
        client.login(who)
        ok(client.post(path, json={"target_type": kind, "target_id": public_id}))
    n, data = check(db, fcm, to=owner, actor=fan, event=f"{kind}_{action}", type_=type_,
                    message=f"nv_fan {verb} your {kind}", screen=f"{kind}_detail", target=(kind, row.id), devices=2)
    assert data["target_id"] == str(public_id)
    # taken back and done again: still the same news
    client.login(fan)
    if action == "like":
        like = db.query(models.VideoLike if kind == "video" else models.Like).filter_by(user_id=fan.id).one()
        db.delete(like); db.commit()
    else:
        db.query(models.VideoSavedItem if kind == "video" else models.SavedItem).filter_by(user_id=fan.id).delete(); db.commit()
    ok(client.post(path, json={"target_type": kind, "target_id": public_id}))
    only(db, owner, f"{kind}_{action}")
    assert client.post(path, json={"target_type": kind, "target_id": 999999 if kind == "post" else "no-such-uid"}).status_code == 404


def test_likes_are_grouped_until_read(client, db, fcm, people, make_user, make_post):
    owner, _, _ = people
    post = make_post(owner)
    likers = [make_user(f"nv_l{i}") for i in range(6)]
    for u in likers:
        client.login(u)
        ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    n = only(db, owner, "post_like")
    assert (n.message, n.actor_count, n.actor_id) == ("nv_l5 and 5 others liked your post", 6, likers[5].id)
    rows = fcm.rows(owner)
    assert len(rows) == 2                                         # still one per phone
    assert len(fcm.to(owner)) == 2 * 3                            # the first three, then not for 10 minutes
    assert {p["android"]["notification"]["tag"] for p in fcm.to(owner)} == {f"n{n.id}"}       # replaces itself
    assert fcm.to(owner)[-1]["notification"]["body"] == "nv_l2 and 2 others liked your post"
    db.query(models.PushDelivery).update({"sent_at": datetime.now(timezone.utc) - timedelta(minutes=11)}); db.commit()
    late = make_user("nv_late"); client.login(late)
    ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    assert len(fcm.to(owner)) == 8

    client.login(owner)
    body = client.get("/api/notifications").json()
    assert (body["total"], body["unread_count"]) == (1, 1) and body["items"][0]["actor_count"] == 7
    ok(client.put(f"/api/notifications/{n.id}/read"))
    db.query(models.Like).filter_by(user_id=likers[0].id).delete(); db.commit()
    client.login(likers[0]); ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    assert len(notes(db, owner)) == 1                             # already told about this person
    new = make_user("nv_new"); client.login(new)
    ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    assert [x.message for x in notes(db, owner)][1:] == ["nv_new liked your post"]     # a new row after reading


def test_comment_like(client, db, fcm, people, make_post):
    owner, fan, stranger = people
    c = models.Comment(post_id=make_post(owner).id, user_id=fan.id, content="x"); db.add(c); db.commit()
    client.login(stranger)
    ok(client.post("/api/likes", json={"target_type": "comment", "target_id": c.id}))
    _, data = check(db, fcm, to=fan, actor=stranger, event="comment_like", type_="like",
                    message="nv_other liked your comment", screen="comments", target=("comment", c.id))
    assert (data["comment_id"], data["content_type"]) == (str(c.id), "post")


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_share_tells_the_owner_and_the_receiver_gets_the_message(client, db, fcm, people, phones, follow, make_post, make_reel, kind):
    owner, fan, stranger = people
    follow(stranger, fan)
    row = make_post(owner) if kind == "post" else make_reel(owner)
    ref = row.id if kind == "post" else row.video_uid
    client.login(fan)
    for _ in range(2):
        ok(client.post("/api/share/internal", json={"target_type": kind, "target_id": ref, "recipient_ids": [stranger.id]}))
    check(db, fcm, to=owner, actor=fan, event=f"{kind}_share", type_="share", message=f"nv_fan shared your {kind}",
          screen=f"{kind}_detail", target=(kind, row.id))
    assert [n.event for n in notes(db, stranger)] == ["direct_message"] * 2
    # sent to the owner: they get the message, not also "shared your post"
    other = make_post(owner)
    ok(client.post("/api/share/internal", json={"target_type": "post", "target_id": other.id, "recipient_ids": [owner.id]}))
    assert notes(db, owner, event="post_share", target_id=other.id) == []


# ---------------------------------------------------------------- comments, mentions, tags

@pytest.mark.parametrize("kind", ["post", "reel", "video"])
def test_comment_and_reply(client, db, fcm, people, make_post, make_reel, kind):
    owner, fan, stranger = people
    if kind == "video":
        row = models.Video(user_id=owner.id, video_uid="nv-video-uid-2", title="v", video_url="/static/v.mp4", file_size=1,
                           upload_status="PUBLISHED", visibility="public", orientation="horizontal", tags=[], tag_user_ids=[])
        db.add(row); db.commit()
        base = f"/api/videos/uid/{row.video_uid}/comments"
    else:
        row = make_post(owner) if kind == "post" else make_reel(owner)
        base = f"/api/posts/{row.id}/comments" if kind == "post" else f"/api/reels/uid/{row.video_uid}/comments"
    client.login(owner)
    ok(client.post(base, json={"content": "mine"}))
    assert notes(db, owner) == []
    client.login(fan)
    c = ok(client.post(base, json={"content": "lovely"}))
    n, data = check(db, fcm, to=owner, actor=fan, event=f"{kind}_comment", type_="comment",
                    message=f"nv_fan commented on your {kind}: lovely", screen="comments", target=(kind, row.id))
    assert data["comment_id"] == str(c["id"]) and n.data["comment_id"] == str(c["id"])
    client.login(stranger)
    url = f"{base}/{c['id']}/reply" if kind != "post" else f"/api/comments/{c['id']}/reply"
    r = client.post(url, json={"content": "@nv_fan same"})
    if r.status_code in (404, 405):
        r = client.post(f"/api/comments/{c['id']}/reply", json={"content": "@nv_fan same"})
    ok(r)
    reply_event = "video_comment_reply" if kind == "video" else "comment_reply"
    _, data = check(db, fcm, to=fan, actor=stranger, event=reply_event, type_="comment",
                    message="nv_other replied to your comment: @nv_fan same", screen="comments", target=(kind, row.id))
    assert data["parent_comment_id"] == str(c["id"])
    assert len(notes(db, fan)) == 1                               # not a second one for the @mention


def test_comment_the_owner_hides_or_restricted_people_are_silent(client, db, fcm, people, make_post):
    owner, fan, stranger = people
    post = make_post(owner)
    db.add_all([models.UserCommentSettings(user_id=owner.id, manual_filter_enabled=True),
                models.UserHiddenWord(user_id=owner.id, word="ugly"),
                models.UserRestrict(restricter_id=owner.id, restricted_id=stranger.id)]); db.commit()
    client.login(fan); ok(client.post(f"/api/posts/{post.id}/comments", json={"content": "so ugly"}))
    client.login(stranger)
    ok(client.post(f"/api/posts/{post.id}/comments", json={"content": "fine"}))
    ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    assert notes(db, owner) == []


def test_edited_comment_only_tells_newly_mentioned(client, db, fcm, people, make_post):
    owner, fan, stranger = people
    post = make_post(owner)
    client.login(fan)
    c = ok(client.post(f"/api/posts/{post.id}/comments", json={"content": "a"}))
    ok(client.patch(f"/api/comments/{c['id']}", json={"content": "a @nv_other"}))
    ok(client.patch(f"/api/comments/{c['id']}", json={"content": "b @nv_other"}))
    assert len(notes(db, owner)) == 1
    only(db, stranger, "comment_mention")


def test_post_mention_and_tag(client, db, fcm, people, media_root):
    owner, fan, stranger = people
    post = publish_post(client, owner, "hi @nv_other", tag_user_ids=str(fan.id))
    fcm.worker()
    check(db, fcm, to=stranger, actor=owner, event="post_mention", type_="mention",
          message="nv_owner mentioned you in a post", screen="post_detail", target=("post", post["id"]))
    check(db, fcm, to=fan, actor=owner, event="post_tag", type_="tag",
          message="nv_owner tagged you in a post", screen="post_detail", target=("post", post["id"]))
    assert len(notes(db, fan)) == 1                               # no "new post" on top
    client.login(owner)
    ok(client.put(f"/api/posts/{post['id']}", json={"caption": "bye"}))
    ok(client.put(f"/api/posts/{post['id']}", json={"caption": "hi again @nv_other"}))
    only(db, stranger, "post_mention")


def test_private_account_mention_only_reaches_who_can_open_it(client, db, fcm, phones, follow, media_root):
    private, friend, outsider = phones("nv_pr", "ios", is_private=True), phones("nv_in", "ios"), phones("nv_out", "ios")
    follow(friend, private)
    publish_post(client, private, "@nv_in @nv_out")
    fcm.worker()
    only(db, friend, "post_mention")
    assert notes(db, outsider) == [] and fcm.to(outsider) == []


# ---------------------------------------------------------------- remixes, audio, collaborators

def test_remix_and_original_audio(client, db, fcm, people, make_reel, clips, media_root):
    owner, fan, stranger = people
    path = media_root / "reels"; path.mkdir()
    (path / "o.mp4").write_bytes(clips["portrait"])
    original = make_reel(owner, video_url="/static/reels/o.mp4", title="orig")
    client.login(fan)
    remix = ok(client.post(f"/api/reels/uid/{original.video_uid}/audio-remix",
                           files={"file": ("m.mp4", clips["portrait"], "video/mp4")}, data={"title": "mix"}))
    remix_row = db.query(models.Reel).filter_by(remixed_from_id=original.id).one()
    n, data = check(db, fcm, to=owner, actor=fan, event="reel_remix", type_="other", message="nv_fan remixed your reel",
                    screen="reel_detail", target=("reel", remix_row.id))
    assert (data["content_uid"], data["original_content_uid"]) == (remix_row.video_uid, original.video_uid)
    assert notes(db, owner, event="audio_used") == []             # one notification for one remix
    db.expire_all()
    audio_id = db.get(models.Reel, original.id).audio_id
    client.login(stranger)
    used = ok(client.post("/api/reels", files={"file": ("n.mp4", clips["portrait"], "video/mp4")},
                          data={"title": "t", "audio_id": str(audio_id)}))
    _, data = check(db, fcm, to=owner, actor=stranger, event="audio_used", type_="other",
                    message="nv_other used your original audio", screen="reel_detail")
    assert (data["audio_id"], data["original_content_uid"]) == (str(audio_id), original.video_uid)


def test_collaborator_added_and_request_accepted(client, db, fcm, people, make_reel):
    owner, fan, stranger = people
    reel = make_reel(owner)
    client.login(owner)
    for _ in range(2):
        ok(client.post(f"/api/reel-tools/uid/{reel.video_uid}/collaborators", json={"user_id": fan.id}))
    check(db, fcm, to=fan, actor=owner, event="reel_collaborator", type_="other",
          message="nv_owner added you as a collaborator on a reel", screen="reel_detail", target=("reel", reel.id))
    ok(client.put(f"/api/reels/uid/{reel.video_uid}/metadata", json={"collaborator_user_ids": [fan.id, stranger.id]}))
    only(db, stranger, "reel_collaborator"); only(db, fan, "reel_collaborator")
    # an invitation the other person accepts ("collaborated on my reel")
    ask = ok(client.post("/api/creator-collaborations", json={"partner_user_id": stranger.id, "reel_uid": make_reel(owner).video_uid, "message": "hi"}), 200, 201)
    only(db, stranger, "collaboration_request")
    client.login(stranger); ok(client.post(f"/api/creator-collaborations/{ask['id']}/accept"))
    check(db, fcm, to=owner, actor=stranger, event="collaboration_accepted", type_="collaboration_accepted",
          message="nv_other accepted your collaboration request", screen="collaboration_request")


# ---------------------------------------------------------------- stories

def test_story_events(client, db, fcm, people, media_root):
    owner, fan, _ = people
    story = _post_story(client, owner, mention_user_ids=str(fan.id), poll_question="A or B?",
                        poll_option_1="A", poll_option_2="B")
    _, data = check(db, fcm, to=fan, actor=owner, event="story_mention", type_="mention",
                    message="nv_owner mentioned you in their story", screen="story_viewer", target=("story", story["id"]))
    client.login(fan)
    ok(client.post(f"/api/stories/{story['id']}/react", json={"emoji": "🔥"}))
    check(db, fcm, to=owner, actor=fan, event="story_reaction", type_="like",
          message="nv_fan reacted 🔥 to your story", screen="story_viewer", target=("story", story["id"]))
    ok(client.post(f"/api/stories/{story['id']}/reply", json={"content": "wow"}))
    check(db, fcm, to=owner, actor=fan, event="story_reply", type_="message",
          message="nv_fan replied to your story: wow", screen="story_viewer", target=("story", story["id"]))
    for option in story["poll"]["options"]:     # changing the vote is no news
        ok(client.post(f"/api/stories/{story['id']}/poll/vote", json={"option_id": option["id"]}))
    check(db, fcm, to=owner, actor=fan, event="poll_vote", type_="other",
          message="nv_fan voted in your poll", screen="story_viewer", target=("story", story["id"]))
    assert client.post(f"/api/stories/{story['id']}/poll/vote", json={"option_id": 99999}).status_code == 404
    new = ok(client.post(f"/api/stories/{story['id']}/reshare"))
    _, data = check(db, fcm, to=owner, actor=fan, event="story_reshare", type_="share",
                    message="nv_fan added your story to their story", screen="story_viewer", target=("story", new["id"]))
    assert data["source_story_id"] == str(story["id"])


# ---------------------------------------------------------------- chats, groups, polls

def test_message_request_then_acceptance(client, db, fcm, people):
    owner, _fan, stranger = people          # owner doesn't follow stranger
    cid = _dm(client, stranger, owner)
    for text_ in ("hi", "anyone there?"):
        _say(client, stranger, cid, text_)
    check(db, fcm, to=owner, actor=stranger, event="message_request", type_="message",
          message="nv_other sent you a message request", screen="message_requests", target=("conversation", cid))
    assert fcm.to(owner)[0]["notification"]["body"] == "hi"             # as before
    client.login(owner)
    for _ in range(2):
        ok(client.post(f"/api/chat/conversations/{cid}/accept"))
    check(db, fcm, to=stranger, actor=owner, event="message_request_accepted", type_="message",
          message="nv_owner accepted your message request", screen="chat", target=("conversation", cid))
    _say(client, stranger, cid, "thanks")
    check(db, fcm, to=owner, actor=stranger, event="direct_message", type_="message",
          message="nv_other sent you a message", screen="chat", target=("conversation", cid))


def test_group_invite_message_mention_and_activity(client, db, fcm, people, phones):
    owner, fan, stranger = people
    late = phones("nv_late", "ios")
    cid = group(client, owner, fan, stranger)
    for u in (fan, stranger):
        assert only(db, u, "group_invite").message == "nv_owner added you to Goa trip"
        assert fcm.to(u)[-1]["data"]["conversation_id"] == str(cid)
    _say(client, owner, cid, "tickets @nv_fan")
    assert only(db, fan, "group_mention").message == "nv_owner mentioned you in Goa trip"
    assert fcm.to(fan)[-1]["notification"] == {"title": "Goa trip", "body": "nv_owner mentioned you: tickets @nv_fan"}
    assert only(db, stranger, "group_message").message == "nv_owner sent a message in Goa trip"
    assert notes(db, fan, event="group_message") == [] and notes(db, stranger, event="group_mention") == []
    client.login(owner)
    ok(client.post(f"/api/chat/conversations/{cid}/members", json={"user_ids": [late.id]}))
    only(db, late, "group_invite")
    assert only(db, fan, "group_activity").message == "nv_owner added 1 new member to Goa trip"
    assert notes(db, late, event="group_activity") == [] and notes(db, owner) == []
    for title in ("Goa 2027", "Goa 2028"):
        ok(client.patch(f"/api/chat/conversations/{cid}", json={"title": title}))
    assert len(notes(db, fan, event="group_activity")) == 2       # one per kind of change and hour


def test_group_mention_falls_back_when_mentions_are_off_and_mute_wins(client, db, fcm, people):
    owner, fan, stranger = people
    cid = group(client, owner, fan, stranger)
    client.login(fan); ok(client.put(PREFS, json={"mentions_enabled": False}))
    db.add(models.ConversationMute(user_id=stranger.id, conversation_id=cid, mute_messages=True)); db.commit()
    _say(client, owner, cid, "@nv_fan @nv_other")
    only(db, fan, "group_message")
    assert [n.event for n in notes(db, stranger)] == ["group_invite"]
    client.login(fan); ok(client.put(PREFS, json={"groups_enabled": False}))
    _say(client, owner, cid, "again")
    assert len(notes(db, fan, event="group_message")) == 1


def test_chat_poll_vote_and_reply_and_reaction(client, db, fcm, people):
    owner, fan, stranger = people
    cid = group(client, owner, fan, stranger)
    poll = ok(client.post(f"/api/chat/conversations/{cid}/attachments/poll", json={"question": "When?", "options": ["Fri", "Sat"]}))
    options = [o["id"] for o in poll["poll"]["options"]]
    for who, option in ((owner, 0), (fan, 0), (fan, 1), (stranger, 1)):
        client.login(who)
        ok(client.post(f"/api/chat/messages/{poll['id']}/poll/vote", json={"option_ids": [options[option]]}))
    n = only(db, owner, "poll_vote")
    assert (n.message, n.actor_count, n.target_type) == ("nv_other and 1 other voted in your poll", 2, "conversation")
    client.login(fan)
    ok(client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "Sat!", "reply_to_message_id": poll["id"]}))
    check(db, fcm, to=owner, actor=fan, event="poll_reply", type_="message", message="nv_fan replied to your poll",
          screen="chat", target=("conversation", cid))
    assert notes(db, stranger, event="group_message")             # for the others it is a message
    ok(client.post(f"/api/chat/messages/{poll['id']}/react", json={"emoji": "👍"}))
    check(db, fcm, to=owner, actor=fan, event="message_reaction", type_="like",
          message="nv_fan reacted 👍 to your message", screen="chat", target=("conversation", cid))
    client.login(owner); ok(client.put(PREFS, json={"polls_enabled": False}))


def test_locked_chat_never_names_the_sender(client, db, fcm, people, follow):
    owner, fan, _ = people
    follow(owner, fan)
    cid = _dm(client, fan, owner)
    db.add(models.ConversationThemePreference(conversation_id=cid, user_id=owner.id, is_locked=True,
                                              lock_hide_notification_content=True)); db.commit()
    m = _say(client, fan, cid, "secret")
    data = fcm.to(owner)[-1]["data"]
    assert data["preview"] == "nothing", data
    assert "actor_username" not in data and "nv_fan" not in json.dumps(fcm.to(owner)[-1]) and "secret" not in json.dumps(data)
    client.login(owner)
    item = client.get("/api/notifications").json()["items"][0]
    assert item["message"] == "New message" and item["actor_username"] is None


# ---------------------------------------------------------------- preferences

CASES = [
    ("follows_enabled", lambda c, x: c.post(f"/api/follow/{x['owner'].id}"), "stranger"),
    ("likes_enabled", lambda c, x: c.post("/api/likes", json={"target_type": "post", "target_id": x["post"].id}), "fan"),
    ("comments_enabled", lambda c, x: c.post(f"/api/posts/{x['post'].id}/comments", json={"content": "x"}), "fan"),
    ("engagement_enabled", lambda c, x: c.post("/api/saved", json={"target_type": "post", "target_id": x["post"].id}), "fan"),
    ("shares_enabled", lambda c, x: c.post("/api/share/internal", json={
        "target_type": "post", "target_id": x["post"].id, "recipient_ids": [x["stranger"].id]}), "fan"),
    ("messages_enabled", lambda c, x: c.post("/api/chat/conversations/%d/messages" % c.post(
        "/api/chat/conversations", json={"participant_ids": [x["owner"].id]}).json()["id"], json={"content": "x"}), "fan"),
    ("groups_enabled", lambda c, x: c.post("/api/chat/conversations", json={
        "participant_ids": [x["owner"].id, x["stranger"].id], "title": "g"}), "fan"),
]


@pytest.mark.parametrize("field,act,who", CASES, ids=[c[0] for c in CASES])
def test_a_switched_off_category_blocks_only_new_ones(client, db, fcm, people, make_post, field, act, who):
    owner, fan, stranger = people
    x = {"owner": owner, "fan": fan, "stranger": stranger, "post": make_post(owner)}
    old = models.Notification(user_id=owner.id, actor_id=fan.id, type=models.NotificationType.other, message="old")
    db.add(old); db.commit()
    client.login(owner); assert ok(client.put(PREFS, json={field: False}))[field] is False
    client.login(x[who]); ok(act(client, x))
    assert [n.message for n in notes(db, owner)] == ["old"] and fcm.to(owner) == []      # nothing deleted, nothing sent


def test_push_off_keeps_the_notification(client, db, fcm, people, make_post):
    owner, fan, _ = people
    client.login(owner); ok(client.put(PREFS, json={"push_enabled": False}))
    post = make_post(owner)
    client.login(fan); ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    n = only(db, owner, "post_like")
    assert fcm.sent == [] and {r.error_code for r in fcm.rows(owner)} == {"push_disabled"}


def test_preferences_have_every_category(client, make_user):
    client.login(make_user("nv_pref"))
    body = ok(client.get(PREFS))
    assert set(body) == {f"{n}_enabled" for n in (
        "likes", "comments", "follows", "mentions", "messages", "collaboration_requests", "push", "stories",
        "posts", "shares", "groups", "polls", "remixes", "engagement")} and all(body.values())
    for field in body:
        assert ok(client.put(PREFS, json={field: False}))[field] is False
        assert client.put(PREFS, json={field: None}).status_code == 400
    assert not any(ok(client.get(PREFS)).values())


# ---------------------------------------------------------------- list, details, counts

def test_pagination_unread_count_and_details(client, db, make_user):
    me, other = make_user("nv_me"), make_user("nv_you")
    other.avatar_url = "/static/avatars/test.jpg"
    db.add_all([models.Notification(user_id=me.id, actor_id=other.id, type=models.NotificationType.like, message=f"m{i}",
                                    target_type="post", target_id=1, is_read=i < 2) for i in range(5)])
    theirs = models.Notification(user_id=other.id, actor_id=me.id, type=models.NotificationType.like, message="x")
    db.add(theirs); db.commit()
    client.login(me)
    assert ok(client.get("/api/notifications/unread-count")) == {"unread_count": 3}
    pages = [client.get("/api/notifications", params={"limit": 2, "offset": o}).json() for o in (0, 2, 4, 6)]
    assert [len(p["items"]) for p in pages] == [2, 2, 1, 0] and all((p["total"], p["unread_count"]) == (5, 3) for p in pages)
    ids = [i["id"] for p in pages for i in p["items"]]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 5
    item = ok(client.get(f"/api/notifications/{ids[0]}"))
    assert item == pages[0]["items"][0] and item["is_read"] is False
    assert (item["actor_username"], item["actor_avatar_url"], item["screen"], item["event"]) == (
        "nv_you", "/static/avatars/test.jpg", "post_detail", None)
    assert client.get(f"/api/notifications/{theirs.id}").status_code == 404
    assert client.get("/api/notifications/999999").status_code == 404
    assert client.get("/api/notifications/abc").status_code == 400
    ok(client.put(f"/api/notifications/{ids[0]}/read"))
    assert ok(client.get("/api/notifications/unread-count")) == {"unread_count": 2}
    ok(client.put("/api/notifications/read-all"))
    assert ok(client.get("/api/notifications/unread-count")) == {"unread_count": 0}
    client.login(None)
    for path in ("", "/unread-count", f"/{ids[0]}"):
        assert client.get(f"/api/notifications{path}").status_code == 401


def test_the_list_does_not_query_per_item(client, db, make_user):
    me = make_user("nv_me")
    for i in range(20):
        u = make_user(f"nv_a{i}")
        db.add(models.Notification(user_id=me.id, actor_id=u.id, type=models.NotificationType.follow, message="m"))
    db.commit(); client.login(me)
    count = []
    listener = lambda *a: count.append(a[2])  # noqa: E731
    sa_event.listen(db.get_bind(), "before_cursor_execute", listener)
    items = client.get("/api/notifications").json()["items"]
    sa_event.remove(db.get_bind(), "before_cursor_execute", listener)
    assert len({i["actor_username"] for i in items}) == 20 and len(count) <= 6, count


# ---------------------------------------------------------------- reliability

def test_temporary_failure_is_retried_and_dead_tokens_removed(client, db, fcm, people, make_post):
    owner, fan, _ = people
    fcm.answers = {f"tok-{owner.id}-android": [fb_errors.UnavailableError("busy")],
                   f"tok-{owner.id}-ios": [messaging.UnregisteredError("gone")]}
    post = make_post(owner)
    client.login(fan); ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    only(db, owner, "post_like")
    assert {r.status for r in fcm.rows(owner)} == {"retry", "failed"} and fcm.sent == []
    assert [d.token for d in db.query(models.DeviceToken).filter_by(user_id=owner.id)] == [f"tok-{owner.id}-android"]
    fcm.make_due(); fcm.worker()
    assert len(fcm.to(owner)) == 1 and {r.status for r in fcm.rows(owner)} == {"sent", "failed"}
    fcm.make_due(); fcm.worker()
    assert len(fcm.to(owner)) == 1


@pytest.mark.parametrize("broken", ["save", "push", "socket"])
def test_a_notification_error_never_breaks_the_action(client, db, fcm, people, make_post, monkeypatch, broken):
    owner, fan, _ = people
    post = make_post(owner)

    def boom(*a, **k):
        raise RuntimeError("broken on purpose")
    monkeypatch.setattr(*{"save": (notification_service, "_save"), "push": (push_service, "prepare"),
                          "socket": (notification_service.notification_manager, "send_to_user")}[broken], boom)
    client.login(fan)
    ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    ok(client.post(f"/api/posts/{post.id}/comments", json={"content": "still here"}))
    _say(client, fan, _dm(client, fan, owner), "me too")
    ok(client.post("/api/saved", json={"target_type": "post", "target_id": post.id}))
    db.expire_all()
    assert db.query(models.Like).count() == 1 and db.query(models.Comment).count() == 1
    assert db.query(models.Message).filter_by(content="me too").count() == 1
    assert len(notes(db, owner)) == (0 if broken == "save" else 4)


def test_with_a_push_worker_the_request_does_not_call_fcm(client, db, fcm, people, make_post, monkeypatch):
    owner, fan, _ = people
    monkeypatch.setattr(media_jobs, "push_worker_running", lambda: True)
    post = make_post(owner)
    client.login(fan); ok(client.post("/api/likes", json={"target_type": "post", "target_id": post.id}))
    assert fcm.calls == 0 and {r.status for r in fcm.rows(owner)} == {"pending"}
    fcm.worker()
    assert len(fcm.to(owner)) == 2 and {r.status for r in fcm.rows(owner)} == {"sent"}


def test_two_requests_at_once_make_one_row(tmp_path, monkeypatch):
    """Real threads on a file database: the unique index decides."""
    from app.database import Base
    engine = create_engine(f"sqlite:///{tmp_path}/n.db", connect_args={"check_same_thread": False, "timeout": 30})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    db = Session()
    users = [models.User(username=f"u{i}", email=f"u{i}@x.test", hashed_password="x") for i in range(7)]
    db.add_all(users); db.commit()
    ids = [u.id for u in users]
    barrier = threading.Barrier(6)

    def run(actor_id, **extra):
        s = Session()
        actor = s.get(models.User, actor_id); s.commit()
        barrier.wait()
        notification_service.notify_user_sync(
            s, user_id=ids[0], actor=actor, notif_type=models.NotificationType.like, message=f"{actor_id}",
            target_type="post", target_id=1, **extra)
        s.close()
    for extra, actors in (({"dedupe_key": "once"}, [ids[1]] * 6),
                          ({"dedupe_key": "grp", "group_message": lambda who: who}, ids[1:])):
        threads = [threading.Thread(target=run, args=(a,), kwargs=extra) for a in actors]
        [t.start() for t in threads]; [t.join() for t in threads]
    rows = db.query(models.Notification).order_by(models.Notification.id).all()
    assert [r.dedupe_key for r in rows] == ["once", "grp:1"] and rows[1].actor_count == 6
    assert sorted(rows[1].actor_ids) == sorted(ids[1:])
    db.close(); engine.dispose()


def test_payload_always_fits_fcm(db):
    data = {"message": "न" * 500, "actor_avatar": "a" * 500, "content_uid": "u" * 36, "conversation_id": 7}
    p = push_service.fit_payload("न" * 150, "न" * 2000, data)
    size = len((p["title"] + p["body"]).encode()) + sum(len(k) + len(v.encode()) for k, v in p["data"].items())
    assert size <= push_service.MAX_PAYLOAD_BYTES and p["data"]["content_uid"] == "u" * 36 and p["data"]["conversation_id"] == "7"


def test_schema_sync_upgrades_an_old_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE notifications (id INTEGER PRIMARY KEY, user_id INTEGER, actor_id INTEGER, type VARCHAR(30), "
                       "message VARCHAR(500), target_type VARCHAR(20), target_id INTEGER, is_read BOOLEAN, created_at DATETIME)"))
        c.execute(text("INSERT INTO notifications (user_id, message) VALUES (1, 'old'), (1, 'old too')"))
        c.execute(text("CREATE TABLE notification_preferences (id INTEGER PRIMARY KEY, user_id INTEGER, messages_enabled BOOLEAN)"))
        c.execute(text("INSERT INTO notification_preferences (user_id, messages_enabled) VALUES (1, 0), (2, 1)"))
    assert schema_sync.sync_schema(engine)
    assert schema_sync.sync_schema(engine) == []                  # running it again does nothing
    with engine.connect() as c:
        assert c.execute(text("SELECT message, event, actor_count FROM notifications ORDER BY id")).all() == [
            ("old", None, 1), ("old too", None, 1)]
        # group messages used to follow the Messages toggle
        assert c.execute(text("SELECT groups_enabled, posts_enabled FROM notification_preferences ORDER BY user_id")).all() == [(0, 1), (1, 1)]

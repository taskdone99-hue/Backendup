"""One post count for an account, whichever profile API is read and whoever reads it."""
from datetime import datetime, timedelta

import pytest

from app import models


def _future():
    return datetime.utcnow() + timedelta(days=2)


def _numbers(client, user):
    """posts_count from every profile API, for the logged-in viewer."""
    out = {}
    for name in ("", "/stats", "/share-profile"):
        r = client.get(f"/api/users/{user.id}{name}")
        assert r.status_code == 200, r.text
        out[name or "profile"] = r.json()["posts_count"]
    return out


def _all_same(client, user, viewers, expected):
    for viewer in viewers:
        client.login(viewer)
        got = _numbers(client, user)
        assert set(got.values()) == {expected}, (viewer and viewer.username, got)


def test_reported_case_4_posts_and_17_reels_is_21_everywhere(client, make_user, make_post, make_reel, follow):
    owner, other = make_user("owner"), make_user("other")
    for i in range(3):
        follow(make_user(f"fan{i}"), owner)
    for _ in range(4):
        make_post(owner)
    for _ in range(17):
        make_reel(owner)
    _all_same(client, owner, (owner, other, None), 21)

    client.login(owner)
    mine = client.get(f"/api/users/{owner.id}").json()
    client.login(other)
    theirs = client.get(f"/api/users/{owner.id}").json()
    assert set(mine) == set(theirs)
    for body in (mine, theirs):
        assert (body["posts_count"], body["reels_count"], body["followers_count"]) == (21, 17, 3)


def test_profile_update_returns_the_real_counts(client, make_user, make_post, make_reel, follow):
    owner, fan = make_user("owner"), make_user("fan")
    follow(fan, owner)
    make_post(owner)
    make_reel(owner)
    client.login(owner)
    read = client.get(f"/api/users/{owner.id}").json()
    r = client.put(f"/api/users/{owner.id}", json={"full_name": "Owner", "bio": "new"})
    assert r.status_code == 200, r.text
    assert set(r.json()) == set(read)
    for key in ("posts_count", "reels_count", "followers_count", "following_count"):
        assert r.json()[key] == read[key], key
    assert r.json()["posts_count"] == 2


def test_chat_participant_card_has_the_same_count(client, make_user, make_post, make_reel):
    owner, other = make_user("owner"), make_user("other")
    make_post(owner)
    make_reel(owner)
    make_reel(owner, visibility="private")
    client.login(other)
    r = client.post("/api/chat/conversations", json={"participant_ids": [owner.id]})
    assert r.status_code in (200, 201), r.text
    url = f"/api/chat/conversations/{r.json()['id']}/participants/{owner.id}/details"
    for viewer in (other, owner):
        client.login(viewer)
        r = client.get(url)
        assert r.status_code == 200, r.text
        assert r.json()["posts_count"] == 2


def test_zero_content(client, make_user):
    owner, other = make_user("owner"), make_user("other")
    _all_same(client, owner, (owner, other, None), 0)


@pytest.mark.parametrize("hidden", [
    {"visibility": "private"},
    {"visibility": "members"},
    {"audience": "followers"},
    {"audience": "close_friends"},
    {"schedule_enabled": True, "scheduled_at": "future"},
    {"upload_status": "PENDING", "video_url": None},
    {"upload_status": "UPLOADING", "video_url": None},
    {"upload_status": "PROCESSING"},
    {"upload_status": "READY"},
    {"upload_status": "FAILED"},
], ids=lambda h: "-".join(str(v) for v in h.values()))
def test_content_not_open_to_everyone_is_not_in_the_post_count(
    client, make_user, make_post, make_reel, follow, db, hidden
):
    owner, fan, other = make_user("owner"), make_user("fan"), make_user("other")
    follow(fan, owner)
    db.add(models.CloseFriend(owner_id=owner.id, friend_id=fan.id))
    make_post(owner)
    make_reel(owner)
    kwargs = {k: _future() if v == "future" else v for k, v in hidden.items()}
    make_reel(owner, **kwargs)
    _all_same(client, owner, (owner, fan, other, None), 2)


@pytest.mark.parametrize("status", ["PENDING", "UPLOADING", "PROCESSING", "READY", "FAILED"])
def test_unpublished_reel_is_in_nobodys_reels_count(client, make_user, make_reel, status):
    owner, other = make_user("owner"), make_user("other")
    make_reel(owner)
    make_reel(owner, upload_status=status)
    for viewer in (owner, other, None):
        client.login(viewer)
        assert client.get(f"/api/users/{owner.id}").json()["reels_count"] == 1
        assert client.get(f"/api/users/{owner.id}/reels").json()["total"] == 1


def test_scheduled_reel_counts_once_its_time_has_passed(client, make_user, make_reel):
    owner, other = make_user("owner"), make_user("other")
    make_reel(owner, schedule_enabled=True, scheduled_at=datetime.utcnow() - timedelta(minutes=5))
    _all_same(client, owner, (owner, other, None), 1)


def test_drafts_and_long_videos_are_not_posts(client, make_user, make_post, db):
    owner, other = make_user("owner"), make_user("other")
    make_post(owner)
    db.add(models.ReelDraft(user_id=owner.id, video_url="/static/reels/draft.mp4"))
    db.add(models.Video(user_id=owner.id, video_uid="v-1", title="long", video_url="/static/videos/a.mp4"))
    db.commit()
    _all_same(client, owner, (owner, other, None), 1)


def test_deleting_content_through_the_api_lowers_the_count(client, make_user, make_post, make_reel):
    owner, other = make_user("owner"), make_user("other")
    post, reel = make_post(owner), make_reel(owner)
    make_post(owner)
    client.login(owner)
    r = client.delete(f"/api/posts/{post.id}")
    assert r.status_code in (200, 204), r.text
    _all_same(client, owner, (owner, other), 2)
    client.login(owner)
    r = client.delete(f"/api/reels/uid/{reel.video_uid}")
    assert r.status_code in (200, 204), r.text
    _all_same(client, owner, (owner, other), 1)


def test_related_rows_do_not_multiply_the_count(client, make_user, make_post, make_reel, follow, db):
    owner = make_user("owner")
    people = [make_user(f"p{i}") for i in range(3)]
    post, reel = make_post(owner), make_reel(owner)
    for i, p in enumerate(people):
        follow(p, owner)
        db.add_all([
            models.PostMedia(post_id=post.id, media_url=f"/static/posts/{i}.jpg", position=i),
            models.PostTag(post_id=post.id, user_id=p.id),
            models.ReelCollaborator(reel_id=reel.id, user_id=p.id),
            models.CloseFriend(owner_id=owner.id, friend_id=p.id),
        ])
    db.commit()
    _all_same(client, owner, (owner, people[0], None), 2)
    client.login(people[0])
    body = client.get(f"/api/users/{owner.id}").json()
    assert (body["reels_count"], body["followers_count"]) == (1, 3)


def test_private_account_same_count_but_no_content_for_strangers(
    client, make_user, make_post, make_reel, follow
):
    owner, fan, stranger = make_user("owner", is_private=True), make_user("fan"), make_user("stranger")
    follow(fan, owner)
    make_post(owner)
    make_reel(owner)
    make_reel(owner, visibility="private")
    _all_same(client, owner, (owner, fan, stranger, None), 2)
    for viewer, code in ((owner, 200), (fan, 200), (stranger, 403), (None, 403)):
        client.login(viewer)
        for tab in ("posts", "reels"):
            assert client.get(f"/api/users/{owner.id}/{tab}").status_code == code


def test_another_accounts_content_is_not_counted(client, make_user, make_post, make_reel):
    owner, other = make_user("owner"), make_user("other")
    make_post(owner)
    make_post(other)
    make_reel(other)
    _all_same(client, owner, (owner, other), 1)

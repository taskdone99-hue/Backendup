from datetime import datetime, timedelta, timezone

import pytest

from app import models


def _make_eligible_creator(db, user):
    now = datetime.now(timezone.utc)
    user.created_at = now - timedelta(days=5)
    user.is_email_verified = True
    user.is_phone_verified = True
    user.phone_number = user.phone_number or "+919999999999"
    # Create enough followers using separate valid user rows.
    for index in range(500):
        follower = models.User(username=f"kppf{user.id}_{index}", email=f"kppf{user.id}_{index}@example.test")
        db.add(follower)
        db.flush()
        db.add(models.Follow(follower_id=follower.id, following_id=user.id))
    reel = models.Reel(user_id=user.id, video_url="/static/reels/kpp.mp4", created_at=now - timedelta(days=2))
    db.add(reel)
    db.flush()
    for offset in (2, 1, 0):
        if offset == 2:
            continue
        db.add(models.Reel(user_id=user.id, video_url=f"/static/reels/kpp{offset}.mp4", created_at=now - timedelta(days=offset)))
    viewer = models.User(username=f"kppviewer{user.id}", email=f"kppviewer{user.id}@example.test")
    db.add(viewer)
    db.flush()
    db.add(models.WatchSession(user_id=viewer.id, reel_id=reel.id, started_at=now-timedelta(hours=501),
                               ended_at=now-timedelta(hours=500), watch_seconds=500*3600,
                               active_owner_id=None, is_valid=True))
    db.commit()


def test_kpp_endpoints_reject_ineligible_and_show_upload_rule(client, db, make_user):
    user = make_user("kpp_ineligible")
    client.login(user)
    response = client.get("/api/v1/kpp/eligibility")
    assert response.status_code == 200
    data = response.json()
    assert data["eligible"] is False
    upload = next(item for item in data["requirements"] if item["key"] == "recent_uploads")
    assert upload["required"] == 3
    assert upload["period"] == "last_3_utc_calendar_days"
    submit = client.post("/api/v1/kpp/applications")
    assert submit.status_code == 409
    assert client.get("/api/v1/kpp/overview").status_code == 200
    assert client.get("/api/v1/kpp/earning-methods").status_code == 200


def test_kpp_application_revalidates_and_prevents_duplicate(client, db, make_user):
    user = make_user("kpp_eligible")
    _make_eligible_creator(db, user)
    db.refresh(user)
    client.login(user)
    eligibility = client.get("/api/v1/kpp/eligibility").json()
    assert eligibility["eligible"] is True
    submitted = client.post("/api/v1/kpp/applications")
    assert submitted.status_code == 201
    assert submitted.json()["application"]["status"] == "submitted"
    duplicate = client.post("/api/v1/kpp/applications")
    assert duplicate.status_code == 409
    current = client.get("/api/v1/kpp/applications/current")
    assert current.status_code == 200
    assert current.json()["application"]["status"] == "submitted"


def test_analytics_dashboard_returns_metrics_and_revenue_unavailable(client, db, make_user, make_reel):
    creator = make_user("analytics_creator")
    viewer = make_user("analytics_viewer")
    reel = make_reel(creator)
    now = datetime.now(timezone.utc)
    db.add_all([
        models.ReelInsightEvent(reel_id=reel.id, viewer_id=viewer.id, event_type="view", audience_type="non_followers",
                                watched_seconds=30, created_at=now - timedelta(hours=2)),
        models.Follow(follower_id=viewer.id, following_id=creator.id, created_at=now - timedelta(days=1)),
    ])
    db.commit()
    client.login(creator)
    response = client.get("/api/v1/analytics/dashboard?period=30d")
    assert response.status_code == 200
    data = response.json()
    assert data["metrics"]["total_views"]["value"] == 1
    assert data["metrics"]["unique_views"]["value"] == 1
    assert data["metrics"]["followers"]["value"] == 1
    assert data["metrics"]["estimated_revenue"]["value"] is None
    assert data["realtime_views"]["window_hours"] == 48
    assert len(data["realtime_views"]["timeline"]) >= 48


# ---------------------------------------------------------------- analytics content search

def _seed_analytics(db, make_user, make_reel, make_post):
    import uuid
    me, fan1, fan2 = make_user("an_me"), make_user("an_fan1"), make_user("an_fan2")
    reel = make_reel(me, video_uid=str(uuid.uuid4()), title="Sunset timelapse", caption="golden hour",
                     hashtags=["travel", "goa"])
    reel2 = make_reel(me, video_uid=str(uuid.uuid4()), title="Kitchen hacks", caption="quick tips")
    post = make_post(me, caption="weekend dump")
    tag = models.Hashtag(name="foodie"); db.add(tag); db.flush()
    db.add(models.PostHashtag(post_id=post.id, hashtag_id=tag.id))
    video = models.Video(user_id=me.id, video_uid=str(uuid.uuid4()), title="Studio tour", description="behind the scenes",
                         video_url="/static/v.mp4", upload_status="PUBLISHED", visibility="public",
                         orientation="horizontal", file_size=1, tags=["studio"], tag_user_ids=[])
    db.add(video); db.flush()
    for f in (fan1, fan2):
        db.add(models.ReelInsightEvent(reel_id=reel2.id, viewer_id=f.id, event_type="view", audience_type="follower",
                                       client_event_id=uuid.uuid4().hex))
    db.add(models.Like(user_id=fan1.id, target_type=models.LikeTargetType.reel, target_id=reel.id))
    db.add(models.Comment(post_id=post.id, user_id=fan1.id, content="nice"))
    db.add(models.VideoLike(video_id=video.id, user_id=fan2.id))
    other = make_user("an_other")
    make_reel(other, video_uid=str(uuid.uuid4()), title="Sunset somewhere else")      # not mine
    db.commit()
    return me, reel, reel2, post, video


@pytest.mark.parametrize("q,expected_type", [
    ("sunset", "reel"), ("#travel", "reel"), ("goa", "reel"), ("Kitchen", "reel"),
    ("foodie", "post"), ("weekend", "post"), ("studio", "video"), ("scenes", "video"),
])
def test_analytics_search_title_caption_hashtags(client, db, make_user, make_reel, make_post, q, expected_type):
    me, *_ = _seed_analytics(db, make_user, make_reel, make_post)
    client.login(me)
    r = client.get("/api/analytics/content", params={"q": q})
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["content_type"] for i in items] == [expected_type], items


def test_analytics_metrics_sort_and_filters(client, db, make_user, make_reel, make_post):
    me, reel, reel2, post, video = _seed_analytics(db, make_user, make_reel, make_post)
    client.login(me)
    body = client.get("/api/analytics/content").json()
    assert body["pagination"]["total"] == 4 and body["filters"]["sort"] == "latest"
    # reels and long videos carry their uid only (no numeric id)
    assert all("id" not in i for i in body["items"] if i["content_type"] != "post")
    by = {(i["content_type"], i.get("id", i.get("uid"))): i for i in body["items"]}
    assert by[("reel", reel.video_uid)]["title"] == "Sunset timelapse" and by[("reel", reel.video_uid)]["likes_count"] == 1
    assert by[("reel", reel2.video_uid)]["views_count"] == 2
    assert by[("post", post.id)]["comments_count"] == 1 and by[("post", post.id)]["views_count"] is None
    assert by[("video", video.video_uid)]["likes_count"] == 1
    top = client.get("/api/analytics/content", params={"sort": "most_viewed"}).json()["items"][0]
    assert (top["content_type"], top["uid"]) == ("reel", reel2.video_uid)
    reels = client.get("/api/analytics/content", params={"content_type": "reel", "sort": "most_liked"}).json()
    assert [i["uid"] for i in reels["items"]] == [reel.video_uid, reel2.video_uid]
    assert client.get("/api/analytics/content", params={"q": "%"}).json()["pagination"]["total"] == 0
    assert client.get("/api/analytics/content", params={"sort": "popular"}).status_code == 400
    assert client.get("/api/analytics/content", params={"content_type": "story"}).status_code == 400
    page2 = client.get("/api/analytics/content", params={"limit": 3, "page": 2}).json()
    assert len(page2["items"]) == 1 and page2["pagination"]["has_previous"] is True

from datetime import datetime, timedelta, timezone

from app import models


def test_video_audience_viewers_paginates_distinct_accounts(client, db, make_user):
    owner = make_user("video_insights_owner")
    viewer_a = make_user("video_insights_viewer_a")
    viewer_b = make_user("video_insights_viewer_b")
    viewer_c = make_user("video_insights_viewer_c")
    video = models.Video(
        user_id=owner.id,
        video_uid="video-insights-pagination",
        title="Pagination test",
        video_url="/static/videos/pagination.mp4",
        file_size=1,
        visibility="public",
    )
    db.add(video)
    db.commit()
    db.refresh(video)

    now = datetime.now(timezone.utc)
    for viewer, minutes_ago in (
        (viewer_a, 1), (viewer_a, 2), (viewer_a, 3),
        (viewer_b, 4), (viewer_c, 5),
    ):
        db.add(models.VideoInsightEvent(
            video_id=video.id, viewer_id=viewer.id, event_type="view",
            created_at=now - timedelta(minutes=minutes_ago),
        ))
    db.commit()

    client.login(owner)
    url = f"/api/videos/uid/{video.video_uid}/audience/viewers"
    pages = [client.get(url, params={"limit": 1, "offset": i}) for i in range(3)]
    assert all(response.status_code == 200 for response in pages)
    bodies = [response.json() for response in pages]
    assert [body["total"] for body in bodies] == [3, 3, 3]
    ids = [body["items"][0]["user_id"] for body in bodies]
    assert ids == [viewer_a.id, viewer_b.id, viewer_c.id]
    assert len(set(ids)) == 3
    assert client.get(url, params={"limit": 1, "offset": 3}).json()["items"] == []

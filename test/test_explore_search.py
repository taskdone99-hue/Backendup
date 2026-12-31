"""GET /api/explore/search — Explore screen: tabs All / Accounts / Videos /
Posts / Reels, Sort by (Top, Most Viewed, Most Liked, Latest), Upload time
(All Time, Today, Week, Month, Year), pagination, visibility."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app import models

NOW = datetime.now(timezone.utc)


def _ago(**kw):
    return NOW - timedelta(**kw)


@pytest.fixture()
def world(db, make_user, make_reel, follow):
    """maya.visuals (verified, 2 followers), kaito.motion (3 followers), and
    content with known likes / views / comments / ages."""
    maya = make_user("maya.visuals"); maya.full_name = "Maya Lin"
    kaito = make_user("kaito.motion"); kaito.full_name = "Kaito Sato"
    mayank = make_user("mayank_k"); mayank.full_name = "Mayank K"
    fans = [make_user(f"fan{i}") for i in range(4)]
    viewer = make_user("viewer")
    db.add(models.KPPApplication(user_id=maya.id, status="approved", eligibility_snapshot={}))
    db.add(models.UserContentCategory(user_id=maya.id, category="artist", custom_category="Street & Neon"))
    db.commit()
    for f in fans[:2]:
        follow(f, maya)
    for f in fans[:3]:
        follow(f, kaito)
    follow(viewer, kaito)

    def reel(owner, caption, age, likes=0, views=0, comments=0, **kw):
        r = make_reel(owner, caption=caption, video_uid=str(uuid.uuid4()), **kw)
        r.created_at = age
        for i in range(likes):
            db.add(models.Like(user_id=fans[i].id, target_type=models.LikeTargetType.reel, target_id=r.id))
        for i in range(views):
            db.add(models.ReelInsightEvent(reel_id=r.id, viewer_id=fans[i % 4].id, event_type="view",
                                           audience_type="follower", client_event_id=uuid.uuid4().hex))
        for i in range(comments):
            db.add(models.Comment(reel_id=r.id, user_id=fans[i].id, content="nice"))
        db.commit()
        return r

    def post(owner, caption, age, likes=0, comments=0):
        p = models.Post(user_id=owner.id, media_url="/static/posts/p.jpg", caption=caption)
        db.add(p); db.flush()
        p.created_at = age
        for i in range(likes):
            db.add(models.Like(user_id=fans[i].id, target_type=models.LikeTargetType.post, target_id=p.id))
        for i in range(comments):
            db.add(models.Comment(post_id=p.id, user_id=fans[i].id, content="cool"))
        db.commit()
        return p

    def video(owner, title, age, views=0, likes=0, visibility="public", status="PUBLISHED", tags=None):
        v = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title=title, video_url="/static/videos/v.mp4",
                         upload_status=status, visibility=visibility, orientation="horizontal", file_size=1,
                         tags=tags or [], tag_user_ids=[])
        db.add(v); db.flush()
        v.created_at = age
        for i in range(views):
            db.add(models.VideoInsightEvent(video_id=v.id, viewer_id=fans[i % 4].id, event_type="view"))
        for i in range(likes):
            db.add(models.VideoLike(video_id=v.id, user_id=fans[i].id))
        db.commit()
        return v

    w = dict(maya=maya, kaito=kaito, mayank=mayank, fans=fans, viewer=viewer)
    w["r_old_popular"] = reel(maya, "neon city walk", _ago(days=40), likes=1, views=9)
    w["r_week_liked"] = reel(kaito, "neon 3D loop", _ago(days=3), likes=4, views=1)
    w["r_today"] = reel(maya, "neon sunrise", _ago(hours=2), likes=0, views=2, comments=2)
    w["p_hashtag"] = post(maya, "street shots #neonnights", _ago(days=2), likes=1, comments=3)
    w["p_liked"] = post(kaito, "neon render", _ago(days=20), likes=3)
    w["v_views"] = video(kaito, "Neon motion breakdown", _ago(days=5), views=6, likes=1)
    w["v_likes"] = video(maya, "City at night", _ago(days=200), views=1, likes=3, tags=["neon", "street"])
    w["v_private"] = video(maya, "neon private cut", _ago(days=1), visibility="private")
    w["v_processing"] = video(maya, "neon processing", _ago(days=1), status="PROCESSING")
    return w


def _search(client, **params):
    r = client.get("/api/explore/search", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(section):
    # reels by reel_uid, long videos by video_uid (no numeric id in responses)
    return [_ref(i) for i in section["items"]]


def _ref(item):
    return item[{"post": "id", "reel": "reel_uid", "video": "video_uid"}[item["content_type"]]]


# ------------------------------------------------------------------ accounts

def test_accounts_tab_rows_match_the_ui(client, world):
    client.login(world["viewer"])
    body = _search(client, q="maya", tab="accounts")
    assert body["videos"] is None and body["posts"] is None and body["reels"] is None
    accounts = body["accounts"]["items"]
    assert [a["username"] for a in accounts] == ["maya.visuals", "mayank_k"]  # match, then followers
    maya = accounts[0]
    assert maya["full_name"] == "Maya Lin" and maya["category"] == "Street & Neon"
    assert maya["is_verified"] is True and maya["followers_count"] == 2 and maya["is_following"] is False
    kaito = _search(client, q="kaito", tab="accounts")["accounts"]["items"][0]
    assert kaito["is_following"] is True and kaito["followers_count"] == 4 and kaito["is_verified"] is False


def test_accounts_exact_username_ranks_first(client, world, make_user):
    star = make_user("neon")
    for i in range(3):
        make_user(f"neon_fan{i}")
    client.login(world["viewer"])
    names = [a["username"] for a in _search(client, q="neon", tab="accounts")["accounts"]["items"]]
    assert names[0] == "neon"


def test_accounts_hide_blocked_and_suspended(client, world, db):
    db.add(models.UserBlock(blocker_id=world["maya"].id, blocked_id=world["viewer"].id))
    world["mayank"].is_suspended = True
    db.commit()
    client.login(world["viewer"])
    assert _search(client, q="maya", tab="accounts")["accounts"]["items"] == []


def test_accounts_sorts_and_basis(client, world, db):
    db.add_all([models.ProfileView(profile_user_id=world["mayank"].id, viewer_user_id=f.id) for f in world["fans"]])
    db.commit()
    client.login(world["viewer"])
    mv = _search(client, q="ma", tab="accounts", sort="most_viewed")
    assert mv["accounts"]["items"][0]["username"] == "mayank_k" and mv["sort_basis"]["accounts"] == "profile_views"
    ml = _search(client, q="ma", tab="accounts", sort="most_liked")
    assert ml["sort_basis"]["accounts"] == "followers"
    latest = _search(client, q="ma", tab="accounts", sort="latest")["accounts"]["items"]
    assert latest[0]["username"] == "mayank_k"   # newest account


# ------------------------------------------------------------------ reels

def test_reels_sort_by(client, world):
    client.login(world["viewer"])
    w = world
    top = _search(client, q="neon", tab="reels", sort="top")["reels"]
    # scores: old 9+3=12, week 1+12=13, today 2+10=12 (tie -> newer first)
    assert _ids(top) == [w["r_week_liked"].video_uid, w["r_today"].video_uid, w["r_old_popular"].video_uid]
    assert _ids(_search(client, q="neon", tab="reels", sort="most_viewed")["reels"])[0] == w["r_old_popular"].video_uid
    assert _ids(_search(client, q="neon", tab="reels", sort="most_liked")["reels"])[0] == w["r_week_liked"].video_uid
    assert _ids(_search(client, q="neon", tab="reels", sort="latest")["reels"]) == \
        [w["r_today"].video_uid, w["r_week_liked"].video_uid, w["r_old_popular"].video_uid]
    item = top["items"][0]
    assert (item["likes_count"], item["views_count"], item["comments_count"]) == (4, 1, 0)
    assert item["user"]["username"] == "kaito.motion" and item["reel_uid"]


@pytest.mark.parametrize("upload_time,expected", [
    ("today", ["r_today"]), ("week", ["r_today", "r_week_liked"]),
    ("month", ["r_today", "r_week_liked"]), ("year", ["r_today", "r_week_liked", "r_old_popular"]),
    ("all_time", ["r_today", "r_week_liked", "r_old_popular"]),
])
def test_reels_upload_time(client, world, upload_time, expected):
    client.login(world["viewer"])
    body = _search(client, q="neon", tab="reels", sort="latest", upload_time=upload_time)
    assert _ids(body["reels"]) == [world[k].video_uid for k in expected]
    assert body["counts"]["reels"] == len(expected)


def test_reels_respect_privacy_and_reel_settings(client, world, db, make_user, make_reel):
    secret = make_user("neon_private", is_private=True)
    make_reel(secret, caption="neon secret", video_uid=str(uuid.uuid4()))
    fol_only = make_reel(world["kaito"], caption="neon followers only", video_uid=str(uuid.uuid4()))
    fol_only.audience = "followers"
    draft = make_reel(world["kaito"], caption="neon draft", video_uid=str(uuid.uuid4()))
    draft.upload_status = "PROCESSING"
    db.commit()
    stranger = make_user("stranger")
    client.login(stranger)
    captions = [i["caption"] for i in _search(client, q="neon", tab="reels")["reels"]["items"]]
    assert "neon secret" not in captions and "neon followers only" not in captions and "neon draft" not in captions
    client.login(world["viewer"])                       # follows kaito
    captions = [i["caption"] for i in _search(client, q="neon", tab="reels")["reels"]["items"]]
    assert "neon followers only" in captions and "neon draft" not in captions


# ------------------------------------------------------------------ posts

def test_posts_search_hashtags_and_sorts(client, world, db):
    from app.services.hashtag_service import sync_post_hashtags
    sync_post_hashtags(db, world["p_hashtag"], world["p_hashtag"].caption)
    db.commit()
    client.login(world["viewer"])
    by_tag = _search(client, q="#neonnights", tab="posts")["posts"]
    assert _ids(by_tag) == [world["p_hashtag"].id]
    liked = _search(client, q="neon", tab="posts", sort="most_liked")
    assert _ids(liked["posts"]) == [world["p_liked"].id, world["p_hashtag"].id]
    viewed = _search(client, q="neon", tab="posts", sort="most_viewed")
    assert viewed["sort_basis"]["posts"] == "engagement"              # no post view tracking
    assert _ids(viewed["posts"])[0] == world["p_hashtag"].id          # 3*1 + 5*3 = 18 > 9
    item = viewed["posts"]["items"][0]
    assert (item["likes_count"], item["comments_count"], item["media_count"]) == (1, 3, 1)
    assert _ids(_search(client, q="neon", tab="posts", upload_time="week")["posts"]) == [world["p_hashtag"].id]


# ------------------------------------------------------------------ videos

def test_videos_search_visibility_and_sorts(client, world):
    client.login(world["viewer"])
    body = _search(client, q="neon", tab="videos")
    ids = _ids(body["videos"])
    assert world["v_private"].video_uid not in ids and world["v_processing"].video_uid not in ids
    assert set(ids) == {world["v_views"].video_uid, world["v_likes"].video_uid}      # tags match too
    assert _ids(_search(client, q="neon", tab="videos", sort="most_viewed")["videos"])[0] == world["v_views"].video_uid
    assert _ids(_search(client, q="neon", tab="videos", sort="most_liked")["videos"])[0] == world["v_likes"].video_uid
    assert _ids(_search(client, q="neon", tab="videos", upload_time="month")["videos"]) == [world["v_views"].video_uid]
    client.login(world["maya"])                                        # owner sees her private video
    assert world["v_private"].video_uid in _ids(_search(client, q="neon", tab="videos")["videos"])


# ------------------------------------------------------------------ all tab, pagination, validation

def test_all_tab_returns_every_section_with_counts(client, world):
    client.login(world["viewer"])
    body = _search(client, q="neon")
    assert body["tab"] == "all" and body["sort"] == "top" and body["upload_time"] == "all_time"
    assert body["counts"] == {"accounts": 0, "videos": 2, "posts": 2, "reels": 3}
    assert body["accounts"]["total"] == 0 and len(body["reels"]["items"]) == 3
    assert body["videos"]["total"] == 2 and body["posts"]["total"] == 2


def test_browse_without_query(client, world):
    client.login(world["viewer"])
    body = _search(client, tab="reels", sort="latest")
    assert body["query"] is None and body["reels"]["items"][0]["reel_uid"] == world["r_today"].video_uid


def test_pagination(client, world):
    client.login(world["viewer"])
    p1 = _search(client, q="neon", tab="reels", sort="latest", limit=2, page=1)["reels"]
    p2 = _search(client, q="neon", tab="reels", sort="latest", limit=2, page=2)["reels"]
    assert p1["has_more"] is True and p2["has_more"] is False and p1["total"] == p2["total"] == 3
    assert _ids(p1) + _ids(p2) == [world["r_today"].video_uid, world["r_week_liked"].video_uid, world["r_old_popular"].video_uid]
    assert _search(client, q="neon", tab="reels", limit=2, page=5)["reels"]["items"] == []


def test_works_logged_out(client, world):
    client.login(None)
    body = _search(client, q="kaito", tab="accounts")
    assert body["accounts"]["items"][0]["is_following"] is False


@pytest.mark.parametrize("params", [{"tab": "people"}, {"sort": "oldest"}, {"upload_time": "decade"},
                                    {"page": 0}, {"limit": 51}, {"q": "x" * 101}])
def test_invalid_filters_are_400(client, world, params):
    client.login(world["viewer"])
    assert client.get("/api/explore/search", params=params).status_code == 400


def test_like_wildcards_are_literal(client, world):
    client.login(world["viewer"])
    assert _search(client, q="%", tab="accounts")["accounts"]["total"] == 0
    assert _search(client, q="_", tab="reels")["reels"]["total"] == 0


# ---------------------------------------------------------------- search fields, metadata, media, pagination

@pytest.fixture()
def meta_world(db, make_user, make_reel):
    owner = make_user("ravi.lens"); owner.full_name = "Ravi Lens"; owner.business_category = "Photographer"
    audio = models.Audio(title="Monsoon Drive", artist="DJ Kiran", audio_url="/static/audio/m.mp3", created_by_user_id=owner.id)
    db.add(audio); db.commit()
    reel_tag = make_reel(owner, caption="evening ride", video_uid=str(uuid.uuid4()))
    reel_tag.hashtags = ["kerala", "travel"]
    reel_loc = make_reel(owner, caption="beach day", video_uid=str(uuid.uuid4()))
    reel_loc.location_name = "Varkala Cliff"; reel_loc.language = "Malayalam"
    reel_audio = make_reel(owner, caption="drive", video_uid=str(uuid.uuid4()))
    reel_audio.audio_id = audio.id; reel_audio.title = "Ghat road"
    carousel = models.Post(user_id=owner.id, media_url="/static/posts/c1.jpg", caption="weekend dump",
                           location_name="Munnar Hills")
    db.add(carousel); db.flush()
    for i, (url, kind) in enumerate([("/static/posts/c1.jpg", models.MediaType.image),
                                     ("/static/posts/c2.mp4", models.MediaType.video)]):
        db.add(models.PostMedia(post_id=carousel.id, media_url=url, media_type=kind, position=i))
    tag = models.Hashtag(name="tea"); db.add(tag); db.flush()
    db.add(models.PostHashtag(post_id=carousel.id, hashtag_id=tag.id))
    video = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="Plantation tour",
                         description="A long walk", video_url="/static/videos/tour.mp4", thumbnail_url="/static/t.jpg",
                         upload_status="PUBLISHED", visibility="public", orientation="horizontal", file_size=1,
                         tags=["estate"], tag_user_ids=[], category="Travel", location_name="Wayanad")
    db.add(video); db.commit()
    return dict(owner=owner, reel_tag=reel_tag, reel_loc=reel_loc, reel_audio=reel_audio, carousel=carousel, video=video)


@pytest.mark.parametrize("q,tab,expect", [
    ("#kerala", "reels", "reel_tag"), ("kerala", "reels", "reel_tag"),          # reel hashtags (with / without #)
    ("varkala", "reels", "reel_loc"), ("malayalam", "reels", "reel_loc"),       # location / language
    ("monsoon", "reels", "reel_audio"), ("dj kiran", "reels", "reel_audio"),    # sound title / artist
    ("ghat", "reels", "reel_audio"),                                            # title
    ("munnar", "posts", "carousel"), ("#tea", "posts", "carousel"),             # post location / hashtag
    ("estate", "videos", "video"), ("#estate", "videos", "video"),              # video tags
    ("travel", "videos", "video"), ("wayanad", "videos", "video"),              # category / location
    ("long walk", "videos", "video"),                                           # description
])
def test_search_matches_hashtags_and_metadata(client, meta_world, q, tab, expect):
    body = _search(client, q=q, tab=tab)
    ref = {"posts": "id", "reels": "reel_uid", "videos": "video_uid"}[tab]      # reels and long videos: UID only
    assert [i[ref] for i in body[tab]["items"]] == [getattr(meta_world[expect], ref.replace("reel_", "video_"))], body[tab]
    assert body["counts"][tab] == 1


def test_account_search_matches_business_category(client, meta_world):
    body = _search(client, q="photographer", tab="accounts")
    assert [a["username"] for a in body["accounts"]["items"]] == ["ravi.lens"]


def test_result_metadata_and_media_urls(client, meta_world):
    body = _search(client, q="ravi", tab="all")
    reels = {r["reel_uid"]: r for r in body["reels"]["items"]}
    r = reels[meta_world["reel_audio"].video_uid]
    assert r["content_type"] == "reel" and r["video_url"] and r["title"] == "Ghat road"
    assert r["audio"] == {"id": meta_world["reel_audio"].audio_id, "title": "Monsoon Drive", "artist": "DJ Kiran"}
    assert reels[meta_world["reel_tag"].video_uid]["hashtags"] == ["kerala", "travel"]
    assert reels[meta_world["reel_loc"].video_uid]["location_name"] == "Varkala Cliff"

    post = body["posts"]["items"][0]
    assert post["content_type"] == "post" and post["media_count"] == 2
    assert [(m["url"], m["type"]) for m in post["media"]] == [("/static/posts/c1.jpg", "image"), ("/static/posts/c2.mp4", "video")]
    assert post["hashtags"] == ["tea"] and post["location_name"] == "Munnar Hills"

    video = body["videos"]["items"][0]
    assert video["content_type"] == "video" and video["video_url"] == "/static/videos/tour.mp4"
    assert video["tags"] == ["estate"] and video["category"] == "Travel" and video["location_name"] == "Wayanad"


def test_single_media_post_gets_one_media_item(client, world):
    post = next(p for p in _search(client, q="neon render", tab="posts")["posts"]["items"])
    assert post["media"] == [{"url": "/static/posts/p.jpg", "type": "image", "thumbnail_url": None, "position": 0}]


def test_pagination_fields(client, world):
    first = _search(client, q="neon", tab="reels", limit=2, page=1)["reels"]
    assert first["total"] == 3 and first["total_pages"] == 2 and first["next_page"] == 2 and first["has_more"] is True
    last = _search(client, q="neon", tab="reels", limit=2, page=2)["reels"]
    assert last["page"] == 2 and last["next_page"] is None and len(last["items"]) == 1
    ids = {i["reel_uid"] for i in first["items"]} | {i["reel_uid"] for i in last["items"]}
    assert len(ids) == 3                                   # no overlap between pages
    empty = _search(client, q="zzzz-no-match", tab="reels")["reels"]
    assert empty == {"total": 0, "has_more": False, "page": 1, "total_pages": 0, "next_page": None, "items": []}


@pytest.mark.parametrize("tab", ["all", "accounts", "videos", "posts", "reels"])
@pytest.mark.parametrize("sort", ["top", "most_viewed", "most_liked", "latest"])
@pytest.mark.parametrize("upload_time", ["all_time", "today", "week", "month", "year"])
def test_every_filter_combination_works(client, world, tab, sort, upload_time):
    body = _search(client, q="neon", tab=tab, sort=sort, upload_time=upload_time)
    sections = ["accounts", "videos", "posts", "reels"] if tab == "all" else [tab]
    for name in ["accounts", "videos", "posts", "reels"]:
        assert (body[name] is not None) == (name in sections)
    for name in sections:
        assert body[name]["total"] == body["counts"][name]


def test_filters_endpoint(client):
    r = client.get("/api/explore/filters")
    assert r.status_code == 200
    body = r.json()
    assert [o["label"] for o in body["sort"]] == ["Top", "Most Viewed", "Most Liked", "Latest"]
    assert [o["label"] for o in body["upload_time"]] == ["All Time", "Today", "Week", "Month", "Year"]
    assert [o["value"] for o in body["tabs"]] == ["all", "accounts", "videos", "posts", "reels"]


# ------------------------------------------------------------------ videos alongside posts and reels (tab=all)

def _content(body):
    return [(i["content_type"], _ref(i)) for i in body["content"]["items"]]


def test_all_tab_mixes_videos_with_posts_and_reels(client, world):
    client.login(world["viewer"])
    body = _search(client, q="neon", sort="latest")
    w = world
    assert _content(body) == [("reel", w["r_today"].video_uid), ("post", w["p_hashtag"].id), ("reel", w["r_week_liked"].video_uid),
                              ("video", w["v_views"].video_uid), ("post", w["p_liked"].id), ("reel", w["r_old_popular"].video_uid),
                              ("video", w["v_likes"].video_uid)]
    assert body["content"]["total"] == 7 == body["counts"]["videos"] + body["counts"]["posts"] + body["counts"]["reels"]
    video = next(i for i in body["content"]["items"] if i["content_type"] == "video")
    assert video["video_uid"] == w["v_views"].video_uid and video["title"] == "Neon motion breakdown"
    # the per-type sections are unchanged
    assert body["videos"]["total"] == 2 and body["posts"]["total"] == 2 and body["reels"]["total"] == 3


def test_all_tab_content_sort_and_pagination(client, world):
    client.login(world["viewer"])
    w = world
    liked = _content(_search(client, q="neon", sort="most_liked"))
    assert liked[:3] == [("reel", w["r_week_liked"].video_uid), ("post", w["p_liked"].id), ("video", w["v_likes"].video_uid)]
    pages = [_search(client, q="neon", sort="latest", limit=3, page=p)["content"] for p in (1, 2, 3)]
    assert [len(p["items"]) for p in pages] == [3, 3, 1] and pages[0]["has_more"] and not pages[2]["has_more"]
    flat = [(i["content_type"], _ref(i)) for p in pages for i in p["items"]]
    assert flat == _content(_search(client, q="neon", sort="latest"))      # no gaps, no repeats
    viewed = _search(client, q="neon", sort="most_viewed")
    assert _content(viewed)[0] == ("reel", w["r_old_popular"].video_uid) and "content" in viewed["sort_basis"]


def test_all_tab_content_respects_visibility(client, world, db):
    w = world
    client.login(w["viewer"])
    ids = _content(_search(client, q="neon"))
    assert ("video", w["v_private"].video_uid) not in ids and ("video", w["v_processing"].video_uid) not in ids
    client.login(w["maya"])                                                # owner sees her own private video
    assert ("video", w["v_private"].video_uid) in _content(_search(client, q="neon"))
    client.login(None)                                                     # logged out: public + published only
    assert ("video", w["v_views"].video_uid) in _content(_search(client, q="neon"))
    db.add(models.UserBlock(blocker_id=w["kaito"].id, blocked_id=w["viewer"].id)); db.commit()
    client.login(w["viewer"])                                              # blocked by kaito: none of his content
    assert all(i["user"]["id"] != w["kaito"].id for i in _search(client, q="neon")["content"]["items"])
    w["maya"].is_private = True; db.commit()                              # private account, viewer not a follower
    assert all(i["user"]["id"] != w["maya"].id for i in _search(client, q="neon")["content"]["items"])
    assert _search(client, q="neon", tab="videos").get("content") is None   # only on tab=all


def test_uploaded_long_video_shows_in_explore(client, db, make_user, tmp_path, monkeypatch):
    """End to end through the real upload endpoints (async path, then the worker)."""
    from test_media_async_processing import ASYNC, _clip
    from app.services import media_jobs, media_service, video_quality_service as vqs
    from sqlalchemy.orm import sessionmaker
    root = tmp_path / "static"; root.mkdir()
    for mod in (media_service, vqs):
        monkeypatch.setattr(mod, "STATIC_ROOT", root)
    monkeypatch.setattr(media_service, "PUBLIC_BASE_URL", "")
    monkeypatch.setenv("MEDIA_PREGENERATE_QUALITIES", "0")
    clip = _clip(tmp_path / "l.mp4", 320, 180)
    owner, viewer = make_user("lv_owner"), make_user("lv_viewer")
    client.login(owner)
    up = client.post("/api/videos", headers=ASYNC, data={"title": "Harbor timelapse"},
                     files={"file": ("v.mp4", clip, "video/mp4")})
    hidden = client.post("/api/videos", headers=ASYNC, data={"title": "Harbor private", "visibility": "private"},
                         files={"file": ("v.mp4", clip, "video/mp4")})
    client.login(viewer)
    assert _search(client, q="harbor")["counts"]["videos"] == 0            # still processing: hidden
    media_jobs.run_pending(sessionmaker(bind=db.get_bind())); db.expire_all()
    body = _search(client, q="harbor")
    # long videos are identified by video_uid only (no numeric id anywhere)
    assert all("id" not in i for i in body["videos"]["items"])
    assert [i["video_uid"] for i in body["videos"]["items"]] == [up.json()["content_uid"]]
    assert [(i["content_type"], i["video_uid"]) for i in body["content"]["items"]] == [("video", up.json()["content_uid"])]
    assert hidden.json()["content_uid"] not in [i.get("video_uid") for i in body["content"]["items"]]

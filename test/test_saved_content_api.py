"""GET /api/saved — posts, reels and long videos with filtering + pagination."""

from datetime import datetime, timedelta, timezone

import pytest

from app import models


@pytest.fixture()
def world(db, make_user, make_post, make_reel):
    me, creator = make_user("me"), make_user("creator")
    creator.avatar_url = "/static/avatars/c.jpg"
    post = make_post(creator, caption="a post", media_url="/static/posts/p.jpg")
    reel = make_reel(creator, video_url="/static/reels/r.mp4", thumbnail_url="/static/thumbnails/r.jpg",
                     caption="a reel", duration_seconds=12.5, video_uid="reel-uid-1")
    video = models.Video(user_id=creator.id, video_uid="vid-uid-1", title="a video",
                         video_url="/static/videos/v.mp4", thumbnail_url="/static/thumbnails/v.jpg",
                         duration_seconds=300, width=1920, height=1080, file_size=1)
    db.add(video)
    db.commit()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    db.add_all([
        models.SavedItem(user_id=me.id, target_type=models.SavedItemType.post, target_id=post.id,
                         created_at=base),
        models.SavedItem(user_id=me.id, target_type=models.SavedItemType.reel, target_id=reel.id,
                         created_at=base + timedelta(minutes=1)),
        models.VideoSavedItem(user_id=me.id, video_id=video.id, created_at=base + timedelta(minutes=2)),
    ])
    db.commit()
    return dict(me=me, creator=creator, post=post, reel=reel, video=video)


def test_all_mixes_posts_reels_videos_newest_first(client, world):
    client.login(world["me"])
    r = client.get("/api/saved")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 3 and body["category"] == "all" and body["has_more"] is False
    assert [i["type"] for i in body["items"]] == ["video", "reel", "post"]

    video, reel, post = body["items"]
    assert video["video"]["video_uid"] == "vid-uid-1"
    assert video["video"]["user"]["username"] == "creator"
    assert video["preview"] == {
        **video["preview"], "content_type": "video", "uid": "vid-uid-1", "title": "a video",
        "media_url": "/static/videos/v.mp4", "thumbnail_url": "/static/thumbnails/v.jpg",
        "media_type": "video", "duration_seconds": 300.0, "width": 1920, "height": 1080,
    }
    assert video["preview"]["creator"] == {
        "id": world["creator"].id, "username": "creator", "full_name": None,
        "avatar_url": "/static/avatars/c.jpg", "is_following": False,
    }
    assert reel["preview"]["thumbnail_url"] == "/static/thumbnails/r.jpg"
    assert reel["preview"]["media_url"] == "/static/reels/r.mp4"
    assert reel["preview"]["uid"] == "reel-uid-1" and reel["reel"]["video_uid"] == "reel-uid-1"
    assert "id" not in reel["preview"] and "id" not in reel["reel"]
    assert post["preview"]["media_url"] == post["preview"]["thumbnail_url"] == "/static/posts/p.jpg"
    assert post["preview"]["media_type"] == "image" and post["post"]["id"] == world["post"].id


@pytest.mark.parametrize("category,expected", [
    ("posts", ["post"]), ("post", ["post"]), ("reels", ["reel"]),
    ("videos", ["video"]), ("video", ["video"]), ("audio", []),
])
def test_category_filter(client, world, category, expected):
    client.login(world["me"])
    body = client.get(f"/api/saved?category={category}").json()
    assert [i["type"] for i in body["items"]] == expected
    assert body["total"] == len(expected)


def test_pagination_across_both_tables(client, world):
    client.login(world["me"])
    p1 = client.get("/api/saved?limit=2&offset=0").json()
    p2 = client.get("/api/saved?limit=2&offset=2").json()
    assert [i["type"] for i in p1["items"]] == ["video", "reel"] and p1["has_more"] is True
    assert [i["type"] for i in p2["items"]] == ["post"] and p2["has_more"] is False
    assert p1["total"] == p2["total"] == 3
    assert client.get("/api/saved?category=bogus").status_code == 400
    assert client.get("/api/saved?limit=0").status_code == 400


def test_video_that_went_private_drops_out(client, db, world):
    world["video"].visibility = "private"
    db.commit()
    client.login(world["me"])
    body = client.get("/api/saved?category=videos").json()
    assert body["total"] == 0 and body["items"] == []


def test_save_and_unsave_video_through_saved_api_uses_video_saved_items(client, db, make_user, world):
    other = make_user("other")
    client.login(other)
    vid, uid = world["video"].id, world["video"].video_uid
    # long videos are saved by UID; a numeric target_id is refused (nothing saved)
    r = client.post("/api/saved", json={"target_type": "video", "target_id": vid})
    assert r.status_code == 422 and "UID" in r.json()["message"]
    assert db.query(models.VideoSavedItem).filter_by(user_id=other.id).count() == 0
    assert client.post("/api/saved", json={"target_type": "video", "target_uid": uid}).status_code == 201
    assert db.query(models.VideoSavedItem).filter_by(user_id=other.id, video_id=vid).count() == 1
    assert db.query(models.SavedItem).filter_by(user_id=other.id).count() == 0
    assert client.get("/api/saved?category=videos").json()["total"] == 1
    # same row the legacy endpoint reads
    assert client.get("/api/videos/saved").json()["items"][0]["user"]["username"] == "creator"
    assert client.delete(f"/api/saved?target_type=video&target_id={vid}").status_code == 422
    assert client.get("/api/saved?category=videos").json()["total"] == 1
    assert client.delete(f"/api/saved?target_type=video&target_uid={uid}").status_code == 200
    assert client.get("/api/saved?category=videos").json()["total"] == 0
    assert client.post("/api/saved", json={"target_type": "video", "target_uid": "no-such-video"}).status_code == 404
    item = None
    assert client.post("/api/saved", json={"target_type": "video", "target_uid": uid}).status_code == 201
    item = client.get("/api/saved?category=videos").json()["items"][0]
    assert item["preview"]["uid"] == uid and "id" not in item["preview"] and "id" not in item["video"]


# ==========================================================================
# CLAUDE.md "ID and Save Rules": reels / videos by UID, posts by numeric id.
# ==========================================================================

# Far-apart numeric ids, so one that leaks into a response can't be confused
# with any other number in it.
REEL_ID, VIDEO_ID, POST_ID = 777001, 888001, 555001
UNKNOWN = "00000000-0000-4000-8000-000000000000"


@pytest.fixture()
def items(db, make_user, make_post, make_reel):
    me, creator, friend = make_user("me2"), make_user("maker"), make_user("friend2")
    post = make_post(creator, id=POST_ID, caption="p")
    reel = make_reel(creator, id=REEL_ID, video_uid="11111111-aaaa-4aaa-8aaa-111111111111", caption="r",
                     upload_status="PUBLISHED")
    video = models.Video(id=VIDEO_ID, user_id=creator.id, video_uid="22222222-bbbb-4bbb-8bbb-222222222222",
                         title="v", video_url="/static/videos/v.mp4", duration_seconds=30, file_size=1)
    db.add(video)
    db.commit()
    return dict(me=me, creator=creator, friend=friend, post=post, reel=reel, video=video,
                ids={"post": post.id, "reel": reel.video_uid, "video": video.video_uid})


def _no_numeric_ids(response):
    assert str(REEL_ID) not in response.text and str(VIDEO_ID) not in response.text, response.text
    return response


KINDS = ["post", "reel", "video"]


@pytest.mark.parametrize("kind", KINDS)
def test_like_comment_send_save_work_for_every_type(client, items, kind):
    ref = {"target_type": kind, "target_id": items["ids"][kind]}
    client.login(items["me"])

    liked = _no_numeric_ids(client.post("/api/likes", json=ref))
    assert liked.status_code == 201, liked.text
    assert liked.json()["likes_count"] == 1
    assert (liked.json()["like"]["target_type"], liked.json()["like"]["target_id"]) == (kind, ref["target_id"])
    assert client.post("/api/likes", json=ref).json()["likes_count"] == 1      # twice = one like

    base = f"/api/comments/{kind}/{ref['target_id']}" if kind == "post" else f"/api/comments/{kind}/uid/{ref['target_id']}"
    comment = _no_numeric_ids(client.post(base, json={"content": "nice"}))
    assert comment.status_code == 201, comment.text
    assert _no_numeric_ids(client.get(base)).json()["total"] == 1

    sent = _no_numeric_ids(client.post("/api/share/internal", json={**ref, "recipient_ids": [items["friend"].id]}))
    assert sent.status_code == 201, sent.text
    share = sent.json()["shares"][0]
    assert share.get("content_id" if kind == "post" else "content_uid") == ref["target_id"]
    assert ("content_uid" if kind == "post" else "content_id") not in share

    # ... and from inside the chat thread
    thread = sent.json()["messages"][0]["conversation_id"]
    message = _no_numeric_ids(client.post(f"/api/chat/conversations/{thread}/messages", json=ref))
    assert message.status_code == 201, message.text
    card = message.json()[f"shared_{kind}"]
    assert card["is_available"] is True
    assert card["post_id" if kind == "post" else f"{kind}_uid"] == ref["target_id"]
    thread_items = _no_numeric_ids(client.get(f"/api/chat/conversations/{thread}/messages")).json()["items"]
    assert len([m for m in thread_items if m[f"shared_{kind}"]]) == 2      # (a new chat also gets an intro message)

    assert _no_numeric_ids(client.post("/api/saved", json=ref)).status_code == 201
    saved = _no_numeric_ids(client.get("/api/saved")).json()
    assert [(i["target_type"], i["target_id"]) for i in saved["items"]] == [(kind, ref["target_id"])]

    assert client.delete("/api/likes", params=ref).status_code == 200
    assert client.delete("/api/likes", params=ref).status_code == 200
    assert client.post("/api/likes", json=ref).json()["likes_count"] == 1      # was 0 after the unlike
    assert client.delete("/api/saved", params=ref).status_code == 200
    assert client.get("/api/saved").json()["total"] == 0


def _calls(client, items, kind, ref):
    """Every CTA for `ref`, by body / query and by path."""
    collection = client.post("/api/saved/collections", json={"name": "c"}).json()["id"]
    thread = client.post("/api/share/internal", json={
        "target_type": "post", "target_id": items["post"].id, "recipient_ids": [items["friend"].id],
    }).json()["messages"][0]["conversation_id"]
    body = {"target_type": kind, "target_id": ref}
    calls = {
        "like": client.post("/api/likes", json=body),
        "unlike": client.delete("/api/likes", params=body),
        "save": client.post("/api/saved", json=body),
        "unsave": client.delete("/api/saved", params=body),
        "collection add": client.post(f"/api/saved/collections/{collection}/items", json=body),
        "collection remove": client.delete(f"/api/saved/collections/{collection}/items", params=body),
        "share": client.post("/api/share/internal", json={**body, "recipient_ids": [items["friend"].id]}),
        "chat": client.post(f"/api/chat/conversations/{thread}/messages", json=body),
        "not interested": client.post("/api/not-interested", json=body),
    }
    if kind == "post":
        paths = {"like": ("GET", "likes"), "save": ("POST", "save"), "comment": ("POST", "comments")}
        base = f"/api/posts/{ref}"
    else:
        paths = {"like": ("POST", "like"), "unlike": ("DELETE", "like"), "likes": ("GET", "likes"),
                 "save": ("POST", "save"), "unsave": ("DELETE", "save"),
                 "comment": ("POST", "comments"), "comments": ("GET", "comments"),
                 "edit comment": ("PATCH", "comments/1"), "reply": ("POST", "comments/1/reply"),
                 "replies": ("GET", "comments/1/replies"), "delete comment": ("DELETE", "comments/1")}
        base = f"/api/{kind}s/uid/{ref}"
        calls["path link"] = client.get(f"/api/share/{kind}s/uid/{ref}/link")
        calls["global comments"] = client.get(f"/api/comments/{kind}/uid/{ref}")
    for name, (method, tail) in paths.items():
        payload = {"json": {"content": "x"}} if "comment" in tail and method in ("POST", "PATCH") else {}
        calls[f"path {name}"] = client.request(method, f"{base}/{tail}", **payload)
    return calls


@pytest.mark.parametrize("kind,bad", [
    ("reel", REEL_ID), ("reel", str(REEL_ID)), ("video", VIDEO_ID), ("video", str(VIDEO_ID)),
    ("reel", "bad uid!"), ("video", "x" * 37), ("post", "11111111-aaaa-4aaa-8aaa-111111111111"), ("post", "abc"),
])
def test_wrong_or_malformed_id_is_422_everywhere(client, items, kind, bad):
    client.login(items["me"])
    calls = _calls(client, items, kind, bad)
    assert {name: r.status_code for name, r in calls.items() if r.status_code != 422} == {}
    assert client.get("/api/saved").json()["total"] == 0


@pytest.mark.parametrize("kind,unknown", [("reel", UNKNOWN), ("video", UNKNOWN), ("post", 999999)])
def test_well_formed_but_unknown_id_is_404_everywhere(client, items, kind, unknown):
    client.login(items["me"])
    calls = _calls(client, items, kind, unknown)
    assert {name: r.status_code for name, r in calls.items() if r.status_code != 404} == {}


def test_missing_target_is_422_and_uid_of_the_other_type_is_404(client, items):
    client.login(items["me"])
    for url in ("/api/likes", "/api/saved", "/api/not-interested"):
        r = client.post(url, json={"target_type": "reel"})
        assert (r.status_code, r.json()["message"]) == (422, "target_id is required")
        assert client.post(url, json={"target_id": 5}).status_code == 422
        swapped = client.post(url, json={"target_type": "reel", "target_id": items["ids"]["video"]})
        assert swapped.status_code == 404
        two = client.post(url, json={"target_type": "reel", "target_id": "a", "content_uid": "b"})
        assert two.status_code == 422


def test_old_field_names_still_work_but_not_with_a_numeric_reel_id(client, items):
    """Until the app is updated (approved 29 Dec)."""
    client.login(items["me"])
    reel, video, friend = items["ids"]["reel"], items["ids"]["video"], items["friend"].id
    ok = [
        client.post("/api/saved", json={"target_type": "video", "target_uid": video}),
        client.post("/api/share/internal", json={"content_type": "reel", "content_uid": reel, "recipient_ids": [friend]}),
        client.post("/api/share/internal", json={"content_type": "post", "content_id": POST_ID, "recipient_ids": [friend]}),
        client.post("/api/watch/start", json={"reel_uid": reel}),
        client.post("/api/not-interested", json={"content_type": "reel", "content_id": reel}),
    ]
    assert [r.status_code for r in ok] == [201] * 5, [r.text for r in ok]
    thread = ok[1].json()["messages"][0]["conversation_id"]
    url = f"/api/chat/conversations/{thread}/messages"
    assert client.post(url, json={"shared_post_id": POST_ID}).status_code == 201
    assert client.post(url, json={"shared_reel_id": reel}).status_code == 201
    refused = [
        client.post(url, json={"shared_reel_id": REEL_ID}),
        client.post("/api/share/internal", json={"content_type": "reel", "content_id": REEL_ID, "recipient_ids": [friend]}),
        client.post("/api/watch/start", json={"reel_id": REEL_ID}),
        client.post("/api/not-interested", json={"content_type": "video", "content_id": VIDEO_ID}),
    ]
    assert [r.status_code for r in refused] == [422] * 4


# ---- Save behavior ----

def _collection(client, name="Trip"):
    return client.post("/api/saved/collections", json={"name": name}).json()["id"]


def _add(client, collection, kind, ref):
    return client.post(f"/api/saved/collections/{collection}/items", json={"target_type": kind, "target_id": ref})


def test_one_collection_holds_reel_video_and_post_without_duplicates(client, db, items):
    client.login(items["me"])
    c = _collection(client)
    for kind in KINDS * 2:                                   # everything added twice
        r = _add(client, c, kind, items["ids"][kind])
        assert r.status_code == 200, r.text
    body = _no_numeric_ids(client.get(f"/api/saved/collections/{c}")).json()
    assert body["total"] == 3
    assert {(i["target_type"], i["target_id"]) for i in body["items"]} == set(items["ids"].items())
    by_type = {i["type"]: i for i in body["items"]}
    assert by_type["reel"]["reel"]["video_uid"] == by_type["reel"]["preview"]["uid"] == items["ids"]["reel"]
    assert by_type["video"]["video"]["video_uid"] == by_type["video"]["preview"]["uid"] == items["ids"]["video"]
    assert by_type["post"]["post"]["id"] == by_type["post"]["preview"]["id"] == POST_ID
    assert db.query(models.SavedCollectionItem).count() == 3
    # adding to a collection also saves: each once in "All Saved"
    everything = _no_numeric_ids(client.get("/api/saved")).json()
    assert everything["total"] == 3 and sorted(i["type"] for i in everything["items"]) == sorted(KINDS)
    # paging
    p1 = client.get(f"/api/saved/collections/{c}?limit=2").json()
    p2 = client.get(f"/api/saved/collections/{c}?limit=2&offset=2").json()
    assert (len(p1["items"]), p1["has_more"], len(p2["items"]), p2["has_more"]) == (2, True, 1, False)


@pytest.mark.parametrize("kind", KINDS)
def test_same_item_in_two_collections_and_removal(client, db, items, kind):
    client.login(items["me"])
    ref = {"target_type": kind, "target_id": items["ids"][kind]}
    a, b = _collection(client, "A"), _collection(client, "B")
    for c in (a, b):
        assert _add(client, c, kind, ref["target_id"]).status_code == 200
    counts = {c["id"]: c["items_count"] for c in client.get("/api/saved/collections").json()["items"]}
    assert counts == {a: 1, b: 1}

    # out of A only
    for _ in range(2):
        assert client.delete(f"/api/saved/collections/{a}/items", params=ref).status_code == 200
    assert client.get(f"/api/saved/collections/{a}").json()["total"] == 0
    assert client.get(f"/api/saved/collections/{b}").json()["total"] == 1
    assert client.get("/api/saved").json()["total"] == 1

    # unsave: out of everything; the original stays
    assert client.delete("/api/saved", params=ref).status_code == 200
    assert client.get(f"/api/saved/collections/{b}").json()["total"] == client.get("/api/saved").json()["total"] == 0
    model = {"post": models.Post, "reel": models.Reel, "video": models.Video}[kind]
    assert db.query(model).count() == 1


def test_only_the_owner_can_use_a_collection(client, items):
    client.login(items["me"])
    c = _collection(client)
    assert _add(client, c, "reel", items["ids"]["reel"]).status_code == 200
    client.login(items["friend"])
    ref = {"target_type": "reel", "target_id": items["ids"]["reel"]}
    assert client.get(f"/api/saved/collections/{c}").status_code == 403
    assert _add(client, c, "video", items["ids"]["video"]).status_code == 403
    assert client.delete(f"/api/saved/collections/{c}/items", params=ref).status_code == 403
    assert client.delete(f"/api/saved/collections/{c}").status_code == 403
    assert client.get("/api/saved").json()["total"] == 0        # nothing was saved on the way
    client.login(items["me"])
    assert client.get(f"/api/saved/collections/{c}").json()["total"] == 1
    assert client.get("/api/saved/collections/999999").status_code == 404
    assert client.get("/api/saved/collections/abc").status_code == 422


def test_all_saved_is_the_default_collection(client, items):
    client.login(items["me"])
    assert client.get("/api/saved/collections").json()["all_saved"] == {
        "name": "All Saved", "is_default": True, "items_count": 0, "items_url": "/api/saved"}
    c = _collection(client)
    client.post("/api/saved", json={"target_type": "post", "target_id": POST_ID})      # no collection chosen
    _add(client, c, "video", items["ids"]["video"])
    body = client.get("/api/saved/collections").json()
    assert body["all_saved"]["items_count"] == 2
    assert [x["items_count"] for x in body["items"]] == [1]


@pytest.mark.parametrize("kind", KINDS)
def test_deleted_original_leaves_every_saved_list(client, db, items, kind):
    client.login(items["me"])
    c = _collection(client)
    for k in KINDS:
        _add(client, c, k, items["ids"][k])
    client.login(items["creator"])
    url = f"/api/posts/{POST_ID}" if kind == "post" else f"/api/{kind}s/uid/{items['ids'][kind]}"
    assert client.delete(url).status_code == 200
    client.login(items["me"])
    for body in (client.get("/api/saved").json(), client.get(f"/api/saved/collections/{c}").json()):
        assert body["total"] == 2 and kind not in [i["type"] for i in body["items"]]
    counts = client.get("/api/saved/collections").json()
    assert (counts["all_saved"]["items_count"], counts["items"][0]["items_count"]) == (2, 2)


def test_a_row_left_behind_by_an_old_delete_is_not_listed_or_counted(client, db, items):
    client.login(items["me"])
    db.add_all([models.SavedItem(user_id=items["me"].id, target_type=t, target_id=424242)
                for t in (models.SavedItemType.post, models.SavedItemType.reel, models.SavedItemType.audio)])
    db.commit()
    assert client.get("/api/saved").json()["total"] == 0
    assert client.get("/api/saved/collections").json()["all_saved"]["items_count"] == 0


@pytest.mark.parametrize("kind,expected", [("post", 403), ("reel", 403), ("video", 404)])
def test_cannot_save_what_you_cannot_open(client, db, items, kind, expected):
    """Saving a private account's item by its id used to show it in the saved list."""
    items["creator"].is_private = True
    db.commit()
    client.login(items["me"])
    ref = {"target_type": kind, "target_id": items["ids"][kind]}
    assert client.post("/api/saved", json=ref).status_code == expected
    assert _add(client, _collection(client), kind, ref["target_id"]).status_code == expected
    path = f"/api/posts/{POST_ID}/save" if kind == "post" else f"/api/{kind}s/uid/{ref['target_id']}/save"
    assert client.post(path).status_code == expected
    assert client.get("/api/saved").json()["total"] == 0


# ---- Share links, reel comment routes, other responses ----

def test_video_share_link_matches_the_reel_one(client, items):
    client.login(items["me"])
    for kind, prefix in (("reel", "r"), ("video", "v")):
        uid = items["ids"][kind]
        r = client.get(f"/api/share/{kind}s/uid/{uid}/link")
        assert r.status_code == 200
        assert set(r.json()) == {f"{kind}_uid", "url"} and r.json()[f"{kind}_uid"] == uid
        assert r.json()["url"].endswith(f"/{prefix}/{uid}")
        assert client.get(f"/{prefix}/{uid}").status_code == 200


@pytest.mark.parametrize("kind", ["reel", "video"])
def test_reel_and_video_have_the_same_comment_routes(client, items, kind):
    client.login(items["me"])
    base = f"/api/{kind}s/uid/{items['ids'][kind]}/comments"
    cid = _no_numeric_ids(client.post(base, json={"content": "first"})).json()["id"]
    edited = _no_numeric_ids(client.patch(f"{base}/{cid}", json={"content": "edited"}))
    assert edited.status_code == 200 and edited.json()["content"] == "edited"
    assert edited.json()[f"{kind}_uid"] == items["ids"][kind]
    reply = _no_numeric_ids(client.post(f"{base}/{cid}/reply", json={"content": "re"}))
    assert reply.status_code == 201 and reply.json()["parent_id"] == cid
    assert [c["content"] for c in _no_numeric_ids(client.get(f"{base}/{cid}/replies")).json()["items"]] == ["re"]
    client.login(items["friend"])
    assert client.patch(f"{base}/{cid}", json={"content": "x"}).status_code == 403


def test_reel_comment_routes_check_the_comment_is_on_that_reel(client, items, make_reel):
    client.login(items["me"])
    cid = client.post(f"/api/reels/uid/{items['ids']['reel']}/comments", json={"content": "a"}).json()["id"]
    other = f"/api/reels/uid/{make_reel(items['creator']).video_uid}/comments/{cid}"
    assert client.patch(other, json={"content": "b"}).status_code == 404
    assert client.post(f"{other}/reply", json={"content": "b"}).status_code == 404
    assert client.get(f"{other}/replies").status_code == 404


@pytest.mark.parametrize("kind", KINDS)
def test_lists_and_logs_name_the_item_by_its_public_id(client, db, items, kind):
    me, ref = items["me"], items["ids"][kind]
    numeric = {"post": POST_ID, "reel": REEL_ID, "video": VIDEO_ID}[kind]
    key = "content_id" if kind == "post" else "content_uid"
    client.login(me)
    body = {"target_type": kind, "target_id": ref}

    assert _no_numeric_ids(client.post("/api/not-interested", json=body)).json()[key] == ref
    assert _no_numeric_ids(client.get("/api/not-interested")).json()["items"][0][key] == ref
    assert client.delete(f"/api/not-interested/{kind}/{ref}").status_code == 200

    r = _no_numeric_ids(client.post(f"/api/analytics/content/{kind}/{ref}/interactions", json={"event_type": "view"}))
    assert r.status_code == 201 and r.json()[key] == ref

    db.add(models.Notification(user_id=me.id, actor_id=items["creator"].id, type=models.NotificationType.tag,
                               message="m", target_type=kind, target_id=numeric))
    db.commit()
    note = _no_numeric_ids(client.get("/api/notifications")).json()["items"][0]
    assert note["target_id" if kind == "post" else "target_uid"] == ref

    client.login(items["creator"])
    assert client.get(f"/api/analytics/content/{kind}/{ref}/interactions").json()[key] == ref
    auto = _no_numeric_ids(client.post("/api/comment-dm-automations", json=body))
    assert auto.status_code == 201 and auto.json()[key] == ref
    listed = _no_numeric_ids(client.get("/api/comment-dm-automations", params={"content_type": kind, "content_id": ref}))
    assert [a[key] for a in listed.json()["items"]] == [ref]


@pytest.mark.parametrize("kind", ["post", "reel"])
def test_report_names_the_item_by_its_public_id(client, db, items, kind):
    client.login(items["me"])
    ref = items["ids"][kind]
    made = _no_numeric_ids(client.post("/api/reports", json={"target_type": kind, "target_id": ref, "reason": "spam"}))
    assert made.status_code == 201 and made.json()["target_id"] == ref
    assert _no_numeric_ids(client.get("/api/reports/mine")).json()["items"][0]["target_id"] == ref
    assert _no_numeric_ids(client.get(f"/api/reports/{made.json()['id']}")).json()["target_id"] == ref
    assert client.post("/api/reports", json={"target_type": "reel", "target_id": REEL_ID, "reason": "spam"}).status_code == 422
    assert client.post("/api/reports", json={"target_type": "reel", "target_id": UNKNOWN, "reason": "spam"}).status_code == 404


def test_reel_responses_never_carry_the_numeric_id(client, db, items, make_reel):
    creator, uid = items["creator"], items["ids"]["reel"]
    remix = make_reel(creator, remixed_from_id=REEL_ID, video_uid="33333333-cccc-4ccc-8ccc-333333333333",
                      upload_status="PUBLISHED")
    client.login(creator)
    urls = [f"/api/reels/uid/{uid}", f"/api/reels/uid/{uid}/remix-info", f"/api/reels/uid/{uid}/qualities",
            "/api/reels/feed", f"/api/users/{creator.id}/reels", "/api/analytics/content",
            "/api/content/search?q=r&content_type=reel", "/api/explore/search?q=r"]
    urls += [f"/api/reels/uid/{uid}/{tail}" for tail in (
        "insights", "insights/engagement", "insights/reach", "insights/views", "insights/interactions",
        "insights/timeline", "insights/impact-rates", "insights/retention", "insights/sources", "audience",
        "audience/viewers", "audience/age", "audience/countries", "audience/gender")]
    for url in urls:
        r = _no_numeric_ids(client.get(url))
        assert r.status_code == 200, (url, r.text)
    for tail in ("insights", "audience", "insights/reach"):
        assert client.get(f"/api/reels/uid/{uid}/{tail}").json()["reel_uid"] == uid
    detail = client.get(f"/api/reels/uid/{remix.video_uid}").json()
    assert detail["remixed_from_uid"] == uid and detail["remix_of"]["video_uid"] == uid
    assert "id" not in detail and "remixed_from_id" not in detail


def test_collection_and_saved_lists_do_not_look_up_uids_one_by_one(client, db, items, make_reel):
    """The UID lookup itself is one query per type, whatever the page size."""
    from sqlalchemy import event
    from app.services import engagement

    ids = [("reel", make_reel(items["creator"]).id) for _ in range(15)] + [("video", VIDEO_ID), ("post", POST_ID)]
    seen = []
    listener = lambda conn, cur, statement, *a: seen.append(statement)   # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        out = engagement.public_ids(db, ids)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    assert len(seen) == 2 and len(out) == 17 and out[("post", POST_ID)] == POST_ID


def test_startup_adds_video_to_the_saved_items_type():
    """An existing saved_items table predates `video` (see schema_sync)."""
    from app.schema_sync import _REQUIRED_ENUMS
    values, nullable = _REQUIRED_ENUMS[("saved_items", "target_type")]
    assert set(values) == {t.value for t in models.SavedItemType} and nullable is False


# ---------------------------------------------------------------- collection update and details

@pytest.mark.parametrize("kind", ["reel", "video"])
def test_collection_rename_cover_and_details(client, items, kind):
    client.login(items["me"])
    c = _collection(client, "Trip")
    ref = items["ids"][kind]
    _add(client, c, kind, ref)
    r = client.patch(f"/api/saved/collections/{c}", json={"name": "  Goa 2027 "})
    assert r.status_code == 200, r.text
    assert (r.json()["id"], r.json()["name"], r.json()["items_count"], r.json()["cover_url"]) == (c, "Goa 2027", 1, None)
    assert client.patch(f"/api/saved/collections/{c}", json={"cover_url": "/static/c.jpg"}).json()["name"] == "Goa 2027"
    detail = client.get(f"/api/saved/collections/{c}").json()
    assert detail["collection"]["name"] == "Goa 2027" and detail["collection"]["cover_url"] == "/static/c.jpg"
    assert detail["collection"]["items_count"] == detail["total"] == len(detail["items"]) == 1
    assert client.patch(f"/api/saved/collections/{c}", json={"cover_url": None}).json()["cover_url"] is None
    assert [i["name"] for i in client.get("/api/saved/collections").json()["items"]] == ["Goa 2027"]


@pytest.mark.parametrize("body", [{}, {"name": ""}, {"name": "   "}, {"name": None}, {"name": "x" * 101}, {"cover_url": "x" * 501}])
def test_collection_update_rejects_bad_values(client, items, body):
    client.login(items["me"])
    c = _collection(client, "Trip")
    assert client.patch(f"/api/saved/collections/{c}", json=body).status_code == 400


def test_collection_update_is_owner_only(client, items):
    client.login(items["me"])
    c = _collection(client, "Trip")
    assert client.patch("/api/saved/collections/999999", json={"name": "a"}).status_code == 404
    client.login(items["creator"])
    assert client.patch(f"/api/saved/collections/{c}", json={"name": "stolen"}).status_code == 403
    client.login(None)
    assert client.patch(f"/api/saved/collections/{c}", json={"name": "a"}).status_code == 401

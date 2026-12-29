"""Audio & Remixes hub + Remix Camera & Share (UI screens 1 and 2).

Screen 1 (hub): GET /api/audio/{id} header (cover, ORIGINAL AUDIO label,
owner with verified badge + Follow, remixes, plays, duration, waveform,
save, share) and GET /api/audio/{id}/reels?sort=popular&include_original=true
(ORIGINAL tile first, then remixes by plays).
Screen 2 (camera): the same audio details carry remix_options (max length =
track length, speeds 0.5/1/2, filters) and remix_target; Share
publishes with POST /api/reels/uid/{uid}/audio-remix + speed /
filter / audio_start_seconds.

Real media files are used so FFmpeg duration / waveform / thumbnail run.
"""
import shutil
import sys
import uuid
from pathlib import Path

import pytest

from app import models

MEDIA = Path(__file__).parent / "sweep_media"


@pytest.fixture()
def static_dir(monkeypatch, tmp_path):
    for name, module in list(sys.modules.items()):
        if name.startswith("app") and hasattr(module, "STATIC_ROOT"):
            monkeypatch.setattr(module, "STATIC_ROOT", tmp_path)
    (tmp_path / "reels").mkdir()
    return tmp_path


@pytest.fixture()
def original(static_dir, make_user, make_reel):
    """priya.ux's reel with a real 1.5s video (its sound becomes the original audio)."""
    owner = make_user("priya_ux")
    name = f"{uuid.uuid4().hex}.mp4"
    shutil.copy(MEDIA / "clip_with_audio.mp4", static_dir / "reels" / name)
    reel = make_reel(owner, video_url=f"/static/reels/{name}", video_uid=str(uuid.uuid4()),
                     caption="120Hz OLED Pulse", thumbnail_url="/static/thumbnails/pulse.jpg",
                     duration_seconds=1.5)
    return reel


def _clip():
    return {"file": ("remix.mp4", (MEDIA / "clip.mp4").read_bytes(), "video/mp4")}


def _remix(client, reel, **form):
    form.setdefault("title", "Test title")   # titles are mandatory on new reels
    return client.post(f"/api/reels/uid/{reel.video_uid}/audio-remix", files=_clip(),
                       data={k: str(v) for k, v in form.items()})


def _view(db, reel, viewer, n=1):
    for i in range(n):
        db.add(models.ReelInsightEvent(reel_id=reel.id, viewer_id=viewer.id, event_type="view",
                                       audience_type="follower", client_event_id=uuid.uuid4().hex))
    db.commit()


# ------------------------------------------------------------------ publish (screen 2 Share)

def test_publish_remix_with_camera_settings(client, make_user, original, db):
    fan = make_user("arjun_tech")
    client.login(fan)
    r = _remix(client, original, speed="0.5", filter="neon", audio_start_seconds="0.2",
               caption="my take")
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["remix_speed"], body["remix_filter"], body["audio_start_seconds"]) == (0.5, "neon", 0.2)
    assert "remix_layout" not in body                          # remix layouts were removed
    assert body["remixed_from_uid"] == original.video_uid and body["video_uid"] and body["thumbnail_url"]
    assert body["audio"]["id"] == db.get(models.Reel, original.id).audio_id


def test_publish_defaults(client, make_user, original):
    client.login(make_user("dev_karan"))
    body = _remix(client, original).json()
    assert (body["remix_speed"], body["remix_filter"], body["audio_start_seconds"]) == (1.0, "natural", 0.0)
    assert "remix_layout" not in body


@pytest.mark.parametrize("form,msg", [
    ({"layout": "grid"}, "layout is not supported: remix layouts were removed"),
    ({"layout": "pip"}, "layout is not supported: remix layouts were removed"),       # layouts removed
    ({"speed": "3"}, "speed must be one of"),
    ({"filter": "sepia"}, "filter must be one of"),
    ({"audio_start_seconds": "-1"}, "can't be negative"),
    ({"audio_start_seconds": "5"}, "less than the track length"),
])
def test_publish_rejects_bad_camera_settings(client, make_user, original, db, form, msg):
    client.login(make_user("bad_input"))
    before = db.query(models.Reel).count()
    r = _remix(client, original, **form)
    assert r.status_code == 400 and msg in r.json()["message"]
    assert db.query(models.Reel).count() == before   # nothing published


def test_clip_longer_than_the_rest_of_the_track_is_rejected(client, make_user, original, db, static_dir):
    client.login(make_user("too_long"))
    _remix(client, original)                               # creates the audio (1.5s track -> 2s rounded)
    audio = db.get(models.Audio, db.get(models.Reel, original.id).audio_id)
    audio.duration_seconds = 1
    db.commit()
    files_before = len(list((static_dir / "reels").iterdir()))
    r = _remix(client, original, audio_start_seconds="0.6")  # 0.4s left (+1s tolerance) < 1.5s clip
    assert r.status_code == 400 and "track allows at most" in r.json()["message"]
    assert len(list((static_dir / "reels").iterdir())) == files_before  # uploaded file removed


def test_video_uid_alias_accepts_camera_settings(client, make_user, original):
    client.login(make_user("alias_user"))
    r = client.post(f"/api/videos/uid/{original.video_uid}/audio-remix", files=_clip(),
                    data={"title": "Test title", "speed": "2", "filter": "warm"})
    assert r.status_code == 201, r.text
    assert (r.json()["remix_speed"], r.json()["remix_filter"]) == (2.0, "warm")
    bad = client.post(f"/api/videos/uid/{original.video_uid}/audio-remix", files=_clip(), data={"title": "Test title", "speed": "fast"})
    assert bad.status_code == 400 and "speed must be a number" in bad.json()["message"]


def test_remixing_disabled_still_blocks_publish(client, make_user, original, db):
    db.get(models.Reel, original.id).remixing_enabled = False
    db.commit()
    client.login(make_user("blocked_fan"))
    assert _remix(client, original).status_code == 403


# ------------------------------------------------------------------ hub header (screen 1)

def test_audio_details_for_the_hub_header(client, make_user, original, db, follow):
    owner = original.user
    db.add(models.KPPApplication(user_id=owner.id, status="approved", eligibility_snapshot={}))
    db.commit()
    fans = [make_user(f"fan{i}") for i in range(3)]
    for f in fans:
        client.login(f)
        _view(db, _remix_reel(client, original, db), f, 2)
    _view(db, original, fans[0], 5)
    viewer = make_user("viewer")
    follow(viewer, owner)
    audio_id = db.get(models.Reel, original.id).audio_id
    client.login(viewer)
    assert client.post(f"/api/audio/{audio_id}/save").status_code == 200

    d = client.get(f"/api/audio/{audio_id}").json()
    assert d["is_original"] is True and d["label"] == "Original Audio" and d["title"] == "120Hz OLED Pulse"
    assert d["owner"]["username"] == "priya_ux" and d["owner"]["is_verified"] is True
    assert d["owner"]["is_following"] is True and d["owner"]["is_followed_by"] is False
    assert d["remixes_count"] == 3 and d["reels_count"] == 4
    assert d["plays_count"] == 3 * 2 + 5                       # views of remixes + original
    assert d["duration_seconds"] == 2                          # 1.5s video, whole seconds
    assert isinstance(d["waveform"], list) and len(d["waveform"]) == 48 and max(d["waveform"]) == 1.0
    assert d["is_saved"] is True
    assert d["cover_url"] == "/static/thumbnails/pulse.jpg"
    assert d["original_reel"]["video_uid"] == original.video_uid
    assert d["can_remix"] is True and d["remix_disabled_reason"] is None
    assert d["remix_target"] == {"kind": "reel", "method": "POST", "reel_uid": original.video_uid,
                                 "endpoint": f"/api/reels/uid/{original.video_uid}/audio-remix", "audio_id": audio_id}
    opts = d["remix_options"]
    assert opts["max_duration_seconds"] == 2 and opts["speeds"] == [0.5, 1.0, 2.0]
    assert "layouts" not in opts and "default_layout" not in opts      # remix layouts were removed
    assert opts["filters"] == ["natural", "warm", "neon", "raw"]
    # waveform is cached after the first call
    assert db.get(models.AudioWaveform, audio_id) is not None


def _remix_reel(client, original, db, **form):
    body = _remix(client, original, **form).json()
    return db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one()


def test_audio_details_anonymous_and_disabled_states(client, make_user, original, db):
    client.login(make_user("seed"))
    _remix(client, original)
    audio_id = db.get(models.Reel, original.id).audio_id

    client.login(None)
    d = client.get(f"/api/audio/{audio_id}").json()
    assert (d["can_remix"], d["remix_disabled_reason"], d["is_saved"]) == (False, "login_required", False)

    db.get(models.Reel, original.id).remixing_enabled = False
    db.commit()
    client.login(make_user("other"))
    d = client.get(f"/api/audio/{audio_id}").json()
    assert (d["can_remix"], d["remix_disabled_reason"]) == (False, "remixing_disabled")
    client.login(original.user)
    assert client.get(f"/api/audio/{audio_id}").json()["can_remix"] is True   # the owner still can


def test_private_owners_original_is_not_available(client, make_user, original, db):
    client.login(make_user("seed2"))
    _remix(client, original)
    audio_id = db.get(models.Reel, original.id).audio_id
    original.user.is_private = True
    db.commit()
    client.login(make_user("stranger"))
    d = client.get(f"/api/audio/{audio_id}").json()
    assert d["original_reel"] is None and (d["can_remix"], d["remix_disabled_reason"]) == (False, "not_available")


def test_uploaded_sound_gets_duration_waveform_and_audio_target(client, make_user, static_dir):
    client.login(make_user("beatmaker"))
    r = client.post("/api/audio", data={"title": "Lo-fi loop"},
                    files={"file": ("loop.m4a", (MEDIA / "audio.m4a").read_bytes(), "audio/mp4")})
    assert r.status_code == 201, r.text
    audio_id = r.json()["id"]
    d = client.get(f"/api/audio/{audio_id}").json()
    assert d["duration_seconds"] == 2 and len(d["waveform"]) == 48
    assert d["is_original"] is False and d["label"] is None and d["original_reel"] is None
    assert d["owner"]["username"] == "beatmaker"
    assert d["can_remix"] is True
    assert d["remix_target"] == {"kind": "audio", "method": "POST", "endpoint": "/api/reels",
                                 "reel_uid": None, "audio_id": audio_id}


def test_unknown_audio_is_404(client):
    assert client.get("/api/audio/99999").status_code == 404
    assert client.get("/api/audio/99999/reels").status_code == 404


# ------------------------------------------------------------------ remix grid (screen 1)

def test_remix_grid_original_first_then_by_plays(client, make_user, original, db):
    users = [make_user(f"grid{i}") for i in range(4)]
    plays = [2, 9, 0, 5]
    remixes = []
    for u, n in zip(users, plays):
        client.login(u)
        reel = _remix_reel(client, original, db)
        _view(db, reel, u, n)
        remixes.append(reel)
    _view(db, original, users[0], 1)
    audio_id = db.get(models.Reel, original.id).audio_id

    client.login(make_user("browser"))
    body = client.get(f"/api/audio/{audio_id}/reels", params={"sort": "popular", "include_original": "true"}).json()
    assert body["total"] == 5
    ids = [i["video_uid"] for i in body["items"]]
    assert ids == [r.video_uid for r in (original, remixes[1], remixes[3], remixes[0], remixes[2])]
    first = body["items"][0]
    assert first["is_original_audio"] is True and first["plays_count"] == 1
    assert all("remix_layout" not in i for i in body["items"])
    assert [i["plays_count"] for i in body["items"][1:]] == [9, 5, 2, 0]

    # paging keeps the order: page 1 has the original + 1, page 2 continues
    p1 = client.get(f"/api/audio/{audio_id}/reels",
                    params={"sort": "popular", "include_original": "true", "limit": 2}).json()
    p2 = client.get(f"/api/audio/{audio_id}/reels",
                    params={"sort": "popular", "include_original": "true", "limit": 2, "offset": 2}).json()
    assert [i["video_uid"] for i in p1["items"] + p2["items"]] == ids[:4]

    # default call is unchanged: newest first, no original pinning
    plain = client.get(f"/api/audio/{audio_id}/reels").json()
    assert plain["total"] == 5 and plain["items"][0]["video_uid"] == remixes[-1].video_uid
    assert client.get(f"/api/audio/{audio_id}/reels", params={"sort": "views"}).status_code == 400


def test_reel_remixes_list_has_no_layout(client, make_user, original, db):
    client.login(make_user("layout_user"))
    _remix(client, original, speed="2")
    items = client.get(f"/api/reels/uid/{original.video_uid}/remixes").json()["items"]
    assert items[0]["remix_speed"] == 2.0 and "remix_layout" not in items[0]


# ------------------------------------------------------------------ defects D1 / D2 from the QA run

def test_D1_non_follower_cannot_remix_a_private_accounts_reel(client, make_user, original, db, follow):
    client.login(make_user("first_fan"))
    _remix(client, original)                                 # the audio exists
    audio_id = db.get(models.Reel, original.id).audio_id
    original.user.is_private = True
    db.commit()
    stranger, follower = make_user("stranger_kabir"), make_user("follower_ok")
    follow(follower, original.user)
    before = db.query(models.Reel).count()

    client.login(stranger)
    r = _remix(client, original)
    assert r.status_code == 403 and r.json()["message"] == "This account is private"
    alias = client.post(f"/api/videos/uid/{original.video_uid}/audio-remix", files=_clip(), data={"title": "Test title"})
    assert alias.status_code == 403
    assert client.post(f"/api/reels/uid/{original.video_uid}/audio-remix", files=_clip(), data={"title": "Test title"}).status_code == 403
    # its sound can't be reused either
    assert client.post("/api/reels", data={"title": "Test title", "audio_id": str(audio_id)}, files=_clip()).status_code == 403
    assert client.get(f"/api/reels/uid/{original.video_uid}/remixes").status_code == 403
    assert db.query(models.Reel).count() == before           # nothing published

    client.login(follower)                                   # followers still can
    assert _remix(client, original).status_code == 201
    client.login(original.user)                              # and the owner
    assert _remix(client, original).status_code == 201


def test_D1_blocked_user_cannot_remix(client, make_user, original, db):
    blocked = make_user("blocked_user")
    db.add(models.UserBlock(blocker_id=original.user_id, blocked_id=blocked.id))
    db.commit()
    client.login(blocked)
    assert _remix(client, original).status_code == 404


def test_D2_missing_token_is_401(client, original):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.auth import get_current_user

    saved = app.dependency_overrides.pop(get_current_user, None)  # use the real auth
    try:
        raw = TestClient(app)
        r = raw.post(f"/api/reels/uid/{original.video_uid}/audio-remix", files=_clip())
        assert r.status_code == 401 and r.json()["message"] == "Not authenticated"
        assert r.headers.get("www-authenticate") == "Bearer"
        assert raw.post("/api/reels", files=_clip()).status_code == 401
        assert raw.get("/api/audio/saved", headers={"Authorization": "Bearer "}).status_code == 401
        assert raw.get("/api/audio/saved", headers={"Authorization": "Bearer nope"}).status_code == 401
    finally:
        if saved is not None:
            app.dependency_overrides[get_current_user] = saved



# ------------------------------------------------------------------ remix layouts removed

@pytest.mark.parametrize("route", ["reel_uid", "videos_alias"])
def test_any_layout_is_rejected_on_every_remix_route(client, make_user, original, db, route):
    """Remix layouts (pip / top_bottom / sequence / side_by_side) were removed:
    a request that still sends one gets a clear 400 and nothing is saved."""
    client.login(make_user(f"lay_{route}"))
    url = {"reel_uid": f"/api/reels/uid/{original.video_uid}/audio-remix",
           "videos_alias": f"/api/videos/uid/{original.video_uid}/audio-remix"}[route]
    before = db.query(models.Reel).count()
    for value in ("pip", "top_bottom", "sequence", "side_by_side", " PIP "):
        r = client.post(url, files=_clip(), data={"layout": value, "title": "Test title"})
        assert r.status_code == 400, r.text
        assert r.json()["message"] == "layout is not supported: remix layouts were removed"
    assert db.query(models.Reel).count() == before          # nothing published
    ok = client.post(url, files=_clip(), data={"title": "Test title", "speed": "2", "filter": "raw"})
    assert ok.status_code == 201 and "remix_layout" not in ok.json()
    assert (ok.json()["remix_speed"], ok.json()["remix_filter"]) == (2.0, "raw")
    assert db.query(models.Reel).filter_by(video_uid=ok.json()["video_uid"]).one().remix_layout is None


def test_existing_rows_with_a_layout_are_kept_but_not_returned(client, make_user, original, db):
    """Reels saved with a layout before the removal aren't changed or hidden;
    the stored value is just no longer returned."""
    client.login(make_user("legacy_fan"))
    legacy = _remix_reel(client, original, db)
    legacy.remix_layout = "side_by_side"                     # as stored before the change
    db.commit()
    audio_id = db.get(models.Reel, original.id).audio_id
    items = client.get(f"/api/audio/{audio_id}/reels").json()["items"]
    item = next(i for i in items if i["video_uid"] == legacy.video_uid)
    assert "remix_layout" not in item
    assert db.get(models.Reel, legacy.id).remix_layout == "side_by_side"


# ------------------------------------------------------------------ caption screen fields on publish

def test_remix_publish_with_all_caption_screen_fields(client, make_user, original, db, follow):
    me, friend, collab = make_user("cap_me"), make_user("cap_friend"), make_user("cap_collab")
    follow(friend, me); follow(collab, me)
    client.login(me)
    r = _remix(client, original, caption="Pulse remix @cap_friend #oled",
               title="My OLED take", hashtags="tech, #display", tag_user_ids=str(friend.id),
               collaborator_user_ids=f"[{collab.id}]", location_name="Bengaluru", location_city="Bengaluru",
               location_country="India", location_latitude="12.97", location_longitude="77.59",
               audience="followers", comments_enabled="false", hide_like_count="true",
               remixing_enabled="false", downloads_enabled="false", language="en", ai_generated="true",
               editor_state='{"text": [{"value": "hi"}]}')
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["caption"] == "Pulse remix @cap_friend #oled" and body["title"] == "My OLED take"
    assert body["hashtags"] == ["tech", "display"]
    assert [t["id"] for t in body["tags"]] == [friend.id]
    assert [c["user"]["id"] for c in body["collaborators"]] == [collab.id]
    assert body["location_name"] == "Bengaluru" and body["location"]["name"] == "Bengaluru"
    assert body["audience"] == "followers" and body["comments_enabled"] is False
    assert body["hide_like_count"] is True and body["downloads_enabled"] is False
    assert body["language"] == "en" and body["ai_generated"] is True
    assert body["editor_state"]["text"][0]["value"] == "hi"
    assert "remix_layout" not in body

    remix = db.query(models.Reel).filter_by(video_uid=body["video_uid"]).one()
    assert remix.remixing_enabled is False
    mention = db.query(models.Notification).filter_by(user_id=friend.id, type=models.NotificationType.mention).first()
    assert mention is not None and mention.target_id == remix.id


def test_remix_caption_fields_are_optional(client, make_user, original):
    client.login(make_user("cap_plain"))
    r = _remix(client, original, caption="just a caption")
    assert r.status_code == 201
    body = r.json()
    assert body["tags"] == [] and body["collaborators"] == [] and body["location"] is None


@pytest.mark.parametrize("form,status,msg", [
    ({"title": "x" * 151}, 400, "title"),
    ({"caption": "x" * 2201}, 400, "caption"),
    ({"audience": "everyone_on_earth"}, 400, "audience"),
    ({"comments_enabled": "maybe"}, 400, "comments_enabled"),
    ({"hashtags": ",".join(f"t{i}" for i in range(31))}, 400, "hashtags"),
    ({"tag_user_ids": "abc"}, 400, "tag_user_ids"),
    ({"tag_user_ids": "999999"}, 404, ""),
    ({"collaborator_user_ids": "999999"}, 404, "User not found"),
    ({"location_latitude": "123", "location_name": "X"}, 400, "location_latitude"),
    ({"location_id": "999999"}, 404, ""),
    ({"editor_state": "{not json"}, 400, "editor_state"),
])
def test_remix_caption_validation_creates_nothing(client, make_user, original, db, static_dir, form, status, msg):
    client.login(make_user("cap_bad"))
    before = db.query(models.Reel).count()
    r = _remix(client, original, **form)
    assert r.status_code == status, r.text
    assert msg in r.text
    assert db.query(models.Reel).count() == before
    assert len(list((static_dir / "reels").iterdir())) == 1   # only the original's video


def test_remix_collaborator_self_and_blocked(client, make_user, original, db):
    me, blocker = make_user("cap_self"), make_user("cap_blocker")
    db.add(models.UserBlock(blocker_id=blocker.id, blocked_id=me.id)); db.commit()
    client.login(me)
    assert _remix(client, original, collaborator_user_ids=str(me.id)).status_code == 400
    assert _remix(client, original, collaborator_user_ids=str(blocker.id)).status_code == 404


@pytest.mark.parametrize("route", ["reel_id", "videos_alias"])
def test_caption_fields_on_other_remix_routes(client, make_user, original, route):
    client.login(make_user(f"cap_route_{route}"))
    url = {"reel_id": f"/api/reels/uid/{original.video_uid}/audio-remix",
           "videos_alias": f"/api/videos/uid/{original.video_uid}/audio-remix"}[route]
    r = client.post(url, files=_clip(), data={"caption": "c", "title": "T", "hashtags": '["a","b"]',
                                               "location_name": "Goa", "comments_enabled": "false"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["title"] == "T" and body["hashtags"] == ["a", "b"] and body["location_name"] == "Goa"
    assert body["comments_enabled"] is False
    bad = client.post(url, files=_clip(), data={"title": "x" * 200})
    assert bad.status_code == 400


def test_put_reel_edit_info_unchanged_after_refactor(client, make_user, original, db):
    client.login(make_user("cap_put"))
    remix = _remix(client, original, caption="before").json()
    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"caption": "after #new", "title": "T2",
                                                       "location": {"name": "Pune"}, "comments_enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["caption"] == "after #new" and r.json()["location_name"] == "Pune"
    assert r.json()["comments_enabled"] is False


# ------------------------------------------------------------------ editing the remix later (existing PUT APIs)

def test_put_metadata_replaces_collaborators_and_sets_location_by_id(client, make_user, original, db):
    me, c1, c2 = make_user("ed_me"), make_user("ed_c1"), make_user("ed_c2")
    client.login(me)
    remix = _remix(client, original, caption="v1", collaborator_user_ids=str(c1.id)).json()
    loc = models.Location(name="Lalbagh", city="Bengaluru", country="India")
    db.add(loc); db.commit()

    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata",
                   json={"collaborator_user_ids": [c2.id], "location_id": loc.id})
    assert r.status_code == 200, r.text
    assert [c["user"]["id"] for c in r.json()["collaborators"]] == [c2.id]
    assert r.json()["location"]["id"] == loc.id and r.json()["location_name"] == "Lalbagh"

    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"collaborator_user_ids": [], "location_id": None})
    assert r.json()["collaborators"] == [] and r.json()["location"] is None
    assert r.json()["caption"] == "v1"   # untouched fields stay


def test_put_location_with_details(client, make_user, original):
    client.login(make_user("ed_loc"))
    remix = _remix(client, original).json()
    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"location": {
        "name": "Cubbon Park", "city": "Bengaluru", "country": "India", "place_id": "gp_123",
        "latitude": 12.97, "longitude": 77.59}})
    assert r.status_code == 200, r.text
    assert r.json()["location"]["city"] == "Bengaluru" and r.json()["location"]["place_id"] == "gp_123"


@pytest.mark.parametrize("payload,status", [
    ({"collaborator_user_ids": [999999]}, 404),
    ({"location_id": 999999}, 404),
    ({"collaborator_user_ids": list(range(1, 13))}, 400),
    ({"location": {"name": "X", "latitude": 100}}, 400),
])
def test_put_metadata_validation(client, make_user, original, payload, status):
    client.login(make_user(f"ed_bad_{status}_{len(str(payload))}"))
    remix = _remix(client, original).json()
    assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json=payload).status_code == status


def test_put_self_as_collaborator_rejected(client, make_user, original):
    me = make_user("ed_self")
    client.login(me)
    remix = _remix(client, original).json()
    assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"collaborator_user_ids": [me.id]}).status_code == 400


def test_removing_collaborator_with_revenue_share_is_409(client, make_user, original, db):
    me, c1 = make_user("ed_rev"), make_user("ed_rev_c")
    client.login(me)
    remix = _remix(client, original, collaborator_user_ids=str(c1.id)).json()
    db.add(models.ReelRevenueShare(reel_id=db.query(models.Reel).filter_by(video_uid=remix["video_uid"]).one().id, user_id=c1.id, percentage=30)); db.commit()
    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"collaborator_user_ids": []})
    assert r.status_code == 409
    assert db.query(models.ReelCollaborator).filter_by(reel_id=db.query(models.Reel).filter_by(video_uid=remix["video_uid"]).one().id).count() == 1


def test_editing_caption_records_and_notifies_mentions(client, make_user, original, db, follow):
    me, friend = make_user("ed_men"), make_user("ed_men_f")
    follow(friend, me)
    client.login(me)
    remix = _remix(client, original, caption="no mentions yet").json()
    r = client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"caption": "now with @ed_men_f"})
    assert r.status_code == 200
    n = db.query(models.Notification).filter_by(user_id=friend.id, type=models.NotificationType.mention,
                                                target_id=db.query(models.Reel).filter_by(video_uid=remix["video_uid"]).one().id).count()
    assert n == 1
    client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"caption": "still @ed_men_f"})   # not notified twice
    assert db.query(models.Notification).filter_by(user_id=friend.id, type=models.NotificationType.mention,
                                                   target_id=db.query(models.Reel).filter_by(video_uid=remix["video_uid"]).one().id).count() == 1


# ------------------------------------------------------------------ mandatory titles + remix ownership

@pytest.mark.parametrize("title", [None, "", "   "])
def test_title_required_on_new_reels(client, make_user, original, static_dir, title):
    client.login(make_user(f"tt_{len(title or 'n')}_{title is None}"))
    data = {} if title is None else {"title": title}
    for url in ("/api/reels", "/api/videos/upload", f"/api/reels/uid/{original.video_uid}/audio-remix"):
        r = client.post(url, files=_clip(), data={**data, "caption": "c"})
        assert r.status_code == 400 and r.json()["message"] == "title is required", (url, r.text)
    assert len(list((static_dir / "reels").iterdir())) == 1        # nothing saved


def test_title_cant_be_cleared_but_old_untitled_reels_still_edit(client, make_user, original, db, make_reel):
    me = make_user("tt_edit")
    client.login(me)
    remix = _remix(client, original, title="First").json()
    assert remix["title"] == "First"
    assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"title": "Second"}).json()["title"] == "Second"
    for bad in ({"title": None}, {"title": "  "}):
        assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json=bad).status_code == 400
    old = make_reel(me, video_uid=str(uuid.uuid4()))                 # created before titles were required
    assert client.put(f"/api/reels/uid/{old.video_uid}/metadata", json={"caption": "still editable"}).status_code == 200


def test_draft_publish_needs_title(client, db, make_user):
    me = make_user("tt_draft")
    draft = models.ReelDraft(user_id=me.id, video_url="/static/reels/d.mp4", caption="no title yet")
    db.add(draft); db.commit()
    client.login(me)
    r = client.post(f"/api/videos/drafts/{draft.id}/publish")
    assert r.status_code == 400 and r.json()["message"] == "Add a title before publishing"


def test_remix_ownership_and_attribution(client, make_user, original, db):
    a = original.user
    b = make_user("own_b")
    client.login(b)
    remix = _remix(client, original, title="B's take").json()
    assert remix["user"]["id"] == b.id and remix["remixed_from_uid"] == original.video_uid
    assert remix["remix_of"]["video_uid"] == original.video_uid and remix["remix_of"]["user"]["id"] == a.id
    db.refresh(original)
    assert original.user_id == a.id and original.remixed_from_id is None
    client.login(a)
    assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"caption": "mine now"}).status_code == 403
    assert client.delete(f"/api/reels/uid/{remix['video_uid']}").status_code == 403
    assert client.get(f"/api/reels/uid/{original.video_uid}").json()["remix_of"] is None
    client.login(b)
    assert client.put(f"/api/reels/uid/{original.video_uid}/metadata", json={"caption": "x"}).status_code == 403
    assert client.put(f"/api/reels/uid/{remix['video_uid']}/metadata", json={"caption": "edited by me"}).status_code == 200


def test_long_video_remix_attribution_block_and_remove(client, make_user, db):
    a, b, blocked = make_user("lv_a"), make_user("lv_b"), make_user("lv_blocked")
    video = models.Video(user_id=a.id, video_uid=str(uuid.uuid4()), title="Studio tour", video_url="/static/v.mp4",
                         upload_status="PUBLISHED", visibility="public", orientation="horizontal", file_size=1,
                         tags=[], tag_user_ids=[])
    audio = models.Audio(title="Beat", audio_url="/static/a.mp3", created_by_user_id=a.id)
    db.add_all([video, audio]); db.add(models.UserBlock(blocker_id=a.id, blocked_id=blocked.id)); db.commit()
    url = f"/api/videos/uid/{video.video_uid}/audio-remix"
    client.login(b)
    r = client.post(url, json={"audio_id": audio.id})
    assert r.status_code == 201 and r.json()["user"]["id"] == b.id and r.json()["original"]["user"]["id"] == a.id
    db.refresh(video)
    assert video.user_id == a.id
    client.login(blocked)
    assert client.post(url, json={"audio_id": audio.id}).status_code == 404
    client.login(a)
    assert client.delete(url).status_code == 404                      # A can't remove B's remix
    client.login(b)
    assert client.delete(url).json()["message"] == "Remix removed"
    assert client.delete(url).status_code == 404


# ---------------------------------------------------------------- 28 Dec: remix editor_state is validated
@pytest.mark.parametrize("state,needle", [
    ({"zoom": "max"}, "zoom"), ({"position": {"x": 0.1, "y": 0.5}}, "needs zoom"), ({"filters": [{"name": "sparkle"}]}, "sparkle"),
])
def test_remix_editor_state_that_cant_be_applied_is_rejected(client, make_user, original, db, state, needle):
    import json

    client.login(make_user("rx_bad_state"))
    before = db.query(models.Reel).count()
    r = _remix(client, original, title="Remix", editor_state=json.dumps(state))
    assert r.status_code == 400 and needle in r.json()["message"], r.text
    assert db.query(models.Reel).count() == before                           # no remix row


def test_remix_keeps_zoom_position_and_cool_from_editor_state(client, make_user, original, db):
    import json

    client.login(make_user("rx_state"))
    state = {"zoom": 1.5, "position": {"x": 0.3, "y": 0.6}, "filters": [{"name": "cool"}]}
    r = _remix(client, original, title="Remix", editor_state=json.dumps(state))
    assert r.status_code == 201, r.text
    remix = db.query(models.Reel).filter_by(video_uid=r.json()["video_uid"]).one()
    assert remix.editor_state == state and remix.remix_layout is None and remix.remixed_from_id == original.id
    job = db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=remix.id, kind="render").one()
    assert {"filter cool", "zoom x1.5 at (0.3, 0.6)"} <= set(job.result["applied"]) and job.result["skipped"] == []


# ------------------------------------------------------------------ deleting a published remix

def _static_file(static_dir, url):
    return static_dir / url.split("/static/", 1)[1]


def test_owner_deletes_a_published_remix_and_everything_attached(client, db, make_user, original, static_dir):
    fan, tagged, other = make_user("remix_owner"), make_user("tagged_friend"), make_user("other_fan")
    client.login(fan)
    r = _remix(client, original, tag_user_ids=tagged.id, collaborator_user_ids=tagged.id)
    assert r.status_code == 201, r.text
    remix = r.json()
    ruid = remix["video_uid"]
    rid = db.query(models.Reel).filter_by(video_uid=ruid).one().id
    files = [_static_file(static_dir, remix["video_url"])]
    assert all(p.exists() for p in files)
    assert db.query(models.ReelTag).filter_by(reel_id=rid).count() == 1

    client.login(other)
    assert client.post(f"/api/reels/uid/{ruid}/like").status_code == 201
    assert client.post(f"/api/reels/uid/{ruid}/comments", json={"content": "nice"}).status_code == 201
    assert client.post(f"/api/reels/uid/{ruid}/save").status_code == 200
    from datetime import datetime, timezone
    db.add(models.WatchSession(reel_id=rid, user_id=other.id, started_at=datetime.now(timezone.utc)))
    db.commit()
    _view(db, db.get(models.Reel, rid), other)
    child = _remix(client, db.get(models.Reel, rid)).json()                     # a remix of the remix

    # auth and ownership: nobody else can delete it, and nothing is touched
    client.login(None)
    assert client.delete(f"/api/reels/uid/{ruid}").status_code == 401
    for who in (original.user, other, tagged):
        client.login(who)
        r = client.delete(f"/api/reels/uid/{ruid}")
        assert r.status_code == 403 and r.json()["message"] == "You can only delete your own reels"
    assert db.get(models.Reel, rid) is not None

    client.login(fan)
    r = client.delete(f"/api/reels/uid/{ruid}")
    assert r.status_code == 200, r.text                      # was 409: reel_tags still referenced it
    assert r.json() == {"message": "Reel deleted"}
    db.expire_all()
    assert db.get(models.Reel, rid) is None
    for model in (models.ReelTag, models.ReelCollaborator, models.Comment, models.WatchSession, models.ReelInsightEvent):
        assert db.query(model).filter_by(reel_id=rid).count() == 0, model.__name__
    assert db.query(models.Like).filter_by(target_type=models.LikeTargetType.reel, target_id=rid).count() == 0
    assert db.query(models.SavedItem).filter_by(target_type=models.SavedItemType.reel, target_id=rid).count() == 0
    assert not any(p.exists() for p in files)
    # only the requested remix: the original and the remix of the remix stay
    assert db.get(models.Reel, original.id) is not None
    assert _static_file(static_dir, original.video_url).exists()
    assert db.query(models.Reel).filter_by(video_uid=child["video_uid"]).one() is not None

    client.login(other)
    assert client.get(f"/api/reels/uid/{ruid}").status_code == 404
    assert ruid not in client.get(f"/api/users/{fan.id}/reels").text
    assert ruid not in client.get(f"/api/reels/uid/{original.video_uid}/remixes").text
    assert ruid not in client.get("/api/reels/feed?limit=50").text
    assert ruid not in client.get("/api/saved").text
    assert client.get(f"/api/reels/uid/{child['video_uid']}").json()["remix_of"] is None
    client.login(fan)
    assert client.delete(f"/api/reels/uid/{ruid}").status_code == 404
    assert client.delete("/api/reels/uid/no-such-reel").status_code == 404


def test_normal_reel_delete_still_works_with_and_without_tags(client, db, make_user, make_reel):
    owner, friend = make_user("normal_owner"), make_user("normal_friend")
    plain = make_reel(owner, video_uid=str(uuid.uuid4()))
    tagged = make_reel(owner, video_uid=str(uuid.uuid4()))
    db.add(models.ReelTag(reel_id=tagged.id, user_id=friend.id))
    db.commit()
    client.login(friend)
    assert client.delete(f"/api/reels/uid/{plain.video_uid}").status_code == 403
    client.login(owner)
    for reel in (plain, tagged):
        rid = reel.id
        r = client.delete(f"/api/reels/uid/{reel.video_uid}")
        assert r.status_code == 200 and r.json() == {"message": "Reel deleted"}, r.text
        db.expire_all()
        assert db.get(models.Reel, rid) is None
        assert db.query(models.ReelTag).filter_by(reel_id=rid).count() == 0

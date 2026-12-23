import pytest

from app.routers import video_routes


def test_comment_dm_automation_owner_can_save_and_read(client, make_user, make_reel):
    owner = make_user("automation_owner")
    reel = make_reel(owner)
    client.login(owner)

    response = client.put(
        f"/api/reel-tools/uid/{reel.video_uid}/comment-dm-automation",
        json={
            "enabled": True,
            "greeting": "Thanks for commenting!",
            "message": "Here is the link you asked for.",
            "link_url": "https://example.com/info",
            "button_label": "Open link",
            "button_url": "https://example.com/info",
            "follow_gate_enabled": True,
            "follow_message": "Thanks for following!",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True
    assert response.json()["follow_gate_enabled"] is True

    read = client.get(f"/api/reel-tools/uid/{reel.video_uid}/comment-dm-automation")
    assert read.status_code == 200
    assert read.json()["greeting"] == "Thanks for commenting!"


def test_comment_dm_automation_rejects_non_http_urls(client, make_user, make_reel):
    owner = make_user("automation_invalid_url")
    reel = make_reel(owner)
    client.login(owner)
    response = client.put(
        f"/api/reel-tools/uid/{reel.video_uid}/comment-dm-automation",
        json={"enabled": True, "message": "Hi", "button_url": "javascript:alert(1)"},
    )
    assert response.status_code == 400


def test_reel_caption_upload_list_and_delete(client, make_user, make_reel, monkeypatch, tmp_path):
    owner = make_user("caption_owner")
    reel = make_reel(owner)
    client.login(owner)
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)

    response = client.post(
        f"/api/reel-tools/uid/{reel.video_uid}/captions",
        data={"language": "English"},
        files={"file": ("captions.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n", "text/vtt")},
    )
    assert response.status_code == 201, response.text
    track = response.json()
    assert track["format"] == "vtt"
    assert track["language"] == "English"

    listed = client.get(f"/api/reel-tools/uid/{reel.video_uid}/captions")
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1

    deleted = client.delete(f"/api/reel-tools/uid/{reel.video_uid}/captions/{track['id']}")
    assert deleted.status_code == 204


def test_reel_draft_is_private_until_published(client, make_user, monkeypatch):
    owner = make_user("draft_owner")
    client.login(owner)
    monkeypatch.setattr(video_routes, "save_upload_file", lambda *args, **kwargs: ("/static/reels/draft.mp4", "video"))
    monkeypatch.setattr(video_routes, "generate_video_thumbnail", lambda *args, **kwargs: "/static/thumbnails/draft.jpg")

    created = client.post(
        "/api/videos/drafts/upload",
        data={"title": "Saved for later", "description": "Draft description", "visibility": "private"},
        files={"file": ("draft.mp4", b"fake-video-bytes", "video/mp4")},
    )
    assert created.status_code == 201, created.text
    draft = created.json()
    assert draft["title"] == "Saved for later"

    drafts = client.get("/api/videos/drafts"); print("DRAFT ERROR:", drafts.status_code, drafts.text)
    assert drafts.status_code == 200
    assert any(item["id"] == draft["id"] for item in drafts.json())
    # a draft is not a reel yet (drafts have no reel UID): the owner has no reels
    assert client.get(f"/api/users/{owner.id}/reels").json()["total"] == 0

    published = client.post(f"/api/videos/drafts/{draft['id']}/publish")
    assert published.status_code == 201, published.text
    assert published.json()["reel"]["title"] == "Saved for later"
    assert client.get("/api/videos/drafts").json() == []


# ---------------------------------------------------------------- Share Reel fields on drafts

def _fake_draft_media(monkeypatch):
    monkeypatch.setattr(video_routes, "save_upload_file", lambda *args, **kwargs: ("/static/reels/share.mp4", "video"))
    monkeypatch.setattr(video_routes, "generate_video_thumbnail", lambda *args, **kwargs: "/static/thumbnails/share.jpg")


def test_reel_draft_share_fields_save_edit_and_publish(client, db, make_user, monkeypatch):
    from app import models
    owner, friend = make_user("share_owner"), make_user("share_friend")
    loc = models.Location(name="Marine Drive", city="Mumbai", country="India")
    db.add(loc)
    db.commit()
    client.login(owner)
    _fake_draft_media(monkeypatch)

    created = client.post(
        "/api/videos/drafts/upload",
        data={"title": "Sunset", "description": "Evening walk #sea", "hashtags": "#Sea, sunset",
              "tagged_people": f"[{friend.id}]", "location_id": str(loc.id),
              "scheduled_at": "2030-01-01T15:30:00+05:30", "audience": "followers", "age_restriction": "18+"},
        files={"file": ("d.mp4", b"x", "video/mp4")},
    )
    assert created.status_code == 201, created.text
    d = created.json()
    assert d["hashtags"] == ["Sea", "sunset"]
    assert d["tag_user_ids"] == [friend.id]
    assert d["location_id"] == loc.id and d["location_name"] == "Marine Drive"
    assert d["schedule_enabled"] is True and d["scheduled_at"].startswith("2030-01-01T10:00:00")
    assert d["audience"] == "followers" and d["age_restriction"] == "18_plus"

    edited = client.put(f"/api/videos/drafts/{d['id']}", json={
        "title": "Sunset at the sea", "hashtags": ["sea", "goa"], "location_id": None,
        "location_name": "Goa", "scheduled_at": None})
    assert edited.status_code == 200, edited.text
    e = edited.json()
    assert e["hashtags"] == ["sea", "goa"] and e["location_id"] is None and e["location_name"] == "Goa"
    assert e["schedule_enabled"] is False and e["scheduled_at"] is None
    assert e["tag_user_ids"] == [friend.id]  # untouched

    published = client.post(f"/api/videos/drafts/{d['id']}/publish")
    assert published.status_code == 201, published.text
    reel = published.json()["reel"]
    assert reel["title"] == "Sunset at the sea"
    assert reel["hashtags"] == ["sea", "goa"]
    assert reel["location_name"] == "Goa"
    assert [t["id"] for t in reel["tags"]] == [friend.id]
    assert reel["schedule_enabled"] is False


def test_reel_draft_publish_keeps_future_schedule(client, make_user, monkeypatch):
    client.login(make_user("share_sched"))
    _fake_draft_media(monkeypatch)
    d = client.post("/api/videos/drafts/upload",
                    data={"title": "Later", "scheduled_at": "2031-06-01T09:00:00Z"},
                    files={"file": ("d.mp4", b"x", "video/mp4")}).json()
    reel = client.post(f"/api/videos/drafts/{d['id']}/publish").json()["reel"]
    assert reel["schedule_enabled"] is True and reel["scheduled_at"].startswith("2031-06-01T09:00:00")


@pytest.mark.parametrize("data, status, message", [
    ({"scheduled_at": "2001-01-01T00:00:00Z"}, 400, "future"),
    ({"scheduled_at": "tomorrow"}, 400, "ISO 8601"),
    ({"tagged_people": "[999999]"}, 404, "not found"),
    ({"location_id": "999999"}, 404, "Location"),
    ({"hashtags": ",".join(f"t{i}" for i in range(31))}, 400, "30 hashtags"),
    ({"description": "x" * 2201}, 400, ""),
])
def test_reel_draft_share_fields_validation(client, make_user, monkeypatch, data, status, message):
    client.login(make_user("share_bad"))
    _fake_draft_media(monkeypatch)
    r = client.post("/api/videos/drafts/upload", data={"title": "t", **data},
                    files={"file": ("d.mp4", b"x", "video/mp4")})
    assert r.status_code == status, r.text
    assert message in r.json()["message"]
    assert client.get("/api/videos/drafts").json() == []


def test_reel_initiate_rejects_overlong_title_and_caption(client, make_user):
    client.login(make_user("share_init"))
    assert client.post("/api/reels/initiate", data={"title": "x" * 151}).status_code == 422
    assert client.post("/api/reels/initiate", data={"caption": "x" * 2201}).status_code == 422
    ok = client.post("/api/reels/initiate", data={"title": "x" * 100, "caption": "x" * 2200})
    assert ok.status_code == 201, ok.text


# ---------------------------------------------------------------- regressions (QA 2026-12-12)

_VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"
_SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello\n"


def _upload_caption(client, reel_uid, language, name="c.vtt", body=_VTT):
    return client.post(f"/api/reel-tools/uid/{reel_uid}/captions", data={"language": language},
                       files={"file": (name, body, "text/plain")})


def test_caption_language_spellings_share_one_track(client, make_user, make_reel, monkeypatch, tmp_path):
    owner = make_user("caption_lang_owner")
    reel = make_reel(owner)
    client.login(owner)
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)

    first = _upload_caption(client, reel.video_uid, "en")
    assert first.status_code == 201, first.text
    assert first.json()["language"] == "English"
    for spelling, name, body in (("English", "c.srt", _SRT), ("EN", "c.vtt", _VTT), (" english ", "c.srt", _SRT)):
        again = _upload_caption(client, reel.video_uid, spelling, name, body)
        assert again.status_code == 201, again.text
        assert again.json()["id"] == first.json()["id"], spelling
    assert len(client.get(f"/api/reel-tools/uid/{reel.video_uid}/captions").json()["items"]) == 1
    # only the latest file is kept on disk
    assert len(list((tmp_path / "captions").iterdir())) == 1


def test_caption_reupload_replaces_legacy_code_row(client, make_user, make_reel, db, monkeypatch, tmp_path):
    from app import models
    owner = make_user("caption_legacy_owner")
    reel = make_reel(owner)
    db.add(models.ReelCaptionTrack(reel_id=reel.id, language="hi", format="vtt", file_url="/static/captions/old.vtt"))
    db.commit()
    client.login(owner)
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)
    r = _upload_caption(client, reel.video_uid, "Hindi")
    assert r.status_code == 201, r.text
    items = client.get(f"/api/reel-tools/uid/{reel.video_uid}/captions").json()["items"]
    assert [(i["language"], i["id"]) for i in items] == [("Hindi", r.json()["id"])]


@pytest.mark.parametrize("language,name,body,message", [
    ("Klingon", "c.vtt", _VTT, "Unsupported language"),
    ("en", "c.srt", b"just notes\n", "no cue timing line"),
    ("en", "c.vtt", b"WEBVTT\n\nno cues here\n", "no cue timing line"),
])
def test_caption_upload_rejects_unusable_tracks(client, make_user, make_reel, monkeypatch, tmp_path, language, name, body, message):
    owner = make_user("caption_reject_owner")
    reel = make_reel(owner)
    client.login(owner)
    monkeypatch.setattr(video_routes, "STATIC_ROOT", tmp_path)
    r = _upload_caption(client, reel.video_uid, language, name, body)
    assert r.status_code == 400 and message in r.json()["message"], r.text
    assert client.get(f"/api/reel-tools/uid/{reel.video_uid}/captions").json()["items"] == []
    assert not (tmp_path / "captions").exists() or not list((tmp_path / "captions").iterdir())
"""Chat attachments: gallery, location, contact, document, poll and GIF
(GIPHY / Tenor search, trending, favourites, send) — success paths,
validation errors, permissions, and that existing chat behaviour is intact."""
import io
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from app import models
from app.services import chat_attachment_service as cat
from app.services.media_service import STATIC_ROOT

WATCHED_DIRS = ("chat_media", "chat_documents")


@pytest.fixture(autouse=True)
def _clean_static_files():
    before = {sub: set((STATIC_ROOT / sub).glob("*")) if (STATIC_ROOT / sub).exists() else set()
              for sub in WATCHED_DIRS}
    yield
    for sub, old in before.items():
        folder = STATIC_ROOT / sub
        if folder.exists():
            for path in set(folder.glob("*")) - old:
                path.unlink(missing_ok=True)


@pytest.fixture()
def convo(client):
    def _make(creator, *others):
        client.login(creator)
        r = client.post("/api/chat/conversations", json={"participant_ids": [u.id for u in others]})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return _make


def _png(color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "PNG")
    return buf.getvalue()


def _att(cid, kind):
    return f"/api/chat/conversations/{cid}/attachments/{kind}"


# ---------------------------------------------------------------- gallery

def test_gallery_album_sends_one_message_per_item(client, make_user, convo, db):
    alice, bob = make_user("ga_alice"), make_user("ga_bob")
    cid = convo(alice, bob)
    files = [("files", (f"p{i}.png", io.BytesIO(_png()), "image/png")) for i in range(3)]
    r = client.post(_att(cid, "gallery"), files=files, data={"caption": "trip"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["count"] == 3 and len(body["items"]) == 3
    first = body["items"][0]
    assert first["content"] == "trip" and first["media_type"] == "image" and first["message_type"] == "text"
    assert [i["attachment"]["album_index"] for i in body["items"]] == [0, 1, 2]
    assert {i["attachment"]["album_id"] for i in body["items"]} == {body["album_id"]}
    assert body["items"][1]["content"] is None
    # gallery items are ordinary media: they show in the Media tab
    client.login(bob)
    assert client.get(f"/api/chat/conversations/{cid}/media").json()["total"] == 3
    # one notification for the whole album (bob is offline)
    notes = db.query(models.Notification).filter(models.Notification.user_id == bob.id,
                                                 models.Notification.type == models.NotificationType.message).count()
    assert notes == 1


def _files(sub):
    folder = STATIC_ROOT / sub
    return set(folder.glob("*")) if folder.exists() else set()


def test_gallery_validation_and_permissions(client, make_user, convo):
    alice, bob, eve = make_user("gv_alice"), make_user("gv_bob"), make_user("gv_eve")
    cid = convo(alice, bob)
    stored_before = _files("chat_media")
    too_many = [("files", (f"p{i}.png", io.BytesIO(_png()), "image/png")) for i in range(11)]
    assert client.post(_att(cid, "gallery"), files=too_many).status_code == 400
    bad = [("files", ("ok.png", io.BytesIO(_png()), "image/png")),
           ("files", ("x.pdf", io.BytesIO(b"%PDF-1.4"), "application/pdf"))]
    assert client.post(_att(cid, "gallery"), files=bad).status_code == 400
    fake = [("files", ("fake.png", io.BytesIO(b"not an image at all"), "image/png"))]
    assert client.post(_att(cid, "gallery"), files=fake).status_code == 400
    # nothing was sent by the failed attempts, and no files were left behind
    assert not any(m["attachment"] for m in client.get(f"/api/chat/conversations/{cid}/messages").json()["items"])
    assert _files("chat_media") == stored_before

    client.login(eve)
    ok = [("files", ("p.png", io.BytesIO(_png()), "image/png"))]
    assert client.post(_att(cid, "gallery"), files=ok).status_code == 403
    client.login(None)
    assert client.post(_att(cid, "gallery"), files=ok).status_code == 401
    client.login(alice)
    assert client.post(_att(999999, "gallery"), files=ok).status_code == 404


# ---------------------------------------------------------------- location / contact

def test_location_message(client, make_user, convo):
    alice, bob = make_user("lo_alice"), make_user("lo_bob")
    cid = convo(alice, bob)
    r = client.post(_att(cid, "location"), json={"latitude": 12.9715987, "longitude": 77.594566,
                                                 "address": " MG Road, Bengaluru ", "name": "Cafe"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["message_type"] == "location"
    assert body["attachment"] == {"kind": "location", "latitude": 12.9715987, "longitude": 77.594566,
                                  "address": "MG Road, Bengaluru", "name": "Cafe"}
    client.login(bob)
    listed = client.get(f"/api/chat/conversations/{cid}/attachments?type=location").json()
    assert listed["total"] == 1 and listed["items"][0]["attachment"]["name"] == "Cafe"


@pytest.mark.parametrize("payload", [
    {"latitude": 91, "longitude": 0}, {"latitude": 0, "longitude": -181},
    {"latitude": "north", "longitude": 0}, {"longitude": 10}, {"latitude": 1, "longitude": 1, "address": "x" * 501},
])
def test_location_validation(client, make_user, convo, payload):
    cid = convo(make_user("lv_a"), make_user("lv_b"))
    assert client.post(_att(cid, "location"), json=payload).status_code == 400


def test_contact_message(client, make_user, convo):
    alice, bob = make_user("co_alice"), make_user("co_bob")
    cid = convo(alice, bob)
    r = client.post(_att(cid, "contact"), json={"name": " Ravi Kumar ", "phone": "+91 98765 43210",
                                                "email": "Ravi@Example.com"})
    assert r.status_code == 201, r.text
    assert r.json()["message_type"] == "contact"
    assert r.json()["attachment"] == {"kind": "contact", "name": "Ravi Kumar", "phone": "+919876543210",
                                      "email": "ravi@example.com"}
    assert client.post(_att(cid, "contact"), json={"name": "Email only", "email": "a@b.co"}).status_code == 201


@pytest.mark.parametrize("payload", [
    {"name": "No way to reach"}, {"name": "", "phone": "12345"}, {"name": "x", "phone": "call me"},
    {"name": "x", "email": "not-an-email"}, {"name": "x", "phone": "+1 2"},
])
def test_contact_validation(client, make_user, convo, payload):
    cid = convo(make_user("cv_a"), make_user("cv_b"))
    assert client.post(_att(cid, "contact"), json=payload).status_code == 400


def test_blocked_one_to_one_cannot_send_attachments(client, make_user, convo, db):
    alice, bob = make_user("bl_alice"), make_user("bl_bob")
    cid = convo(alice, bob)
    db.add(models.UserBlock(blocker_id=bob.id, blocked_id=alice.id))
    db.commit()
    assert client.post(_att(cid, "location"), json={"latitude": 1, "longitude": 1}).status_code == 403
    assert client.post(_att(cid, "contact"), json={"name": "x", "phone": "12345"}).status_code == 403


# ---------------------------------------------------------------- document

def _doc(name, data, ctype):
    return {"file": (name, io.BytesIO(data), ctype)}


def test_document_message(client, make_user, convo):
    alice, bob = make_user("do_alice"), make_user("do_bob")
    cid = convo(alice, bob)
    r = client.post(_att(cid, "document"), files=_doc("Invoice March.pdf", b"%PDF-1.4\n%test\n", "application/pdf"),
                    data={"caption": "here"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["message_type"] == "document" and body["content"] == "here"
    assert body["media_url"].startswith("/static/chat_documents/") and body["media_url"].endswith(".pdf")
    assert body["attachment"]["file_name"] == "Invoice March.pdf"
    assert body["attachment"]["mime_type"] == "application/pdf" and body["attachment"]["file_size"] == 15
    # documents are listed under attachments, not in the photo/video Media tab
    assert client.get(f"/api/chat/conversations/{cid}/media").json()["total"] == 0
    assert client.get(f"/api/chat/conversations/{cid}/attachments?type=document").json()["total"] == 1
    # generic octet-stream is fine when the content matches the extension
    assert client.post(_att(cid, "document"), files=_doc("notes.txt", b"hello", "application/octet-stream")).status_code == 201


@pytest.mark.parametrize("name,data,ctype", [
    ("run.exe", b"MZ....", "application/octet-stream"),
    ("evil.pdf", b"MZ not a pdf", "application/pdf"),          # signature mismatch
    ("sheet.xlsx", b"%PDF-1.4", "application/pdf"),           # type mismatch
    ("page.html", b"<script>", "text/html"),
    ("empty.pdf", b"", "application/pdf"),
    ("bin.txt", b"abc\x00def", "text/plain"),
])
def test_document_validation(client, make_user, convo, name, data, ctype):
    cid = convo(make_user("dv_a"), make_user("dv_b"))
    before = _files("chat_documents")
    assert client.post(_att(cid, "document"), files=_doc(name, data, ctype)).status_code == 400
    assert _files("chat_documents") == before  # rejected uploads are not kept


def test_document_size_limit(client, make_user, convo, monkeypatch):
    monkeypatch.setattr(cat, "MAX_DOCUMENT_BYTES", 10)
    cid = convo(make_user("ds_a"), make_user("ds_b"))
    r = client.post(_att(cid, "document"), files=_doc("big.txt", b"x" * 11, "text/plain"))
    assert r.status_code == 400 and "too large" in r.json()["message"]


# ---------------------------------------------------------------- polls

def test_poll_create_vote_change_retract_close(client, make_user, convo):
    alice, bob, carol = make_user("po_alice"), make_user("po_bob"), make_user("po_carol")
    cid = convo(alice, bob, carol)
    r = client.post(_att(cid, "poll"), json={"question": "Lunch?", "options": ["Pizza", "Dosa", "Salad"]})
    assert r.status_code == 201, r.text
    msg = r.json()
    assert msg["message_type"] == "poll" and msg["content"] == "Lunch?"
    poll = msg["poll"]
    assert poll["question"] == "Lunch?" and [o["text"] for o in poll["options"]] == ["Pizza", "Dosa", "Salad"]
    assert msg["attachment"] == {"kind": "poll", "poll_id": poll["id"]}
    pizza, dosa, salad = (o["id"] for o in poll["options"])
    vote = f"/api/chat/messages/{msg['id']}/poll/vote"

    client.login(bob)
    r = client.post(vote, json={"option_ids": [pizza]})
    assert r.status_code == 200 and r.json()["my_option_ids"] == [pizza] and r.json()["total_votes"] == 1
    r = client.post(vote, json={"option_ids": [dosa]})  # change vote
    assert r.json()["my_option_ids"] == [dosa] and r.json()["total_votes"] == 1
    assert client.post(vote, json={"option_ids": [pizza, dosa]}).status_code == 400  # single answer

    client.login(carol)
    r = client.post(vote, json={"option_ids": [dosa]})
    dosa_out = next(o for o in r.json()["options"] if o["id"] == dosa)
    assert dosa_out["votes_count"] == 2 and dosa_out["percent"] == 100.0 and dosa_out["voter_ids"] == sorted([bob.id, carol.id])
    r = client.delete(vote)
    assert r.json()["total_votes"] == 1 and r.json()["my_option_ids"] == []

    # results are per viewer in the message list too
    client.login(bob)
    items = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    mine = next(m for m in items if m["id"] == msg["id"])
    assert mine["poll"]["my_option_ids"] == [dosa]

    assert client.post(f"/api/chat/messages/{msg['id']}/poll/close").status_code == 403  # not the creator
    client.login(alice)
    r = client.post(f"/api/chat/messages/{msg['id']}/poll/close")
    assert r.status_code == 200 and r.json()["is_closed"] is True
    client.login(bob)
    assert client.post(vote, json={"option_ids": [salad]}).status_code == 409
    assert client.delete(vote).status_code == 409


def test_poll_multiple_answers_and_validation(client, make_user, convo):
    alice, bob, eve = make_user("pm_alice"), make_user("pm_bob"), make_user("pm_eve")
    cid = convo(alice, bob)
    r = client.post(_att(cid, "poll"), json={"question": "Days?", "options": ["Mon", "Tue", "Wed"],
                                             "allow_multiple_answers": True})
    msg = r.json()
    ids = [o["id"] for o in msg["poll"]["options"]]
    vote = f"/api/chat/messages/{msg['id']}/poll/vote"
    client.login(bob)
    assert client.post(vote, json={"option_ids": ids[:2]}).json()["total_votes"] == 2
    assert client.post(vote, json={"option_ids": [ids[0], ids[0]]}).status_code == 400
    assert client.post(vote, json={"option_ids": []}).status_code == 400
    assert client.post(vote, json={"option_ids": [999999]}).status_code == 400
    client.login(eve)  # not a participant
    assert client.post(vote, json={"option_ids": ids[:1]}).status_code == 403
    assert client.get(f"/api/chat/messages/{msg['id']}/poll").status_code == 403
    client.login(alice)
    assert client.get("/api/chat/messages/999999/poll").status_code == 404
    for bad in ({"question": "q", "options": ["one"]},
                {"question": "q", "options": ["a", "A"]},
                {"question": " ", "options": ["a", "b"]},
                {"question": "q", "options": ["a", ""]},
                {"question": "q", "options": [str(i) for i in range(13)]}):
        assert client.post(_att(cid, "poll"), json=bad).status_code == 400, bad


def test_deleted_poll_hides_results_and_cannot_be_voted_or_forwarded(client, make_user, convo):
    alice, bob = make_user("pd_alice"), make_user("pd_bob")
    cid, cid2 = convo(alice, bob), convo(alice, make_user("pd_carol"))
    msg = client.post(_att(cid, "poll"), json={"question": "Q", "options": ["a", "b"]}).json()
    r = client.post(f"/api/chat/messages/{msg['id']}/forward", json={"target_chat_ids": [cid2]})
    assert r.status_code == 400
    assert client.delete(f"/api/chat/messages/{msg['id']}").status_code == 200
    client.login(bob)
    items = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    gone = next(m for m in items if m["id"] == msg["id"])
    assert gone["poll"] is None and gone["attachment"] is None
    assert client.post(f"/api/chat/messages/{msg['id']}/poll/vote",
                       json={"option_ids": [msg["poll"]["options"][0]["id"]]}).status_code == 404


def test_expired_poll_cannot_be_voted(client, make_user, convo, db):
    alice, bob = make_user("pe_alice"), make_user("pe_bob")
    cid = convo(alice, bob)
    msg = client.post(_att(cid, "poll"), json={"question": "Q", "options": ["a", "b"]}).json()
    row = db.get(models.Message, msg["id"])
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    client.login(bob)
    r = client.post(f"/api/chat/messages/{msg['id']}/poll/vote", json={"option_ids": [msg["poll"]["options"][0]["id"]]})
    assert r.status_code == 410


# ---------------------------------------------------------------- GIFs

GIPHY_ITEM = {
    "id": "abc123", "title": "Happy dance",
    "images": {"original": {"url": "https://media.giphy.com/media/abc123/giphy.gif", "width": "480",
                            "height": "270", "mp4": "https://media.giphy.com/media/abc123/giphy.mp4"},
               "fixed_width": {"url": "https://media.giphy.com/media/abc123/200w.gif"}},
}
TENOR_ITEM = {
    "id": "777", "content_description": "Cat wave",
    "media_formats": {"gif": {"url": "https://media.tenor.com/777/cat.gif", "dims": [220, 160]},
                      "tinygif": {"url": "https://media.tenor.com/777/tiny.gif"},
                      "mp4": {"url": "https://media.tenor.com/777/cat.mp4"}},
}


@pytest.fixture()
def gif_api(monkeypatch):
    """Fake GIPHY + Tenor: records calls, never touches the network."""
    monkeypatch.setenv("GIPHY_API_KEY", "giphy-test")
    monkeypatch.setenv("TENOR_API_KEY", "tenor-test")
    monkeypatch.delenv("GIF_PROVIDER", raising=False)
    calls = []

    def fake_get(url, params):
        calls.append((url, dict(params)))
        if "api.giphy.com" in url:
            if url.endswith("/search") or url.endswith("/trending"):
                return {"data": [GIPHY_ITEM], "pagination": {"offset": params.get("offset", 0), "count": 1, "total_count": 5}}
            if url.endswith("/abc123"):
                return {"data": GIPHY_ITEM}
            return {"data": []}
        if url.endswith("/posts"):
            return {"results": [TENOR_ITEM] if params.get("ids") == "777" else []}
        return {"results": [TENOR_ITEM], "next": "CAgQAA"}

    monkeypatch.setattr(cat, "_http_get", fake_get)
    return calls


def test_gif_search_trending_and_pagination(client, make_user, gif_api):
    client.login(make_user("gs_user"))
    r = client.get("/api/chat/gifs/search", params={"q": "happy", "limit": 10})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "giphy" and body["next"] == "1"
    item = body["items"][0]
    assert item == {"provider": "giphy", "gif_id": "abc123", "title": "Happy dance",
                    "url": GIPHY_ITEM["images"]["original"]["url"],
                    "preview_url": GIPHY_ITEM["images"]["fixed_width"]["url"],
                    "mp4_url": GIPHY_ITEM["images"]["original"]["mp4"], "width": 480, "height": 270,
                    "is_favorite": False}
    url, params = gif_api[-1]
    assert url.endswith("/v1/gifs/search") and params["q"] == "happy" and params["rating"] == "pg-13"

    r = client.get("/api/chat/gifs/trending", params={"provider": "tenor", "pos": "abc"})
    assert r.status_code == 200 and r.json()["provider"] == "tenor" and r.json()["next"] == "CAgQAA"
    assert r.json()["items"][0]["gif_id"] == "777" and r.json()["items"][0]["width"] == 220
    url, params = gif_api[-1]
    assert url.endswith("/v2/featured") and params["pos"] == "abc" and params["contentfilter"] == "low"


def test_gif_provider_not_configured_and_errors(client, make_user, monkeypatch):
    for key in ("GIPHY_API_KEY", "TENOR_API_KEY", "GIF_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    client.login(make_user("gn_user"))
    assert client.get("/api/chat/gifs/search", params={"q": "x"}).status_code == 503
    assert client.get("/api/chat/gifs/trending").status_code == 503
    assert client.get("/api/chat/gifs/favorites").status_code == 200  # favourites need no provider
    monkeypatch.setenv("GIPHY_API_KEY", "k")
    assert client.get("/api/chat/gifs/search", params={"q": ""}).status_code == 400
    assert client.get("/api/chat/gifs/search", params={"q": "x", "provider": "imgur"}).status_code == 400

    def down(url, params):
        raise cat._bad("GIF provider is unavailable, try again", 502)
    monkeypatch.setattr(cat, "_http_get", down)
    assert client.get("/api/chat/gifs/search", params={"q": "x"}).status_code == 502
    client.login(None)
    assert client.get("/api/chat/gifs/trending").status_code == 401


def test_gif_favorites_add_list_remove(client, make_user, gif_api):
    me = make_user("gf_user")
    client.login(me)
    r = client.post("/api/chat/gifs/favorites", json={"provider": "giphy", "gif_id": "abc123"})
    assert r.status_code == 201 and r.json()["url"] == GIPHY_ITEM["images"]["original"]["url"]
    again = client.post("/api/chat/gifs/favorites", json={"provider": "giphy", "gif_id": "abc123"})
    assert again.json()["message"] == "Already in favorites"
    assert client.post("/api/chat/gifs/favorites", json={"provider": "tenor", "gif_id": "nope"}).status_code == 404
    assert client.post("/api/chat/gifs/favorites", json={"provider": "giphy", "gif_id": "../etc"}).status_code == 400

    listed = client.get("/api/chat/gifs/favorites").json()
    assert listed["total"] == 1 and listed["items"][0]["gif_id"] == "abc123"
    assert client.get("/api/chat/gifs/search", params={"q": "happy"}).json()["items"][0]["is_favorite"] is True

    client.login(make_user("gf_other"))  # favourites are per user
    assert client.get("/api/chat/gifs/favorites").json()["total"] == 0

    client.login(me)
    assert client.delete("/api/chat/gifs/favorites/giphy/abc123").json()["is_favorite"] is False
    assert client.get("/api/chat/gifs/favorites").json()["total"] == 0


def test_send_gif_resolves_from_provider(client, make_user, convo, gif_api, monkeypatch):
    alice, bob = make_user("sg_alice"), make_user("sg_bob")
    cid = convo(alice, bob)
    r = client.post(_att(cid, "gif"), json={"provider": "tenor", "gif_id": "777"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["message_type"] == "gif" and body["media_url"] == TENOR_ITEM["media_formats"]["gif"]["url"]
    assert body["attachment"]["provider"] == "tenor" and body["attachment"]["mp4_url"].endswith("cat.mp4")
    assert client.get(f"/api/chat/conversations/{cid}/media").json()["total"] == 0
    assert client.get(f"/api/chat/conversations/{cid}/attachments?type=gif").json()["total"] == 1
    assert client.post(_att(cid, "gif"), json={"provider": "tenor", "gif_id": "000"}).status_code == 404

    # provider down: a favourite of the same GIF is still sendable
    client.post("/api/chat/gifs/favorites", json={"provider": "giphy", "gif_id": "abc123"})
    monkeypatch.setattr(cat, "_http_get", lambda url, params: (_ for _ in ()).throw(cat._bad("down", 502)))
    r = client.post(_att(cid, "gif"), json={"provider": "giphy", "gif_id": "abc123"})
    assert r.status_code == 201 and r.json()["attachment"]["gif_id"] == "abc123"
    assert client.post(_att(cid, "gif"), json={"provider": "giphy", "gif_id": "other1"}).status_code == 502

    client.login(make_user("sg_eve"))
    assert client.post(_att(cid, "gif"), json={"provider": "tenor", "gif_id": "777"}).status_code == 403


# ---------------------------------------------------------------- existing behaviour

def test_forward_copies_attachment_and_listing_filters(client, make_user, convo):
    alice, bob, carol = make_user("fw_alice"), make_user("fw_bob"), make_user("fw_carol")
    cid, cid2 = convo(alice, bob), convo(alice, carol)
    loc = client.post(_att(cid, "location"), json={"latitude": 1.5, "longitude": 2.5}).json()
    r = client.post(f"/api/chat/messages/{loc['id']}/forward", json={"target_chat_ids": [cid2]})
    assert r.status_code == 201
    fwd = r.json()["items"][0]
    assert fwd["message_type"] == "location" and fwd["attachment"]["latitude"] == 1.5

    client.post(_att(cid, "contact"), json={"name": "Z", "phone": "12345"})
    everything = client.get(f"/api/chat/conversations/{cid}/attachments").json()
    assert everything["total"] == 2
    assert client.get(f"/api/chat/conversations/{cid}/attachments?type=video").status_code == 400
    client.login(carol)
    assert client.get(f"/api/chat/conversations/{cid}/attachments").status_code == 403


def test_plain_text_and_media_messages_unchanged(client, make_user, convo):
    alice, bob = make_user("pt_alice"), make_user("pt_bob")
    cid = convo(alice, bob)
    r = client.post(f"/api/chat/conversations/{cid}/messages", json={"content": "hi"})
    assert r.status_code == 201
    assert r.json()["message_type"] == "text" and r.json()["attachment"] is None and r.json()["poll"] is None
    r = client.post(f"/api/chat/conversations/{cid}/media", files={"file": ("p.png", io.BytesIO(_png()), "image/png")})
    assert r.status_code == 201 and r.json()["media_type"] == "image"
    assert client.get(f"/api/chat/conversations/{cid}/media").json()["total"] == 1
    # the plain send API still only accepts text / sticker types
    assert client.post(f"/api/chat/conversations/{cid}/messages",
                       json={"content": "x", "message_type": "poll"}).status_code == 400

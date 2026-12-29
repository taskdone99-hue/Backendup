"""Comment-to-DM automation: CRUD, validation, preview/test, live execution
(public reply -> DM with reaction button -> hook DM with CTA links), duplicate
prevention, logs and ownership."""

import pytest

from app import models
from app.services import comment_automation_service as svc

BASE = "/api/comment-dm-automations"


def full_payload(**overrides):
    body = {
        "name": "Guide giveaway",
        "reply_enabled": True,
        "reply_message": "Check your DMs!",
        "keywords": ["link", "Guide"],
        "dm_message": "Hey! Thanks for commenting. Tap below to get the link 👇",
        "reaction_label": "Send link",
        "hook_message": "Here is your exclusive resource! Tap the button below to open it:",
        "buttons": [{"label": "Open Resource →", "url": "https://krizil.app/guide"}],
    }
    body.update(overrides)
    return body


@pytest.fixture()
def setup(db, make_user, make_reel, follow):
    owner, fan = make_user("krizil.studio"), make_user("alex.codes")
    follow(fan, owner)
    reel = make_reel(owner)
    return owner, fan, reel


def _messages(client, cid):
    items = client.get(f"/api/chat/conversations/{cid}/messages").json()["items"]
    return sorted((m for m in items if not m["is_auto_message"]), key=lambda m: m["id"])


def test_create_draft_reports_missing_fields_and_blocks_activation(client, setup):
    owner, _, _ = setup
    client.login(owner)
    r = client.post(BASE, json={"reply_message": "Check your DMs!", "keywords": ["link"]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "draft" and body["is_live"] is False
    assert body["keywords"] == ["LINK"]
    assert body["missing_fields"] == ["dm_message", "reaction_label", "hook_message", "buttons"]
    act = client.post(f"{BASE}/{body['id']}/activate")
    assert act.status_code == 400 and "dm_message" in act.json()["message"]


def test_full_flow_comment_reply_dm_button_hook(client, db, setup):
    owner, fan, reel = setup
    client.login(owner)
    created = client.post(BASE, json=full_payload(content_type="reel", content_id=reel.video_uid, activate=True))
    assert created.status_code == 201, created.text
    a = created.json()
    assert a["status"] == "active" and a["keywords"] == ["LINK", "GUIDE"] and a["missing_fields"] == []

    # Fan comments with a keyword (case-insensitive, whole word).
    client.login(fan)
    c = client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "Can you send me the link please? 🔥"})
    assert c.status_code == 201, c.text

    # 1) public reply under the comment
    reply = db.query(models.Comment).filter_by(parent_id=c.json()["id"]).one()
    assert reply.user_id == owner.id and reply.content == "Check your DMs!"

    # 2) DM with the reaction button
    log = db.query(models.CommentDMAutomationExecution).one()
    assert log.status == "completed" and log.matched_keyword == "LINK"
    assert log.reply_comment_id == reply.id
    msgs = _messages(client, log.conversation_id)
    dm = next(m for m in msgs if m["id"] == log.dm_message_id)
    assert dm["sender_id"] == owner.id and dm["content"].startswith("Hey! Thanks")
    assert [(o["title"], o["url"]) for o in dm["options"]] == [("Send link", None)]

    # 3) fan taps "Send link" -> hook DM with CTA link buttons
    tap = client.post(f"/api/chat/messages/{dm['id']}/option", json={"option_id": dm["options"][0]["id"]})
    assert tap.status_code == 200, tap.text
    db.expire_all()
    log = db.query(models.CommentDMAutomationExecution).one()
    assert log.hook_sent_at is not None and log.reaction_tapped_at is not None
    hook = next(m for m in _messages(client, log.conversation_id) if m["id"] == log.hook_message_id)
    assert hook["content"].startswith("Here is your exclusive resource")
    assert [(o["title"], o["url"]) for o in hook["options"]] == [("Open Resource →", "https://krizil.app/guide")]

    # tapping again never sends a second hook
    client.post(f"/api/chat/messages/{dm['id']}/option", json={"option_id": dm["options"][0]["id"]})
    assert len([m for m in _messages(client, log.conversation_id) if m["content"] and m["content"].startswith("Here is")]) == 1

    # stats
    client.login(owner)
    stats = client.get(f"{BASE}/{a['id']}").json()["stats"]
    assert stats == {"dms_sent": 1, "reaction_taps": 1, "skipped": 0, "failed": 0}


def test_non_matching_owner_paused_and_repeat_comments(client, db, setup, make_user):
    owner, fan, reel = setup
    client.login(owner)
    aid = client.post(BASE, json=full_payload(activate=True)).json()["id"]  # all content

    client.login(fan)
    client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "follow me on linkedin"})
    assert db.query(models.CommentDMAutomationExecution).count() == 0

    client.login(owner)
    client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "LINK"})  # owner's own comment
    assert db.query(models.CommentDMAutomationExecution).count() == 0

    client.login(fan)
    client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "guide pls"})
    client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "link again"})
    logs = db.query(models.CommentDMAutomationExecution).order_by(models.CommentDMAutomationExecution.id).all()
    assert [(l.status, l.skip_reason) for l in logs] == [("completed", None), ("skipped", "already_sent_to_user")]

    client.login(owner)
    assert client.post(f"{BASE}/{aid}/pause").json()["status"] == "paused"
    other = make_user("other")
    client.login(other)
    client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "link"})
    assert db.query(models.CommentDMAutomationExecution).count() == 2


@pytest.mark.anyio
async def test_same_comment_event_is_processed_once(client, db, setup):
    owner, fan, reel = setup
    client.login(owner)
    client.post(BASE, json=full_payload(activate=True))
    comment = models.Comment(reel_id=reel.id, user_id=fan.id, content="link")
    db.add(comment)
    db.commit()
    await svc.on_comment_created(db, comment)
    await svc.on_comment_created(db, comment)  # retry / duplicate delivery
    assert db.query(models.CommentDMAutomationExecution).count() == 1
    assert db.query(models.Message).filter_by(sender_id=owner.id, is_auto_message=False).count() == 1


def test_video_comment_triggers_with_mention_reply(client, db, make_user, follow):
    owner, fan = make_user("creator"), make_user("viewer")
    follow(fan, owner)
    video = models.Video(user_id=owner.id, video_uid="cdm-vid", title="t", video_url="/static/v.mp4", file_size=1)
    db.add(video)
    db.commit()
    client.login(owner)
    client.post(BASE, json=full_payload(content_type="video", content_id=video.video_uid, activate=True))
    client.login(fan)
    r = client.post("/api/videos/uid/cdm-vid/comments", json={"content": "GUIDE please"})
    assert r.status_code == 201, r.text
    replies = db.query(models.VideoComment).filter_by(user_id=owner.id).all()
    assert [x.content for x in replies] == ["@viewer Check your DMs!"]
    assert db.query(models.CommentDMAutomationExecution).one().status == "completed"


def test_blocked_commenter_logs_failure_but_comment_succeeds(client, db, setup):
    owner, fan, reel = setup
    client.login(owner)
    client.post(BASE, json=full_payload(activate=True))
    from app.services import privacy_service
    original = privacy_service.is_blocked
    try:
        import app.routers.chat_routes as cr
        cr.is_blocked = lambda db_, a, b: (a, b) == (owner.id, fan.id)
        client.login(fan)
        assert client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "link"}).status_code == 201
    finally:
        cr.is_blocked = original
    log = db.query(models.CommentDMAutomationExecution).one()
    assert log.status == "failed" and log.skip_reason == "cannot_message_user"
    assert db.query(models.Comment).filter_by(user_id=owner.id).count() == 0  # reply rolled back too


def test_validation_and_ownership(client, setup, make_user, make_reel):
    owner, fan, reel = setup
    client.login(owner)
    assert client.post(BASE, json=full_payload(reply_message="x" * 141)).status_code == 400
    assert client.post(BASE, json=full_payload(buttons=[{"label": "Go", "url": "ftp://x"}])).status_code == 400
    assert client.post(BASE, json=full_payload(buttons=[{"label": f"B{i}", "url": "https://a.io"} for i in range(4)])).status_code == 400
    assert client.post(BASE, json=full_payload(reaction_label="x" * 25)).status_code == 400
    assert client.post(BASE, json=full_payload(content_type="reel")).status_code == 422
    assert client.post(BASE, json=full_payload(content_type="reel", content_id="no-such-reel")).status_code == 404
    fans_reel = make_reel(fan)
    assert client.post(BASE, json=full_payload(content_type="reel", content_id=fans_reel.video_uid)).status_code == 403

    aid = client.post(BASE, json=full_payload(activate=True)).json()["id"]
    # same scope + overlapping keyword -> 409
    dup = client.post(BASE, json=full_payload(keywords=["guide", "pdf"], activate=True))
    assert dup.status_code == 409 and "GUIDE" in dup.json()["message"]
    # live automation can't lose required fields
    assert client.patch(f"{BASE}/{aid}", json={"buttons": []}).status_code == 400

    client.login(fan)
    assert client.get(f"{BASE}/{aid}").status_code == 404
    assert client.patch(f"{BASE}/{aid}", json={"name": "x"}).status_code == 404
    assert client.delete(f"{BASE}/{aid}").status_code == 404
    assert client.get(BASE).json()["total"] == 0
    client.login(None)
    assert client.get(BASE).status_code == 401


def test_update_list_preview_test_logs_delete(client, db, setup):
    owner, fan, reel = setup
    client.login(owner)
    aid = client.post(BASE, json=full_payload()).json()["id"]
    up = client.patch(f"{BASE}/{aid}", json={
        "keywords": ["pdf", "PDF", "template"],
        "buttons": [{"label": "Open Resource →", "url": "https://krizil.app/guide"},
                    {"label": "Join list", "url": "https://krizil.app/join"}],
        "reply_enabled": False,
    })
    assert up.status_code == 200, up.text
    body = up.json()
    assert body["keywords"] == ["PDF", "TEMPLATE"] and len(body["buttons"]) == 2
    assert body["reply_enabled"] is False and body["missing_fields"] == []

    assert client.get(BASE, params={"status": "draft"}).json()["total"] == 1
    assert client.get(BASE, params={"status": "active"}).json()["total"] == 0

    pv = client.get(f"{BASE}/{aid}/preview").json()
    assert pv["ready"] is True and pv["would_trigger"] is True
    assert [s["step"] for s in pv["thread"]] == ["comment", "dm", "reaction", "hook"]
    assert pv["summary"]["hook_links"][1] == {"label": "Join list", "url": "https://krizil.app/join"}

    t = client.post(f"{BASE}/{aid}/test", json={"comment_text": "send the template!"}).json()
    assert t["would_trigger"] is True and t["thread"][0]["matched_keyword"] == "TEMPLATE"
    miss = client.post(f"{BASE}/{aid}/test", json={"comment_text": "nice video"}).json()
    assert miss["would_trigger"] is False
    logs = client.get(f"{BASE}/{aid}/logs").json()
    assert logs["total"] == 2 and {i["status"] for i in logs["items"]} == {"dry_run"}
    assert logs["items"][0]["skip_reason"] == "no_keyword_match"
    assert db.query(models.Message).count() == 0  # test never messages anyone

    assert client.delete(f"{BASE}/{aid}").status_code == 200
    assert client.get(f"{BASE}/{aid}").status_code == 404
    assert db.query(models.CommentDMAutomationExecution).count() == 0


def test_suggestions_and_swagger(client, setup):
    client.login(setup[0])
    s = client.get(f"{BASE}/suggestions").json()
    assert "Check your DMs!" in s["reply_messages"] and "Send link" in s["reaction_labels"]
    paths = client.get("/openapi.json").json()["paths"]
    for p in (BASE, f"{BASE}/{{automation_id}}", f"{BASE}/{{automation_id}}/activate",
              f"{BASE}/{{automation_id}}/pause", f"{BASE}/{{automation_id}}/preview",
              f"{BASE}/{{automation_id}}/test", f"{BASE}/{{automation_id}}/logs"):
        assert p in paths


# ---------------------------------------------------------------- 24 Dec: Comment-to-DM on a reel by its video_uid (content_uid). Sending the reel UID used to answer 500 (KeyError: 'content_id').

FF_AUTOMATIONS = "/api/comment-dm-automations"
FF_FLOW = {
    "name": "Guide", "reply_enabled": True, "reply_message": "Check your DMs!", "keywords": ["LINK"],
    "dm_message": "Thanks! Tap below for the link", "reaction_label": "Send link",
    "hook_message": "Here you go:", "buttons": [{"label": "Open", "url": "https://example.com/g"}],
}

@pytest.fixture()
def ff_scene(db, make_user, make_reel, follow):
    owner, fan, other = make_user("ff_owner"), make_user("ff_fan"), make_user("ff_other")
    follow(fan, owner)
    reel = make_reel(owner, duration_seconds=10)
    return owner, fan, other, reel

def test_automation_on_a_reel_by_uid_sends_the_dm_with_comment_reference(client, db, ff_scene):
    owner, fan, _, reel = ff_scene
    client.login(owner)
    r = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "reel", "content_uid": reel.video_uid, "activate": True})
    assert r.status_code == 201, r.text
    a = r.json()
    assert (a["content_type"], a["content_id"], a["content_uid"]) == ("reel", None, reel.video_uid)
    assert a["status"] == "active"

    client.login(fan)
    c = client.post(f"/api/reels/uid/{reel.video_uid}/comments", json={"content": "send the link pls"})
    assert c.status_code == 201
    log = db.query(models.CommentDMAutomationExecution).one()
    assert log.status == "completed"
    assert (log.commenter_id, log.comment_id, log.comment_text) == (fan.id, c.json()["id"], "send the link pls")
    assert (log.content_type, log.content_id, log.matched_keyword) == ("reel", reel.id, "LINK")
    dm = db.get(models.Message, log.dm_message_id)
    assert dm.sender_id == owner.id and dm.content == FF_FLOW["dm_message"]
    members = {p.user_id for p in db.query(models.ConversationParticipant).filter_by(conversation_id=dm.conversation_id)}
    assert members == {owner.id, fan.id}

    client.login(owner)
    logs = client.get(f"{FF_AUTOMATIONS}/{a['id']}/logs").json()["items"]
    assert logs[0]["comment_id"] == c.json()["id"] and logs[0]["commenter_id"] == fan.id
    assert client.get(f"{FF_AUTOMATIONS}/{a['id']}").json()["content_uid"] == reel.video_uid

def test_automation_content_uid_validation_and_ownership(client, ff_scene, make_post):
    owner, _, other, reel = ff_scene
    post = make_post(owner)
    client.login(owner)
    both = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "reel", "content_uid": reel.video_uid, "content_id": reel.id})
    assert both.status_code == 422
    assert client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "reel"}).status_code == 422
    assert client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_uid": reel.video_uid}).status_code == 422
    assert client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "post", "content_uid": "x"}).status_code == 422
    r = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "reel", "content_uid": "no-such-reel"})
    assert r.status_code == 404 and r.json()["message"] == "Reel not found"
    # posts keep the numeric id; a numeric reel id is refused, the UID is accepted in either field
    p = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "keywords": ["POST"], "content_type": "post", "content_id": post.id})
    assert p.status_code == 201 and p.json()["content_uid"] is None
    numeric = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "keywords": ["OLD"], "content_type": "reel", "content_id": reel.id})
    assert numeric.status_code == 422
    legacy = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "keywords": ["OLD"], "content_type": "reel", "content_id": reel.video_uid})
    assert legacy.status_code == 201 and legacy.json()["content_uid"] == reel.video_uid
    # widen to all content again
    widened = client.patch(f"{FF_AUTOMATIONS}/{legacy.json()['id']}", json={"content_type": None, "content_id": None})
    assert widened.status_code == 200 and widened.json()["content_type"] is None and widened.json()["content_uid"] is None
    client.login(other)
    r = client.post(FF_AUTOMATIONS, json={**FF_FLOW, "content_type": "reel", "content_uid": reel.video_uid})
    assert r.status_code == 403
    assert client.get(f"{FF_AUTOMATIONS}/{p.json()['id']}").status_code == 404

"""Bugs found by the endpoint sweep (test_api_endpoint_sweep.py):

1. app/services/payment_service.py was an empty file, so
   POST /api/payments/create-order and POST /api/payments/webhook always
   raised AttributeError (500).
2. POST /api/payments/webhook crashed (500) on a body that isn't JSON.
3. PUT /api/videos/drafts/{draft_id} crashed (500) whenever `visibility`
   was sent (the enum was converted to a string twice).
4. DELETE /api/chat/conversations/{id}/mute didn't check that the caller is
   in the chat (POST .../mute does).
"""
import hashlib
import hmac
import json
import time

import pytest

from app import models
from app.services import payment_service


@pytest.fixture()
def plan(db):
    p = models.MembershipPlan(name="Gold", price_amount=9900)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@pytest.fixture()
def no_payment_env(monkeypatch):
    for name in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "STRIPE_SECRET_KEY",
                 "STRIPE_PUBLISHABLE_KEY", "STRIPE_WEBHOOK_SECRET", "PAYMENT_WEBHOOK_ALLOW_UNSIGNED"):
        monkeypatch.delenv(name, raising=False)


def _order(client, user, plan, provider="razorpay"):
    client.login(user)
    r = client.post("/api/payments/create-order", json={"plan_id": plan.id, "provider": provider})
    assert r.status_code == 201, r.text
    return r.json()


def test_create_order_dev_mode_without_keys(client, make_user, plan, no_payment_env, db):
    u = make_user("pay_dev")
    for provider in ("razorpay", "stripe"):
        body = _order(client, u, plan, provider)
        assert body["order_id"].startswith("dev_order_")
        assert body["provider_key"] is None and body["amount"] == 9900 and body["status"] == "created"
    assert db.query(models.PaymentOrder).filter_by(user_id=u.id).count() == 2


def test_create_order_unknown_plan_is_404(client, make_user, no_payment_env):
    client.login(make_user("pay_404"))
    assert client.post("/api/payments/create-order", json={"plan_id": 999}).status_code == 404


def test_create_order_with_razorpay_keys_calls_provider(client, make_user, plan, monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_key")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "rzp_test_secret")
    calls = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id": "order_RZP123"}

    def _post(url, **kw):
        calls["url"], calls["kw"] = url, kw
        return _Resp()

    monkeypatch.setattr(payment_service.requests, "post", _post)
    body = _order(client, make_user("pay_rzp"), plan)
    assert body["order_id"] == "order_RZP123" and body["provider_key"] == "rzp_test_key"
    assert calls["url"] == "https://api.razorpay.com/v1/orders"
    assert calls["kw"]["json"]["amount"] == 9900 and calls["kw"]["auth"] == ("rzp_test_key", "rzp_test_secret")


def test_provider_failure_is_502_not_500(client, make_user, plan, monkeypatch):
    monkeypatch.setenv("RAZORPAY_KEY_ID", "k")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "s")

    def _boom(*a, **k):
        raise payment_service.requests.ConnectionError("down")

    monkeypatch.setattr(payment_service.requests, "post", _boom)
    client.login(make_user("pay_down"))
    assert client.post("/api/payments/create-order", json={"plan_id": plan.id}).status_code == 502


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b""])
def test_webhook_rejects_non_object_body_with_400(client, body):
    r = client.post("/api/payments/webhook", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_webhook_rejected_without_configured_secret(client, make_user, plan, no_payment_env, db):
    order = _order(client, make_user("pay_unsigned"), plan)
    r = client.post("/api/payments/webhook", json={"provider": "razorpay", "order_id": order["order_id"],
                                                   "event": "payment.captured"})
    assert r.status_code == 401
    assert db.query(models.PaymentOrder).filter_by(provider_order_id=order["order_id"]).one().status.value == "created"


def test_webhook_razorpay_signature(client, make_user, plan, no_payment_env, monkeypatch, db):
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec")
    order = _order(client, make_user("pay_rzp_wh"), plan)
    raw = json.dumps({"provider": "razorpay", "order_id": order["order_id"], "event": "payment.captured"}).encode()
    bad = client.post("/api/payments/webhook", content=raw,
                      headers={"Content-Type": "application/json", "X-Razorpay-Signature": "deadbeef"})
    assert bad.status_code == 401
    sig = hmac.new(b"whsec", raw, hashlib.sha256).hexdigest()
    ok = client.post("/api/payments/webhook", content=raw,
                     headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig})
    assert ok.status_code == 200, ok.text
    db.expire_all()
    assert db.query(models.PaymentOrder).filter_by(provider_order_id=order["order_id"]).one().status.value == "paid"


def test_webhook_stripe_signature(client, make_user, plan, no_payment_env, monkeypatch, db):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_s")
    order = _order(client, make_user("pay_stripe_wh"), plan, "stripe")
    raw = json.dumps({"provider": "stripe", "order_id": order["order_id"], "event": "payment_intent.succeeded"}).encode()
    t = int(time.time())
    v1 = hmac.new(b"whsec_s", f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    old = int(time.time()) - 3600
    stale = hmac.new(b"whsec_s", f"{old}.".encode() + raw, hashlib.sha256).hexdigest()
    hdr = {"Content-Type": "application/json"}
    assert client.post("/api/payments/webhook", content=raw,
                       headers={**hdr, "Stripe-Signature": f"t={old},v1={stale}"}).status_code == 401
    r = client.post("/api/payments/webhook", content=raw, headers={**hdr, "Stripe-Signature": f"t={t},v1={v1}"})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.query(models.PaymentOrder).filter_by(provider_order_id=order["order_id"]).one().status.value == "paid"


def test_update_reel_draft_with_visibility(client, make_user, db):
    u = make_user("draft_vis")
    d = models.ReelDraft(user_id=u.id, video_url="/static/reels/d.mp4")
    db.add(d)
    db.commit()
    client.login(u)
    r = client.put(f"/api/videos/drafts/{d.id}", json={"visibility": "private", "audience": "everyone",
                                                       "caption": "draft"})
    assert r.status_code == 200, r.text
    assert r.json()["visibility"] == "private"
    db.expire_all()
    assert db.get(models.ReelDraft, d.id).visibility == "private"


def test_unmute_requires_being_in_the_chat(client, make_user, follow):
    a, b, outsider = make_user("um_a"), make_user("um_b"), make_user("um_out")
    follow(b, a)
    client.login(a)
    cid = client.post("/api/chat/conversations", json={"participant_ids": [b.id]}).json()["id"]
    assert client.post(f"/api/chat/conversations/{cid}/mute").status_code == 200
    assert client.delete(f"/api/chat/conversations/{cid}/mute").status_code == 200
    client.login(outsider)
    assert client.delete(f"/api/chat/conversations/{cid}/mute").status_code == 403
    assert client.delete("/api/chat/conversations/999999/mute").status_code == 403

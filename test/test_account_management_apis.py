from datetime import datetime, timedelta, timezone

import pytest

from app import auth, models
from app.routers import auth_routes


@pytest.fixture

def account_otp_delivery(monkeypatch):
    """Return OTPs in test responses and prevent external SMS/email delivery."""
    monkeypatch.setattr(auth_routes, "DEBUG_RETURN_OTP", True)
    monkeypatch.setattr(auth_routes, "send_otp_email", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth_routes, "send_password_reset_email", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth_routes, "send_otp_sms", lambda *args, **kwargs: None)


def test_change_email_requires_otp_and_marks_new_email_verified(
    client, db, make_user, account_otp_delivery
):
    user = make_user("email_change_owner")
    user.is_email_verified = True
    db.commit()
    client.login(user)

    requested = client.post(
        "/api/auth/change-email/request",
        json={"email": "new-address@example.test"},
    )
    assert requested.status_code == 200
    otp = requested.json()["debug_otp"]

    verified = client.post(
        "/api/auth/change-email/verify",
        json={"email": "new-address@example.test", "otp": otp},
    )
    assert verified.status_code == 200
    assert user.email == "new-address@example.test"
    assert user.is_email_verified is True


def test_change_phone_requires_otp_and_marks_new_phone_verified(
    client, db, make_user, account_otp_delivery
):
    user = make_user("phone_change_owner")
    client.login(user)

    requested = client.post(
        "/api/auth/change-phone/request",
        json={"phone_number": "+919876543210"},
    )
    assert requested.status_code == 200
    otp = requested.json()["debug_otp"]

    verified = client.post(
        "/api/auth/change-phone/verify",
        json={"phone_number": "+919876543210", "otp": otp},
    )
    assert verified.status_code == 200
    assert user.phone_number == "+919876543210"
    assert user.is_phone_verified is True


def test_change_contact_rejects_identifier_used_by_another_user(
    client, make_user
):
    owner = make_user("contact_owner")
    other = make_user("contact_other")
    client.login(owner)

    response = client.post(
        "/api/auth/change-email/request",
        json={"email": other.email},
    )
    assert response.status_code == 409


def test_change_password_verifies_current_password_and_revokes_refresh_tokens(
    client, db, make_user
):
    user = make_user("password_change_owner")
    user.hashed_password = auth.hash_password("OldPassword123")
    db.add(
        models.RefreshToken(
            user_id=user.id,
            token_hash="refresh-hash-before-password-change",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            revoked=False,
        )
    )
    db.commit()
    client.login(user)

    response = client.post(
        "/api/auth/change-password",
        json={"current_password": "OldPassword123", "new_password": "NewPassword456"},
    )
    assert response.status_code == 200
    assert auth.verify_password("NewPassword456", user.hashed_password)
    token = db.query(models.RefreshToken).filter_by(user_id=user.id).one()
    assert token.revoked is True


def test_delete_account_requires_verified_contact_otp_and_password(
    client, db, make_user, account_otp_delivery
):
    user = make_user("delete_account_owner")
    user.hashed_password = auth.hash_password("DeletePassword123")
    user.is_email_verified = True
    db.add(
        models.RefreshToken(
            user_id=user.id,
            token_hash="refresh-hash-before-delete",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            revoked=False,
        )
    )
    db.add(models.DeviceToken(user_id=user.id, token="device-token-before-delete"))
    db.commit()
    old_user_id = user.id
    old_email = user.email
    client.login(user)

    requested = client.post(
        "/api/auth/delete-account/request",
        json={"channel": "email"},
    )
    assert requested.status_code == 200
    otp = requested.json()["debug_otp"]

    bad_password = client.post(
        "/api/auth/delete-account/confirm",
        json={
            "identifier": old_email,
            "otp": otp,
            "confirmation": "DELETE",
            "current_password": "wrong-password",
        },
    )
    assert bad_password.status_code == 400
    assert user.is_active is True

    deleted = client.post(
        "/api/auth/delete-account/confirm",
        json={
            "identifier": old_email,
            "otp": otp,
            "confirmation": "DELETE",
            "current_password": "DeletePassword123",
        },
    )
    assert deleted.status_code == 200
    assert user.is_active is False
    assert user.email is None
    assert user.phone_number is None
    assert user.hashed_password is None
    assert user.username.startswith(f"deleted_{old_user_id}_")
    assert db.query(models.RefreshToken).filter_by(user_id=old_user_id).one().revoked is True
    assert db.query(models.DeviceToken).filter_by(user_id=old_user_id).count() == 0


def test_delete_account_passwordless_user_can_confirm_with_otp(
    client, db, make_user, account_otp_delivery
):
    user = make_user("otp_only_delete_owner")
    user.hashed_password = None
    user.is_phone_verified = True
    user.phone_number = "+919876543211"
    db.commit()
    client.login(user)

    requested = client.post(
        "/api/auth/delete-account/request",
        json={"channel": "phone"},
    )
    assert requested.status_code == 200
    otp = requested.json()["debug_otp"]

    deleted = client.post(
        "/api/auth/delete-account/confirm",
        json={
            "identifier": "+919876543211",
            "otp": otp,
            "confirmation": "DELETE",
        },
    )
    assert deleted.status_code == 200
    assert user.is_active is False


def test_generic_otp_endpoint_does_not_expose_account_change_purposes(client):
    response = client.post(
        "/api/auth/request-otp",
        json={"identifier": "someone@example.test", "purpose": "delete_account"},
    )
    assert response.status_code == 400


# ==========================================================================
# Forgot password: secure 6-digit OTP delivered by the MSG91 Email API
# ==========================================================================
import logging
import re

from app.services import email_service


class _FakeResponse:
    def __init__(self, status_code, data):
        self.status_code, self._data, self.text = status_code, data, str(data)

    def json(self):
        return self._data


@pytest.fixture()
def msg91_email(monkeypatch):
    """MSG91 email configured; requests.post captured (no network)."""
    monkeypatch.setattr(email_service, "EMAIL_BACKEND", "auto")
    monkeypatch.setattr(email_service, "MSG91_AUTHKEY", "test-authkey")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_DOMAIN", "mail.backendup.test")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_FROM", "no-reply@mail.backendup.test")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_OTP_TEMPLATE_ID", "otp_template")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_RESET_TEMPLATE_ID", "reset_password_template")
    monkeypatch.setattr(auth_routes, "DEBUG_RETURN_OTP", True)      # still must not leak once MSG91 is set
    sent = {"calls": [], "reply": (200, {"status": "success", "hasError": False, "data": {"unique_id": "u-1"}})}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent["calls"].append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(*sent["reply"])
    monkeypatch.setattr(email_service.requests, "post", fake_post)
    return sent


def _otp_from(call) -> str:
    return call["json"]["recipients"][0]["variables"]["otp"]


def test_generate_otp_is_secure_six_digits():
    codes = {auth.generate_otp() for _ in range(200)}
    assert all(re.fullmatch(r"\d{6}", c) for c in codes) and len(codes) > 150
    assert auth.hash_otp("123456") != "123456" and auth.verify_otp_hash("123456", auth.hash_otp("123456"))


def test_forgot_password_sends_via_msg91_and_resets(client, db, make_user, msg91_email):
    user = make_user("fp_user")
    user.email = "fp.user@example.test"; user.is_email_verified = True
    user.hashed_password = auth.hash_password("OldPass#123"); db.commit()
    db.add(models.RefreshToken(user_id=user.id, token_hash="t" * 64,
                               expires_at=datetime.now(timezone.utc) + timedelta(days=1))); db.commit()

    r = client.post("/api/auth/forgot-password", json={"identifier": "fp.user@example.test"})
    assert r.status_code == 200 and r.json()["debug_otp"] is None       # never in the response with MSG91 on
    call = msg91_email["calls"][-1]
    assert call["url"] == "https://control.msg91.com/api/v5/email/send"
    assert call["headers"]["authkey"] == "test-authkey"
    assert call["json"]["template_id"] == "reset_password_template"
    assert call["json"]["domain"] == "mail.backendup.test"
    assert call["json"]["from"]["email"] == "no-reply@mail.backendup.test"
    assert call["json"]["recipients"][0]["to"] == [{"email": "fp.user@example.test"}]
    otp = _otp_from(call)
    assert re.fullmatch(r"\d{6}", otp)
    row = db.query(models.OTP).filter_by(identifier="fp.user@example.test").first()
    assert row.otp_hash != otp                                              # stored hashed

    assert client.post("/api/auth/reset-password", json={"identifier": "fp.user@example.test", "otp": "000000"
                       if otp != "000000" else "111111", "new_password": "NewPass#456"}).status_code == 400
    r = client.post("/api/auth/reset-password", json={"identifier": "fp.user@example.test", "otp": otp,
                                                      "new_password": "NewPass#456"})
    assert r.status_code == 200 and r.json()["message"] == "Password reset successfully"
    assert client.post("/api/auth/reset-password", json={"identifier": "fp.user@example.test", "otp": otp,
                                                         "new_password": "Again#789"}).status_code == 400   # single use
    db.refresh(user)
    assert auth.verify_password("NewPass#456", user.hashed_password)
    assert db.query(models.RefreshToken).filter_by(user_id=user.id, revoked=False).count() == 0
    login = client.post("/api/auth/login", json={"identifier": "fp.user@example.test", "password": "NewPass#456"})
    assert login.status_code == 200


def test_forgot_password_unknown_email_sends_nothing(client, msg91_email):
    r = client.post("/api/auth/forgot-password", json={"identifier": "nobody@example.test"})
    assert r.status_code == 200 and "If an account exists" in r.json()["message"]
    assert msg91_email["calls"] == []


def test_msg91_rejection_is_logged_without_the_code(client, db, make_user, msg91_email, caplog):
    user = make_user("fp_reject")
    user.email = "fp.reject@example.test"; db.commit()
    msg91_email["reply"] = (401, {"status": "fail", "hasError": True, "errors": {"authkey": ["Invalid authkey"]}})
    with caplog.at_level(logging.INFO):
        r = client.post("/api/auth/forgot-password", json={"identifier": "fp.reject@example.test"})
        # requirement change: a code MSG91 refused was never sent, so say so (was a silent 200)
        assert r.status_code == 503 and "couldn't send the code" in r.json()["message"]
        signup = client.post("/api/auth/request-otp", json={"identifier": "new.person@example.test", "purpose": "signup"})
        assert signup.status_code == 503 and "couldn't send the code" in signup.json()["message"]
    otps = [_otp_from(c) for c in msg91_email["calls"]]
    assert "Invalid authkey" in caplog.text and "HTTP 401" in caplog.text
    assert not any(code in caplog.text for code in otps)                    # the code is never logged
    # the undelivered code was dropped, so a retry isn't blocked by the cooldown
    assert db.query(models.OTP).filter_by(identifier="fp.reject@example.test").count() == 0
    msg91_email["reply"] = (200, {"hasError": False, "data": {"unique_id": "u-2"}})
    assert client.post("/api/auth/request-otp", json={"identifier": "new.person@example.test",
                                                      "purpose": "signup"}).status_code == 200


def test_email_not_configured_fails_loudly(client, db, make_user, monkeypatch, caplog):
    for name in ("MSG91_AUTHKEY", "MSG91_EMAIL_DOMAIN", "MSG91_EMAIL_FROM", "MSG91_EMAIL_OTP_TEMPLATE_ID",
                 "MSG91_EMAIL_RESET_TEMPLATE_ID", "SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD"):
        monkeypatch.setattr(email_service, name, None)
    monkeypatch.setattr(email_service, "EMAIL_BACKEND", "auto")
    with caplog.at_level(logging.ERROR):
        r = client.post("/api/auth/request-otp", json={"identifier": "nc.person@example.test", "purpose": "signup"})
    assert r.status_code == 503
    assert "no email backend configured" in caplog.text and "MSG91_EMAIL_DOMAIN" in caplog.text
    assert email_service.active_backend() is None


def test_msg91_from_address_must_match_domain(monkeypatch):
    monkeypatch.setattr(email_service, "MSG91_AUTHKEY", "k")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_DOMAIN", "mail.backendup.test")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_FROM", "no-reply@gmail.com")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_OTP_TEMPLATE_ID", "t")
    assert any("MSG91_EMAIL_FROM" in m for m in email_service.msg91_missing_settings())


# ==========================================================================
# Forgot password: 6-digit code by email or SMS (MSG91), verify step,
# expiry, attempts, reset
# ==========================================================================
from app.services import sms_service


@pytest.fixture()
def msg91_sms(monkeypatch):
    """MSG91 SMS (Send OTP API) configured; requests.post captured."""
    monkeypatch.setattr(sms_service, "SMS_BACKEND", "auto")
    monkeypatch.setattr(sms_service, "MSG91_AUTHKEY", "test-authkey")
    monkeypatch.setattr(sms_service, "MSG91_SMS_OTP_TEMPLATE_ID", "sms_otp_template")
    monkeypatch.setattr(sms_service, "MSG91_SMS_RESET_TEMPLATE_ID", "sms_reset_template")
    monkeypatch.setattr(auth_routes, "DEBUG_RETURN_OTP", True)      # must not leak once MSG91 SMS is set
    sent = {"calls": [], "reply": (200, {"type": "success", "request_id": "r-1"})}

    def fake_post(url, params=None, headers=None, timeout=None, **kw):
        sent["calls"].append({"url": url, "params": params, "headers": headers})
        return _FakeResponse(*sent["reply"])
    monkeypatch.setattr(sms_service.requests, "post", fake_post)
    return sent


def _email_user(db, make_user, name, email, password="OldPass#123"):
    user = make_user(name)
    user.email = email; user.is_email_verified = True
    user.hashed_password = auth.hash_password(password); db.commit()
    return user


def test_forgot_password_by_phone_sends_msg91_sms(client, db, make_user, msg91_sms):
    user = make_user("fp_phone")
    user.phone_number = "+919876543210"; user.hashed_password = auth.hash_password("OldPass#123"); db.commit()
    r = client.post("/api/auth/forgot-password", json={"identifier": "+919876543210"})
    assert r.status_code == 200 and r.json()["debug_otp"] is None and r.json()["expires_in_seconds"] == 300
    call = msg91_sms["calls"][-1]
    assert call["url"] == "https://control.msg91.com/api/v5/otp" and call["headers"]["authkey"] == "test-authkey"
    p = call["params"]
    assert p["template_id"] == "sms_reset_template" and p["mobile"] == "919876543210"
    assert re.fullmatch(r"\d{6}", p["otp"]) and p["otp_length"] == 6 and p["otp_expiry"] == 5
    r = client.post("/api/auth/reset-password", json={"identifier": "+919876543210", "otp": p["otp"],
                                                      "new_password": "NewPass#456"})
    assert r.status_code == 200
    db.refresh(user)
    assert auth.verify_password("NewPass#456", user.hashed_password)


def test_forgot_password_sms_rejected_is_503_and_code_dropped(client, db, make_user, msg91_sms, caplog):
    user = make_user("fp_phone_bad"); user.phone_number = "+919876500000"; db.commit()
    msg91_sms["reply"] = (200, {"type": "error", "message": "The provided flow ID or template ID is invalid."})
    with caplog.at_level(logging.INFO):
        r = client.post("/api/auth/forgot-password", json={"identifier": "+919876500000"})
    assert r.status_code == 503 and "couldn't send the code" in r.json()["message"]
    assert "template ID is invalid" in caplog.text
    assert msg91_sms["calls"][-1]["params"]["otp"] not in caplog.text          # code never logged
    assert db.query(models.OTP).filter_by(identifier="+919876500000").count() == 0


def test_forgot_password_sms_forced_but_not_configured_is_503(client, db, make_user, monkeypatch):
    monkeypatch.setattr(sms_service, "SMS_BACKEND", "msg91")
    monkeypatch.setattr(sms_service, "MSG91_SMS_OTP_TEMPLATE_ID", None)
    monkeypatch.setattr(sms_service, "MSG91_SMS_RESET_TEMPLATE_ID", None)
    # 503 whether or not the account exists (no enumeration)
    assert client.post("/api/auth/forgot-password", json={"identifier": "+919800000001"}).status_code == 503


def test_forgot_password_verify_step_then_reset_with_token(client, db, make_user, msg91_email):
    user = _email_user(db, make_user, "fp_verify", "fp.verify@example.test")
    client.post("/api/auth/forgot-password", json={"identifier": "fp.verify@example.test"})
    otp = _otp_from(msg91_email["calls"][-1])

    bad = client.post("/api/auth/forgot-password/verify", json={"identifier": "fp.verify@example.test",
                                                                "otp": "000000" if otp != "000000" else "111111"})
    assert bad.status_code == 400 and bad.json()["message"] == "Incorrect code"
    ok = client.post("/api/auth/forgot-password/verify", json={"identifier": "FP.Verify@example.test", "otp": otp})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["message"] == "Code verified" and body["identifier"] == "fp.verify@example.test"
    assert body["expires_in_seconds"] == 600 and len(body["reset_token"]) >= 40
    # the code itself is used up
    assert client.post("/api/auth/forgot-password/verify", json={"identifier": "fp.verify@example.test",
                                                                 "otp": otp}).status_code == 400
    r = client.post("/api/auth/reset-password", json={"identifier": "fp.verify@example.test",
                                                      "reset_token": body["reset_token"], "new_password": "NewPass#456"})
    assert r.status_code == 200 and r.json() == {"message": "Password reset successfully"}
    assert client.post("/api/auth/reset-password", json={"identifier": "fp.verify@example.test",
                                                         "reset_token": body["reset_token"],
                                                         "new_password": "Again#789"}).status_code == 400   # single use
    db.refresh(user)
    assert auth.verify_password("NewPass#456", user.hashed_password)


def test_forgot_password_code_expiry(client, db, make_user, msg91_email):
    _email_user(db, make_user, "fp_exp", "fp.exp@example.test")
    client.post("/api/auth/forgot-password", json={"identifier": "fp.exp@example.test"})
    otp = _otp_from(msg91_email["calls"][-1])
    row = db.query(models.OTP).filter_by(identifier="fp.exp@example.test", is_used=False).one()
    assert 290 <= (row.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds() <= 300
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1); db.commit()
    r = client.post("/api/auth/reset-password", json={"identifier": "fp.exp@example.test", "otp": otp,
                                                      "new_password": "NewPass#456"})
    assert r.status_code == 400 and r.json()["message"] == "Code has expired. Request a new one."


def test_forgot_password_token_expiry(client, db, make_user, msg91_email):
    _email_user(db, make_user, "fp_texp", "fp.texp@example.test")
    client.post("/api/auth/forgot-password", json={"identifier": "fp.texp@example.test"})
    token = client.post("/api/auth/forgot-password/verify", json={
        "identifier": "fp.texp@example.test", "otp": _otp_from(msg91_email["calls"][-1])}).json()["reset_token"]
    row = db.query(models.OTP).filter_by(identifier="fp.texp@example.test", is_used=False).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1); db.commit()
    r = client.post("/api/auth/reset-password", json={"identifier": "fp.texp@example.test", "reset_token": token,
                                                      "new_password": "NewPass#456"})
    assert r.status_code == 400 and "expired" in r.json()["message"]


def test_forgot_password_attempt_limit_and_resend(client, db, make_user, msg91_email):
    _email_user(db, make_user, "fp_att", "fp.att@example.test")
    client.post("/api/auth/forgot-password", json={"identifier": "fp.att@example.test"})
    first = _otp_from(msg91_email["calls"][-1])
    wrong = "000000" if first != "000000" else "111111"
    # within the cooldown: no new code is sent, the first one stays valid
    r = client.post("/api/auth/forgot-password", json={"identifier": "fp.att@example.test"})
    assert r.status_code == 200 and len(msg91_email["calls"]) == 1
    for _ in range(auth_routes.OTP_MAX_ATTEMPTS):
        assert client.post("/api/auth/forgot-password/verify", json={"identifier": "fp.att@example.test",
                                                                     "otp": wrong}).status_code == 400
    r = client.post("/api/auth/forgot-password/verify", json={"identifier": "fp.att@example.test", "otp": first})
    assert r.status_code == 429 and "Too many incorrect attempts" in r.json()["message"]
    # after the cooldown a new code replaces the old one
    db.query(models.OTP).filter_by(identifier="fp.att@example.test").update(
        {"created_at": datetime.now(timezone.utc) - timedelta(minutes=2)}); db.commit()
    client.post("/api/auth/forgot-password", json={"identifier": "fp.att@example.test"})
    second = _otp_from(msg91_email["calls"][-1])
    assert len(msg91_email["calls"]) == 2
    r = client.post("/api/auth/reset-password", json={"identifier": "fp.att@example.test", "otp": second,
                                                      "new_password": "NewPass#456"})
    assert r.status_code == 200


@pytest.mark.parametrize("body,fragment", [
    ({"identifier": "x@example.test", "otp": "12345", "new_password": "NewPass#456"}, "6-digit"),
    ({"identifier": "x@example.test", "otp": "12ab56", "new_password": "NewPass#456"}, "6-digit"),
    ({"identifier": "x@example.test", "new_password": "NewPass#456"}, "otp or reset_token"),
    ({"identifier": "x@example.test", "otp": "123456", "reset_token": "t" * 43, "new_password": "NewPass#456"}, "not both"),
    ({"identifier": "x@example.test", "otp": "123456", "new_password": "weak"}, "assword"),
    ({"identifier": "not-an-email", "otp": "123456", "new_password": "NewPass#456"}, ""),
])
def test_reset_password_validation(client, body, fragment):
    r = client.post("/api/auth/reset-password", json=body)
    assert r.status_code == 400 and fragment in r.json()["message"], r.text


def test_reset_code_is_six_digits_even_if_otp_length_differs(client, db, make_user, msg91_email, monkeypatch):
    monkeypatch.setattr(auth, "OTP_LENGTH", 4)
    _email_user(db, make_user, "fp_len", "fp.len@example.test")
    client.post("/api/auth/forgot-password", json={"identifier": "fp.len@example.test"})
    assert re.fullmatch(r"\d{6}", _otp_from(msg91_email["calls"][-1]))
    r = client.post("/api/auth/forgot-password/verify", json={"identifier": "fp.len@example.test", "otp": "12 34 56"})
    assert r.status_code == 400 and r.json()["message"] in ("Incorrect code",)      # spaces stripped, then checked

"""Step-by-step signup, and the older sign-up / login requests it must not change."""
import io
import logging
import re
import smtplib
from datetime import date, datetime, timedelta, timezone

import pytest
import requests
from PIL import Image
from sqlalchemy import create_engine, inspect, text

from app import models, schema_sync
from app.auth import get_current_user, get_current_user_optional, hash_password, verify_password
from app.main import app
from app.routers import auth_routes, signup_routes
from app.services import email_service, signup_service, sms_service

EMAIL, PHONE = "new.person@example.test", "+919876543210"
PASSWORD = "Signup-test-1"
DETAILS = {"full_name": "New Person", "date_of_birth": "2000-01-15"}
A = "/api/auth"


@pytest.fixture()
def api(client, monkeypatch):
    """The real token check, and every code that is sent (client.codes)."""
    app.dependency_overrides.pop(get_current_user)
    app.dependency_overrides.pop(get_current_user_optional)
    client.codes = []
    monkeypatch.setattr(auth_routes, "send_otp_email", lambda to, otp: client.codes.append((to, otp)))
    monkeypatch.setattr(auth_routes, "send_otp_sms", lambda to, otp, reset=False: client.codes.append((to, otp)))
    monkeypatch.setattr(sms_service, "SMS_BACKEND", "console")
    return client


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _start(api, identifier=EMAIL):
    r = api.post(f"{A}/register", json={"identifier": identifier})
    assert r.status_code == 201, r.text
    return api.codes[-1][1]


def _verify(api, identifier, otp, purpose="signup"):
    return api.post(f"{A}/verify-otp", json={"identifier": identifier, "otp": otp, "purpose": purpose})


def _session(api, identifier=EMAIL):
    r = _verify(api, identifier, _start(api, identifier))
    assert r.status_code == 200, r.text
    return _bearer(r.json()["signup_token"])


def _details(api, h, **changes):
    return api.put(f"{A}/signup/personal-details", headers=h, json={**DETAILS, **changes})


def _password(api, h, password=PASSWORD, confirm=None):
    return api.put(f"{A}/signup/password", headers=h,
                   json={"password": password, "confirm_password": password if confirm is None else confirm})


def _username(api, h, username="new_person"):
    return api.put(f"{A}/signup/username", headers=h, json={"username": username})


def _ready(api, identifier=EMAIL, username="new_person"):
    h = _session(api, identifier)
    for r in (_details(api, h), _password(api, h), _username(api, h, username)):
        assert r.status_code == 200, r.text
    return h


def _complete(api, h):
    return api.post(f"{A}/signup/complete", headers=h)


def _png():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, "PNG")
    return out.getvalue()


def _age_codes(db, seconds):
    for row in db.query(models.OTP):
        row.created_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    db.commit()


@pytest.mark.parametrize("identifier, phone, email", [(EMAIL, None, EMAIL), ("98765 43210", PHONE, None)])
def test_whole_signup(api, db, identifier, phone, email):
    r = api.post(f"{A}/register", json={"identifier": identifier})
    assert r.status_code == 201
    assert r.json() == {"message": "Enter the code we sent to continue your signup", "identifier": phone or email,
                        "expires_in_seconds": auth_routes.OTP_EXPIRE_MINUTES * 60, "debug_otp": None}
    assert db.query(models.User).count() == 0

    r = _verify(api, identifier, api.codes[-1][1])
    assert r.status_code == 200 and "access_token" not in r.json()
    assert r.json()["next_step"] == "personal_details" and not r.json()["can_complete"]
    assert db.query(models.User).count() == 0
    h = _bearer(r.json()["signup_token"])

    assert _details(api, h, gender="other").json()["next_step"] == "password"
    r = _password(api, h)
    assert r.json()["next_step"] == "username" and r.json()["password_set"] is True
    assert PASSWORD not in r.text and "$2" not in r.text
    assert api.post(f"{A}/check-username", json={"username": "New_Person"}).json()["available"] is True
    r = _username(api, h, "New_Person")
    assert r.json()["username"] == "new_person" and r.json()["can_complete"] and r.json()["next_step"] == "profile"
    r = api.post(f"{A}/signup/avatar", headers=h, files={"file": ("me.png", _png(), "image/png")})
    assert r.status_code == 200 and (avatar := r.json()["avatar_url"])
    assert api.put(f"{A}/signup/bio", headers=h, json={"bio": " Hello "}).json()["bio"] == "Hello"
    status = api.get(f"{A}/signup", headers=h).json()
    assert status["full_name"] == "New Person" and status["missing_steps"] == []

    r = _complete(api, h)
    assert r.status_code == 201
    done = r.json()
    assert done["signup_completed"] is True and done["next_screen"] == "home" and done["token_type"] == "bearer"
    assert done["user"]["username"] == "new_person" and "$2" not in r.text and PASSWORD not in r.text
    profile = done["profile"]
    assert (profile["full_name"], profile["bio"], profile["avatar_url"], profile["gender"]) == (
        "New Person", "Hello", avatar, "other")

    user = db.query(models.User).one()
    assert (user.phone_number, user.email, user.date_of_birth) == (phone, email, date(2000, 1, 15))
    assert (user.is_phone_verified, user.is_email_verified) == (bool(phone), bool(email))
    assert verify_password(PASSWORD, user.hashed_password)
    assert db.query(models.PendingSignup).count() == 0

    me = api.get(f"{A}/me", headers=_bearer(done["access_token"]))                 # the tokens work
    assert me.status_code == 200 and me.json() == done["user"]
    assert api.get(f"/api/users/{user.id}", headers=_bearer(done["access_token"])).json() == profile
    assert api.get("/api/posts/feed", headers=_bearer(done["access_token"])).status_code == 200
    assert api.post(f"{A}/refresh-token", json={"refresh_token": done["refresh_token"]}).status_code == 200
    for login in (identifier, "new_person"):
        r = api.post(f"{A}/login", json={"identifier": login, "password": PASSWORD})
        assert r.status_code == 200 and set(r.json()) == {"access_token", "refresh_token", "token_type", "user"}


def test_profile_picture_and_bio_can_be_skipped(api):
    r = _complete(api, _ready(api))
    assert r.status_code == 201
    assert (r.json()["profile"]["avatar_url"], r.json()["profile"]["bio"], r.json()["profile"]["gender"]) == (None,) * 3


@pytest.mark.parametrize("identifier", ["", "not-an-email", "12345", "a@b", None])
def test_register_needs_a_valid_phone_or_email(api, identifier):
    assert api.post(f"{A}/register", json={"identifier": identifier}).status_code == 400
    assert api.post(f"{A}/register", json={}).status_code == 400
    r = api.post(f"{A}/register", json={"identifier": "not-an-email"})
    assert r.json()["message"] == "This does not look like a valid phone number"
    assert not api.codes


def test_registered_phone_or_email_is_refused(api, make_user):
    user = make_user("taken")
    r = api.post(f"{A}/register", json={"identifier": user.email.upper()})
    assert r.status_code == 409 and r.json() == {"message": "An account with this email/phone number already exists"}
    assert not api.codes


def test_wrong_code_and_attempt_limit(api, db):
    otp = _start(api)
    wrong = "000000" if otp != "000000" else "111111"
    for _ in range(auth_routes.OTP_MAX_ATTEMPTS):
        r = _verify(api, EMAIL, wrong)
        assert r.status_code == 400 and r.json() == {"message": "Incorrect code"}
    assert _verify(api, EMAIL, otp).status_code == 429                              # even the right one now
    assert _verify(api, EMAIL, otp).status_code == 400
    assert db.query(models.User).count() == 0


def test_expired_code(api, db):
    otp = _start(api)
    db.query(models.OTP).one().expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    r = _verify(api, EMAIL, otp)
    assert r.status_code == 400 and r.json() == {"message": "Code has expired. Request a new one."}


def test_code_works_once(api):
    otp = _start(api)
    assert _verify(api, EMAIL, otp).status_code == 200
    r = _verify(api, EMAIL, otp)
    assert r.status_code == 400 and r.json() == {"message": "No active code for this request. Request a new one."}


def test_resend_cooldown_and_old_code(api, db):
    first = _start(api)
    for path, body in (("request-otp", {"identifier": EMAIL, "purpose": "signup"}), ("register", {"identifier": EMAIL})):
        r = api.post(f"{A}/{path}", json=body)
        assert r.status_code == 429 and r.json()["message"].startswith("Please wait ")
    _age_codes(db, auth_routes.OTP_RESEND_COOLDOWN_SECONDS + 1)
    r = api.post(f"{A}/request-otp", json={"identifier": EMAIL, "purpose": "signup"})
    assert r.status_code == 200 and len(api.codes) == 2
    second = api.codes[-1][1]
    if first != second:
        assert _verify(api, EMAIL, first).status_code == 400
    assert "signup_token" in _verify(api, EMAIL, second).json()


@pytest.mark.parametrize("change, message", [
    ({"full_name": None}, "full_name is required"),
    ({"full_name": "   "}, "full_name is required"),
    ({"full_name": "x" * 101}, "full_name: String should have at most 100 characters"),
    ({"date_of_birth": None}, "date_of_birth is required"),
    ({"date_of_birth": "31-02-2000"}, "date_of_birth must be a valid date (YYYY-MM-DD)"),
    ({"date_of_birth": "2999-01-01"}, "Date of birth can't be in the future"),
    ({"date_of_birth": str(date.today() - timedelta(days=12 * 365))}, "You must be at least 13 years old to sign up"),
    ({"gender": "robot"}, None),
])
def test_wrong_personal_details(api, change, message):
    h = _session(api)
    r = _details(api, h, **change)
    assert r.status_code == 400 and (message is None or r.json() == {
        "message": message, "errors": [{"field": next(iter(change)), "message": message}]})
    for missing in DETAILS:
        r = api.put(f"{A}/signup/personal-details", headers=h, json={k: v for k, v in DETAILS.items() if k != missing})
        assert r.status_code == 400 and r.json()["message"] == f"{missing} is required"


@pytest.mark.parametrize("gender", ["male", "female", "other", "prefer_not_to_say", None])
def test_gender_values(api, gender):
    assert _details(api, _session(api), gender=gender).json()["gender"] == gender


@pytest.mark.parametrize("password, confirm, message", [
    (PASSWORD, "Something-else-1", "Password and confirm password do not match"),
    ("a1b2", None, "Password must be at least 8 characters long"),
    ("onlyletters", None, "Password must contain at least one letter and one number"),
    ("1234567890", None, "Password must contain at least one letter and one number"),
    ("a1" * 37, None, "Password must be at most 72 bytes long"),
])
def test_wrong_passwords(api, db, password, confirm, message):
    h = _session(api)
    _details(api, h)
    r = _password(api, h, password, confirm)
    assert r.status_code == 400 and r.json() == {
        "message": message, "errors": [{"field": "confirm_password" if "match" in message else "password", "message": message}]}
    assert db.query(models.PendingSignup).one().hashed_password is None


def test_wrong_and_taken_usernames(api, make_user):
    make_user("taken")
    h = _session(api)
    _details(api, h), _password(api, h)
    for bad in ("", "a", "ab", "has space", "_start", "end.", "x" * 31, "emoji😀name"):
        assert _username(api, h, bad).status_code == 400, bad
        assert api.post(f"{A}/check-username", json={"username": bad}).status_code == 400, bad
    r = _username(api, h, "TAKEN")
    assert r.status_code == 409 and r.json() == {"message": "Username is already taken"}
    check = api.post(f"{A}/check-username", json={"username": "taken"}).json()
    assert check["available"] is False and check["suggestions"]


def test_steps_cannot_be_skipped(api, db):
    h = _session(api)
    for r in (_password(api, h), _username(api, h), api.put(f"{A}/signup/bio", headers=h, json={"bio": "x"}),
              api.post(f"{A}/signup/avatar", headers=h, files={"file": ("a.png", _png(), "image/png")}),
              _complete(api, h)):
        assert r.status_code == 409 and r.json() == {"message": "Complete the personal_details step first"}
    _details(api, h)
    assert _username(api, h).json() == {"message": "Complete the password step first"}
    _password(api, h)
    assert _complete(api, h).json() == {"message": "Complete the username step first"}
    assert db.query(models.User).count() == 0
    _username(api, h)
    assert _details(api, h, full_name="Changed").status_code == 200                 # going back is fine
    assert _complete(api, h).json()["profile"]["full_name"] == "Changed"


def test_signup_token_is_checked(api, db, make_user):
    h = _ready(api)
    for headers, message in ((None, "Not authenticated"),
                             (_bearer("nope"), "This signup session is invalid, expired or already completed")):
        for r in (api.get(f"{A}/signup", headers=headers), _complete(api, headers),
                  api.put(f"{A}/signup/bio", headers=headers, json={"bio": "x"})):
            assert r.status_code == 401 and r.json() == {"message": message}
    assert api.get(f"{A}/me", headers=h).status_code == 401                         # it is no login token
    token = h["Authorization"].split()[1]
    assert token not in str([c for c in db.execute(text("select * from pending_signups"))])
    db.query(models.PendingSignup).one().session_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert _complete(api, h).status_code == 401
    assert db.query(models.User).count() == 0


def test_expired_signup_is_resumed_with_a_new_code(api, db):
    old = _ready(api)
    db.query(models.PendingSignup).one().session_expires_at = datetime.now(timezone.utc) - timedelta(days=3)
    _age_codes(db, 3600)
    h = _session(api)
    assert api.get(f"{A}/signup", headers=old).status_code == 401                   # replaced by the new token
    assert api.get(f"{A}/signup", headers=h).json()["username"] == "new_person"
    assert _complete(api, h).status_code == 201


def test_complete_works_once(api, db):
    h = _ready(api)
    assert _complete(api, h).status_code == 201
    r = _complete(api, h)
    assert r.status_code == 401
    assert db.query(models.User).count() == 1
    assert api.post(f"{A}/register", json={"identifier": EMAIL}).status_code == 409


def test_username_or_email_taken_before_completing(api, db, make_user):
    first, second = _ready(api, EMAIL, "same_name"), _ready(api, PHONE, "same_name")
    assert _complete(api, first).status_code == 201
    r = _complete(api, second)
    assert r.status_code == 409 and r.json() == {"message": "Username is already taken"}
    assert _username(api, second, "other_name").status_code == 200                  # still open
    user = make_user("phone_owner")
    user.phone_number = PHONE
    db.commit()
    r = _complete(api, second)
    assert r.status_code == 409 and r.json() == {"message": "An account with this email/phone number already exists"}


def test_profile_picture_is_checked_and_replaced(api, monkeypatch):
    deleted = []
    monkeypatch.setattr(signup_routes, "delete_media_file", deleted.append)
    h = _ready(api)
    for name, data, kind in (("a.txt", b"hello", "text/plain"), ("a.png", b"not an image", "image/png")):
        assert api.post(f"{A}/signup/avatar", headers=h, files={"file": (name, data, kind)}).status_code == 400
    urls = [api.post(f"{A}/signup/avatar", headers=h, files={"file": ("a.png", _png(), "image/png")}).json()["avatar_url"]
            for _ in range(2)]
    assert deleted == urls[:1]
    assert api.put(f"{A}/signup/bio", headers=h, json={"bio": "x" * 151}).status_code == 400
    assert _complete(api, h).json()["profile"]["avatar_url"] == urls[1]


def test_phone_code_that_cannot_be_sent(api, db, monkeypatch, caplog):
    """SMS_BACKEND=auto without MSG91 only logs the code: this signup says so
    instead. The MSG91 widget can still verify the number."""
    monkeypatch.setattr(sms_service, "SMS_BACKEND", "auto")
    monkeypatch.setattr(sms_service, "MSG91_SMS_OTP_TEMPLATE_ID", None)
    with caplog.at_level(logging.DEBUG):
        for path in ("register", "request-otp"):
            assert api.post(f"{A}/{path}", json={"identifier": PHONE}).status_code == 503
    assert not api.codes and "code is" not in caplog.text
    monkeypatch.setattr(auth_routes, "verify_msg91_access_token", lambda token: "919876543210")
    r = api.post(f"{A}/verify-msg91-token", json={"access_token": "widget-token"})
    assert r.status_code == 200 and r.json()["next_step"] == "personal_details"
    assert db.query(models.User).count() == 0


@pytest.mark.parametrize("backend, problem, status", [
    ("smtp", None, 503),                                                  # no provider configured
    ("smtp", smtplib.SMTPAuthenticationError(535, b"refused"), 502),
    ("smtp", ConnectionRefusedError(), 502),
    ("smtp", TimeoutError(), 504),
    ("msg91", requests.ConnectionError(), 502),
    ("msg91", requests.ReadTimeout(), 504),
])
def test_email_provider_failure(api, db, monkeypatch, caplog, backend, problem, status):
    sent = []

    def fail(*args, **kwargs):
        sent.append(re.search(r"\b\d{6}\b", str(args) + str(kwargs))[0])
        raise problem

    monkeypatch.setattr(auth_routes, "send_otp_email", email_service.send_otp_email)
    monkeypatch.setattr(email_service, "EMAIL_BACKEND", backend)
    for name in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "MSG91_AUTHKEY", "MSG91_EMAIL_OTP_TEMPLATE_ID"):
        monkeypatch.setattr(email_service, name, problem and "x")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_DOMAIN", "example.com")
    monkeypatch.setattr(email_service, "MSG91_EMAIL_FROM", "a@example.com")
    monkeypatch.setattr(email_service, "_send_via_smtp", fail)
    monkeypatch.setattr(email_service.requests, "post", fail)
    with caplog.at_level(logging.DEBUG):
        r = api.post(f"{A}/register", json={"identifier": EMAIL})
    assert (r.status_code, r.json()) == (
        status, {"message": "We couldn't send the code right now. Please try again in a moment."})
    assert len(sent) == (problem is not None) and "email_service" in caplog.text
    assert not any(code in caplog.text for code in sent)
    assert db.query(models.OTP).count() == 0              # a retry is not blocked by the cooldown
    monkeypatch.setattr(auth_routes, "send_otp_email", lambda to, otp: api.codes.append((to, otp)))
    assert _start(api)


def test_all_in_one_phone_signup_without_sms_does_not_log_the_code(api, monkeypatch, caplog):
    monkeypatch.setattr(auth_routes, "send_otp_sms", sms_service.send_otp_sms)
    monkeypatch.setattr(sms_service, "SMS_BACKEND", "auto")
    monkeypatch.setattr(sms_service, "MSG91_SMS_OTP_TEMPLATE_ID", None)
    with caplog.at_level(logging.DEBUG):
        r = api.post(f"{A}/register", json={
            "identifier": PHONE, "username": "asha.rao", "password": "Test-pass-123",
            "confirm_password": "Test-pass-123", "date_of_birth": "2000-01-15"})
    assert r.status_code == 201
    assert "SMS not sent" in caplog.text and "code is" not in caplog.text


def test_nothing_secret_in_the_log(api, caplog):
    with caplog.at_level(logging.DEBUG):
        h = _ready(api)
        _complete(api, h)
    for secret in (api.codes[-1][1], PASSWORD, h["Authorization"].split()[1]):
        assert secret not in caplog.text


# ---- what older apps send ----

OLD = {"username": "old_app", "identifier": EMAIL, "password": "oldpassword", "confirm_password": "oldpassword",
       "date_of_birth": "1999-05-05"}


def test_all_in_one_register_still_works(api, db):
    r = api.post(f"{A}/register", json=OLD)
    assert r.status_code == 201 and r.json()["message"] == "Enter the code we sent to finish creating your account"
    r = _verify(api, EMAIL, api.codes[-1][1])
    assert r.status_code == 200 and set(r.json()) == {"access_token", "refresh_token", "token_type", "user"}
    assert r.json()["user"]["username"] == "old_app"
    for field in OLD:
        r = api.post(f"{A}/register", json={k: v for k, v in {**OLD, "identifier": PHONE}.items() if k != field})
        assert r.status_code == 400 and r.json() == {
            "message": f"{field} is required", "errors": [{"field": field, "message": f"{field} is required"}]}


def test_code_login_still_creates_or_opens_an_account(api, db):
    for _ in range(2):
        r = api.post(f"{A}/request-otp", json={"identifier": EMAIL, "purpose": "login"})
        assert r.status_code == 200
        r = _verify(api, EMAIL, api.codes[-1][1], "login")
        assert r.status_code == 200 and r.json()["user"]["username"] == "newperson"
        _age_codes(db, 3600)
    assert db.query(models.User).count() == 1


def test_mixing_old_and_new_signup(api, db):
    """Neither kind of signup can slip data into the other one."""
    api.post(f"{A}/register", json=OLD)
    _age_codes(db, 3600)
    h = _session(api)
    status = api.get(f"{A}/signup", headers=h).json()
    assert status["username"] is None and status["password_set"] is False
    _details(api, h)
    r = api.post(f"{A}/register", json=OLD)                                         # somebody else, perhaps
    assert r.status_code == 409 and r.json() == {
        "message": "A signup for this email/phone number is already in progress"}
    assert api.get(f"{A}/signup", headers=h).json()["full_name"] == "New Person"
    db.query(models.PendingSignup).one().session_expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    _age_codes(db, 3600)
    assert api.post(f"{A}/register", json=OLD).status_code == 201                   # given up long ago
    assert api.get(f"{A}/signup", headers=h).status_code == 401
    assert _verify(api, EMAIL, api.codes[-1][1]).json()["user"]["username"] == "old_app"
    assert db.query(models.User).one().full_name is None


def test_existing_user_login_and_profile_unchanged(api, db, make_user):
    user = make_user("existing")
    user.hashed_password = hash_password("existing-pass")
    db.commit()
    r = api.post(f"{A}/login", json={"identifier": "existing", "password": "existing-pass"})
    assert r.status_code == 200
    h = _bearer(r.json()["access_token"])
    assert api.post(f"{A}/login", json={"identifier": "existing", "password": "wrong"}).status_code == 401
    r = api.put(f"/api/users/{user.id}", headers=h, json={"full_name": "Ex Isting", "bio": "hi", "gender": "non_binary"})
    assert r.status_code == 200 and r.json()["gender"] == "non_binary"
    r = api.patch("/v1/me/personal-details", headers=h, json={"gender": "other"})
    assert r.status_code == 200 and r.json()["gender"] == "other"


def test_existing_pending_signups_table_gets_the_new_columns():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE pending_signups (id INTEGER PRIMARY KEY, identifier VARCHAR(255))"))
        conn.execute(text("INSERT INTO pending_signups (identifier) VALUES ('a@example.test'), ('b@example.test')"))
    schema_sync.sync_schema(engine)
    assert {"full_name", "bio", "avatar_url", "session_expires_at", "session_token_hash"} <= {
        c["name"] for c in inspect(engine).get_columns("pending_signups")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM pending_signups")).scalar() == 2
    assert schema_sync.sync_schema(engine) == []


# ---- what is wrong with a /register request ----

@pytest.mark.parametrize("change,errors", [
    ({"username": "", "password": " ", "date_of_birth": ""},
     {"username": "username is required", "password": "password is required",
      "date_of_birth": "date_of_birth is required"}),
    ({"identifier": None}, {"identifier": "identifier is required"}),
    ({"confirm_password": ""}, {"confirm_password": "confirm_password is required"}),
    ({"confirm_password": "different1"}, {"confirm_password": "Password and confirm password do not match"}),
    ({"username": "z"}, {"username": "Username must be at least 3 characters long"}),
    ({"username": 5}, {"username": "username must be text"}),
    ({"password": "short"}, {"password": "Password must be at least 8 characters long"}),
    ({"date_of_birth": "31/12/1999"}, {"date_of_birth": "date_of_birth must be a valid date (YYYY-MM-DD)"}),
    ({"gender": "robot"}, {"gender": None}),
])
def test_register_names_every_wrong_field(api, change, errors):
    r = api.post(f"{A}/register", json={**OLD, **change})
    body = r.json()
    assert r.status_code == 400 and body["message"] == body["errors"][0]["message"]
    assert [e["field"] for e in body["errors"]] == list(errors)
    assert all(errors[e["field"]] in (None, e["message"]) for e in body["errors"])
    assert not api.codes


@pytest.mark.parametrize("email", ["a@b", "a@", "@b.com", "a b@c.com", "a..b@c.com", ".a@c.com", "a@c..com",
                                   "a@c.1", "<a@c.com>", "x" * 250 + "@e.com"])
def test_register_refuses_a_wrong_email(api, email):
    for body in ({"identifier": email}, {**OLD, "identifier": email}):
        r = api.post(f"{A}/register", json=body)
        assert r.status_code == 400 and r.json()["errors"] == [
            {"field": "identifier", "message": "This does not look like a valid email address"}]


@pytest.mark.parametrize("email", ["a@b.co", "First.Last+tag@sub.example-site.com", "o'neil_1@example.travel"])
def test_register_accepts_normal_emails(api, email):
    r = api.post(f"{A}/register", json={"identifier": f"  {email} "})
    assert r.status_code == 201 and r.json()["identifier"] == email.lower()


def test_register_with_only_an_email_ignores_null_fields(api):
    r = api.post(f"{A}/register", json={**dict.fromkeys(OLD), "identifier": EMAIL})
    assert r.status_code == 201 and r.json()["message"] == "Enter the code we sent to continue your signup"


def test_register_without_a_json_object(api):
    for sent in ({"data": OLD}, {"content": "{x", "headers": {"Content-Type": "application/json"}}, {}):
        r = api.post(f"{A}/register", **sent)
        assert r.status_code == 400 and r.json()["message"] == "Send the fields as JSON (Content-Type: application/json)"


def test_register_refuses_taken_email_phone_and_username(api, make_user, db):
    user = make_user("dup")
    user.phone_number = "+919876500001"
    db.commit()
    taken = {"message": "An account with this email/phone number already exists"}
    for identifier in (user.email.upper(), "98765 00001"):
        for body in ({"identifier": identifier}, {**OLD, "identifier": identifier}):
            r = api.post(f"{A}/register", json=body)
            assert r.status_code == 409 and r.json() == taken
    r = api.post(f"{A}/register", json={**OLD, "username": user.username.upper()})
    assert r.status_code == 409 and "username" in r.json()["message"].lower()

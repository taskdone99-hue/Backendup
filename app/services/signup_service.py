"""Step-by-step signup, kept in `pending_signups` until it is completed.

    POST /api/auth/register {"identifier"}   -> row opened, code sent
    POST /api/auth/verify-otp                -> signup token
    PUT  /api/auth/signup/...                -> one step each
    POST /api/auth/signup/complete           -> the User row, row deleted

`session_expires_at` is only set on these rows; a row without it comes from the
all-in-one /register request and behaves as it always did.
"""
import os
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import OTP_EXPIRE_MINUTES, _hash_refresh_token, bearer_scheme
from app.database import get_db
from app.services.media_service import delete_media_file

# How long after the code was verified the signup can be continued.
SIGNUP_SESSION_EXPIRE_MINUTES = int(os.getenv("SIGNUP_SESSION_EXPIRE_MINUTES", "60"))


def reset(pending: models.PendingSignup) -> None:
    """Forget everything entered so far."""
    if pending.avatar_url:
        delete_media_file(pending.avatar_url)
    for field in ("username", "hashed_password", "date_of_birth", "gender", "full_name", "bio",
                  "avatar_url", "session_expires_at", "session_token_hash"):
        setattr(pending, field, None)


def start(db: Session, identifier: str, channel: models.OTPChannel) -> models.PendingSignup:
    """Open the row for this phone number / email and hold its lock, so two
    taps send one code. What its verified owner already entered is kept."""
    pending = lock(db, identifier)
    if pending is None:
        db.add(models.PendingSignup(identifier=identifier, channel=channel, session_expires_at=_expiry()))
        db.commit()
        return lock(db, identifier)
    if pending.session_expires_at is None:
        reset(pending)  # /register data nobody has proved to own
    renew(pending)
    return pending


def renew(pending: models.PendingSignup) -> None:
    """A new code is going out: an expired session is open again, but only
    for the token that code will give."""
    if pending.session_expires_at is None or _utc(pending.session_expires_at) < datetime.now(timezone.utc):
        pending.session_token_hash = None
        pending.session_expires_at = _expiry()


def is_open(pending: models.PendingSignup) -> bool:
    """While a code or token of this signup can still be used, an all-in-one
    /register must not replace it: the owner's code would then confirm an
    account with somebody else's password."""
    return pending.session_expires_at is not None and (
        _utc(pending.session_expires_at) + timedelta(minutes=OTP_EXPIRE_MINUTES) > datetime.now(timezone.utc))


def lock(db: Session, identifier: str) -> models.PendingSignup | None:
    db.rollback()  # read after the lock, not from an older snapshot
    return (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.identifier == identifier)
        .populate_existing().with_for_update().first()
    )


def open_session(db: Session, pending: models.PendingSignup) -> schemas.SignupSessionResponse:
    """The phone number / email was just verified: give out a signup token
    (only its hash is stored). An earlier token stops working."""
    token = secrets.token_urlsafe(48)
    pending.session_token_hash = _hash_refresh_token(token)
    pending.session_expires_at = _expiry()
    response = schemas.SignupSessionResponse(
        **status_of(pending, "Code verified. Continue your signup."),
        signup_token=token,
        expires_in_seconds=SIGNUP_SESSION_EXPIRE_MINUTES * 60,
    )
    db.commit()
    return response


def current_signup(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> models.PendingSignup:
    """The signup this token belongs to, locked until the request ends, so
    repeated and simultaneous requests are handled one after the other."""
    headers = {"WWW-Authenticate": "Bearer"}
    if credentials is None or not credentials.credentials:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers)
    pending = (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.session_token_hash == _hash_refresh_token(credentials.credentials))
        .with_for_update().first()
    )
    if pending is None or _utc(pending.session_expires_at) < datetime.now(timezone.utc):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "This signup session is invalid, expired or already completed", headers)
    return pending


def missing_steps(pending: models.PendingSignup) -> list[str]:
    """Mandatory steps still to do, in order."""
    done = {
        "personal_details": bool(pending.full_name and pending.date_of_birth),
        "password": bool(pending.hashed_password),
        "username": bool(pending.username),
    }
    return [step for step, ok in done.items() if not ok]


def require_before(pending: models.PendingSignup, step: str) -> None:
    """409 when a mandatory step before `step` is not done yet."""
    missing = missing_steps(pending)
    if missing and missing[0] != step and (
            step not in schemas.SIGNUP_STEPS
            or schemas.SIGNUP_STEPS.index(missing[0]) < schemas.SIGNUP_STEPS.index(step)):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Complete the {missing[0]} step first")


def status_of(pending: models.PendingSignup, message: str) -> dict:
    missing = missing_steps(pending)
    return {
        "message": message,
        "identifier": pending.identifier,
        "full_name": pending.full_name,
        "date_of_birth": pending.date_of_birth,
        "gender": pending.gender,
        "password_set": bool(pending.hashed_password),
        "username": pending.username,
        "avatar_url": pending.avatar_url,
        "bio": pending.bio,
        "missing_steps": missing,
        "next_step": missing[0] if missing else "profile",
        "can_complete": not missing,
    }


def _expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=SIGNUP_SESSION_EXPIRE_MINUTES)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

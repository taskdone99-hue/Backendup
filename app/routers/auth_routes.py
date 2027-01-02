import os
import re

from fastapi import HTTPException
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.database import get_db, retry_on_conflict
from app import models, schemas
from app.models import OTPChannel, OTPPurpose
from app.auth import (
    generate_otp,
    hash_otp,
    verify_otp_hash,
    otp_expiry_time,
    hash_password,
    verify_password,
    create_access_token,
    create_refresh_token,
    get_valid_refresh_token,
    revoke_refresh_token,
    get_current_user,
    OTP_EXPIRE_MINUTES,
    OTP_RESEND_COOLDOWN_SECONDS,
    OTP_MAX_ATTEMPTS,
)
from app.services import signup_service, sms_service
from app.services.sms_service import SmsDeliveryError, send_otp_sms
from app.services import email_service
from app.services.email_service import EmailDeliveryError, send_otp_email, send_password_reset_email
from app.services.msg91_service import (
    verify_msg91_access_token,
    MSG91ConfigError,
    MSG91VerificationError,
    MSG91APIError,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

DEBUG_RETURN_OTP = os.getenv("DEBUG_RETURN_OTP", "false").lower() == "true"


def _debug_otp(otp: str | None, channel: OTPChannel) -> str | None:
    """The code in the API response is a local-development aid only: never
    returned once real email delivery (MSG91 / SMTP) is configured, so a
    server can't hand out password-reset codes to whoever asks."""
    if not (DEBUG_RETURN_OTP and otp):
        return None
    if channel == OTPChannel.email and email_service.delivery_configured():
        return None
    if channel == OTPChannel.phone and sms_service.delivery_configured(reset=True):
        return None
    return otp


# Password-reset codes are always 6 digits, whatever OTP_LENGTH says.
RESET_OTP_LENGTH = 6
# After POST /forgot-password/verify: how long the reset_token stays valid.
RESET_TOKEN_EXPIRE_MINUTES = 10


# ---- internal helpers ----

def _get_user_by_identifier(db: Session, identifier: str, channel: OTPChannel):
    if channel == OTPChannel.email:
        return db.query(models.User).filter(models.User.email == identifier).first()
    return db.query(models.User).filter(models.User.phone_number == identifier).first()


def _username_taken(db: Session, username: str) -> bool:
    return db.query(models.User).filter(models.User.username == username).first() is not None


def _generate_placeholder_username(db: Session, identifier: str) -> str:
    """
    Only used for the passwordless OTP-only path (verify-otp for an identifier
    that has never registered a username). Derives a starting point from the
    identifier, then appends a random suffix until it's unique — the user can
    change it later.
    """
    base = re.sub(r"[^a-z0-9]", "", identifier.split("@")[0].lower()) or "user"
    base = base[:20]
    candidate = base
    while _username_taken(db, candidate):
        candidate = f"{base}_{secrets.token_hex(3)}"
    return candidate


def _issue_otp(db: Session, identifier: str, channel: OTPChannel, purpose: OTPPurpose) -> str:
    """Creates and sends a fresh OTP, enforcing the resend cooldown. Returns the raw OTP."""
    now = datetime.now(timezone.utc)

    recent = (
        db.query(models.OTP)
        .filter(models.OTP.identifier == identifier, models.OTP.purpose == purpose)
        .order_by(models.OTP.created_at.desc())
        .first()
    )
    if recent is not None:
        recent_created = recent.created_at
        if recent_created.tzinfo is None:
            recent_created = recent_created.replace(tzinfo=timezone.utc)
        seconds_since = (now - recent_created).total_seconds()
        if seconds_since < OTP_RESEND_COOLDOWN_SECONDS:
            wait_for = int(OTP_RESEND_COOLDOWN_SECONDS - seconds_since)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Please wait {wait_for}s before requesting another code",
            )

    # Invalidate any previous unused OTPs for this identifier + purpose
    db.query(models.OTP).filter(
        models.OTP.identifier == identifier,
        models.OTP.purpose == purpose,
        models.OTP.is_used == False,
    ).update({"is_used": True})

    otp = generate_otp(RESET_OTP_LENGTH if purpose == OTPPurpose.reset_password else None)
    record = models.OTP(
        identifier=identifier,
        channel=channel,
        purpose=purpose,
        otp_hash=hash_otp(otp),
        expires_at=otp_expiry_time(),
    )
    db.add(record)
    db.commit()

    try:
        if channel == OTPChannel.email:
            if purpose == OTPPurpose.reset_password:
                send_password_reset_email(identifier, otp)
            else:
                send_otp_email(identifier, otp)
        else:
            send_otp_sms(identifier, otp, reset=purpose == OTPPurpose.reset_password)
    except (EmailDeliveryError, SmsDeliveryError) as exc:
        # The code never reached the user: drop it (so the resend cooldown
        # doesn't block a retry) and say so. email_service logged why,
        # without the code.
        db.delete(record)
        db.commit()
        raise HTTPException(
            # signup: 502 refused / unreachable, 503 not configured, 504 timeout
            status_code=exc.status_code if purpose == OTPPurpose.signup else status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We couldn't send the code right now. Please try again in a moment.",
        )

    return otp


def _issue_signup_otp(db: Session, pending: models.PendingSignup) -> str:
    """Code for the step-by-step signup. Without an SMS provider the shared
    sender only writes the code to the server log: say that it wasn't sent,
    unless SMS_BACKEND=console asks for that. (The signup stays open, so the
    MSG91 widget + /verify-msg91-token can still verify the number.)"""
    if (pending.channel == OTPChannel.phone and sms_service.SMS_BACKEND != "console"
            and not sms_service.delivery_configured()):
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We couldn't send the code right now. Please try again in a moment.",
        )
    return _issue_otp(db, pending.identifier, pending.channel, OTPPurpose.signup)


def _consume_otp(db: Session, identifier: str, purpose: OTPPurpose, otp: str) -> models.OTP:
    """Validates and marks an OTP as used, raising HTTPException on any failure."""
    now = datetime.now(timezone.utc)

    otp_record = (
        db.query(models.OTP)
        .filter(
            models.OTP.identifier == identifier,
            models.OTP.purpose == purpose,
            models.OTP.is_used == False,
        )
        .order_by(models.OTP.created_at.desc())
        # locked: simultaneous guesses are all counted, and a code works once
        .populate_existing().with_for_update().first()
    )

    if otp_record is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active code for this request. Request a new one.",
        )

    expires_at = otp_record.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if now > expires_at:
        otp_record.is_used = True
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Code has expired. Request a new one.",
        )

    if otp_record.attempts >= OTP_MAX_ATTEMPTS:
        otp_record.is_used = True
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect attempts. Request a new code.",
        )

    if not verify_otp_hash(otp, otp_record.otp_hash):
        otp_record.attempts += 1
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect code",
        )

    otp_record.is_used = True
    db.commit()
    return otp_record


def _issue_token_pair(db: Session, user: models.User) -> schemas.TokenResponse:
    access_token = create_access_token(data={"sub": str(user.id)})
    refresh_token = create_refresh_token(db, user.id)
    return schemas.TokenResponse(
        access_token=access_token, refresh_token=refresh_token, user=user
    )


def _finalize_verified_identifier(
    db: Session, identifier: str, channel: OTPChannel
) -> schemas.TokenResponse | schemas.SignupSessionResponse:
    """
    Shared find-or-create-user + issue-JWT logic for anything that has
    already independently confirmed ownership of `identifier` (a local
    OTP check, or MSG91's verifyAccessToken). Same behavior /verify-otp
    has always had: an existing account for this identifier logs in;
    otherwise a new account is created (from a matching PendingSignup if
    /register was called first, or a placeholder-username account
    otherwise), matching Instagram's passwordless-first-login pattern.
    A step-by-step signup gets its signup token instead: no account exists
    until POST /api/auth/signup/complete.
    """
    user = _get_user_by_identifier(db, identifier, channel)
    is_new_user = user is None

    if user is None:
        pending = (
            db.query(models.PendingSignup)
            .filter(models.PendingSignup.identifier == identifier)
            .first()
        )

        if pending is not None and pending.session_expires_at is not None:
            return signup_service.open_session(db, pending)

        if pending is not None:
            username = pending.username

            if _username_taken(db, username):
                username = _generate_placeholder_username(db, username)

            user = models.User(
                username=username,
                hashed_password=pending.hashed_password,
                date_of_birth=pending.date_of_birth,
                gender=pending.gender,
            )

            db.delete(pending)

        else:
            user = models.User(
                username=_generate_placeholder_username(db, identifier)
            )

        if channel == OTPChannel.email:
            user.email = identifier
        else:
            user.phone_number = identifier

        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # Race condition: another request created this exact account
            # (unique constraint on phone_number/email/username) between
            # our lookup above and this commit — not a real failure, just
            # two near-simultaneous verifications of the same identifier.
            # Roll back and use whichever row won, instead of erroring out.
            db.rollback()
            user = _get_user_by_identifier(db, identifier, channel)
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="An account with this identifier already exists",
                )
        except SQLAlchemyError as e:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="A database error occurred — please try again shortly.",
            ) from e
        else:
            db.refresh(user)

    if channel == OTPChannel.email:
        user.is_email_verified = True
    else:
        user.is_phone_verified = True

    try:
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="A database error occurred — please try again shortly.",
        ) from e
    db.refresh(user)

    return _issue_token_pair(db, user)
import random

def _generate_username_suggestions(db: Session, base: str, count: int = 4) -> list[str]:
    suggestions = []
    candidates = [
        f"{base}{random.randint(10, 999)}",
        f"{base}_{random.randint(1, 99)}",
        f"the_{base}",
        f"{base}_official",
        f"real_{base}",
        f"{base}{random.randint(1000, 9999)}",
    ]
    for candidate in candidates:
        if len(suggestions) >= count:
            break
        if not _username_taken(db, candidate):
            suggestions.append(candidate)
    return suggestions
# ---- Username availability -
@router.post("/check-username", response_model=schemas.CheckUsernameResponse)
def check_username(payload: schemas.CheckUsernameRequest, db: Session = Depends(get_db)):
    taken = _username_taken(db, payload.username)
    suggestions = _generate_username_suggestions(db, payload.username) if taken else None
    return schemas.CheckUsernameResponse(
        username=payload.username,
        available=not taken,
        message="Username is available" if not taken else "Username is already taken",
        suggestions=suggestions,
    ) 
# ---- Register (steps 1-4: username -> identifier -> password -> DOB) ----

@router.post("/register", response_model=schemas.OTPResponse, status_code=status.HTTP_201_CREATED)
@retry_on_conflict
def register(
    payload: schemas.RegisterBody = Body(discriminator=schemas.REGISTER_KIND),
    db: Session = Depends(get_db),
):
    """With only `identifier`: step 1 of the step-by-step signup
    (app/services/signup_service.py). With all fields: everything at once."""
    identifier, channel = schemas.normalize_identifier(payload.identifier)

    existing = _get_user_by_identifier(db, identifier, channel)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email/phone number already exists",
        )

    if isinstance(payload, schemas.SignupStartRequest):
        otp = _issue_signup_otp(db, signup_service.start(db, identifier, channel))
        return schemas.OTPResponse(
            message="Enter the code we sent to continue your signup",
            identifier=identifier,
            expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
            debug_otp=_debug_otp(otp, channel),
        )

    if _username_taken(db, payload.username):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username is already taken",
        )

    # Store (or overwrite) the pending signup — the real account isn't
    # created until the OTP below is verified.
    pending = signup_service.lock(db, identifier)
    if pending is None:
        pending = models.PendingSignup(identifier=identifier)
        db.add(pending)
    elif signup_service.is_open(pending):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A signup for this email/phone number is already in progress",
        )
    elif pending.session_expires_at is not None:
        signup_service.reset(pending)  # replaces an expired step-by-step signup

    pending.channel = channel
    pending.username = payload.username
    pending.hashed_password = hash_password(payload.password)
    pending.date_of_birth = payload.date_of_birth
    pending.gender = payload.gender
    db.commit()

    otp = _issue_otp(db, identifier, channel, OTPPurpose.signup)

    return schemas.OTPResponse(
        message="Enter the code we sent to finish creating your account",
        identifier=identifier,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=_debug_otp(otp, channel),
    )


# ---- Login ----
# ---- Login ----

@router.post("/login", response_model=schemas.TokenResponse)
def login(payload: schemas.LoginRequest, db: Session = Depends(get_db)):
    identifier = payload.identifier.strip()

    # Try email or phone first
    try:
        normalized, channel = schemas.normalize_identifier(identifier)
        user = _get_user_by_identifier(db, normalized, channel)
    except ValueError:
        # If it's not an email or phone, treat it as a username
        user = (
            db.query(models.User)
            .filter(models.User.username == identifier)
            .first()
        )

    invalid_credentials = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect username/email/phone number or password",
    )

    if user is None or not user.hashed_password:
        raise invalid_credentials

    if not verify_password(payload.password, user.hashed_password):
        raise invalid_credentials

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been deactivated",
        )
    if user.is_suspended:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been suspended",
        )

    return _issue_token_pair(db, user)


# ---- Refresh token ----

@router.post("/refresh-token", response_model=schemas.AccessTokenResponse)
def refresh_token(payload: schemas.RefreshTokenRequest, db: Session = Depends(get_db)):
    record = get_valid_refresh_token(db, payload.refresh_token)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )

    user = db.query(models.User).filter(models.User.id == record.user_id).first()
    if user is None or not user.is_active or user.is_suspended:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired refresh token"
        )

    access_token = create_access_token(data={"sub": str(user.id)})
    return schemas.AccessTokenResponse(access_token=access_token)


# ---- Logout ----

@router.post("/logout", response_model=schemas.MessageResponse)
def logout(payload: schemas.LogoutRequest, db: Session = Depends(get_db)):
    record = get_valid_refresh_token(db, payload.refresh_token)
    if record is not None:
        user_id = record.user_id
        revoke_refresh_token(db, record)
        # Logged out on the last device: none of them may show pushes any more.
        # (Other sessions still open: the app removes its own token with
        # DELETE /api/notifications/device-token.)
        still_open = db.query(models.RefreshToken.id).filter(
            models.RefreshToken.user_id == user_id, models.RefreshToken.revoked.is_(False),
            models.RefreshToken.expires_at > datetime.now(timezone.utc),
        ).first()
        if still_open is None:
            db.query(models.DeviceToken).filter(models.DeviceToken.user_id == user_id).delete(synchronize_session=False)
            db.commit()
    # Always respond success — logout is idempotent and shouldn't leak whether
    # the token existed.
    return schemas.MessageResponse(message="Logged out successfully")


# ---- Forgot / Reset password ----

def _require_reset_delivery(channel: OTPChannel) -> None:
    """503 for everyone (account or not) when codes can't be delivered at
    all, so the app doesn't say "code sent" when nothing can be sent."""
    if channel == OTPChannel.email and email_service.active_backend(reset=True) is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="We couldn't send the code right now. Please try again in a moment.")
    if channel == OTPChannel.phone and sms_service.active_backend(reset=True) is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="We couldn't send the code right now. Please try again in a moment.")


@router.post("/forgot-password", response_model=schemas.OTPResponse)
def forgot_password(payload: schemas.ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Step 1: send a 6-digit reset code by email (MSG91 Email) or SMS
    (MSG91 Send OTP). Valid for OTP_EXPIRE_MINUTES; requesting a new code
    invalidates the previous one; one request per OTP_RESEND_COOLDOWN_SECONDS.

    The reply is the same whether or not an account exists. Within the resend
    cooldown no new code is sent and the previous one stays valid. 503 when
    the provider can't take the code (it was not sent; try again)."""
    identifier, channel = schemas.normalize_identifier(payload.identifier)
    _require_reset_delivery(channel)
    user = _get_user_by_identifier(db, identifier, channel)

    # Always return a generic success response, whether or not the account
    # exists, so this endpoint can't be used to enumerate registered accounts.
    debug_otp = None
    if user is not None:
        try:
            otp = _issue_otp(db, identifier, channel, OTPPurpose.reset_password)
        except HTTPException as exc:
            if exc.status_code != status.HTTP_429_TOO_MANY_REQUESTS:
                raise          # provider failure: the code was NOT sent — say so
            otp = None         # resend cooldown: the previous code is still valid
        debug_otp = _debug_otp(otp, channel)

    return schemas.OTPResponse(
        message="If an account exists for this email/phone number, a reset code has been sent",
        identifier=identifier,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=debug_otp,
    )


@router.post("/forgot-password/verify", response_model=schemas.ResetCodeVerifiedResponse)
def verify_reset_code(payload: schemas.VerifyResetCodeRequest, db: Session = Depends(get_db)):
    """Step 2 (optional, for an "Enter code" screen): check the 6-digit code.
    The code is used up and a one-time `reset_token` (valid
    RESET_TOKEN_EXPIRE_MINUTES) is returned; send it to /reset-password
    instead of the code. Apps that send the code straight to /reset-password
    can skip this step."""
    identifier, channel = schemas.normalize_identifier(payload.identifier)
    _consume_otp(db, identifier, OTPPurpose.reset_password, payload.otp)
    if _get_user_by_identifier(db, identifier, channel) is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect code")
    token = secrets.token_urlsafe(32)
    db.add(models.OTP(
        identifier=identifier, channel=channel, purpose=OTPPurpose.reset_password, otp_hash=hash_otp(token),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=RESET_TOKEN_EXPIRE_MINUTES),
    ))
    db.commit()
    return schemas.ResetCodeVerifiedResponse(
        message="Code verified", identifier=identifier, reset_token=token,
        expires_in_seconds=RESET_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/reset-password", response_model=schemas.MessageResponse)
def reset_password(payload: schemas.ResetPasswordRequest, db: Session = Depends(get_db)):
    """Step 3: set the new password with the 6-digit `otp` (one call) or the
    `reset_token` from /forgot-password/verify. Signs out every existing
    session (refresh tokens are revoked)."""
    identifier, channel = schemas.normalize_identifier(payload.identifier)

    # Validate the OTP before checking the user, so response timing/behavior
    # doesn't reveal whether an account exists for this identifier.
    _consume_otp(db, identifier, OTPPurpose.reset_password, payload.reset_token or payload.otp)

    user = _get_user_by_identifier(db, identifier, channel)
    if user is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect code")

    user.hashed_password = hash_password(payload.new_password)
    db.commit()

    # Reset revokes all existing refresh tokens, so anyone with an old session
    # is signed out once the password changes.
    db.query(models.RefreshToken).filter(
        models.RefreshToken.user_id == user.id, models.RefreshToken.revoked == False
    ).update({"revoked": True})
    db.commit()

    return schemas.MessageResponse(message="Password reset successfully")


# ---- OTP request / verify (email or phone; signup, login, or verification) ----

@router.post("/request-otp", response_model=schemas.OTPResponse)
def request_otp(payload: schemas.RequestOTPRequest, db: Session = Depends(get_db)):
    if payload.purpose not in ("signup", "login", "reset_password"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This OTP purpose is available only through its authenticated account endpoint",
        )
    identifier, channel = schemas.normalize_identifier(payload.identifier)
    pending = signup_service.lock(db, identifier) if payload.purpose == "signup" else None
    if pending is not None and pending.session_expires_at is not None:
        signup_service.renew(pending)
        otp = _issue_signup_otp(db, pending)
    else:
        otp = _issue_otp(db, identifier, channel, OTPPurpose(payload.purpose))

    return schemas.OTPResponse(
        message="OTP sent successfully",
        identifier=identifier,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=_debug_otp(otp, channel),
    )


@router.post("/verify-otp", response_model=schemas.TokenResponse | schemas.SignupSessionResponse)
def verify_otp(
    payload: schemas.VerifyOTPRequest,
    db: Session = Depends(get_db)
):
    """
    Local-OTP-table verification (email always; phone for flows that
    still use a locally issued code, e.g. forgot-password-by-phone).
    Real phone login/signup now goes through the MSG91 OTP Widget and
    POST /api/auth/verify-msg91-token instead — see that endpoint.
    """
    if payload.purpose not in ("signup", "login"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This OTP purpose cannot be used for sign-in verification",
        )
    identifier, channel = schemas.normalize_identifier(payload.identifier)

    _consume_otp(db, identifier, OTPPurpose(payload.purpose), payload.otp)

    return _finalize_verified_identifier(db, identifier, channel)


# ---- MSG91 OTP Widget verification (phone login/signup) ----

@router.post("/verify-msg91-token", response_model=schemas.TokenResponse | schemas.SignupSessionResponse)
def verify_msg91_token(
    payload: schemas.MSG91VerifyTokenRequest,
    db: Session = Depends(get_db),
):
    """
    Completes phone login/signup once the frontend's MSG91 OTP Widget has
    already sent + verified the OTP client-side and handed us its
    access-token. We independently confirm that token with MSG91's
    verifyAccessToken API (server-to-server, using MSG91_AUTHKEY — never
    exposed to the frontend) before trusting it for anything.
    """
    try:
        raw_identifier = verify_msg91_access_token(payload.access_token)
    except MSG91ConfigError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Phone verification is not configured",
        ) from e
    except MSG91VerificationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired access token",
        ) from e
    except MSG91APIError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Couldn't verify the code right now — please try again shortly.",
        ) from e

    # MSG91 typically reports a mobile number as digits with the country
    # code but no leading '+' (e.g. "919876543210"); normalize_identifier's
    # phone parsing needs the '+' to read that as country-code-included
    # rather than a local number. Email contact points come back as-is.
    if "@" in raw_identifier:
        candidate = raw_identifier
    else:
        candidate = raw_identifier if raw_identifier.startswith("+") else f"+{raw_identifier}"

    try:
        identifier, channel = schemas.normalize_identifier(candidate)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="MSG91 returned an unrecognized identifier",
        ) from e

    return _finalize_verified_identifier(db, identifier, channel)


# ---- Current user ----

@router.get("/me", response_model=schemas.UserOut)
def read_current_user(current_user: models.User = Depends(get_current_user)):
    return current_user


# ---- Change password (logged-in user, knows their current password) ----
# Different from forgot-password/reset-password above, which are for
# someone who's locked out and proves ownership via OTP instead.

@router.post("/change-password", response_model=schemas.MessageResponse)
def change_password(
    payload: schemas.ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if not current_user.hashed_password or not verify_password(
        payload.current_password, current_user.hashed_password
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect"
        )

    current_user.hashed_password = hash_password(payload.new_password)
    db.commit()

    # Same as reset-password: changing the password signs out every other
    # session.
    db.query(models.RefreshToken).filter(
        models.RefreshToken.user_id == current_user.id, models.RefreshToken.revoked == False
    ).update({"revoked": True})
    db.commit()

    return schemas.MessageResponse(message="Password changed successfully")

# ---- Change verified email / phone (authenticated + OTP to the new contact) ----

def _ensure_contact_available(
    db: Session, identifier: str, channel: OTPChannel, current_user: models.User
) -> None:
    existing = _get_user_by_identifier(db, identifier, channel)
    if existing is not None and existing.id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address or phone number is already linked to another account",
        )
    current_value = current_user.email if channel == OTPChannel.email else current_user.phone_number
    if current_value == identifier:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This is already your current contact information",
        )


def _revoke_user_refresh_tokens(db: Session, user_id: int) -> None:
    db.query(models.RefreshToken).filter(
        models.RefreshToken.user_id == user_id,
        models.RefreshToken.revoked == False,
    ).update({"revoked": True}, synchronize_session=False)


@router.post("/change-email/request", response_model=schemas.OTPResponse)
def request_change_email(
    payload: schemas.ChangeEmailRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _ensure_contact_available(db, payload.email, OTPChannel.email, current_user)
    otp = _issue_otp(db, payload.email, OTPChannel.email, OTPPurpose.change_email)
    return schemas.OTPResponse(
        message="Verification code sent to the new email address",
        identifier=payload.email,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=_debug_otp(otp, OTPChannel.email),
    )


@router.post("/change-email/verify", response_model=schemas.MessageResponse)
def verify_change_email(
    payload: schemas.VerifyChangeEmailRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _ensure_contact_available(db, payload.email, OTPChannel.email, current_user)
    _consume_otp(db, payload.email, OTPPurpose.change_email, payload.otp)
    current_user.email = payload.email
    current_user.is_email_verified = True
    try:
        _revoke_user_refresh_tokens(db, current_user.id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already linked to another account",
        ) from exc
    return schemas.MessageResponse(message="Email address updated and verified successfully")


@router.post("/change-phone/request", response_model=schemas.OTPResponse)
def request_change_phone(
    payload: schemas.ChangePhoneRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _ensure_contact_available(db, payload.phone_number, OTPChannel.phone, current_user)
    otp = _issue_otp(db, payload.phone_number, OTPChannel.phone, OTPPurpose.change_phone)
    return schemas.OTPResponse(
        message="Verification code sent to the new phone number",
        identifier=payload.phone_number,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=_debug_otp(otp, OTPChannel.phone),
    )


@router.post("/change-phone/verify", response_model=schemas.MessageResponse)
def verify_change_phone(
    payload: schemas.VerifyChangePhoneRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _ensure_contact_available(db, payload.phone_number, OTPChannel.phone, current_user)
    _consume_otp(db, payload.phone_number, OTPPurpose.change_phone, payload.otp)
    current_user.phone_number = payload.phone_number
    current_user.is_phone_verified = True
    try:
        _revoke_user_refresh_tokens(db, current_user.id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This phone number is already linked to another account",
        ) from exc
    return schemas.MessageResponse(message="Phone number updated and verified successfully")


# ---- Delete account (OTP confirmation + current password when configured) ----

@router.post("/delete-account/request", response_model=schemas.OTPResponse)
def request_delete_account(
    payload: schemas.DeleteAccountOTPRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if payload.channel == OTPChannel.email:
        identifier = current_user.email
        verified = current_user.is_email_verified
    else:
        identifier = current_user.phone_number
        verified = current_user.is_phone_verified

    if not identifier or not verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose a verified email address or phone number to receive the deletion code",
        )

    otp = _issue_otp(db, identifier, payload.channel, OTPPurpose.delete_account)
    return schemas.OTPResponse(
        message="Account deletion verification code sent",
        identifier=identifier,
        expires_in_seconds=OTP_EXPIRE_MINUTES * 60,
        debug_otp=_debug_otp(otp, payload.channel),
    )


@router.post("/delete-account/confirm", response_model=schemas.MessageResponse)
def confirm_delete_account(
    payload: schemas.DeleteAccountConfirmRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    identifier, channel = schemas.normalize_identifier(payload.identifier)
    expected_identifier = current_user.email if channel == OTPChannel.email else current_user.phone_number
    is_verified = current_user.is_email_verified if channel == OTPChannel.email else current_user.is_phone_verified
    if identifier != expected_identifier or not is_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The deletion code must be sent to a verified contact on your account",
        )

    if current_user.hashed_password:
        if not payload.current_password or not verify_password(
            payload.current_password, current_user.hashed_password
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Current password is required and must be correct to delete this account",
            )

    _consume_otp(db, identifier, OTPPurpose.delete_account, payload.otp)

    # This project has many historical/content foreign keys without ON DELETE
    # CASCADE. Keep the user row as an anonymized tombstone to preserve referential
    # integrity and accounting/chat history, but remove login/contact/profile PII.
    current_user.is_active = False
    current_user.username = f"deleted_{current_user.id}_{secrets.token_hex(4)}"
    current_user.phone_number = None
    current_user.email = None
    current_user.hashed_password = None
    current_user.date_of_birth = None
    current_user.gender = None
    current_user.full_name = None
    current_user.bio = None
    current_user.avatar_url = None
    current_user.is_private = True
    current_user.is_phone_verified = False
    current_user.is_email_verified = False
    current_user.business_name = None
    current_user.business_category = None
    current_user.business_description = None

    _revoke_user_refresh_tokens(db, current_user.id)
    db.query(models.DeviceToken).filter(
        models.DeviceToken.user_id == current_user.id
    ).delete(synchronize_session=False)
    db.commit()

    return schemas.MessageResponse(
        message=(
            "Account deactivated and personal profile details removed. "
            "Previously shared content, messages, and legally required transaction records may be retained."
        )
    )

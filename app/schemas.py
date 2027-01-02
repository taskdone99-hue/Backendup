from __future__ import annotations

import os
import re
from datetime import date, datetime, timezone
from typing import Annotated, Any, Literal

import phonenumbers
from pydantic import AliasChoices, BaseModel, BeforeValidator, Discriminator, Field, Tag, field_validator, model_serializer, model_validator
from pydantic_core import PydanticCustomError

from app.services import admob_service, chat_option_service
from app.services.engagement import UID_MODELS, check_public_id
from app.services.video_settings_service import normalize_age_restriction, normalize_language

from app.models import (
    DevicePlatform,
    Gender,
    MediaType,
    ReelAudience,
    ReelAgeRestriction,
    ReelVisibility,
    MembershipInterval,
    MembershipStatus,
    NotificationType,
    TagPermission,
    OTPChannel,
    PaymentProvider,
    PaymentStatus,
    SavedItemType,
    ShareContentType,
    AccountType,
    EarningSourceType,
    CollaborationStatus,
    BrandCollaborationStatus,
    LiveStatus,
    ReportTargetType,
    ReportReason,
    ReportStatus,
    ReportAction,
)

PASSWORD_MIN_LENGTH = int(os.getenv("PASSWORD_MIN_LENGTH", "8"))
# Matches Instagram's own minimum signup age.
MIN_SIGNUP_AGE_YEARS = int(os.getenv("MIN_SIGNUP_AGE_YEARS", "13"))
# Region assumed for phone numbers submitted without a country code / '+'
# prefix (e.g. "9876543210" instead of "+919876543210"). Numbers that DO
# include a country code still work exactly as before — this is only a
# fallback for numbers that don't.
DEFAULT_PHONE_REGION = os.getenv("DEFAULT_PHONE_REGION", "IN")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# New signups only (an existing account must still be able to log in): no
# empty part ("a..b@c.com", ".a@c.com"), no quotes or brackets, a real ending.
_EMAIL_PART = r"[^@\s.()<>\[\],;:\\\"]+"
_SIGNUP_EMAIL_RE = re.compile(
    rf"{_EMAIL_PART}(?:\.{_EMAIL_PART})*@{_EMAIL_PART}(?:\.{_EMAIL_PART})*\.[^\W\d_][\w-]*[^\W_]")
# Letters, numbers, periods, and underscores only; must start and end with a
# letter or number (no leading/trailing punctuation) — same shape as
# Instagram's own username rules.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._]{1,28}[A-Za-z0-9])?$")


# ---- Which post / reel / video a request is about ------------------------
# CLAUDE.md "ID and Save Rules": `target_type` + `target_id`, where target_id
# is a UID string for a reel / video and a numeric id for everything else.
# Field names from before that rule are still read, but never a numeric reel
# or video id.
_OLD_ID_NAMES = {   # old field -> the target_type it implies (None: none)
    "target_uid": None, "content_uid": None, "content_id": None,
    "reel_uid": "reel", "reel_id": "reel", "video_uid": "video",
    "shared_post_id": "post", "shared_reel_id": "reel", "shared_reel_uid": "reel", "shared_video_uid": "video",
}


def _target_from_old_names(data):
    """Rename the old id fields of a request body to target_type / target_id."""
    if not isinstance(data, dict):
        return data
    data = dict(data)
    types = {n: data.pop(n) for n in ("target_type", "content_type") if n in data}
    ids = {n: data.pop(n) for n in ("target_id", *_OLD_ID_NAMES) if n in data}
    type_values = {str(getattr(v, "value", v)): v for v in types.values() if v is not None}
    for name, value in ids.items():
        if value is not None and _OLD_ID_NAMES.get(name):
            type_values.setdefault(_OLD_ID_NAMES[name], _OLD_ID_NAMES[name])
    id_values = {str(v): v for v in ids.values() if v is not None}
    if len(type_values) > 1 or len(id_values) > 1:
        raise PydanticCustomError("content_ref", "Send one target_type and one target_id")
    if types or type_values:
        data["target_type"] = next(iter(type_values.values()), None)
    if ids:
        data["target_id"] = next(iter(id_values.values()), None)
    return data


class _TargetRef(BaseModel):
    """Shared checks for every body with target_type / target_id."""

    @model_validator(mode="before")
    @classmethod
    def _read_old_names(cls, data):
        return _target_from_old_names(data)

    @field_validator("target_id", mode="before", check_fields=False)
    @classmethod
    def _check_target_id(cls, v, info):
        kind = info.data.get("target_type")
        return check_public_id(kind, v) if kind is not None and v is not None else v


class ContentTarget(_TargetRef):
    target_type: str
    target_id: int | str = Field(
        ..., description="Reel / video: its UID (string). Post and anything else: its numeric id.")


def _public_ref_only(data: dict, kind, prefix: str) -> dict:
    """Keep `<prefix>_uid` for a reel / video and `<prefix>_id` for anything
    else, so a response never carries a numeric reel / video id."""
    kind = str(getattr(kind, "value", kind))
    data.pop(f"{prefix}_id" if kind in UID_MODELS else f"{prefix}_uid", None)
    return data


def _normalize_phone(value: str) -> str:
    """
    Validate and normalize a phone number to E.164 format (e.g. +919876543210).
    A country code is optional: if the number is given as a bare local
    number (no leading '+'), it's assumed to belong to DEFAULT_PHONE_REGION.
    A number that does include a country code/'+' is parsed as-is either way.
    """
    try:
        parsed = phonenumbers.parse(value, DEFAULT_PHONE_REGION)
    except phonenumbers.NumberParseException:
        raise ValueError("This does not look like a valid phone number")
    if not phonenumbers.is_valid_number(parsed):
        raise ValueError("This does not look like a valid phone number")

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def normalize_identifier(value: str) -> tuple[str, OTPChannel]:
    """Accepts an email address or a phone number and returns (normalized_value, channel)."""
    value = value.strip()
    if not value:
        raise ValueError("Please enter your email or phone number")
    if _EMAIL_RE.match(value):
        return value.lower(), OTPChannel.email
    if "@" in value:
        raise ValueError("This does not look like a valid email address")
    return _normalize_phone(value), OTPChannel.phone


def _signup_identifier(value: str) -> str:
    normalized, channel = normalize_identifier(value)
    if channel == OTPChannel.email and (len(normalized) > 254 or not _SIGNUP_EMAIL_RE.fullmatch(normalized)):
        raise ValueError("This does not look like a valid email address")
    return normalized


def _validate_password_strength(password: str) -> str:
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters long")
    return password


def _validate_username_format(username: str) -> str:
    username = username.strip().lower()
    if not _USERNAME_RE.match(username):
        raise ValueError(
            "Username must be 3-30 characters, using only letters, numbers, "
            "periods, or underscores, and can't start or end with a period/underscore"
        )
    return username


def _validate_new_username(username: str) -> str:
    username = _validate_username_format(username)
    if len(username) < 3:  # the shared pattern lets one character through (old accounts log in with it)
        raise ValueError("Username must be at least 3 characters long")
    return username


def _validate_dob(dob: date) -> date:
    today = date.today()
    age_years = (
        today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    )
    if dob > today:
        raise ValueError("Date of birth can't be in the future")
    if age_years < MIN_SIGNUP_AGE_YEARS:
        raise ValueError(f"You must be at least {MIN_SIGNUP_AGE_YEARS} years old to sign up")
    return dob


# ---- OTP request/verify ----

# Accepts "18+", "18_plus", "All ages", "all_ages", "below_18" (stored as 18_plus / below_18).
AgeRestrictionInput = Annotated[
    ReelAgeRestriction | None, BeforeValidator(normalize_age_restriction)
]

class RequestOTPRequest(BaseModel):
    identifier: str = Field(description="Email address or E.164 phone number")
    purpose: Literal["signup", "login", "reset_password"] = "signup"

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        normalized, _ = normalize_identifier(v)
        return normalized


class VerifyOTPRequest(BaseModel):
    identifier: str
    otp: str = Field(min_length=4, max_length=8)
    purpose: Literal["signup", "login", "reset_password"] = "signup"

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        normalized, _ = normalize_identifier(v)
        return normalized


class OTPResponse(BaseModel):
    message: str
    identifier: str
    expires_in_seconds: int
    # Only populated when DEBUG_RETURN_OTP=true, for local testing without a
    # real SMS/email provider.
    debug_otp: str | None = None


# ---- MSG91 OTP Widget verification ----

class MSG91VerifyTokenRequest(BaseModel):
    """
    Sent by the frontend once the MSG91 OTP Widget has completed its own
    client-side send-OTP/verify-OTP flow and returned a short-lived
    access-token. The backend never sees the OTP itself — only this
    token, which it exchanges with MSG91's verifyAccessToken API for the
    verified phone number (or email) before issuing our own JWT.
    """
    access_token: str = Field(
        min_length=1,
        description="Access token returned by the MSG91 OTP Widget after client-side verification",
    )


# ---- Username availability ----

class CheckUsernameRequest(BaseModel):
    username: str

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        return _validate_new_username(v)


class CheckUsernameResponse(BaseModel):
    username: str
    available: bool
    message: str
    suggestions: list[str] | None = None

# ---- Register / Login ----

class RegisterRequest(BaseModel):
    """
    Mirrors an Instagram-style signup: pick a unique username, provide a
    phone number or email, choose a password, then confirm date of birth.
    Nothing is created yet — this just validates the data, stashes it as a
    pending signup, and sends an OTP. The account itself is only created
    once /verify-otp (purpose=signup) confirms the code.
    """
    username: str = Field(description="Unique username, 3-30 characters (letters, numbers, '.', '_')")
    identifier: str = Field(description="Email address or E.164 phone number")
    password: str
    confirm_password: str = Field(description="Must match password; used only for validation")
    date_of_birth: date
    gender: Gender | None = Field(
        default=None, description="Optional — male, female, non_binary, or prefer_not_to_say"
    )

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        return _validate_new_username(v)

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        return _signup_identifier(v)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return _validate_password_strength(v)

    @field_validator("date_of_birth")
    @classmethod
    def validate_dob(cls, v: date) -> date:
        return _validate_dob(v)

    @model_validator(mode="after")
    def validate_password_confirmation(self) -> "RegisterRequest":
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


# ---- Step-by-step signup (app/services/signup_service.py) ----

SIGNUP_STEPS = ["personal_details", "password", "username"]  # mandatory, in this order


class SignupStartRequest(BaseModel):
    """POST /api/auth/register with only `identifier`: step 1 of the step-by-step signup."""
    identifier: str = Field(description="Email address or E.164 phone number")

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        return _signup_identifier(v)


def _register_kind(body) -> str:
    """"steps" only when none of the other /register fields is sent (null counts
    as not sent), so an incomplete all-in-one request is told what is missing."""
    if isinstance(body, dict):
        return "all" if {k for k, v in body.items() if v is not None} & (set(RegisterRequest.model_fields) - {"identifier"}) else "steps"
    return "steps" if isinstance(body, SignupStartRequest) else "all"


# The route passes REGISTER_KIND to Body(): FastAPI drops a Discriminator written in the annotation.
RegisterBody = Annotated[RegisterRequest, Tag("all")] | Annotated[SignupStartRequest, Tag("steps")]
REGISTER_KIND = Discriminator(_register_kind)


class SignupPersonalDetails(BaseModel):
    full_name: str = Field(max_length=100)
    date_of_birth: date
    gender: Gender | None = Field(
        default=None, description="Optional: male, female, other, prefer_not_to_say or non_binary")

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        return validate_profile_name(v)

    @field_validator("date_of_birth")
    @classmethod
    def validate_dob(cls, v: date) -> date:
        return _validate_dob(v)


class SignupPassword(BaseModel):
    password: str
    confirm_password: str

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        _validate_password_strength(v)
        if not any(c.isalpha() for c in v) or not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one letter and one number")
        if len(v.encode()) > 72:  # bcrypt ignores everything after that
            raise ValueError("Password must be at most 72 bytes long")
        return v

    @model_validator(mode="after")
    def validate_password_confirmation(self) -> "SignupPassword":
        if self.password != self.confirm_password:
            raise ValueError("Password and confirm password do not match")
        return self


class SignupBio(BaseModel):
    bio: str | None = Field(max_length=150)

    @field_validator("bio")
    @classmethod
    def strip_bio(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class SignupStatusResponse(BaseModel):
    message: str
    identifier: str
    full_name: str | None
    date_of_birth: date | None
    gender: Gender | None
    password_set: bool
    username: str | None
    avatar_url: str | None
    bio: str | None
    missing_steps: list[str]
    next_step: str
    can_complete: bool


class SignupSessionResponse(SignupStatusResponse):
    """The OTP was right and the signup continues: no account yet."""
    signup_token: str
    token_type: str = "bearer"
    expires_in_seconds: int


class LoginRequest(BaseModel):
    identifier: str
    password: str

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Please enter your email, phone number, or username")

        # Email
        if _EMAIL_RE.match(v):
            return v.lower()

        # Phone number
        try:
            return _normalize_phone(v)
        except ValueError:
            pass

        # Username
        return _validate_username_format(v)

# ---- Refresh / Logout ----

class RefreshTokenRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: str


# ---- Forgot / Reset password ----

class ForgotPasswordRequest(BaseModel):
    identifier: str

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        normalized, _ = normalize_identifier(v)
        return normalized


def _six_digit_code(v: str | None) -> str | None:
    if v is None:
        return None
    v = v.strip().replace(" ", "")
    if len(v) != 6 or not v.isdigit():
        raise ValueError("otp must be the 6-digit code")
    return v


class VerifyResetCodeRequest(BaseModel):
    """POST /api/auth/forgot-password/verify"""
    identifier: str
    otp: str

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        normalized, _ = normalize_identifier(v)
        return normalized

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, v: str) -> str:
        return _six_digit_code(v)


class ResetCodeVerifiedResponse(BaseModel):
    message: str
    identifier: str
    reset_token: str
    expires_in_seconds: int


class ResetPasswordRequest(BaseModel):
    """Send the 6-digit `otp`, or the `reset_token` from
    /forgot-password/verify."""
    identifier: str
    otp: str | None = None
    reset_token: str | None = Field(default=None, min_length=20, max_length=100)
    new_password: str

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, v: str) -> str:
        normalized, _ = normalize_identifier(v)
        return normalized

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, v: str | None) -> str | None:
        return _six_digit_code(v)

    @model_validator(mode="after")
    def _otp_or_token(self):
        if not self.otp and not self.reset_token:
            raise ValueError("otp or reset_token is required")
        if self.otp and self.reset_token:
            raise ValueError("send otp or reset_token, not both")
        return self

    @field_validator("new_password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return _validate_password_strength(v)


# ---- Responses ----

class UserOut(BaseModel):
    id: int
    username: str
    phone_number: str | None
    email: str | None
    date_of_birth: date | None
    gender: Gender | None
    is_phone_verified: bool
    is_email_verified: bool
    created_at: datetime

    class Config:
        from_attributes = True


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserOut


class SignupCompleteResponse(TokenResponse):
    message: str
    signup_completed: bool
    next_screen: str
    profile: UserProfileOut


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class MessageResponse(BaseModel):
    message: str


# ==========================================================================
# Profile / Follow / Posts / Reels / Stories
# ==========================================================================

# ---- User profile ----

class PersonalDetailsPatch(BaseModel):
    date_of_birth: date | None = None
    gender: Gender | None = None

    @field_validator("date_of_birth")
    @classmethod
    def validate_date_of_birth(cls, value: date | None) -> date | None:
        return _validate_dob(value) if value is not None else value

    @model_validator(mode="after")
    def require_at_least_one_field(self):
        if not self.model_fields_set:
            raise ValueError("Provide date_of_birth and/or gender")
        return self


class PersonalDetailsOut(BaseModel):
    date_of_birth: date | None
    gender: Gender | None

    class Config:
        from_attributes = True


class PersonalDetailsUpdateOut(BaseModel):
    message: str
    date_of_birth: date | None
    gender: Gender | None


class UserProfileOut(BaseModel):
    """Public-facing profile — what GET /api/users/:id and follower/following lists return."""
    id: int
    username: str
    full_name: str | None
    bio: str | None
    gender: Gender | None
    avatar_url: str | None
    is_private: bool
    is_phone_verified: bool
    is_email_verified: bool
    account_type: AccountType = AccountType.personal
    business_name: str | None = None
    business_category: str | None = None
    business_description: str | None = None
    posts_count: int = 0
    reels_count: int = 0
    followers_count: int = 0
    following_count: int = 0
    is_following: bool = False
    # Both only meaningful relative to the logged-in viewer (false/false for
    # an anonymous request, or when viewing your own profile).
    is_followed_by: bool = False  # this user follows the viewer back
    request_pending: bool = False  # viewer has a follow request awaiting this user's response
    created_at: datetime

    class Config:
        from_attributes = True


PROFILE_NAME_REQUIRED = "Name is required"


def validate_profile_name(v: str | None) -> str:
    """Profile name rule shared by profile creation and update: not null, not
    empty, not whitespace-only. Returns the trimmed name."""
    name = v.strip() if isinstance(v, str) else ""
    if not name:
        raise ValueError(PROFILE_NAME_REQUIRED)
    return name


class UserProfileUpdate(BaseModel):
    """PUT /api/users/:id — every field optional so callers can patch just what changed."""
    username: str | None = Field(
        default=None, description="Unique username, 3-30 characters (letters, numbers, '.', '_')"
    )
    full_name: str | None = Field(default=None, max_length=100)
    bio: str | None = Field(default=None, max_length=150)
    gender: Gender | None = None
    is_private: bool | None = None
    date_of_birth: date | None = None
    account_type: AccountType | None = None
    business_name: str | None = Field(default=None, max_length=100)
    business_category: str | None = Field(default=None, max_length=100)
    business_description: str | None = Field(default=None, max_length=500)
    @field_validator("date_of_birth")
    @classmethod
    def validate_date_of_birth(cls, v: date | None) -> date | None:
        return _validate_dob(v) if v is not None else v

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str | None) -> str | None:
        return _validate_username_format(v) if v is not None else v

    @field_validator("full_name")
    @classmethod
    def strip_full_name(cls, v: str | None) -> str:
        # Only runs when full_name is sent. Name is mandatory: an explicit
        # null, "" or whitespace-only value is rejected (HTTP 400 via the
        # app's validation handler), never saved as a blank name.
        return validate_profile_name(v)

    @field_validator("bio")
    @classmethod
    def strip_bio(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class AvatarUploadResponse(BaseModel):
    message: str
    avatar_url: str


class UserStatsOut(BaseModel):
    user_id: int
    posts_count: int
    reels_count: int
    followers_count: int
    following_count: int


class UserSummaryOut(BaseModel):
    """Compact user shape used inside lists — followers, following, suggested."""
    id: int
    username: str
    full_name: str | None
    avatar_url: str | None
    is_following: bool = False
    # Only populated where the caller needs the reverse direction too (e.g.
    # the follow-requests inbox, for Follow/Follow-Back/Following states).
    # Defaults to False everywhere else — unchanged behavior for existing
    # callers of this shape.
    is_followed_by: bool = False

    class Config:
        from_attributes = True


# ---- Follow system ----

class FollowStatusResponse(BaseModel):
    message: str
    following: bool
    # True when this created a pending request to a private account
    # instead of an immediate follow — additive field, false in every
    # case that behaves the way this endpoint always has.
    request_pending: bool = False


class FollowRequestOut(BaseModel):
    id: int
    requester: UserSummaryOut
    created_at: datetime

    class Config:
        from_attributes = True


class FollowRequestsResponse(BaseModel):
    items: list[FollowRequestOut]


class SentFollowRequestOut(BaseModel):
    """A follow request the current user sent to a private account (still pending)."""
    id: int
    target: UserSummaryOut
    created_at: datetime


class SentFollowRequestsResponse(BaseModel):
    items: list[SentFollowRequestOut]


class PaginatedUsersResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[UserSummaryOut]


# ---- Posts / Reels / Saved ----

class PostOut(BaseModel):
    id: int
    user_id: int
    caption: str | None
    media_url: str
    media_type: MediaType
    thumbnail_url: str | None = None
    created_at: datetime

    class Config:
        from_attributes = True


class ReelOut(BaseModel):
    # Numeric id: internal only, never serialized. Reels are identified by
    # `video_uid` in every response.
    id: int | None = Field(default=None, exclude=True)
    video_uid: str | None = None
    upload_status: str = "PUBLISHED"
    upload_progress: int = 100
    user_id: int
    caption: str | None
    video_url: str
    thumbnail_url: str | None
    created_at: datetime
    editor_state: dict | None = None
    source: str = "gallery"

    class Config:
        from_attributes = True


class PaginatedPostsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[PostOut]


class PaginatedReelsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ReelOut]


# ---- Watch tracking (reel watch-time) ----

class WatchStartRequest(ContentTarget):
    """The reel being watched: `target_type` "reel" + `target_id` (its UID).
    The older `reel_uid` field is still read."""
    target_type: Literal["reel"] = "reel"


class WatchStartResponse(BaseModel):
    session_id: int
    reel_uid: str | None = None
    started_at: datetime


class WatchEndRequest(BaseModel):
    session_id: int = Field(..., gt=0)
    # started_at/ended_at are deliberately NOT accepted from the client here —
    # trusting a client-supplied timestamp would let a modified app inflate
    # watch time. started_at was fixed at /watch/start and ended_at is always
    # the server's clock at the moment this request is handled.


class WatchEndResponse(BaseModel):
    session_id: int
    reel_uid: str | None = None
    watch_seconds: int
    counted: bool  # False when under the "ignore short sessions" floor


class WatchHistoryItem(BaseModel):
    session_id: int
    reel_uid: str | None = None
    started_at: datetime
    ended_at: datetime
    watch_seconds: int


class PaginatedWatchHistoryResponse(BaseModel):
    total: int
    limit: int
    offset: int
    # All-time totals across every valid session (not just this page) —
    # same numbers as GET /api/watch/stats -> total, included here too so a
    # profile screen can get the paginated list and the all-time total in
    # one call instead of two.
    total_watch_seconds: int = 0
    total_reels_watched: int = 0
    items: list[WatchHistoryItem]


class WatchPeriodStats(BaseModel):
    watch_seconds: int
    reels_watched: int


class WatchStatsResponse(BaseModel):
    today: WatchPeriodStats
    week: WatchPeriodStats
    month: WatchPeriodStats
    total: WatchPeriodStats


class MonetizationStatusOut(BaseModel):
    monetization_enabled: bool
    watch_time_seconds: int
    required_watch_time_seconds: int
    remaining_seconds: int


class LocationIn(BaseModel):
    """Inline location payload for PUT /api/posts/:id's `location` field —
    kept name-only + optional coordinates for backward compatibility with
    existing callers of that endpoint. To attach a richer location (address,
    city, state, country, place_id) use POST /api/locations first and pass
    its id, or use the location_* fields on post/story creation."""
    name: str = Field(..., max_length=150)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)


class LocationCreate(BaseModel):
    """POST /api/locations — create (or reuse, if it matches an existing
    one) a saved location that can then be attached to posts/stories by id."""
    name: str = Field(..., max_length=150)
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    place_id: str | None = Field(default=None, max_length=255)


class LocationOut(BaseModel):
    """Additive vs. the original (name/latitude/longitude only) shape —
    id/address/city/state/country/place_id are new fields; every existing
    consumer of the old shape still gets name/latitude/longitude unchanged."""
    id: int | None = None
    name: str
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    latitude: float | None
    longitude: float | None
    place_id: str | None = None

    class Config:
        from_attributes = True


class PaginatedLocationSearchResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LocationOut]


class PlaceOut(BaseModel):
    """A real-world place from the external places/geocoding provider — used
    by GET /api/locations/places/search and GET /api/locations/reverse-geocode.
    The name/address/city/state/country/latitude/longitude/place_id fields
    line up with LocationCreate, so a client can pass a result straight to
    POST /api/locations (or the location_* fields on post/story creation).
    `place_id` is namespaced by provider ("google:...", "osm:N123")."""
    place_id: str | None = None
    name: str
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    provider: str


class PlaceSearchResponse(BaseModel):
    items: list[PlaceOut]


# ---- Stories ----

class StoryOut(BaseModel):
    id: int
    user_id: int
    user: UserSummaryOut | None = None
    media_url: str
    media_type: MediaType
    caption: str | None
    created_at: datetime
    expires_at: datetime
    views_count: int = 0
    viewed_by_me: bool = False
    reactions_count: int = 0
    my_reaction: str | None = None
    location: LocationOut | None = None
    mentions: "list[StoryMentionOut]" = []
    # Tap-to-tag bubbles (POST /api/stories/{id}/tags) — approved tags only.
    tags_count: int = 0
    tags: "list[StoryTagOut]" = []
    poll: "StoryPollOut | None" = None
    question: "StoryQuestionOut | None" = None
    close_friends_only: bool = False
    editor_state: dict[str, Any] | None = None
    source_story_id: int | None = None
    is_reshare: bool = False

    class Config:
        from_attributes = True


class PaginatedStoryResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[StoryOut]


class StoryDraftOut(BaseModel):
    id: int
    user_id: int
    media_url: str
    media_type: MediaType
    caption: str | None
    location: LocationOut | None = None
    close_friends_only: bool
    editor_state: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Opaque JSON object saved by the story editor so the draft can be "
            "reopened exactly as it was left (background, media shape, text "
            "layers, positions, effects, stickers, filters, ...). Stored and "
            "returned verbatim - the server never interprets or reshapes it. "
            "`null` for drafts that have no editor state (including every "
            "draft created before this field existed)."
        ),
        examples=[
            {
                "version": 1,
                "background": {"type": "gradient", "colors": ["#833ab4", "#fd1d1d"]},
                "media": {"shape": "rounded", "x": 0.5, "y": 0.45, "scale": 0.9, "rotation": 0},
                "texts": [
                    {"text": "Hello", "x": 0.5, "y": 0.2, "font": "classic", "color": "#ffffff"}
                ],
                "stickers": [{"type": "emoji", "value": "🔥", "x": 0.8, "y": 0.7, "scale": 1.2}],
                "filter": {"name": "warm", "intensity": 0.6},
                "effects": [],
            }
        ],
    )
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class PaginatedStoryDraftsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[StoryDraftOut]


class StoryUserFeedOut(BaseModel):
    """One entry per followed user who has an active story, grouping their stories together."""
    user: UserSummaryOut
    stories: list[StoryOut]
    has_unseen: bool


class StoryFeedResponse(BaseModel):
    items: list[StoryUserFeedOut]


class MyStoriesResponse(BaseModel):
    items: list[StoryOut]


class StoryViewerOut(BaseModel):
    id: int
    user_id: int
    username: str
    full_name: str | None = None
    avatar_url: str | None
    viewed_at: datetime

    class Config:
        from_attributes = True


class StoryViewersResponse(BaseModel):
    views_count: int
    items: list[StoryViewerOut]


class StoryViewResponse(BaseModel):
    message: str
    views_count: int


# ---- Story reactions & replies ----

class StoryReactionCreate(BaseModel):
    emoji: str = Field(..., min_length=1, max_length=16)

    @field_validator("emoji")
    @classmethod
    def strip_emoji(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Reaction can't be empty")
        return v


class StoryReactorOut(BaseModel):
    id: int
    username: str
    avatar_url: str | None
    emoji: str
    created_at: datetime

    class Config:
        from_attributes = True


class StoryReactionsResponse(BaseModel):
    reactions_count: int
    items: list[StoryReactorOut]


class StoryReplyCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=2200)

    @field_validator("content")
    @classmethod
    def strip_content(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Reply can't be empty")
        return v


# ==========================================================================
# Posts (detail) / Reels (detail) / Comments / Likes / Video creation
# ==========================================================================

# ---- Posts ----

_MUSIC_URL_RE = re.compile(r"^(https?://[^\s/$.?#][^\s]*|/(?!/)[^\s]*)$", re.IGNORECASE)


def _clean_music_audio_url(v: str) -> str:
    """A post's music track must be playable media: an http(s) URL or a
    server-relative path such as /static/audio/x.m4a. Anything else
    (javascript:, data:, protocol-relative //host, bare words) is rejected
    instead of being stored and handed to clients as a playable URL."""
    v = (v or "").strip()
    if not _MUSIC_URL_RE.match(v):
        raise ValueError("audio_url must be an http(s) URL or a /static/... path")
    return v


class MusicIn(BaseModel):
    title: str = Field(..., max_length=150)
    artist: str | None = Field(default=None, max_length=150)
    audio_url: str = Field(..., max_length=500)
    start_seconds: int = Field(default=0, ge=0)

    @field_validator("audio_url")
    @classmethod
    def _audio_url(cls, v: str) -> str:
        return _clean_music_audio_url(v)


class PostMediaCaptionUpdate(BaseModel):
    """Update the caption for one existing media item in a post carousel."""
    id: int = Field(..., ge=1, description="Existing PostMedia ID returned in the post's media array.")
    caption: str | None = Field(default=None, max_length=2200)


class PostUpdate(BaseModel):
    """
    PUT /api/posts/:id. Every field is optional and only touched if present
    in the request — omit a field to leave it unchanged, send it as `null`
    to clear it (e.g. `"music": null` removes the post's music).

    Swapping the actual image/video file is a separate call — see
    PUT /api/posts/:id/media — since that needs a multipart upload rather
    than JSON.
    """
    caption: str | None = Field(default=None, max_length=2200)
    # Update captions independently for existing carousel media items.
    # Omit media to leave every per-photo caption unchanged.
    media: list[PostMediaCaptionUpdate] | None = None
    music: MusicIn | None = None
    location: LocationIn | None = None
    alt_text: str | None = Field(default=None, max_length=1000)
    ai_generated: bool | None = None
    # Full replacement lists — send the complete set of user ids you want
    # tagged/added; anyone already tagged/added but missing from the list
    # gets removed. Omit the field entirely to leave tags/members untouched.
    tag_user_ids: list[int] | None = None
    member_user_ids: list[int] | None = None
    editor_state: dict[str, Any] | None = Field(
        default=None,
        description="Replace the stored editor state with this JSON object (any structure, max 2 MB); "
        "`null` clears it; omit to leave it unchanged.",
    )

    @field_validator("caption", "alt_text")
    @classmethod
    def strip_text(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class ReelLocationIn(LocationIn):
    """Reel location: LocationIn plus the optional detail fields the caption
    screen's location picker has (posts keep using plain LocationIn)."""
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    place_id: str | None = Field(default=None, max_length=255)


class ReelUpdate(BaseModel):
    """Update editable Reel information. Omitted fields remain unchanged."""
    caption: str | None = Field(default=None, max_length=2200)
    title: str | None = Field(default=None, max_length=150)
    source: str | None = Field(default=None, pattern="^(gallery|camera)$")
    audio_id: int | None = Field(default=None, ge=1)
    tag_user_ids: list[int] | None = None
    # Full replace of the credited collaborators ([] removes them all).
    collaborator_user_ids: list[int] | None = Field(default=None, max_length=10)
    location: ReelLocationIn | None = None
    # A saved location (from location search / POST /api/locations); null clears.
    location_id: int | None = Field(default=None, ge=1)
    language: str | None = Field(default=None, max_length=50)
    hashtags: list[str] | None = Field(default=None, max_length=30)
    ai_generated: bool | None = None
    editor_state: dict[str, Any] | None = None

    audience: ReelAudience | None = None
    age_restriction: AgeRestrictionInput = None
    visibility: ReelVisibility | None = None

    comments_enabled: bool | None = None
    hide_like_count: bool | None = None
    hide_comments: bool | None = None
    remixing_enabled: bool | None = None
    downloads_enabled: bool | None = None

    # Remix screen fields (remix reels only; ignored on other reels). Same
    # names and rules as POST .../audio-remix; null resets to the default.
    # `layout` is kept only to answer 400: remix layouts were removed.
    layout: str | None = None
    speed: float | None = None
    filter: str | None = None
    seconds: float | None = None
    max_duration_seconds: int | None = None
    audio_start_seconds: float | None = None

    @field_validator("title")
    @classmethod
    def title_not_blank(cls, value):
        # Reel titles are mandatory: an edit can change the title, not remove it.
        if value is None:
            raise ValueError("title can't be removed")
        value = value.strip()
        if not value:
            raise ValueError("title can't be blank")
        return value

    @field_validator("hashtags")
    @classmethod
    def normalize_hashtags(cls, values):
        if values is None:
            return None
        result = []
        for value in values:
            tag = value.strip().lstrip("#").strip()
            if tag and tag not in result:
                result.append(tag)
        if len(result) > 30:
            raise ValueError("A maximum of 30 hashtags is allowed")
        return result

    @field_validator("caption")
    @classmethod
    def strip_reel_caption(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class MusicOut(BaseModel):
    title: str
    artist: str | None
    audio_url: str
    start_seconds: int


class MediaItemOut(BaseModel):
    """One item of a post's media carousel — see app/models.py PostMedia."""
    id: int
    media_url: str
    media_type: MediaType
    position: int = 0
    caption: str | None = None
    thumbnail_url: str | None = None

    class Config:
        from_attributes = True


class NearbyLocationOut(LocationOut):
    distance_km: float

class NearbyLocationsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[NearbyLocationOut] = []

class PostDetailOut(PostOut):
    user: UserSummaryOut | None = None
    likes_count: int | None = Field(
        default=0,
        description="`null` when the owner hides like counts (their global setting) and the viewer is not the owner.",
    )
    comments_count: int = 0
    like_count_hidden: bool = Field(
        default=False,
        description="The owner hides like counts on this post: others get `likes_count: null` and no likers list.",
    )
    comments_hidden: bool = Field(
        default=False,
        description="The owner hides comments on this post: only the owner can read the thread (others get 403).",
    )
    editor_state: dict[str, Any] | None = Field(
        default=None,
        description="The client editor's full state, stored and returned verbatim. `null` if none was saved.",
    )
    share_count: int | None = 0
    share_count_hidden: bool = False
    saved_count: int | None = 0
    save_count_hidden: bool = False
    hashtags: list[str] = []
    # All media attached to the post, in upload order. `media_url`/
    # `media_type` above keep mirroring media[0] for any client that only
    # reads the flat fields — this list is the additive, carousel-aware view.
    media: list[MediaItemOut] = []
    media_count: int = 1
    is_liked: bool = False
    like_id: int | None = None
    is_saved: bool = False
    music: MusicOut | None = None
    location: LocationOut | None = None
    alt_text: str | None = None
    ai_generated: bool = False
    tags_count: int = 0
    members_count: int = 0
    tags: list[UserSummaryOut] = []
    members: list[UserSummaryOut] = []


class PaginatedPostDetailResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[PostDetailOut]


# ---- Hashtags ----

class HashtagOut(BaseModel):
    """GET /api/hashtags/{name} — a hashtag plus how many posts carry it."""
    name: str
    posts_count: int


class TrendingHashtagOut(BaseModel):
    """One row of GET /api/hashtags/trending — a hashtag ranked by recent
    post volume, alongside its all-time post count for context."""
    name: str
    posts_count: int
    recent_posts_count: int


class PaginatedTrendingHashtagsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[TrendingHashtagOut]


# ---- Post details: tag people, add music, add location, add members ----

class PostTagEntry(BaseModel):
    user_id: int = Field(..., gt=0)
    x_position: float | None = Field(default=None, ge=0, le=1, description="Normalized 0.0-1.0 horizontal position on the image")
    y_position: float | None = Field(default=None, ge=0, le=1, description="Normalized 0.0-1.0 vertical position on the image")


class TagPeopleRequest(BaseModel):
    tags: list[PostTagEntry] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_unique(self) -> "TagPeopleRequest":
        user_ids = [t.user_id for t in self.tags]
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("Each user can only be tagged once per request")
        return self


class PostTagOut(BaseModel):
    id: int
    user: UserSummaryOut
    x_position: float | None
    y_position: float | None
    tagged_at: datetime
    # False = waiting on the tagged user's approval; only the content owner
    # and the tagged user are ever shown such a tag.
    is_approved: bool = True

    class Config:
        from_attributes = True


class PostTagsResponse(BaseModel):
    message: str
    tags: list[PostTagOut]


class ReelTagOut(BaseModel):
    id: int
    user: UserSummaryOut
    x_position: float | None
    y_position: float | None
    tagged_at: datetime
    is_approved: bool = True

    class Config:
        from_attributes = True


class ReelTagsResponse(BaseModel):
    message: str
    tags: list[ReelTagOut]


class StoryTagOut(BaseModel):
    id: int
    user: UserSummaryOut
    x_position: float | None
    y_position: float | None
    tagged_at: datetime
    is_approved: bool = True

    class Config:
        from_attributes = True


class StoryTagsResponse(BaseModel):
    message: str
    tags: list[StoryTagOut]


class PostMemberAddRequest(BaseModel):
    user_id: int = Field(..., gt=0)


class PostMemberOut(BaseModel):
    id: int
    user: UserSummaryOut
    added_at: datetime

    class Config:
        from_attributes = True


class PostMembersResponse(BaseModel):
    message: str
    members: list[PostMemberOut]


class MusicUpdateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=150)
    artist: str | None = Field(default=None, max_length=150)
    audio_url: str = Field(..., min_length=1, max_length=500)
    start_seconds: int = Field(default=0, ge=0, description="Where in the track playback should start")

    @field_validator("title", "artist")
    @classmethod
    def strip_text(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v

    @field_validator("audio_url")
    @classmethod
    def _audio_url(cls, v: str) -> str:
        return _clean_music_audio_url(v)


class MusicResponse(BaseModel):
    message: str
    music: MusicOut


class LocationUpdateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=150)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Location name can't be empty")
        return v


class LocationResponse(BaseModel):
    message: str
    location: LocationOut


# ---- Reels / Video ----

class AudioOut(BaseModel):
    id: int
    title: str
    artist: str | None
    audio_url: str
    created_at: datetime
    # Additive: library | original | voice (models.Audio.audio_source)
    audio_source: str | None = None

    class Config:
        from_attributes = True


class AudioOwnerOut(UserSummaryOut):
    is_verified: bool = False  # approved KPP (creator partner) application


class AudioOriginalReelOut(BaseModel):
    """The reel an original audio came from (the ORIGINAL tile), by UID."""
    video_uid: str | None = None
    thumbnail_url: str | None = None
    user_id: int
    remixing_enabled: bool = True

    class Config:
        from_attributes = True


class RemixOptionsOut(BaseModel):
    """What the Remix Camera offers for this audio (validated on publish)."""
    max_duration_seconds: int
    track_duration_seconds: int | None = None
    speeds: list[float]
    filters: list[str]
    default_speed: float
    default_filter: str


class RemixTargetOut(BaseModel):
    """Where the Remix button publishes to: `reel` = remix the original reel
    (POST /api/reels/uid/{reel_uid}/audio-remix); `audio` = the sound has no
    original reel, create a reel with it (POST /api/reels with audio_id)."""
    kind: str
    method: str = "POST"
    endpoint: str
    reel_uid: str | None = None
    audio_id: int


class AudioDetailOut(AudioOut):
    reels_count: int = 0
    # ---- Audio & Remixes hub (all optional: older list responses unchanged)
    duration_seconds: int | None = None
    is_original: bool = False            # came from a user's reel / post ("ORIGINAL AUDIO")
    label: str | None = None             # "Original Audio" for original sounds
    cover_url: str | None = None
    owner: AudioOwnerOut | None = None
    remixes_count: int = 0
    plays_count: int = 0
    is_saved: bool = False
    waveform: list[float] | None = None  # peaks 0..1 for the player
    original_reel: AudioOriginalReelOut | None = None
    can_remix: bool = False
    remix_disabled_reason: str | None = None  # login_required | remixing_disabled | not_available
    remix_target: RemixTargetOut | None = None
    remix_options: RemixOptionsOut | None = None
    share_url: str | None = None


class PaginatedAudioResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[AudioDetailOut]


class CollaboratorOut(BaseModel):
    id: int
    user: UserSummaryOut
    added_at: datetime

    class Config:
        from_attributes = True


class RemixOriginalOut(BaseModel):
    video_uid: str | None = None
    title: str | None = None
    caption: str | None = None
    thumbnail_url: str | None = None
    user: UserSummaryOut


class ReelDetailOut(ReelOut):
    title: str | None = None
    hashtags: list[str] = Field(default_factory=list)

    @field_validator("hashtags", mode="before")
    @classmethod
    def _null_hashtags_as_empty(cls, value):
        # Reels created before the hashtags column (or by paths that never set
        # it) hold NULL; that used to make every list endpoint return 500.
        return [] if value is None else value
    remixed_from_id: int | None = Field(default=None, exclude=True)  # internal only
    # UID of the reel this one was remixed from; null when it is not a remix
    # or the original was deleted.
    remixed_from_uid: str | None = None
    # Remix attribution: the original reel and its creator. The remix itself
    # belongs to `user` (who made it); the original stays its creator's.
    # null when the original was deleted or you can't see it.
    remix_of: "RemixOriginalOut | None" = None
    user: UserSummaryOut | None = None
    likes_count: int | None = Field(
        default=0,
        description="`null` when the owner turned on `hide_like_count` and the viewer is not the owner.",
    )
    comments_count: int = 0
    share_count: int | None = 0
    share_count_hidden: bool = False
    saved_count: int | None = 0
    save_count_hidden: bool = False
    is_liked: bool = False
    like_id: int | None = None
    is_saved: bool = False
    location_name: str | None = None
    location_latitude: float | None = None
    location_longitude: float | None = None
    location: LocationOut | None = None
    collaborators: list[CollaboratorOut] = []
    tags_count: int = 0
    tags: list[UserSummaryOut] = []
    audio: AudioOut | None = None
    # Additive: none | library | original | voice — where this reel's sound came from
    audio_source: str = "none"
    # Upload-page settings (see /api/videos/{id}/language|ai-content|
    # engagement-settings|audience|visibility|schedule). Rows that predate
    # them read as: language/audience null, comments on, nothing hidden,
    # public, no schedule.
    language: str | None = None
    ai_generated: bool = False
    comments_enabled: bool = True
    hide_like_count: bool = False
    hide_comments: bool = False
    audience: ReelAudience = ReelAudience.everyone
    age_restriction: ReelAgeRestriction | None = None
    remixing_enabled: bool = True
    # Remix camera metadata (null on reels that aren't remixes). remix_layout
    # was removed with remix layouts.
    remix_speed: float | None = None
    remix_filter: str | None = None
    audio_start_seconds: float | None = None
    remix_seconds: float | None = None               # Remix screen `seconds`
    remix_max_duration_seconds: int | None = None    # Remix screen `max_duration_seconds`
    # Filled by GET /api/audio/{id}/reels (null elsewhere)
    plays_count: int | None = None
    is_original_audio: bool = False  # the reel the sound came from (ORIGINAL tile)
    downloads_enabled: bool = True
    visibility: ReelVisibility = ReelVisibility.public
    schedule_enabled: bool = False
    scheduled_at: datetime | None = Field(
        default=None, description="UTC. Null unless a schedule is set."
    )
    # EFFECTIVE hide state = the owner's global setting OR this reel's own
    # `hide_like_count` / `hide_comments` above (which keep meaning "this
    # reel's own switch" and are unchanged).
    like_count_hidden: bool = Field(
        default=False,
        description="Like count is hidden from everyone but the owner (global setting or this reel's own).",
    )
    comments_hidden: bool = Field(
        default=False,
        description="Comment thread is hidden from everyone but the owner (global setting or this reel's own).",
    )
    editor_state: dict[str, Any] | None = Field(
        default=None,
        description="The client editor's full state, stored and returned verbatim. `null` if none was saved.",
    )


class ReelFeedRemixOriginalOut(RemixOriginalOut):
    video_uid: str | None = Field(default=None, exclude=True)
    reel_uid: str | None = None


class ReelFeedItemOut(ReelDetailOut):
    """A reel in any feed or list. The reel detail, but every reel is named by
    `reel_uid` (itself and the original it remixes), never `video_uid`: that
    is a long video's UID."""
    video_uid: str | None = Field(default=None, exclude=True)
    reel_uid: str
    remix_of: ReelFeedRemixOriginalOut | None = None


class PaginatedReelFeedResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ReelFeedItemOut]


# ---- Tag controls, tagged feed, pending tags ----

class UserEngagementSettingsOut(BaseModel):
    """GLOBAL engagement switches — apply to every post and reel the user owns."""
    hide_like_count: bool = Field(
        False, description="Hide like counts (and who liked) on all my posts and reels from other users"
    )
    hide_comments: bool = Field(
        False, description="Hide the comment thread on all my posts and reels from other users"
    )
    hide_share_count: bool = False
    # hide_save_count is the preferred API name; hide_saved_count remains
    # for backward compatibility with existing clients.
    hide_save_count: bool = False
    hide_saved_count: bool = False


class UserEngagementSettingsUpdate(BaseModel):
    """PUT /api/users/me/engagement-settings — send either or both."""
    hide_like_count: bool | None = None
    hide_comments: bool | None = None
    hide_share_count: bool | None = None
    hide_save_count: bool | None = None
    hide_saved_count: bool | None = None

    @model_validator(mode="after")
    def validate_fields(self):
        sent = self.model_fields_set & {"hide_like_count", "hide_comments", "hide_share_count", "hide_save_count", "hide_saved_count"}
        if not sent:
            raise ValueError("Send hide_like_count and/or hide_comments")
        for name in sent:
            if getattr(self, name) is None:
                raise ValueError(f"{name} must be true or false, not null")
        return self


class TagSettingsOut(BaseModel):
    approve_tags_manually: bool = False
    allow_tags_from: TagPermission = TagPermission.everyone


class TagSettingsUpdate(BaseModel):
    """PUT /api/tags/settings — send only what you want to change."""
    approve_tags_manually: bool | None = None
    allow_tags_from: TagPermission | None = None

    @model_validator(mode="after")
    def at_least_one(self):
        if self.approve_tags_manually is None and self.allow_tags_from is None:
            raise ValueError("Send approve_tags_manually and/or allow_tags_from")
        return self


class TaggedItemOut(BaseModel):
    """One entry in a user's Tagged tab; exactly one content payload is set."""
    content_type: str
    tagged_at: datetime
    post: PostDetailOut | None = None
    reel: ReelFeedItemOut | None = None
    video: dict[str, Any] | None = None


class PaginatedTaggedResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[TaggedItemOut]


class PendingTagOut(BaseModel):
    """A tag waiting on the caller's approval. `owner` is who tagged them
    (tags are owner-made). `content_uid` for a reel / video, `content_id`
    for a post / story."""
    content_type: str
    content_id: int | None = None
    content_uid: str | None = None
    owner: UserSummaryOut
    preview_url: str | None = None
    tagged_at: datetime

    @model_serializer(mode="wrap")
    def _one_content_ref(self, handler):
        return _public_ref_only(handler(self), self.content_type, "content")


class PaginatedPendingTagsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[PendingTagOut]


class VideoMetadataUpdate(BaseModel):
    """PUT /api/videos/uid/{video_uid}/metadata — every field optional so callers can patch just one.
    `location` follows the same shape/semantics as PUT /api/posts/:id's `location`
    field: omit to leave unchanged, send `null` to clear it, or a name(+coordinates)
    object to set/replace it."""
    title: str | None = Field(default=None, max_length=150)
    description: str | None = Field(default=None, max_length=2200, description="Stored as the reel's caption")
    location: LocationIn | None = None
    editor_state: dict[str, Any] | None = Field(
        default=None,
        description="Replace the stored editor state with this JSON object (any structure, max 2 MB); "
        "`null` clears it; omit to leave it unchanged.",
    )

    @field_validator("title")
    @classmethod
    def strip_title(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v

    @field_validator("description")
    @classmethod
    def strip_description(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class ThumbnailUploadResponse(BaseModel):
    message: str
    thumbnail_url: str


# ---- Upload-page settings: PUT /api/videos/{id}/language | ai-content |
#      engagement-settings | audience | visibility | schedule ----

class VideoLanguageUpdate(BaseModel):
    """PUT /api/reel-tools/uid/{reel_uid}/language"""
    language: str = Field(
        ...,
        max_length=50,
        description="Language name ('English', 'Hindi', 'Telugu'...) or ISO 639-1 code ('en'). "
        "Stored and returned as the canonical name.",
        examples=["English"],
    )

    @field_validator("language")
    @classmethod
    def check_language(cls, v: str) -> str:
        return normalize_language(v)  # ValueError -> 400 {"message": ...}


class VideoAIContentUpdate(BaseModel):
    """PUT /api/videos/uid/{video_uid}/ai-content"""
    ai_generated: bool = Field(..., description="The upload page's 'AI-Generated Content' switch")


class VideoEngagementSettingsUpdate(BaseModel):
    """PUT /api/reel-tools/uid/{reel_uid}/engagement-settings — send one or more switches."""
    comments_enabled: bool | None = Field(default=None, description="false = nobody can add new comments")
    hide_like_count: bool | None = Field(default=None, description="true = like count/likers hidden from everyone but the owner")
    hide_comments: bool | None = Field(default=None, description="true = comment thread hidden from everyone but the owner")
    remixing_enabled: bool | None = Field(default=None, description="false = prevent other users from remixing this reel")
    downloads_enabled: bool | None = Field(default=None, description="false = prevent downloads of this reel")

    @model_validator(mode="after")
    def validate_fields(self):
        allowed = {"comments_enabled", "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled"}
        sent = self.model_fields_set & allowed
        if not sent:
            raise ValueError("Send at least one engagement setting")
        for name in sent:
            if getattr(self, name) is None:
                raise ValueError(f"{name} must be true or false, not null")
        return self


class VideoAudienceUpdate(BaseModel):
    """PUT /api/reel-tools/uid/{reel_uid}/audience — visibility audience, not age category."""
    audience: ReelAudience = Field(..., description="everyone, followers, or close_friends")


class VideoAgeRestrictionUpdate(BaseModel):
    """PUT /api/videos/uid/{video_uid}/age-restriction."""
    age_restriction: AgeRestrictionInput = Field(..., description="18_plus (UI: 18+) or below_18 (UI: All ages); null clears the label")


class VideoVisibilityUpdate(BaseModel):
    """PUT /api/videos/uid/{video_uid}/visibility"""
    visibility: ReelVisibility = Field(..., description="'public', 'private' or 'members'")


class VideoScheduleUpdate(BaseModel):
    """PUT /api/reel-tools/uid/{reel_uid}/schedule — `scheduled_at` is read as UTC when it
    carries no timezone offset, converted to UTC when it does."""
    schedule_enabled: bool
    scheduled_at: datetime | None = Field(
        default=None,
        description="Required when schedule_enabled is true; must be in the future. "
        "Ignored (and cleared) when schedule_enabled is false.",
        examples=["2026-10-10T18:30:00"],
    )

    @model_validator(mode="after")
    def require_time_when_enabled(self):
        if self.schedule_enabled and self.scheduled_at is None:
            raise ValueError("scheduled_at is required when schedule_enabled is true")
        return self


class VideoSettingResponse(BaseModel):
    """Common envelope: what was saved plus the full, updated video."""
    message: str
    reel_uid: str | None = None
    video: ReelDetailOut


class VideoLanguageResponse(VideoSettingResponse):
    language: str


class VideoAIContentResponse(VideoSettingResponse):
    ai_generated: bool


class VideoEngagementSettingsResponse(VideoSettingResponse):
    comments_enabled: bool
    hide_like_count: bool
    hide_comments: bool
    remixing_enabled: bool
    downloads_enabled: bool


class VideoAudienceResponse(VideoSettingResponse):
    audience: ReelAudience


class VideoAgeRestrictionResponse(VideoSettingResponse):
    age_restriction: ReelAgeRestriction | None = None


class VideoVisibilityResponse(VideoSettingResponse):
    visibility: ReelVisibility


class VideoScheduleResponse(VideoSettingResponse):
    schedule_enabled: bool
    scheduled_at: datetime | None = None


class CollaboratorAddRequest(BaseModel):
    user_id: int = Field(..., gt=0)


class CollaboratorsResponse(BaseModel):
    message: str
    collaborators: list[CollaboratorOut]


class RevenueShareEntry(BaseModel):
    user_id: int = Field(..., gt=0)
    percentage: int = Field(..., ge=0, le=100)


class RevenueSplitUpdateRequest(BaseModel):
    """
    PUT /api/videos/:id/revenue-split — replaces the entire split in one call.
    Every entry must be the video's creator or an already-tagged collaborator,
    and percentages must add up to exactly 100.
    """
    splits: list[RevenueShareEntry] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_splits(self) -> "RevenueSplitUpdateRequest":
        user_ids = [s.user_id for s in self.splits]
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("Each user can only appear once in the revenue split")
        total = sum(s.percentage for s in self.splits)
        if total != 100:
            raise ValueError(f"Revenue split percentages must add up to 100 (got {total})")
        return self


class RevenueShareOut(BaseModel):
    user_id: int
    percentage: int


class RevenueSplitResponse(BaseModel):
    message: str
    splits: list[RevenueShareOut]


class WatchTimeSplitUpdateRequest(BaseModel):
    """
    PUT /api/videos/:id/watch-time-split — replaces the entire watch-time split.
    Entries must be the creator or a tagged collaborator; percentages add up to 100.
    """
    splits: list[RevenueShareEntry] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_splits(self) -> "WatchTimeSplitUpdateRequest":
        user_ids = [s.user_id for s in self.splits]
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("Each user can only appear once in the watch-time split")
        total = sum(s.percentage for s in self.splits)
        if total != 100:
            raise ValueError(f"Watch-time split percentages must add up to 100 (got {total})")
        return self


class WatchTimeSplitResponse(BaseModel):
    message: str
    splits: list[RevenueShareOut]


# ---- Comments ----

class CommentCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=2200)

    @field_validator("content")
    @classmethod
    def strip_content(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Comment can't be empty")
        return v


class CommentOut(BaseModel):
    id: int
    post_id: int | None = None
    reel_uid: str | None = None      # the reel's UID when the comment is on a reel
    user_id: int
    user: UserSummaryOut | None = None
    parent_id: int | None
    content: str
    media_url: str | None = None
    media_type: str | None = None
    created_at: datetime
    edited_at: datetime | None = None   # null until the author edits the text
    likes_count: int = 0
    replies_count: int = 0
    is_liked: bool = False
    like_id: int | None = None

    class Config:
        from_attributes = True


class PaginatedCommentsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[CommentOut]


# ---- Likes ----

LikeTarget = Literal["post", "reel", "video", "comment"]


class LikeCreate(ContentTarget):
    target_type: LikeTarget


class LikeOut(BaseModel):
    id: int
    user_id: int
    user: UserSummaryOut | None = None
    target_type: LikeTarget
    # Same id the like was made with: a reel's / video's UID, a post's or
    # comment's numeric id.
    target_id: int | str | None
    created_at: datetime

    class Config:
        from_attributes = True


class LikeActionResponse(BaseModel):
    message: str
    like: LikeOut | None = None
    likes_count: int | None = Field(
        default=None,
        description="`null` when liking a reel whose owner hid its like count (and you're not the owner).",
    )


class LikerOut(UserSummaryOut):
    # False: a deactivated or suspended account; its name and picture are hidden
    is_available: bool = True


class PaginatedReelLikesResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LikerOut]


class PaginatedLikesResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[UserSummaryOut]


# ==========================================================================
# Story Highlights
# ==========================================================================

class HighlightCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=50)
    cover_url: str | None = None
    story_ids: list[int] = Field(
        default_factory=list, description="Active story ids (owned by the caller) to seed the highlight with"
    )

    @field_validator("title")
    @classmethod
    def strip_title(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Title can't be empty")
        return v


class HighlightUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=50)
    cover_url: str | None = None

    @field_validator("title")
    @classmethod
    def strip_title(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("Title can't be empty")
        return v


class AddHighlightStoriesRequest(BaseModel):
    story_ids: list[int] = Field(..., min_length=1)


class HighlightItemOut(BaseModel):
    id: int
    media_url: str
    media_type: MediaType
    caption: str | None
    source_story_id: int | None
    added_at: datetime

    class Config:
        from_attributes = True


class HighlightOut(BaseModel):
    id: int
    user_id: int
    title: str
    cover_url: str | None
    created_at: datetime
    items_count: int = 0

    class Config:
        from_attributes = True


class HighlightDetailOut(HighlightOut):
    items: list[HighlightItemOut] = Field(default_factory=list)


class HighlightsListResponse(BaseModel):
    items: list[HighlightOut]


# ==========================================================================
# Saved Posts
# ==========================================================================

class SavePostRequest(BaseModel):
    post_id: int = Field(..., gt=0)


# ---- Saved (generalized: posts / reels / audio / series / collections) ----

class AudioOut(BaseModel):
    id: int
    title: str
    artist: str | None
    audio_url: str
    # Additive: library | original | voice (models.Audio.audio_source)
    audio_source: str | None = None

    class Config:
        from_attributes = True


class SeriesOut(BaseModel):
    id: int
    user_id: int
    title: str
    cover_url: str | None
    reels_count: int = 0
    created_at: datetime

    class Config:
        from_attributes = True


class SeriesCreate(BaseModel):
    title: str = Field(..., max_length=150)
    cover_url: str | None = None
    reel_ids: list[int] = Field(default_factory=list)


class SavedCreatorOut(BaseModel):
    id: int
    username: str
    full_name: str | None = None
    avatar_url: str | None = None
    is_following: bool = False


class SavedPreviewOut(BaseModel):
    """Uniform card for a saved post / reel / long video so a grid can be
    rendered without branching on the full detail object. `media_url` is
    the playable/viewable file, `thumbnail_url` the still to show in the
    grid (for an image post it is the image itself)."""
    content_type: str  # post | reel | video
    id: int | None = None      # posts only: reels and videos are identified by `uid`
    uid: str | None = None
    title: str | None = None
    caption: str | None = None
    media_url: str | None = None
    media_type: str | None = None  # image | video
    thumbnail_url: str | None = None
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    media_count: int = 1
    created_at: datetime | None = None
    creator: SavedCreatorOut | None = None

    @model_serializer(mode="wrap")
    def _no_numeric_id(self, handler):
        data = handler(self)
        if self.content_type != "post":
            data.pop("id", None)
        return data


class SavedItemOut(BaseModel):
    """One row in the Saved tab — exactly one of post/reel/video/audio/series
    is set, matching `type`. Post, reel and video rows also carry `preview`.
    `target_type` + `target_id` are what the save / unsave / collection
    requests take for this item (UID for reels and videos)."""
    type: SavedItemType
    target_type: SavedItemType | None = None
    target_id: int | str | None = None
    saved_at: datetime
    post: PostDetailOut | None = None
    reel: ReelFeedItemOut | None = None
    video: dict | None = None
    audio: AudioOut | None = None
    series: SeriesOut | None = None
    preview: SavedPreviewOut | None = None


class PaginatedSavedResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[SavedItemOut]
    category: str = "all"
    has_more: bool = False


class SavedCollectionItemsResponse(PaginatedSavedResponse):
    """GET /api/saved/collections/{id}: the collection and a page of its items."""
    collection: "SavedCollectionOut"


class SaveItemRequest(ContentTarget):
    """Save to "All Saved". Reels / videos: UID in `target_id`; posts / audio
    / series: numeric id."""
    target_type: SavedItemType


class SavedCollectionOut(BaseModel):
    id: int
    user_id: int
    name: str
    cover_url: str | None
    items_count: int = 0
    created_at: datetime

    class Config:
        from_attributes = True


class SavedCollectionCreate(BaseModel):
    name: str = Field(..., max_length=100)
    cover_url: str | None = None

    @field_validator("name")
    @classmethod
    def strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Collection name can't be empty")
        return v


class SavedCollectionUpdate(BaseModel):
    """PATCH: only the fields sent change. `cover_url: null` removes the cover."""
    name: str | None = Field(default=None, max_length=100)
    cover_url: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def something_to_change(self):
        if not self.model_fields_set:
            raise ValueError("Send name and/or cover_url")
        if "name" in self.model_fields_set:
            self.name = (self.name or "").strip()
            if not self.name:
                raise ValueError("Collection name can't be empty")
        return self


SavedCollectionItemsResponse.model_rebuild()


class AllSavedOut(BaseModel):
    """The default "All Saved" collection: everything the user saved, whether
    or not it is also in a collection. Its items are GET /api/saved."""
    name: str = "All Saved"
    is_default: bool = True
    items_count: int = 0
    items_url: str = "/api/saved"


class SavedCollectionsResponse(BaseModel):
    all_saved: AllSavedOut = Field(default_factory=AllSavedOut)
    items: list[SavedCollectionOut]


class AddToCollectionRequest(ContentTarget):
    target_type: SavedItemType


# ==========================================================================
# Share
# ==========================================================================

class InternalShareRequest(ContentTarget):
    """Instagram-style Share sheet: send a post, reel or long video into chat
    as a rich preview card (never a raw link). `recipient_ids` are people — a direct
    (1:1) conversation is reused if one already exists, or started fresh
    otherwise, same as tapping a person's name in the Share sheet.
    `conversation_ids` are existing threads (including group chats) to send
    the same share into directly, for picking a group from the sheet.
    At least one of the two is required; a single request can target both
    at once (Instagram lets you multi-select people and groups together)."""
    target_type: ShareContentType
    recipient_ids: list[int] = Field(
        default_factory=list, description="User ids to send a 1:1 share to"
    )
    conversation_ids: list[int] = Field(
        default_factory=list, description="Existing conversation ids (1:1 or group) to share into"
    )
    message: str | None = Field(default=None, max_length=500)

    @field_validator("recipient_ids")
    @classmethod
    def dedupe_recipients(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))

    @field_validator("conversation_ids")
    @classmethod
    def dedupe_conversations(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))

    @field_validator("message")
    @classmethod
    def strip_message(cls, v: str | None) -> str | None:
        v = v.strip() if v is not None else v
        return v or None

    @model_validator(mode="after")
    def require_a_target(self):
        if not self.recipient_ids and not self.conversation_ids:
            raise ValueError("At least one recipient or conversation is required")
        return self


class ShareOut(BaseModel):
    id: int
    sender_id: int
    recipient_id: int
    content_type: ShareContentType
    # Posts: content_id. Reels / long videos: content_uid instead (their
    # numeric id is never returned).
    content_id: int | None = None
    content_uid: str | None = None
    message: str | None
    created_at: datetime

    class Config:
        from_attributes = True

    @model_serializer(mode="wrap")
    def _one_content_ref(self, handler):
        return _public_ref_only(handler(self), self.content_type, "content")


class InternalShareResponse(BaseModel):
    message: str
    shares: list[ShareOut]
    # The chat message actually created in each target conversation (one
    # per recipient/conversation) — the rich preview card the recipient(s)
    # see, same shape as any other chat message.
    messages: list["MessageOut"]


class ShareLinkResponse(BaseModel):
    post_id: int
    url: str


class ReelShareLinkResponse(BaseModel):
    reel_uid: str
    url: str


class VideoShareLinkResponse(BaseModel):
    video_uid: str
    url: str


# ==========================================================================
# Snap / Camera & Filters
# ==========================================================================

class FilterOut(BaseModel):
    id: str
    name: str
    thumbnail_url: str | None = None
    category: str | None = None


class EditorFilterPreview(BaseModel):
    image_url: str                  # GET /api/filters/{id}/preview (JPEG rendered with this filter)
    css_filter: str                 # CSS approximation for a live preview in the app


class EditorFilterFfmpeg(BaseModel):
    filter: str                     # FFmpeg -vf chain at full intensity ("" = no change)
    supports_intensity: bool
    intensity_range: list[float] | None = None


class EditorFilterOut(BaseModel):
    """Video editor filter (reels, long videos, clips). Select it by `id`."""
    id: int
    name: str
    type: str
    description: str
    preview: EditorFilterPreview
    ffmpeg: EditorFilterFfmpeg


class FiltersResponse(BaseModel):
    items: list[FilterOut]                              # Snap camera filters (unchanged)
    editor_filters: list[EditorFilterOut] = []          # video editor filters, numeric ids


class SnapOut(BaseModel):
    id: int
    user_id: int
    media_url: str
    media_type: MediaType
    filter_id: str | None
    caption: str | None
    created_at: datetime

    class Config:
        from_attributes = True


# ==========================================================================
# Chat
# ==========================================================================

class ConversationCreate(BaseModel):
    participant_ids: list[int] = Field(
        ..., min_length=1, description="Other user ids in the conversation (caller is added automatically)"
    )
    title: str | None = Field(default=None, max_length=100, description="Group conversation name")
    description: str | None = Field(
        default=None, max_length=500, description="Group description (groups only, optional)"
    )

    @field_validator("participant_ids")
    @classmethod
    def dedupe_participants(cls, v: list[int]) -> list[int]:
        deduped = list(dict.fromkeys(v))
        if not deduped:
            raise ValueError("At least one other participant is required")
        return deduped


# ---- Interactive chat options (Business / Premium quick-reply buttons) ----

_OPTION_ACTION_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _clean_option_title(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("Option title can't be empty")
    if len(v) > chat_option_service.TITLE_MAX_LENGTH:
        raise ValueError(
            f"Option title can be at most {chat_option_service.TITLE_MAX_LENGTH} characters"
        )
    if not v.isprintable():
        raise ValueError("Option title can't contain line breaks or control characters")
    return v


def _clean_option_action(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("Option action can't be empty")
    if len(v) > chat_option_service.ACTION_MAX_LENGTH:
        raise ValueError(
            f"Option action can be at most {chat_option_service.ACTION_MAX_LENGTH} characters"
        )
    if not _OPTION_ACTION_RE.match(v):
        raise ValueError(
            "Option action may only contain letters, digits, '_', '-', '.' and ':' (e.g. 'track_order')"
        )
    return v


def _clean_greeting(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("Greeting can't be empty (send null to use the default greeting)")
    if len(v) > chat_option_service.GREETING_MAX_LENGTH:
        raise ValueError(f"Greeting can be at most {chat_option_service.GREETING_MAX_LENGTH} characters")
    return v


class ChatOptionIn(BaseModel):
    """One button to create."""
    title: str = Field(..., description="Button label, 1-24 characters", examples=["Today's Deals"])
    action: str = Field(
        ...,
        description="Machine-readable id the client acts on, 1-50 chars of letters, digits, _ - . :",
        examples=["deals"],
    )

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str) -> str:
        return _clean_option_title(v)

    @field_validator("action")
    @classmethod
    def check_action(cls, v: str) -> str:
        return _clean_option_action(v)


class ChatLinkOptionIn(ChatOptionIn):
    """A button that opens `url` (internal use: automation CTA buttons)."""
    url: str = Field(..., max_length=1000)


def _reject_duplicate_options(options: list["ChatOptionIn"]) -> None:
    titles = [o.title.casefold() for o in options]
    actions = [o.action.casefold() for o in options]
    if len(set(titles)) != len(titles):
        raise ValueError("Option titles must be unique within a message")
    if len(set(actions)) != len(actions):
        raise ValueError("Option actions must be unique within a message")


class ChatOptionsCreate(BaseModel):
    """POST /api/chat/options"""
    message_id: int = Field(..., gt=0)
    options: list[ChatOptionIn] = Field(
        ..., min_length=1, max_length=chat_option_service.MAX_OPTIONS_PER_MESSAGE
    )

    @model_validator(mode="after")
    def no_duplicates(self):
        _reject_duplicate_options(self.options)
        return self


class ChatOptionUpdate(BaseModel):
    """PUT /api/chat/options/{option_id} — send only what changes."""
    title: str | None = None
    action: str | None = None
    is_enabled: bool | None = Field(
        default=None, description="false hides the button from recipients and stops it being selectable"
    )

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str | None) -> str | None:
        return None if v is None else _clean_option_title(v)

    @field_validator("action")
    @classmethod
    def check_action(cls, v: str | None) -> str | None:
        return None if v is None else _clean_option_action(v)

    @model_validator(mode="after")
    def at_least_one(self):
        sent = self.model_fields_set & {"title", "action", "is_enabled"}
        if not sent:
            raise ValueError("Send at least one of title, action, is_enabled")
        for name in sent:
            if getattr(self, name) is None:
                raise ValueError(f"{name} can't be null")
        return self


class ChatOptionOut(BaseModel):
    id: int
    title: str
    action: str
    # Set for a link button: the client opens this URL when tapped.
    url: str | None = None
    is_enabled: bool = True

    class Config:
        from_attributes = True


class ChatDefaultMenuUpdate(BaseModel):
    """PUT /api/chat/options/default-menu — send only what changes."""
    is_enabled: bool | None = Field(
        default=None, description="Turn the automatic menu on/off. Needs at least one option to turn on."
    )
    greeting: str | None = Field(
        default=None,
        description="Text of the automatic message (max 1000 chars). `null` resets to the default greeting.",
        examples=["Hi! Welcome to our shop. How can we help you?"],
    )
    options: list[ChatOptionIn] | None = Field(
        default=None,
        max_length=chat_option_service.MAX_OPTIONS_PER_MESSAGE,
        description="The full menu, replacing the saved one (0-5 buttons, in display order).",
    )

    @field_validator("greeting")
    @classmethod
    def check_greeting(cls, v: str | None) -> str | None:
        return None if v is None else _clean_greeting(v)

    @model_validator(mode="after")
    def validate_fields(self):
        sent = self.model_fields_set & {"is_enabled", "greeting", "options"}
        if not sent:
            raise ValueError("Send at least one of is_enabled, greeting, options")
        for name in ("is_enabled", "options"):
            if name in sent and getattr(self, name) is None:
                raise ValueError(f"{name} can't be null")
        if self.options:
            _reject_duplicate_options(self.options)
        return self


class ChatDefaultMenuOptionOut(BaseModel):
    title: str
    action: str


class ChatDefaultMenuOut(BaseModel):
    is_enabled: bool = False
    greeting: str = Field(
        chat_option_service.DEFAULT_GREETING,
        description="The text that will be sent (the default greeting if you haven't set one).",
    )
    options: list[ChatDefaultMenuOptionOut] = []
    inactivity_hours: int = Field(
        chat_option_service.DEFAULT_MENU_INACTIVITY_HOURS,
        description="The menu is (re)sent when a customer writes after this many hours of silence.",
    )


class ChatMessageOptionsOut(BaseModel):
    """A message's text together with its buttons — what the client renders."""
    message_id: int
    text: str | None = None
    options: list[ChatOptionOut] = []


class PaginatedChatOptionsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ChatMessageOptionsOut]


class ChatOptionSelectRequest(BaseModel):
    option_id: int = Field(..., gt=0)


class ChatOptionSelectionOut(BaseModel):
    message_id: int
    option_id: int
    title: str
    action: str
    selected: bool = True


class ChatOptionAnalyticsOut(BaseModel):
    option_id: int
    title: str
    action: str
    selection_count: int = Field(..., description="Distinct users who selected this option")


class MessageCreate(_TargetRef):
    """Text message, or a shared post / reel / video. To share, send
    `target_type` + `target_id` (UID for a reel / video, numeric id for a
    post); `content` is then an optional note. Without a share, `content` is
    required. The older `shared_post_id` / `shared_reel_id` fields are still
    read, but a reel's must hold its UID."""
    content: str | None = Field(default=None, min_length=1, max_length=2200)
    message_type: str = Field(default="text", pattern="^(text|sticker)$")
    sticker_id: int | None = Field(default=None, gt=0)
    reply_to_message_id: int | None = Field(
        default=None, gt=0, description="Reply to another message in this conversation"
    )
    target_type: Literal["post", "reel", "video"] | None = Field(
        default=None, description="Share this kind of content into the conversation"
    )
    target_id: int | str | None = Field(
        default=None, description="Reel / video: its UID. Post: its numeric id."
    )
    options: list[ChatOptionIn] | None = Field(
        default=None,
        max_length=chat_option_service.MAX_OPTIONS_PER_MESSAGE,
        description="Optional clickable buttons (max 5) sent with a text message. "
        "Business / Premium accounts only (403 otherwise); needs `content`.",
    )

    @field_validator("content")
    @classmethod
    def strip_content(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip() or None

    @model_validator(mode="after")
    def require_content_or_share(self):
        shared = self.target_type is not None
        if shared != (self.target_id is not None):
            raise PydanticCustomError("content_ref", "target_type and target_id must be sent together")
        if self.message_type == "sticker":
            if self.sticker_id is None:
                raise ValueError("sticker_id is required for sticker messages")
            if self.content is not None or shared:
                raise ValueError("Sticker messages cannot include text or shared content")
            if self.options:
                raise ValueError("Sticker messages cannot include options")
        elif self.sticker_id is not None:
            raise ValueError("sticker_id is only valid when message_type is 'sticker'")
        elif self.content is None and not shared:
            raise ValueError("Message can't be empty")
        if self.options:
            if self.content is None:
                raise ValueError("A message with options needs text in `content`")
            if shared:
                raise ValueError("Options can't be attached to a shared reel or post")
            _reject_duplicate_options(self.options)
        return self


class MessageEditRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=2200)

    @field_validator("content")
    @classmethod
    def strip_content(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Message can't be empty")
        return v


class MessageReactionCreate(BaseModel):
    emoji: str = Field(..., min_length=1, max_length=16)

    @field_validator("emoji")
    @classmethod
    def strip_emoji(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Reaction can't be empty")
        return v


class MessageReactionOut(BaseModel):
    user_id: int
    emoji: str

    class Config:
        from_attributes = True


class SharedReelOut(BaseModel):
    """Preview card for a reel shared in chat, resolved per viewer: if the
    reel was deleted, or the viewer can't see it (private account they don't
    follow, or a block), `is_available` is False and only `reel_uid` is set
    (null once deleted). Full detail is GET /api/reels/uid/{reel_uid}."""
    reel_uid: str | None = None
    is_available: bool = True
    video_url: str | None = None
    thumbnail_url: str | None = None
    caption: str | None = None
    duration_seconds: float | None = None
    user: UserSummaryOut | None = None


class SharedPostOut(BaseModel):
    """Preview card for a post shared in chat, resolved per viewer — same
    is_available/visibility semantics as SharedReelOut (deleted post, or a
    private/blocked author, both come back unavailable). Full detail is
    GET /api/posts/{post_id}."""
    post_id: int
    is_available: bool = True
    media_url: str | None = None
    media_type: MediaType | None = None
    caption: str | None = None
    user: UserSummaryOut | None = None


class SharedVideoOut(BaseModel):
    """Preview card for a long-form Video shared in chat, resolved per
    viewer — same is_available semantics as SharedReelOut (deleted video,
    unpublished/private video, or a private/blocked author all come back
    unavailable with only `video_uid`, or nothing when the video was
    deleted). Full detail is GET /api/videos/uid/{video_uid}. The numeric
    video id is never returned."""
    video_uid: str | None = None
    is_available: bool = True
    title: str | None = None
    description: str | None = None
    video_url: str | None = None
    thumbnail_url: str | None = None
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    orientation: str | None = None
    user: UserSummaryOut | None = None


class MessageOut(BaseModel):
    id: int
    conversation_id: int
    sender_id: int
    content: str | None
    message_type: str = "text"
    sticker_id: int | None = None
    sticker: dict | None = None
    media_url: str | None = None
    media_type: MediaType | None = None
    forwarded_from_message_id: int | None = None
    reply_to_message_id: int | None = None
    reply_to: "MessageRepliedToOut | None" = None
    reply_to_story_id: int | None = None
    shared_story_id: int | None = None
    shared_story: "StoryPreviewOut | None" = None
    # Non-null `shared_reel`/`shared_post` means this message is a shared
    # reel/post (mutually exclusive); `content` is then just the optional
    # note.
    shared_reel_uid: str | None = None
    shared_reel: SharedReelOut | None = None
    shared_post_id: int | None = None
    shared_post: SharedPostOut | None = None
    # Reels and long videos are identified by UID only.
    shared_video_uid: str | None = None
    shared_video: SharedVideoOut | None = None
    # Chat attachments (additive; null on ordinary messages). message_type
    # says which: gallery item (image/video, album_* keys), location,
    # contact, document, gif, poll. `poll` = live results for this viewer.
    attachment: dict | None = None
    poll: dict | None = None
    is_auto_message: bool = False
    edited_at: datetime | None = None
    expires_at: datetime | None = None
    is_deleted: bool = False
    reactions: list[MessageReactionOut] = []
    # Clickable buttons (Business / Premium senders). Always present; [] for an
    # ordinary message. Recipients only get enabled options.
    options: list[ChatOptionOut] = []
    # Set only on the response to *your* send when it triggered the recipient's
    # automatic default menu: the business's greeting message (with `options`),
    # already created in the conversation. Otherwise null.
    auto_reply: "MessageOut | None" = None
    # "sent" | "delivered" | "read" — see models.MessageStatus. Always
    # "sent" from the sender's own point of view isn't tracked separately;
    # this reflects the furthest state any recipient has reached.
    status: str = "sent"
    # Starred (favourite) messages: POST /api/chat/messages/{id}/favorite.
    is_starred: bool = False
    # Shots (photo / video messages) and Shot Replays. Recipients:
    # replays_used / replays_left for themselves. Sender: is_replayed
    # ("Replayed" under your Shot) when "Tell me when they replay" is on.
    is_shot: bool = False
    replays_used: int = 0
    replays_left: int | None = None
    is_replayed: bool = False
    created_at: datetime

    class Config:
        from_attributes = True


class ChatParticipantOut(BaseModel):
    id: int
    username: str
    full_name: str | None
    avatar_url: str | None
    # False whenever this user has "Show activity status" turned off.
    is_online: bool = False
    # Additive (chat screens): an unexpired story this viewer is allowed to see.
    has_active_story: bool = False
    # Additive: "admin" | "member" for group conversations, null for 1:1.
    role: str | None = None


class PaginatedMessagesResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[MessageOut]


class ConversationNotificationSettingsUpdate(BaseModel):
    """Partial update: omitted settings retain their current values.
    Notifications screen: show_notifications, show_on_lock_screen, preview,
    sound, vibrate."""

    mute_messages: bool | None = None
    mute_calls: bool | None = None
    hide_message_previews: bool | None = None
    show_notifications: bool | None = Field(default=None, description='"Show notifications" for this chat')
    show_on_lock_screen: bool | None = Field(default=None, description='"Show on lock screen"')
    preview: Literal["name_and_message", "name_only", "nothing"] | None = Field(
        default=None, description='"Preview shows": name_and_message | name_only | nothing')
    sound: str | None = Field(default=None, max_length=30, description="A key from notification_sounds (default, none, ...)")
    vibrate: bool | None = None


class ConversationNotificationSettingsOut(BaseModel):
    conversation_id: int
    mute_messages: bool
    mute_calls: bool
    hide_message_previews: bool
    show_notifications: bool = True
    show_on_lock_screen: bool = True
    preview: str = "name_and_message"
    preview_label: str = "Name and message"
    sound: str = "default"
    sound_label: str = "Default"
    vibrate: bool = True


class ConversationMuteUpdate(BaseModel):
    """Mute notifications screen. Body is optional: no body = until you turn
    it back on, silencing messages and Shots (the old behaviour)."""

    duration: Literal["off", "1h", "8h", "1w", "always"] = Field(
        default="always", description="off = Don't mute; always = Until I turn it back on")
    messages: bool = Field(default=True, description="No sound or vibration for new messages")
    shot_sounds: bool = Field(default=True, description="No alert when a Shot arrives")


class ConversationMuteOut(BaseModel):
    message: str
    conversation_id: int
    muted: bool
    duration: str
    duration_label: str
    muted_until: datetime | None = None
    messages: bool
    shot_sounds: bool


SKIP_SECONDS = 10
# A player can report a position a little past the end (rounding / last frame).
SKIP_END_TOLERANCE_SECONDS = 1.0


class VideoSkipRequest(BaseModel):
    """Long-video 10-second skip (double-tap). Send direction OR side."""

    current_position_seconds: float = Field(..., ge=0, le=172800, description="Where the player is now, in seconds")
    direction: Literal["forward", "backward"] | None = Field(default=None, description="forward = +10 s, backward = -10 s")
    side: Literal["right", "left"] | None = Field(default=None, description="Double-tap side: right = forward, left = backward")
    quality: str | None = Field(default=None, description="Rendition being played (e.g. 720p), 'original' or 'auto' (default)")

    @model_validator(mode="after")
    def _direction_or_side(self):
        if self.direction is None and self.side is None:
            raise ValueError("Send direction (forward | backward) or side (right | left)")
        implied = {"right": "forward", "left": "backward"}.get(self.side) if self.side else None
        if self.direction and implied and self.direction != implied:
            raise ValueError(f"side '{self.side}' means {implied}, but direction is '{self.direction}'")
        if self.direction is None:
            self.direction = implied
        if self.side is None:
            self.side = "right" if self.direction == "forward" else "left"
        return self


class VideoPlaybackQualityOut(BaseModel):
    quality: str
    url: str
    width: int | None = None
    height: int | None = None


class VideoSkipResponse(BaseModel):
    message: str
    video_uid: str
    direction: str
    side: str
    skip_seconds: int = SKIP_SECONDS
    previous_position_seconds: float
    position_seconds: float           # the updated playback position - seek the player here
    skipped_seconds: float            # actually moved (negative when going back; less than 10 at an edge)
    duration_seconds: float
    remaining_seconds: float
    at_start: bool
    at_end: bool
    clamped: bool                     # hit 0 or the end, so the full 10 s couldn't be skipped
    playback: VideoPlaybackQualityOut | None = None   # the rendition to keep playing (null for auto)


class ShotReplayResponse(BaseModel):
    message: str
    message_id: int
    conversation_id: int
    replays_used: int
    replays_allowed: int
    replays_left: int


class RestrictStatusOut(BaseModel):
    user_id: int
    username: str
    is_restricted: bool
    restricted_at: datetime | None = None


class ConversationOut(BaseModel):
    id: int
    is_group: bool
    title: str | None
    created_at: datetime
    participants: list[ChatParticipantOut]
    last_message: MessageOut | None = None
    unread_count: int = 0
    # Message-request status of the chat. 1:1: "pending" for BOTH people
    # until the receiver accepts (use request_direction / is_request to tell
    # sender from receiver), then "accepted". Groups: always "accepted".
    status: str = "accepted"
    # The viewer's own participant row status (what `status` used to hold):
    # "pending" = the chat sits in the viewer's Message Requests.
    my_participant_status: str = "accepted"
    # 1:1 pending requests only: "outgoing" (you sent it, waiting for them)
    # or "incoming" (they sent it, you can accept / decline). null otherwise.
    request_direction: str | None = None
    is_muted: bool = False
    # Only meaningful from POST /api/chat/conversations: whether this call
    # just created the 1:1 thread (vs. returning an existing one), and — if
    # so — the auto-intro DM that was sent on B's behalf. Both are None on
    # every other endpoint that returns a ConversationOut (GET /conversations
    # etc), since they're only relevant at the moment of creation.
    is_new_conversation: bool | None = None
    profile_message: "ProfileMessageOut | None" = None
    # ---- Additive fields for the unified Chats / Groups screens. Every one
    # has a default, so existing clients that ignore them are unaffected. ----
    conversation_type: str = "direct"  # "direct" | "group"
    # Ready-to-render row title/avatar: the group's title/avatar, or the other
    # person's full_name-or-username/avatar for a 1:1 chat.
    display_name: str | None = None
    avatar_url: str | None = None
    description: str | None = None
    member_count: int = 0
    my_role: str | None = None  # "admin" | "member" in groups, null for 1:1
    other_participant: ChatParticipantOut | None = None  # 1:1 only
    is_request: bool = False  # incoming request: show Accept / Decline (= request_direction == "incoming")
    is_locked: bool = False   # Chat Lock (synced across devices); locked chats show under filter=locked
    last_message_at: datetime | None = None
    streak: "ConversationStreakOut | None" = None  # 1:1 only, null if never started
    # 1:1 only, the other person's row: "pending" = they haven't accepted
    # your message request yet (awaiting_acceptance = outgoing request).
    other_participant_status: str | None = None
    awaiting_acceptance: bool = False
    # 1:1 only: the other person left this chat (older "delete chat" behaviour);
    # other_participant still shows who it was.
    other_participant_left: bool = False


class ConversationStreakOut(BaseModel):
    days: int
    is_active: bool
    # Both people already sent a shot today (streak day secured).
    completed_today: bool = False
    sent_today_by_me: bool = False
    sent_today_by_them: bool = False
    # When the streak breaks if today isn't completed (end of the streak day
    # in STREAK_TIMEZONE). Null when inactive or already completed today.
    expires_at: datetime | None = None
    longest_days: int = 0


class ProfileMessageOut(BaseModel):
    message: str
    profile_id: int
    account_type: AccountType


class ConversationsResponse(BaseModel):
    items: list[ConversationOut]
    # Additive pagination / badge info (GET /api/chat/conversations only;
    # null elsewhere). total/has_more describe the current filter.
    total: int | None = None
    page: int | None = None
    limit: int | None = None
    has_more: bool = False
    unread_conversations_count: int | None = None
    requests_count: int | None = None  # incoming requests (the Requests badge)
    outgoing_requests_count: int | None = None  # requests you sent that aren't accepted yet


# ---- Group details / management ----

class ChatMemberOut(ChatParticipantOut):
    joined_at: datetime | None = None
    is_me: bool = False


class SharedMediaItemOut(BaseModel):
    message_id: int
    sender_id: int
    media_url: str
    media_type: MediaType | None = None
    created_at: datetime


class ConversationDetailOut(BaseModel):
    id: int
    is_group: bool
    conversation_type: str
    title: str | None = None
    display_name: str | None = None
    description: str | None = None
    avatar_url: str | None = None
    created_at: datetime
    created_by: UserSummaryOut | None = None
    member_count: int
    my_role: str | None = None
    my_status: str = "accepted"
    # Same meaning as on ConversationOut (1:1 message requests).
    request_status: str = "accepted"
    request_direction: str | None = None
    is_request: bool = False
    awaiting_acceptance: bool = False
    other_participant_status: str | None = None
    is_muted: bool = False
    can_manage: bool = False  # caller may edit info / members / roles
    admin_ids: list[int] = []
    admins: list[ChatMemberOut] = []
    # Paginated (members_page / members_limit); null when include_members=false.
    members: list[ChatMemberOut] | None = None
    members_total: int = 0
    members_page: int = 1
    members_limit: int = 0
    members_has_more: bool = False
    shared_media_count: int = 0
    shared_links_count: int = 0
    # Latest media thumbnails; null unless include_shared_media=true. The full
    # gallery is GET /api/chat/conversations/{id}/media.
    shared_media: list[SharedMediaItemOut] | None = None
    streak: ConversationStreakOut | None = None
    other_participant_left: bool = False


class GroupUpdateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    remove_avatar: bool = False

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("title cannot be blank")
        return v


class GroupMembersAddRequest(BaseModel):
    user_ids: list[int] = Field(..., min_length=1, max_length=50)

    @field_validator("user_ids")
    @classmethod
    def _dedupe(cls, v: list[int]) -> list[int]:
        return list(dict.fromkeys(v))


class GroupRoleUpdateRequest(BaseModel):
    role: str = Field(..., pattern="^(admin|member)$")


class GroupActionResponse(BaseModel):
    message: str
    conversation: ConversationDetailOut


# ---- Participant details (chat info screen) ----

class ParticipantDetailsOut(BaseModel):
    user_id: int
    username: str
    full_name: str | None = None
    avatar_url: str | None = None
    bio: str | None = None
    is_private: bool = False
    is_online: bool = False
    # Null when either side has "Show activity status" off (reciprocal,
    # like Instagram), or the user was never seen.
    last_seen_at: datetime | None = None
    activity_status_visible: bool = False
    followers_count: int = 0
    following_count: int = 0
    posts_count: int = 0
    is_following: bool = False
    is_followed_by: bool = False
    request_pending: bool = False
    is_blocked: bool = False
    has_active_story: bool = False
    shared_media_count: int = 0
    shared_links_count: int = 0
    conversation_id: int
    role: str | None = None
    joined_at: datetime | None = None
    membership_status: str = "accepted"
    is_me: bool = False


# ---- Streak dashboard ----

class StreakPartnerOut(BaseModel):
    conversation_id: int
    user: UserSummaryOut
    days: int
    longest_days: int = 0
    is_active: bool
    completed_today: bool = False
    sent_today_by_me: bool = False
    sent_today_by_them: bool = False
    expires_at: datetime | None = None
    last_activity_day: date | None = None
    started_on: date | None = None


class StreakLeaderboardEntryOut(BaseModel):
    rank: int
    user: UserSummaryOut
    best_streak_days: int
    active_streaks: int
    is_me: bool = False


class StreakDashboardOut(BaseModel):
    timezone: str
    today: date
    total_active_streaks: int
    longest_active_streak: int
    my_rank: int | None = None
    my_best_streak_days: int = 0
    streaks: list[StreakPartnerOut]
    streaks_total: int
    leaderboard: list[StreakLeaderboardEntryOut]
    leaderboard_total: int
    page: int
    limit: int
    has_more: bool


class ChatFontUpdateRequest(BaseModel):
    font: str = Field(..., min_length=1, max_length=50)


class ChatFontResponse(BaseModel):
    message: str
    font: str


class MarkReadResponse(BaseModel):
    message: str
    last_read_message_id: int | None


class OnlineStatusOut(BaseModel):
    user_id: int
    is_online: bool


# ==========================================================================
# Notifications
# ==========================================================================

class UploadFileIn(BaseModel):
    # audio: a dubbed / translated soundtrack of the reel or long video, with its language_code
    role: Literal["media", "cover", "audio"] = "media"
    language_code: str | None = Field(default=None, max_length=50, validation_alias=AliasChoices("language_code", "languageCode"))
    file_name: str = Field(min_length=1, max_length=255, validation_alias=AliasChoices("file_name", "fileName"))
    mime_type: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("mime_type", "mimeType"))
    size_bytes: int = Field(gt=0, validation_alias=AliasChoices("size_bytes", "sizeBytes"))

    @field_validator("mime_type")
    @classmethod
    def lower(cls, value: str) -> str:
        return value.lower().split(";")[0].strip()


class UploadCreate(BaseModel):
    """POST /api/uploads. `client_upload_id` (or `clientUploadId`): an id the
    app makes once per upload, e.g. a UUID, and sends again on every retry."""
    client_upload_id: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$",
                                  validation_alias=AliasChoices("client_upload_id", "clientUploadId"))
    content_type: Literal["post", "reel", "video", "story"] = Field(validation_alias=AliasChoices("content_type", "contentType"))
    files: list[UploadFileIn] = Field(min_length=1, max_length=20)
    metadata: dict[str, Any] = Field(default_factory=dict, description="The form fields of the normal create endpoint: caption, title, editor_state...")


class AudioTrackUpdate(BaseModel):
    """PATCH .../audio-tracks/{track_uid}"""
    language_code: str = Field(min_length=2, max_length=50, description="Code or name from GET /api/audio-tracks/languages")


class UploadPartsIn(BaseModel):
    file_id: str | None = Field(default=None, validation_alias=AliasChoices("file_id", "fileId"))
    part_numbers: list[int] | None = Field(default=None, max_length=100, validation_alias=AliasChoices("part_numbers", "partNumbers"),
                                           description="Leave out to get URLs for every missing part")


class NotificationOut(BaseModel):
    id: int
    type: NotificationType
    actor_id: int | None
    message: str
    target_type: str | None
    # Reels and long videos are referenced by `target_uid`, never by their
    # numeric id; every other target keeps `target_id`.
    target_id: int | None
    target_uid: str | None = None
    is_read: bool
    created_at: datetime
    event: str | None = Field(default=None, description="What exactly happened, e.g. post_like; null on older notifications")
    actor_username: str | None = None
    actor_avatar_url: str | None = None
    actor_count: int = Field(default=1, description="People in a grouped notification; actor_id is the latest one")
    screen: str | None = Field(default=None, description="App screen to open")
    data: dict[str, str] | None = Field(default=None, description="More ids for that screen, e.g. comment_id")

    class Config:
        from_attributes = True

    @model_serializer(mode="wrap")
    def _one_target_ref(self, handler):
        return _public_ref_only(handler(self), self.target_type, "target")


class PaginatedNotificationsResponse(BaseModel):
    total: int
    unread_count: int
    limit: int
    offset: int
    items: list[NotificationOut]


class UnreadCountResponse(BaseModel):
    unread_count: int


class NotificationReadResponse(BaseModel):
    message: str
    notification: NotificationOut


class DeviceTokenRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=255, description="The device's Firebase (FCM) token")
    platform: DevicePlatform | None = None

    @field_validator("token")
    @classmethod
    def _is_an_fcm_token(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("token is required")
        # These could be stored but never receive anything.
        if v.startswith(("ExponentPushToken[", "ExpoPushToken[")):
            raise ValueError("This is an Expo push token. Send the device's Firebase (FCM) token")
        if re.fullmatch(r"[0-9A-Fa-f]{64}", v):
            raise ValueError("This is an Apple (APNs) token. Send the device's Firebase (FCM) token")
        return v


class DeviceTokenRemove(BaseModel):
    token: str = Field(..., min_length=1, max_length=255)


class PushDeliveryOut(BaseModel):
    platform: str | None
    status: str = Field(description="pending, retry, sent, failed or skipped")
    error_code: str | None
    attempts: int
    next_attempt_at: datetime | None
    sent_at: datetime | None

    class Config:
        from_attributes = True


class PushStatusOut(BaseModel):
    notification_id: int
    status: str
    deliveries: list[PushDeliveryOut]


class DeviceTokenResponse(BaseModel):
    message: str
    token: str
    platform: DevicePlatform | None

# ==========================================================================
# Membership & Payments
# ==========================================================================

class MembershipPlanOut(BaseModel):
    id: int
    name: str
    description: str | None
    price_amount: int
    currency: str
    interval: MembershipInterval
    is_active: bool

    class Config:
        from_attributes = True


class MembershipPlansResponse(BaseModel):
    plans: list[MembershipPlanOut]


class SubscribeRequest(BaseModel):
    plan_id: int
    # Optional: ties this subscription to a payment that was already
    # confirmed paid via POST /api/payments/create-order + webhook.
    payment_order_id: int | None = None


class MembershipOut(BaseModel):
    id: int
    plan: MembershipPlanOut
    status: MembershipStatus
    current_period_start: datetime
    current_period_end: datetime | None

    class Config:
        from_attributes = True


class SubscribeResponse(BaseModel):
    message: str
    membership: MembershipOut


class MembershipStatusResponse(BaseModel):
    is_member: bool
    membership: MembershipOut | None


class CreateOrderRequest(BaseModel):
    plan_id: int
    provider: PaymentProvider = PaymentProvider.razorpay


class CreateOrderResponse(BaseModel):
    order_id: str  # the provider's id, for its checkout
    payment_order_id: int | None = None  # ours, for POST /api/membership/subscribe
    amount: int
    currency: str
    provider: PaymentProvider
    # Public key the client SDK needs to open the provider's checkout —
    # e.g. RAZORPAY_KEY_ID / STRIPE_PUBLISHABLE_KEY. Null when the server
    # has no provider keys configured (dev/log mode).
    provider_key: str | None
    status: PaymentStatus


class PaymentWebhookResponse(BaseModel):
    message: str
    order_id: str | None = None
    status: PaymentStatus | None = None


# ==========================================================================
# Discord Integration
# ==========================================================================

class DiscordServerStatsOut(BaseModel):
    guild_id: str | None
    name: str | None
    member_count: int | None
    online_count: int | None
    invite_url: str | None
    # True when these numbers came live from Discord's widget API; false
    # when DISCORD_GUILD_ID isn't configured or the widget is unreachable.
    live: bool


class DiscordLinkRequest(BaseModel):
    discord_user_id: str = Field(..., min_length=1, max_length=32)
    discord_username: str | None = Field(default=None, max_length=100)


class DiscordLinkResponse(BaseModel):
    message: str
    discord_user_id: str
    discord_username: str | None
    linked_at: datetime


class DiscordWebhookResponse(BaseModel):
    message: str
    event: str | None = None


# ==========================================================================
# Ads
# ==========================================================================

class AdEventRequest(BaseModel):
    """Body for POST /api/ads/impression and /api/ads/click."""

    placement: str = Field(..., max_length=50)
    platform: str | None = Field(default=None, max_length=10)
    ad_unit_id: str | None = Field(default=None, max_length=100)
    ad_id: str | None = Field(default=None, max_length=100)

    @field_validator("placement")
    @classmethod
    def _valid_placement(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in admob_service.PLACEMENTS:
            raise ValueError(
                "Invalid placement. Must be one of: " + ", ".join(admob_service.PLACEMENTS)
            )
        return v

    @field_validator("platform")
    @classmethod
    def _valid_platform(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower()
        if v not in admob_service.PLATFORMS:
            raise ValueError("Invalid platform. Must be one of: " + ", ".join(admob_service.PLATFORMS))
        return v


class AdEventResponse(BaseModel):
    message: str
    placement: str
    platform: str | None = None
    ad_unit_id: str | None = None
    ad_id: str | None = None


class AdMobPlacementConfig(BaseModel):
    enabled: bool
    ad_format: str  # native | banner | interstitial | app_open
    ad_unit_id: str | None


class AdMobConfigResponse(BaseModel):
    enabled: bool
    platform: str
    app_id: str | None
    placements: dict[str, AdMobPlacementConfig]


# ==========================================================================
# Creator earnings ledger
# ==========================================================================

class CreatorEarningOut(BaseModel):
    id: int
    source_type: EarningSourceType
    source_id: int | None
    amount_cents: int
    currency: str
    description: str | None
    created_at: datetime

    class Config:
        from_attributes = True


class PaginatedCreatorEarningsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    # All-time total across every ledger row (not just this page).
    total_earnings_cents: int
    currency: str
    items: list[CreatorEarningOut]


class CreatorEarningsSummaryOut(BaseModel):
    total_earnings_cents: int
    currency: str
    by_source: dict[str, int]
    monetization: MonetizationStatusOut


# ==========================================================================
# Creator-to-creator collaboration requests
# ==========================================================================

class CreatorCollaborationCreate(_TargetRef):
    partner_user_id: int = Field(..., gt=0)
    # Optional: propose collaborating on a reel you already own. If set, the
    # reel must belong to the requester: `target_type` "reel" + `target_id`
    # (its UID). The older `reel_uid` field is still read.
    target_type: Literal["reel"] | None = None
    target_id: str | None = None
    message: str | None = Field(default=None, max_length=500)
    proposed_revenue_share_percentage: int | None = Field(default=None, ge=0, le=100)
    proposed_amount_cents: int | None = Field(default=None, ge=0)
    watch_time_share_percentage: int | None = Field(default=None, ge=0, le=100)
    watch_time_expires_at: datetime | None = None

    @field_validator("message")
    @classmethod
    def strip_message(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v

    @model_validator(mode="after")
    def _type_and_id(self) -> "CreatorCollaborationCreate":
        if (self.target_type is None) != (self.target_id is None):
            raise PydanticCustomError("content_ref", "target_type and target_id must be sent together")
        return self


class CreatorCollaborationOut(BaseModel):
    id: int
    requester: UserSummaryOut
    partner: UserSummaryOut
    reel_uid: str | None = None
    message: str | None
    proposed_revenue_share_percentage: int | None
    proposed_amount_cents: int | None
    watch_time_share_percentage: int | None
    watch_time_expires_at: datetime | None
    status: CollaborationStatus
    created_at: datetime
    responded_at: datetime | None

    class Config:
        from_attributes = True


class PaginatedCreatorCollaborationResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[CreatorCollaborationOut]


# ==========================================================================
# Brand (paid-partnership) collaborations
# ==========================================================================

class BrandCollaborationCreate(BaseModel):
    creator_user_id: int = Field(..., gt=0)
    brand_name: str = Field(..., min_length=1, max_length=150)
    brand_contact_email: str | None = Field(default=None, max_length=255)
    campaign_title: str = Field(..., min_length=1, max_length=150)
    campaign_description: str | None = Field(default=None, max_length=1000)
    offer_amount_cents: int = Field(..., ge=0)
    currency: str = Field(default="INR", max_length=10)
    deliverables: str | None = Field(default=None, max_length=1000)

    @field_validator("brand_contact_email")
    @classmethod
    def validate_email(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not _EMAIL_RE.match(v):
            raise ValueError("Invalid email address")
        return v

    @field_validator("brand_name", "campaign_title", "campaign_description", "deliverables")
    @classmethod
    def strip_text_fields(cls, v: str | None) -> str | None:
        return v.strip() if v is not None else v


class BrandCollaborationOut(BaseModel):
    id: int
    created_by: UserSummaryOut
    creator: UserSummaryOut
    brand_name: str
    brand_contact_email: str | None
    campaign_title: str
    campaign_description: str | None
    offer_amount_cents: int
    currency: str
    deliverables: str | None
    status: BrandCollaborationStatus
    created_at: datetime
    responded_at: datetime | None

    class Config:
        from_attributes = True


class PaginatedBrandCollaborationResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[BrandCollaborationOut]


# ==========================================================================
# Unified search
# ==========================================================================

class SearchUserOut(BaseModel):
    id: int
    username: str
    full_name: str | None
    avatar_url: str | None
    is_private: bool
    account_type: AccountType
    is_following: bool = False

    class Config:
        from_attributes = True


class SearchSongOut(BaseModel):
    id: int
    title: str
    artist: str | None
    audio_url: str
    # Additive — where the sound comes from and whether you can use it:
    # audio_source library | original (a reel's / long video's own soundtrack,
    # owner + original_reel_uid set) | voice; can_use False + unavailable_reason
    # when it is visible but not reusable (e.g. remixing disabled).
    audio_source: str | None = None
    owner_id: int | None = None
    owner_username: str | None = None
    original_reel_uid: str | None = None
    can_use: bool | None = None
    unavailable_reason: str | None = None

    class Config:
        from_attributes = True


class SearchAllResult(BaseModel):
    users: list[SearchUserOut]
    songs: list[SearchSongOut]
    locations: list[LocationOut]
    hashtags: list[HashtagOut]


class PaginatedSearchUsersResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[SearchUserOut]


class PaginatedSearchSongsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[SearchSongOut]


# ---- Privacy: block / restrict / mute ----

class BlockActionResponse(BaseModel):
    message: str
    is_blocked: bool


class RestrictActionResponse(BaseModel):
    message: str
    is_restricted: bool


class CloseFriendActionResponse(BaseModel):
    message: str
    is_close_friend: bool


class MuteRequest(BaseModel):
    """POST /api/privacy/mute/:user_id — at least one of the two must be
    true (both default true, matching tapping "Mute" in the app, which
    mutes both by default)."""
    mute_posts: bool = True
    mute_stories: bool = True


class MuteOut(BaseModel):
    user: UserSummaryOut
    mute_posts: bool
    mute_stories: bool


class MuteActionResponse(BaseModel):
    message: str
    mute_posts: bool
    mute_stories: bool


class PaginatedMutedUsersResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[MuteOut]


# ---- Advanced stories: mentions / polls / questions ----

class StoryPreviewOut(BaseModel):
    id: int
    user_id: int
    media_url: str
    media_type: MediaType
    caption: str | None = None
    expires_at: datetime | None = None
    source_story_id: int | None = None


class ProfileViewItemOut(BaseModel):
    viewer: UserSummaryOut
    viewed_at: datetime


class ProfileViewsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ProfileViewItemOut]


class StoryMentionOut(BaseModel):
    id: int
    user: UserSummaryOut
    created_at: datetime

    class Config:
        from_attributes = True


class StoryPollOptionIn(BaseModel):
    text: str = Field(..., max_length=60)


class StoryPollIn(BaseModel):
    """Attach a poll sticker at story-creation time. Instagram's own poll
    sticker is always exactly two options, so that's what's enforced here
    (min_length=max_length=2) — see models.StoryPoll's docstring for why
    the table itself doesn't hardcode that."""
    question: str = Field(..., max_length=150)
    options: list[StoryPollOptionIn] = Field(..., min_length=2, max_length=2)


class StoryPollOptionOut(BaseModel):
    id: int
    text: str
    votes_count: int = 0

    class Config:
        from_attributes = True


class StoryPollOut(BaseModel):
    id: int
    question: str
    options: list[StoryPollOptionOut]
    total_votes: int = 0
    my_vote_option_id: int | None = None

    class Config:
        from_attributes = True


class StoryPollVoteRequest(BaseModel):
    option_id: int = Field(..., gt=0)


class StoryQuestionIn(BaseModel):
    """Attach a question sticker ("Ask me anything") at story-creation time."""
    prompt: str = Field(..., max_length=150)


class StoryQuestionResponseIn(BaseModel):
    response_text: str = Field(..., min_length=1, max_length=500)

    @field_validator("response_text")
    @classmethod
    def strip_response(cls, v: str) -> str:
        return v.strip()


class StoryQuestionResponseOut(BaseModel):
    id: int
    user: UserSummaryOut
    response_text: str
    created_at: datetime

    class Config:
        from_attributes = True


class StoryQuestionOut(BaseModel):
    id: int
    prompt: str
    responses_count: int = 0

    class Config:
        from_attributes = True


class StoryQuestionResponsesResponse(BaseModel):
    prompt: str
    items: list[StoryQuestionResponseOut]


# ---- Advanced DM: media messages, replies, message requests ----

class MessageRepliedToOut(BaseModel):
    """Compact preview of the message being replied to — enough to render
    a reply-quote UI without a second fetch."""
    id: int
    sender_id: int
    content: str | None
    media_type: MediaType | None
    is_deleted: bool
    is_reel_share: bool = False
    is_post_share: bool = False
    is_video_share: bool = False

    class Config:
        from_attributes = True


class MediaMessageResponse(BaseModel):
    """Returned by POST /api/chat/conversations/:id/media — same shape as
    MessageOut, kept as its own name since it's documented as a distinct
    upload flow in the API reference; the schema itself doesn't diverge."""
    id: int
    conversation_id: int
    sender_id: int
    content: str | None
    media_url: str | None
    media_type: MediaType | None
    reply_to_message_id: int | None
    created_at: datetime
    # same as MessageOut: starred, Shot and Shot Replays fields
    is_starred: bool = False
    is_shot: bool = False
    replays_used: int = 0
    replays_left: int | None = None
    is_replayed: bool = False
    # The recipient's automatic default menu, if this send triggered it (see MessageOut.auto_reply).
    auto_reply: MessageOut | None = None

    class Config:
        from_attributes = True


class ConversationRequestActionResponse(BaseModel):
    message: str
    conversation_id: int


# ==========================================================================
# Live
# ==========================================================================

class LiveCreate(BaseModel):
    title: str | None = Field(default=None, max_length=150)


class LiveSessionOut(BaseModel):
    id: int
    user: UserSummaryOut
    title: str | None
    status: LiveStatus
    started_at: datetime
    ended_at: datetime | None
    viewer_count: int = 0
    likes_count: int = 0

    class Config:
        from_attributes = True


class PaginatedLiveSessionsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LiveSessionOut]


class LiveActionResponse(BaseModel):
    message: str
    live: LiveSessionOut


class LiveViewerOut(BaseModel):
    id: int
    user: UserSummaryOut
    joined_at: datetime
    left_at: datetime | None

    class Config:
        from_attributes = True


class PaginatedLiveViewersResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LiveViewerOut]


class LiveViewerCountResponse(BaseModel):
    live_id: int
    viewer_count: int


class LiveCommentCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=500)


class LiveCommentOut(BaseModel):
    id: int
    user: UserSummaryOut
    content: str
    created_at: datetime

    class Config:
        from_attributes = True


class PaginatedLiveCommentsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LiveCommentOut]


class LiveLikeActionResponse(BaseModel):
    message: str
    liked: bool
    likes_count: int


# ==========================================================================
# Audio management (create/save) — audio discovery (details/reels/trending)
# already has its own schemas in the Reels section above.
# ==========================================================================

class SavedAudioActionResponse(BaseModel):
    message: str
    is_saved: bool


class PaginatedSavedAudioResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[AudioOut]


# ==========================================================================
# Reports / Moderation
# ==========================================================================

class ReportCreate(ContentTarget):
    target_type: ReportTargetType
    reason: ReportReason
    description: str | None = Field(default=None, max_length=1000)


class ReportOut(BaseModel):
    id: int
    target_type: ReportTargetType
    # A reel's UID (null once the reel is deleted); numeric for everything else.
    target_id: int | str | None
    reason: ReportReason
    description: str | None
    status: ReportStatus
    action: ReportAction | None
    created_at: datetime
    reviewed_at: datetime | None

    class Config:
        from_attributes = True


class PaginatedReportsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ReportOut]


class AdminReportOut(ReportOut):
    reporter: UserSummaryOut
    reviewed_by: UserSummaryOut | None = None


class PaginatedAdminReportsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[AdminReportOut]


class ReportStatusUpdate(BaseModel):
    status: ReportStatus
    action: ReportAction | None = Field(
        default=None,
        description="Optional side-effecting action to take alongside the status change "
        "— see models.ReportAction for what each one does.",
    )


# ==========================================================================
# Hashtag follow
# ==========================================================================

class HashtagFollowActionResponse(BaseModel):
    message: str
    is_following: bool


class PaginatedHashtagsResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[HashtagOut]


# ==========================================================================
# Recent search
# ==========================================================================

class RecentSearchCreate(BaseModel):
    query_text: str | None = Field(default=None, max_length=150)
    target_user_id: int | None = None

    @model_validator(mode="after")
    def _exactly_one(self):
        if bool(self.query_text) == bool(self.target_user_id):
            raise ValueError("Provide exactly one of query_text or target_user_id")
        return self


class RecentSearchOut(BaseModel):
    id: int
    query_text: str | None
    target_user: UserSummaryOut | None = None
    created_at: datetime

    class Config:
        from_attributes = True


class PaginatedRecentSearchResponse(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[RecentSearchOut]


# ==========================================================================
# Notification preferences
# ==========================================================================

class NotificationPreferencesOut(BaseModel):
    likes_enabled: bool
    comments_enabled: bool
    follows_enabled: bool
    mentions_enabled: bool
    messages_enabled: bool
    collaboration_requests_enabled: bool
    push_enabled: bool
    stories_enabled: bool = True
    posts_enabled: bool = True
    shares_enabled: bool = True
    groups_enabled: bool = True
    polls_enabled: bool = True
    remixes_enabled: bool = True
    engagement_enabled: bool = True

    class Config:
        from_attributes = True


class NotificationPreferencesUpdate(BaseModel):
    """Partial update; send true / false for the toggles you change."""
    likes_enabled: bool | None = None
    comments_enabled: bool | None = None
    follows_enabled: bool | None = None
    mentions_enabled: bool | None = None
    messages_enabled: bool | None = None
    collaboration_requests_enabled: bool | None = None
    push_enabled: bool | None = None
    stories_enabled: bool | None = None
    posts_enabled: bool | None = None
    shares_enabled: bool | None = None
    groups_enabled: bool | None = None
    polls_enabled: bool | None = None
    remixes_enabled: bool | None = None
    engagement_enabled: bool | None = None

    @model_validator(mode="after")
    def _no_nulls(self):
        # null used to reach the NOT NULL columns and fail with a 500
        nulls = [key for key in self.model_fields_set if getattr(self, key) is None]
        if nulls:
            raise ValueError(f"{nulls[0]} must be true or false")
        return self


# ==========================================================================
# Account / security
# ==========================================================================

class ChangeEmailRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        normalized, channel = normalize_identifier(value)
        if channel != OTPChannel.email:
            raise ValueError("Please provide a valid email address")
        return normalized


class VerifyChangeEmailRequest(ChangeEmailRequest):
    otp: str = Field(..., min_length=4, max_length=8)


class ChangePhoneRequest(BaseModel):
    phone_number: str = Field(..., min_length=7, max_length=30)

    @field_validator("phone_number")
    @classmethod
    def validate_phone_number(cls, value: str) -> str:
        normalized, channel = normalize_identifier(value)
        if channel != OTPChannel.phone:
            raise ValueError("Please provide a valid phone number")
        return normalized


class VerifyChangePhoneRequest(ChangePhoneRequest):
    otp: str = Field(..., min_length=4, max_length=8)


class DeleteAccountOTPRequest(BaseModel):
    channel: OTPChannel = Field(
        description="Verified contact method to receive the account deletion OTP"
    )


class DeleteAccountConfirmRequest(BaseModel):
    identifier: str = Field(..., description="The verified email or phone number receiving the deletion OTP")
    otp: str = Field(..., min_length=4, max_length=8)
    confirmation: Literal["DELETE"] = Field(
        ..., description='Must be exactly "DELETE" to confirm account deletion'
    )
    current_password: str | None = Field(
        default=None,
        description="Required for accounts that have a password; OTP-only accounts may omit it",
    )

    @field_validator("identifier")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        normalized, _ = normalize_identifier(value)
        return normalized


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        return _validate_password_strength(v)


# ==========================================================================
# Follower management
# ==========================================================================

class FollowStatusOut(BaseModel):
    is_following: bool
    is_followed_by: bool
    request_pending: bool


# ---- Krizil video upload page: captions, drafts, and comment-to-DM configuration ----
class ReelCaptionTrackOut(BaseModel):
    id: int
    reel_uid: str | None = None
    language: str
    format: str
    file_url: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class ReelCaptionTracksResponse(BaseModel):
    items: list[ReelCaptionTrackOut]


class ReelDraftCreateMetadata(BaseModel):
    title: str | None = Field(default=None, max_length=150)
    description: str | None = Field(default=None, max_length=2200)
    language: str | None = Field(default=None, max_length=50)
    ai_generated: bool = False
    audience: ReelAudience = ReelAudience.everyone
    age_restriction: AgeRestrictionInput = None
    visibility: ReelVisibility = ReelVisibility.private
    comments_enabled: bool = True
    hide_like_count: bool = False
    hide_comments: bool = False
    remixing_enabled: bool = True
    downloads_enabled: bool = True
    editor_state: dict[str, Any] | None = None


class ReelDraftOut(BaseModel):
    id: int
    user_id: int
    video_url: str
    thumbnail_url: str | None = None
    title: str | None = None
    caption: str | None = None
    language: str | None = None
    ai_generated: bool = False
    audience: ReelAudience = ReelAudience.everyone
    age_restriction: ReelAgeRestriction | None = None
    visibility: str
    comments_enabled: bool
    hide_like_count: bool
    hide_comments: bool
    remixing_enabled: bool = True
    downloads_enabled: bool = True
    editor_state: dict[str, Any] | None = None
    # Additive: the selected sound (rendered into the video on publish)
    audio_id: int | None = None
    audio_start_seconds: float | None = None
    # Share Reel screen (additive)
    hashtags: list[str] = Field(default_factory=list)
    tag_user_ids: list[int] = Field(default_factory=list)
    location_name: str | None = None
    location_id: int | None = None
    schedule_enabled: bool = False
    scheduled_at: datetime | None = Field(default=None, description="UTC. Null = publish immediately.")
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}

    @field_validator("hashtags", "tag_user_ids", mode="before")
    @classmethod
    def _null_list_as_empty(cls, value):
        return [] if value is None else value

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def _naive_scheduled_at_is_utc(cls, value):
        # Stored naive UTC (see video_settings_service.to_storage_utc).
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class ReelDraftUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=150)
    description: str | None = Field(default=None, max_length=2200)
    language: str | None = Field(default=None, max_length=50)
    ai_generated: bool | None = None
    audience: ReelAudience | None = None
    age_restriction: AgeRestrictionInput = None
    visibility: ReelVisibility | None = None
    comments_enabled: bool | None = None
    hide_like_count: bool | None = None
    hide_comments: bool | None = None
    remixing_enabled: bool | None = None
    downloads_enabled: bool | None = None
    editor_state: dict[str, Any] | None = None
    audio_id: int | None = Field(default=None, gt=0, description="Sound to use (null removes it)")
    audio_start_seconds: float | None = Field(default=None, ge=0)
    # Share Reel screen (additive). null / [] clears.
    hashtags: list[str] | None = Field(default=None, max_length=30)
    tag_user_ids: list[int] | None = Field(default=None, max_length=20)
    location_name: str | None = Field(default=None, max_length=150)
    location_id: int | None = Field(default=None, ge=1)
    scheduled_at: datetime | None = Field(
        default=None, description="ISO 8601, future; no offset = UTC. null = publish immediately."
    )

    @field_validator("hashtags")
    @classmethod
    def normalize_draft_hashtags(cls, values):
        return ReelUpdate.normalize_hashtags(values)

    @model_validator(mode="after")
    def reject_null_for_required_settings(self):
        for name in ("ai_generated", "audience", "visibility", "comments_enabled", "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class ReelDraftPublishResponse(BaseModel):
    message: str
    draft_id: int
    reel: ReelDetailOut


class CommentDMAutomationUpdate(BaseModel):
    enabled: bool = False
    greeting: str | None = Field(default=None, max_length=500)
    message: str | None = Field(default=None, max_length=2200)
    link_url: str | None = Field(default=None, max_length=1000)
    button_label: str | None = Field(default=None, max_length=80)
    button_url: str | None = Field(default=None, max_length=1000)
    follow_gate_enabled: bool = False
    follow_message: str | None = Field(default=None, max_length=2200)
    follow_link_url: str | None = Field(default=None, max_length=1000)
    follow_button_label: str | None = Field(default=None, max_length=80)
    follow_button_url: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_automation(self):
        if self.enabled and not (self.greeting or self.message):
            raise ValueError("Provide a greeting or message when automation is enabled")
        if self.follow_gate_enabled and not self.enabled:
            raise ValueError("follow_gate_enabled requires enabled=true")
        for field_name in ("link_url", "button_url", "follow_link_url", "follow_button_url"):
            value = getattr(self, field_name)
            if value and not value.lower().startswith(("https://", "http://")):
                raise ValueError(f"{field_name} must be an http:// or https:// URL")
        return self


class CommentDMAutomationOut(CommentDMAutomationUpdate):
    id: int
    reel_uid: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class PrivacySettingsPatch(BaseModel):
    """Partial update for the authenticated account's privacy settings."""
    model_config = {"extra": "forbid"}

    visibility: Literal["public", "private"] | None = None
    showActivityStatus: bool | None = None
    showFollowerList: bool | None = None
    showOnlineStatus: bool | None = None
    accountSuggestions: bool | None = None

    @model_validator(mode="after")
    def require_at_least_one_setting(self):
        if not self.model_fields_set:
            raise ValueError("Provide at least one privacy setting to update")
        return self


class PrivacySettingsOut(BaseModel):
    visibility: Literal["public", "private"]
    showActivityStatus: bool
    showFollowerList: bool
    showOnlineStatus: bool
    accountSuggestions: bool

class MessageSettingsPatch(BaseModel):
    """Partial update for the authenticated user's messaging settings."""
    model_config = {"extra": "forbid"}

    allowMessagesFrom: Literal["everyone", "following", "no_one"] | None = None
    readReceipts: bool | None = None
    activityStatus: bool | None = None
    filterMessageRequests: bool | None = None
    groupAddPermission: Literal["everyone", "following", "no_one"] | None = None

    @model_validator(mode="after")
    def require_at_least_one_setting(self):
        if not self.model_fields_set:
            raise ValueError("Provide at least one message setting to update")
        return self


class MessageSettingsOut(BaseModel):
    allowMessagesFrom: Literal["everyone", "following", "no_one"]
    readReceipts: bool
    activityStatus: bool
    filterMessageRequests: bool
    groupAddPermission: Literal["everyone", "following", "no_one"]



CONTENT_CATEGORY_IDS = (
    "artist", "blogger", "digital_creator", "education", "entertainment",
    "fashion", "food_lifestyle", "gaming", "health_fitness", "music",
    "photography", "technology", "travel", "business", "other",
)


class ContentCategorySave(BaseModel):
    """Create/replace the authenticated user's content category."""
    model_config = {"extra": "forbid"}

    category: Literal[
        "artist", "blogger", "digital_creator", "education", "entertainment",
        "fashion", "food_lifestyle", "gaming", "health_fitness", "music",
        "photography", "technology", "travel", "business", "other",
    ]
    customCategory: str | None = None

    @model_validator(mode="after")
    def validate_custom_category(self):
        if self.category == "other":
            if self.customCategory is None:
                raise ValueError("customCategory is required when category is other")
            normalized = self.customCategory.strip()
            if not normalized:
                raise ValueError("customCategory cannot be empty")
            if len(normalized) > 60:
                raise ValueError("customCategory must be 60 characters or fewer")
            self.customCategory = normalized
        elif self.customCategory is not None:
            raise ValueError("customCategory must be null unless category is other")
        return self


class ContentCategoryOut(BaseModel):
    category: str
    customCategory: str | None = None
    updatedAt: datetime | None = None


class ContentCategoryOption(BaseModel):
    id: str
    label: str
    allowsCustom: bool = False


# ---------------------------------------------------------------------------
# Comment-to-DM automation  (/api/comment-dm-automations)
# ---------------------------------------------------------------------------

CDM_MAX_KEYWORDS = 20
CDM_MAX_BUTTONS = 3
_CDM_URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.IGNORECASE)


def _cdm_clean_keyword(v: str) -> str:
    v = " ".join((v or "").split()).upper()
    if not v:
        raise ValueError("Keyword can't be empty")
    if len(v) > 50:
        raise ValueError("Keyword can be at most 50 characters")
    return v


def _cdm_clean_label(v: str) -> str:
    v = (v or "").strip()
    if not v:
        raise ValueError("Button label can't be empty")
    if len(v) > 24:
        raise ValueError("Button label can be at most 24 characters")
    if not v.isprintable():
        raise ValueError("Button label can't contain line breaks")
    return v


class CommentDMFlowButtonIn(BaseModel):
    label: str = Field(..., examples=["Open Resource →"])
    url: str = Field(..., max_length=1000, examples=["https://krizil.app/guide"])

    @field_validator("label")
    @classmethod
    def _label(cls, v: str) -> str:
        return _cdm_clean_label(v)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = (v or "").strip()
        if not _CDM_URL_RE.match(v):
            raise ValueError("Destination URL must be a valid http(s) URL")
        return v


class CommentDMFlowButtonOut(BaseModel):
    id: int
    label: str
    url: str
    position: int

    class Config:
        from_attributes = True


class _CommentDMFlowFields(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    content_type: Literal["post", "reel", "video"] | None = Field(
        default=None, description="Scope to one post/reel/video; omit both for all your content")
    content_id: int | str | None = Field(
        default=None, description="post: its numeric id; reel / video: its UID")
    reply_enabled: bool | None = Field(default=None, description="Step 1: post a public reply under the comment")
    reply_message: str | None = Field(default=None, max_length=140, examples=["Check your DMs!"])
    keywords: list[str] | None = Field(default=None, examples=[["LINK", "GUIDE"]])
    dm_message: str | None = Field(default=None, max_length=1000,
                                   examples=["Hey! Thanks for commenting. Tap below to get the link 👇"])
    reaction_label: str | None = Field(default=None, examples=["Send link"])
    hook_message: str | None = Field(default=None, max_length=1000,
                                     examples=["Here is your exclusive resource! Tap the button below to open it:"])
    buttons: list[CommentDMFlowButtonIn] | None = None
    once_per_user: bool | None = None

    @field_validator("reply_message", "dm_message", "hook_message", "name")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("reaction_label")
    @classmethod
    def _reaction(cls, v: str | None) -> str | None:
        return None if v is None else _cdm_clean_label(v)

    @field_validator("keywords")
    @classmethod
    def _keywords(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        cleaned = list(dict.fromkeys(_cdm_clean_keyword(k) for k in v))
        if len(cleaned) > CDM_MAX_KEYWORDS:
            raise ValueError(f"At most {CDM_MAX_KEYWORDS} keywords")
        return cleaned

    @field_validator("buttons")
    @classmethod
    def _buttons(cls, v: list[CommentDMFlowButtonIn] | None):
        if v is None:
            return None
        if len(v) > CDM_MAX_BUTTONS:
            raise ValueError(f"At most {CDM_MAX_BUTTONS} CTA buttons")
        labels = [b.label.casefold() for b in v]
        if len(set(labels)) != len(labels):
            raise ValueError("CTA button labels must be unique")
        return v

    @model_validator(mode="before")
    @classmethod
    def _read_target_names(cls, data):
        # target_type + target_id is accepted too, like every other request.
        data = _target_from_old_names(data)
        if isinstance(data, dict):
            data = dict(data)
            for name in ("type", "id"):
                if f"target_{name}" in data:
                    data[f"content_{name}"] = data.pop(f"target_{name}")
        return data

    @field_validator("content_id", mode="before")
    @classmethod
    def _check_content_id(cls, v, info):
        kind = info.data.get("content_type")
        return check_public_id(kind, v) if kind is not None and v is not None else v

    @model_validator(mode="after")
    def _scope(self):
        sent = {"content_type", "content_id"} & self.model_fields_set
        if sent and (self.content_type is None) != (self.content_id is None):
            raise PydanticCustomError("content_ref", "content_type and content_id must be sent together")
        return self


class CommentDMFlowAutomationCreate(_CommentDMFlowFields):
    activate: bool = Field(default=False, description="Save and go live in one call (Save button)")


class CommentDMFlowAutomationUpdate(_CommentDMFlowFields):
    """Partial update: only the fields you send change. Send content_type
    and content_id as null together to widen the scope to all content."""


class CommentDMFlowAutomationOut(BaseModel):
    id: int
    user_id: int
    name: str | None
    status: str
    is_live: bool
    content_type: str | None
    content_id: int | None = None   # post only
    content_uid: str | None = None  # reel / video: its UID
    reply_enabled: bool
    reply_message: str | None
    keywords: list[str]
    dm_message: str | None
    reaction_label: str | None
    hook_message: str | None
    buttons: list[CommentDMFlowButtonOut]
    once_per_user: bool
    missing_fields: list[str] = Field(description="What still blocks activation; [] when ready")
    stats: dict
    activated_at: datetime | None
    created_at: datetime
    updated_at: datetime | None


class CommentDMFlowAutomationList(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[CommentDMFlowAutomationOut]


class CommentDMFlowTestRequest(BaseModel):
    comment_text: str = Field(..., min_length=1, max_length=2200, examples=["Can you send me the LINK please? 🔥"])


class CommentDMFlowExecutionOut(BaseModel):
    id: int
    automation_id: int
    is_test: bool
    status: str
    skip_reason: str | None
    error: str | None
    commenter_id: int | None
    content_type: str | None
    content_id: int | None = None   # post only
    content_uid: str | None = None  # reel / video: its UID
    comment_id: int | None
    comment_text: str | None
    matched_keyword: str | None
    reply_comment_id: int | None
    conversation_id: int | None
    dm_message_id: int | None
    hook_message_id: int | None
    reaction_tapped_at: datetime | None
    hook_sent_at: datetime | None
    created_at: datetime

    class Config:
        from_attributes = True


class CommentDMFlowExecutionList(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[CommentDMFlowExecutionOut]


# ==========================================================================
# Explore search (Explore screen: tabs All / Accounts / Videos / Posts /
# Reels, Filter & Sort sheet). GET /api/explore/search
# ==========================================================================

class ExploreAccountOut(BaseModel):
    id: int
    username: str
    full_name: str | None = None
    avatar_url: str | None = None
    category: str | None = None        # "Street & Neon" line (content category / business category)
    is_verified: bool = False          # approved KPP (creator partner) application
    is_private: bool = False
    followers_count: int = 0
    is_following: bool = False         # Follow / Following button (false when logged out)


class ExploreAudioOut(BaseModel):
    id: int
    title: str | None = None
    artist: str | None = None


class ExploreReelOut(BaseModel):
    content_type: str = "reel"
    # Used internally to break ties when ranking; never serialized.
    id: int = Field(exclude=True)
    reel_uid: str | None = None
    thumbnail_url: str | None = None
    video_url: str | None = None
    caption: str | None = None
    title: str | None = None
    hashtags: list[str] = []
    location_name: str | None = None
    language: str | None = None
    audio: ExploreAudioOut | None = None
    is_remix: bool = False
    duration_seconds: float | None = None
    created_at: datetime | None = None
    user: UserSummaryOut
    views_count: int = 0
    likes_count: int = 0
    comments_count: int = 0


class ExploreMediaItemOut(BaseModel):
    url: str
    type: str | None = None           # image | video
    thumbnail_url: str | None = None
    position: int = 0


class ExplorePostOut(BaseModel):
    content_type: str = "post"
    id: int
    media_url: str | None = None      # cover (first item)
    media_type: str | None = None
    media_count: int = 1
    media: list[ExploreMediaItemOut] = []   # every carousel item, in order
    caption: str | None = None
    hashtags: list[str] = []
    location_name: str | None = None
    created_at: datetime | None = None
    user: UserSummaryOut
    likes_count: int = 0
    comments_count: int = 0


class ExploreVideoOut(BaseModel):
    content_type: str = "video"
    # Used internally to break ties when ranking; never serialized: long
    # videos are identified by video_uid only in public responses.
    id: int = Field(exclude=True)
    video_uid: str | None = None
    title: str | None = None
    description: str | None = None
    thumbnail_url: str | None = None
    video_url: str | None = None
    tags: list[str] = []
    category: str | None = None
    location_name: str | None = None
    orientation: str | None = None
    duration_seconds: float | None = None
    created_at: datetime | None = None
    user: UserSummaryOut
    views_count: int = 0
    likes_count: int = 0
    comments_count: int = 0


class ExploreSection(BaseModel):
    total: int
    has_more: bool
    page: int = 1
    total_pages: int = 0
    next_page: int | None = None
    items: list


class ExploreAccountsSection(ExploreSection):
    items: list[ExploreAccountOut]


class ExploreReelsSection(ExploreSection):
    items: list[ExploreReelOut]


class ExplorePostsSection(ExploreSection):
    items: list[ExplorePostOut]


class ExploreVideosSection(ExploreSection):
    items: list[ExploreVideoOut]


class ExploreContentSection(ExploreSection):
    """tab=all: videos, posts and reels in one ranked list (each item carries
    content_type "video" | "post" | "reel"), ordered by the same sort."""
    items: list[ExploreVideoOut | ExplorePostOut | ExploreReelOut]


class ExploreCounts(BaseModel):
    accounts: int = 0
    videos: int = 0
    posts: int = 0
    reels: int = 0


class ExploreSearchResponse(BaseModel):
    query: str | None = None
    tab: str
    sort: str
    upload_time: str
    page: int
    limit: int
    counts: ExploreCounts                 # matches per tab, with the same filters
    # what each section was ordered by, when it differs from `sort`
    # (e.g. posts have no view tracking, so most_viewed orders posts by engagement)
    sort_basis: dict[str, str] = {}
    accounts: ExploreAccountsSection | None = None
    videos: ExploreVideosSection | None = None
    posts: ExplorePostsSection | None = None
    reels: ExploreReelsSection | None = None
    # tab=all only: videos + posts + reels merged into one ranked list
    content: ExploreContentSection | None = None
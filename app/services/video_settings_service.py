"""
Upload-page settings for reels/videos (language, AI label, engagement
switches, audience, visibility, schedule) and the rules that enforce them.

Everything that decides "may this viewer see / interact with this reel?"
for the new settings lives here so the routers share one definition:

  - viewer_can_view / require_reel_viewable   -> a single reel, by id
  - visible_reels_clause                      -> list queries (feeds, profile...)
  - require_comments_open / require_comments_visible / likes visibility

Timezone convention (same as the rest of the app: everything is UTC):
  * incoming datetimes without a tz are read as UTC; aware ones are converted
  * stored as naive UTC (MySQL DATETIME has no tz; SQLite drops it)
  * returned as aware UTC (`...+00:00`)

Scheduling needs no worker for *visibility*: a reel whose schedule is still in
the future is simply filtered out at read time, and it appears on its own the
moment `scheduled_at` passes. That is restart-safe by construction. What a
worker would still be needed for is publish-time *side effects* (e.g.
notifying followers "new reel") — the project has no scheduler/worker today
(only the cron-style script app/cleanup_expired_stories.py), so none of that
is attempted here.
"""

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import models

# ---------------------------------------------------------------------------
# Language
# ---------------------------------------------------------------------------

# Canonical English name -> ISO 639-1 code. A request may use either the name
# (any case) or the code; the canonical name is what gets stored/returned.
# Add a row here to support another language — nothing else needs to change.
_LANGUAGES: dict[str, str] = {
    "Afrikaans": "af", "Albanian": "sq", "Amharic": "am", "Arabic": "ar",
    "Armenian": "hy", "Assamese": "as", "Azerbaijani": "az", "Basque": "eu",
    "Belarusian": "be", "Bengali": "bn", "Bhojpuri": "bho", "Bosnian": "bs",
    "Bulgarian": "bg", "Burmese": "my", "Catalan": "ca", "Chinese": "zh",
    "Croatian": "hr", "Czech": "cs", "Danish": "da", "Dogri": "doi",
    "Dutch": "nl", "English": "en", "Estonian": "et", "Filipino": "fil",
    "Finnish": "fi", "French": "fr", "Galician": "gl", "Georgian": "ka",
    "German": "de", "Greek": "el", "Gujarati": "gu", "Haitian Creole": "ht",
    "Hausa": "ha", "Hebrew": "he", "Hindi": "hi", "Hungarian": "hu",
    "Icelandic": "is", "Indonesian": "id", "Irish": "ga", "Italian": "it",
    "Japanese": "ja", "Javanese": "jv", "Kannada": "kn", "Kashmiri": "ks",
    "Kazakh": "kk", "Khmer": "km", "Konkani": "kok", "Korean": "ko",
    "Lao": "lo", "Latvian": "lv", "Lithuanian": "lt", "Macedonian": "mk",
    "Maithili": "mai", "Malay": "ms", "Malayalam": "ml", "Maltese": "mt",
    "Manipuri": "mni", "Marathi": "mr", "Mongolian": "mn", "Nepali": "ne",
    "Norwegian": "no", "Odia": "or", "Pashto": "ps", "Persian": "fa",
    "Polish": "pl", "Portuguese": "pt", "Punjabi": "pa", "Romanian": "ro",
    "Russian": "ru", "Sanskrit": "sa", "Santali": "sat", "Serbian": "sr",
    "Sindhi": "sd", "Sinhala": "si", "Slovak": "sk", "Slovenian": "sl",
    "Somali": "so", "Spanish": "es", "Swahili": "sw", "Swedish": "sv",
    "Tamil": "ta", "Telugu": "te", "Thai": "th", "Turkish": "tr",
    "Ukrainian": "uk", "Urdu": "ur", "Uzbek": "uz", "Vietnamese": "vi",
    "Welsh": "cy", "Yoruba": "yo", "Zulu": "zu",
}
_LANGUAGE_LOOKUP: dict[str, str] = {}
for _name, _code in _LANGUAGES.items():
    _LANGUAGE_LOOKUP[_name.lower()] = _name
    _LANGUAGE_LOOKUP[_code.lower()] = _name


# How each language writes its own name, for the language picker.
_NATIVE_NAMES: dict[str, str] = {
    "sq": "Shqip", "am": "አማርኛ", "ar": "العربية", "hy": "Հայերեն", "as": "অসমীয়া", "az": "Azərbaycanca", "eu": "Euskara",
    "be": "Беларуская", "bn": "বাংলা", "bho": "भोजपुरी", "bs": "Bosanski", "bg": "Български", "my": "မြန်မာ", "ca": "Català", "zh": "中文",
    "hr": "Hrvatski", "cs": "Čeština", "da": "Dansk", "doi": "डोगरी", "nl": "Nederlands", "et": "Eesti", "fi": "Suomi", "fr": "Français",
    "gl": "Galego", "ka": "ქართული", "de": "Deutsch", "el": "Ελληνικά", "gu": "ગુજરાતી", "ht": "Kreyòl Ayisyen", "he": "עברית", "hi": "हिन्दी",
    "hu": "Magyar", "is": "Íslenska", "id": "Bahasa Indonesia", "ga": "Gaeilge", "it": "Italiano", "ja": "日本語", "jv": "Basa Jawa",
    "kn": "ಕನ್ನಡ", "ks": "کٲشُر", "kk": "Қазақша", "km": "ខ្មែរ", "kok": "कोंकणी", "ko": "한국어", "lo": "ລາວ", "lv": "Latviešu",
    "lt": "Lietuvių", "mk": "Македонски", "mai": "मैथिली", "ms": "Bahasa Melayu", "ml": "മലയാളം", "mt": "Malti", "mr": "मराठी",
    "mn": "Монгол", "ne": "नेपाली", "no": "Norsk", "or": "ଓଡ଼ିଆ", "ps": "پښتو", "fa": "فارسی", "pl": "Polski", "pt": "Português",
    "pa": "ਪੰਜਾਬੀ", "ro": "Română", "ru": "Русский", "sa": "संस्कृतम्", "sr": "Српски", "si": "සිංහල", "sd": "سنڌي", "sk": "Slovenčina",
    "sl": "Slovenščina", "so": "Soomaali", "es": "Español", "sw": "Kiswahili", "sv": "Svenska", "ta": "தமிழ்", "te": "తెలుగు", "th": "ไทย",
    "tr": "Türkçe", "uk": "Українська", "ur": "اردو", "uz": "Oʻzbekcha", "vi": "Tiếng Việt", "cy": "Cymraeg", "yo": "Yorùbá", "zu": "isiZulu",
}


def language_info(raw: str) -> dict:
    """{language_code, language, native_name}; ValueError when unknown."""
    name = normalize_language(raw)
    code = _LANGUAGES[name]
    return {"language_code": code, "language": name, "native_name": _NATIVE_NAMES.get(code, name)}


def language_options() -> list[dict]:
    return [language_info(name) for name in supported_languages()]


def supported_languages() -> list[str]:
    return sorted(_LANGUAGES)


def normalize_language(raw: str | None) -> str:
    """Canonical language name for `raw` (name or ISO 639-1 code, any case).
    Raises ValueError with a client-readable message if empty/unknown."""
    if raw is None or not raw.strip():
        raise ValueError("language must not be empty")
    canonical = _LANGUAGE_LOOKUP.get(raw.strip().lower())
    if canonical is None:
        raise ValueError(
            f"Unsupported language '{raw.strip()[:50]}'. Use a language name such as "
            "'English' or 'Hindi', or its ISO 639-1 code such as 'en'."
        )
    return canonical


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    """Aware UTC view of a stored/incoming datetime (naive = already UTC)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_storage_utc(dt: datetime) -> datetime:
    """Naive-UTC form used for the DB column and for comparing against it."""
    return as_utc(dt).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Schedule state
# ---------------------------------------------------------------------------

def is_schedule_pending(reel: models.Reel, now: datetime | None = None) -> bool:
    """True while the reel is scheduled for a moment that hasn't arrived yet —
    i.e. it must not be shown to anyone but its owner/collaborators."""
    if not reel.schedule_enabled or reel.scheduled_at is None:
        return False
    return as_utc(reel.scheduled_at) > (now or utcnow())


def is_schedule_elapsed(reel: models.Reel, now: datetime | None = None) -> bool:
    """True once a schedule has fired — the reel went live on its schedule, so
    the schedule is history and can't be re-armed (see PUT .../schedule)."""
    if not reel.schedule_enabled or reel.scheduled_at is None:
        return False
    return as_utc(reel.scheduled_at) <= (now or utcnow())


# ---------------------------------------------------------------------------
# Who can see a reel
# ---------------------------------------------------------------------------

def _is_collaborator(db: Session, reel: models.Reel, viewer_id: int) -> bool:
    return (
        db.query(models.ReelCollaborator.id)
        .filter(
            models.ReelCollaborator.reel_id == reel.id,
            models.ReelCollaborator.user_id == viewer_id,
        )
        .first()
        is not None
    )


def viewer_is_member(db: Session, reel: models.Reel, viewer_id: int | None) -> bool:
    """HOOK for `visibility="members"`.

    There is no creator -> member relationship in the project: UserMembership
    is a *platform* subscription (user X pays for plan Y), not "user X
    subscribes to creator Z". Treating "has any active platform plan" as
    "is a member of this creator" would silently invent product semantics, so
    this deliberately returns False (fail closed: owner + collaborators only).
    When a creator-membership table exists, implement the lookup here AND the
    matching condition in visible_reels_clause().
    """
    return False


def viewer_can_view(db: Session, reel: models.Reel, viewer_id: int | None) -> bool:
    """Audience, visibility and schedule check for one reel."""
    if viewer_id is not None:
        if reel.user_id == viewer_id or _is_collaborator(db, reel, viewer_id):
            return True
    if is_schedule_pending(reel):
        return False
    # Uploads still being processed (or drafts) are owner-only, matching
    # the feeds, which list PUBLISHED reels only.
    if (getattr(reel, "upload_status", None) or "PUBLISHED").upper() != "PUBLISHED":
        return False
    visibility = reel.visibility or models.ReelVisibility.public.value
    if visibility == models.ReelVisibility.members.value:
        if not viewer_is_member(db, reel, viewer_id):
            return False
    elif visibility != models.ReelVisibility.public.value:
        return False  # private (or unknown value: fail closed)

    audience = getattr(reel, "audience", None) or models.ReelAudience.everyone.value
    if audience == models.ReelAudience.everyone.value:
        return True
    if viewer_id is None:
        return False
    if audience == models.ReelAudience.followers.value:
        return db.query(models.Follow.id).filter(
            models.Follow.follower_id == viewer_id,
            models.Follow.following_id == reel.user_id,
        ).first() is not None
    if audience == models.ReelAudience.close_friends.value:
        return db.query(models.CloseFriend.id).filter(
            models.CloseFriend.owner_id == reel.user_id,
            models.CloseFriend.friend_id == viewer_id,
        ).first() is not None
    return False


def require_reel_viewable(db: Session, reel: models.Reel, viewer_id: int | None) -> None:
    """404 — not 403 — when the viewer may not see the reel: a private or
    not-yet-published reel shouldn't even reveal that it exists (same stance
    as the block rule in content_routes._require_author_visible)."""
    if not viewer_can_view(db, reel, viewer_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reel not found")


def visible_reels_clause(db: Session, viewer_id: int | None):
    """SQL twin of viewer_can_view for list queries over models.Reel.
    Keep the two in step."""
    now = to_storage_utc(utcnow())
    live = or_(
        models.Reel.schedule_enabled.is_(False),
        models.Reel.scheduled_at.is_(None),
        models.Reel.scheduled_at <= now,
    )
    public = or_(
        models.Reel.visibility == models.ReelVisibility.public.value,
        models.Reel.visibility.is_(None),
    )
    audience = or_(models.Reel.audience == models.ReelAudience.everyone.value, models.Reel.audience.is_(None))
    if viewer_id is not None:
        followed_creator_ids = db.query(models.Follow.following_id).filter(models.Follow.follower_id == viewer_id)
        close_friend_creator_ids = db.query(models.CloseFriend.owner_id).filter(models.CloseFriend.friend_id == viewer_id)
        audience = or_(
            audience,
            and_(models.Reel.audience == models.ReelAudience.followers.value, models.Reel.user_id.in_(followed_creator_ids)),
            and_(models.Reel.audience == models.ReelAudience.close_friends.value, models.Reel.user_id.in_(close_friend_creator_ids)),
        )
    open_to_everyone = and_(public, live, audience)
    if viewer_id is None:
        return open_to_everyone
    collab_reel_ids = db.query(models.ReelCollaborator.reel_id).filter(
        models.ReelCollaborator.user_id == viewer_id
    )
    return or_(
        models.Reel.user_id == viewer_id,
        models.Reel.id.in_(collab_reel_ids),
        open_to_everyone,
    )


# ---------------------------------------------------------------------------
# Engagement switches
# ---------------------------------------------------------------------------

def require_comments_open(reel: models.Reel) -> None:
    """New comments/replies are refused for everyone (owner included) while
    comments are switched off. Existing comments are untouched."""
    if not reel.comments_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Comments are turned off for this reel"
        )


# The two hide switches exist at two levels: the owner's GLOBAL setting
# (User.hide_like_count / hide_comments — covers every post and reel they
# own) and, for reels only, the per-reel setting (Reel.hide_*). Hidden if
# EITHER is on. Posts have no per-post switch, so for them only the global
# one counts. These work on a Reel or a Post.

def like_count_hidden(content) -> bool:
    """Is this post/reel's like count hidden from everyone but the owner?"""
    return bool(getattr(content, "hide_like_count", False)) or bool(
        content.user is not None and content.user.hide_like_count
    )


def comments_hidden(content) -> bool:
    """Is this post/reel's comment thread hidden from everyone but the owner?"""
    return bool(getattr(content, "hide_comments", False)) or bool(
        content.user is not None and content.user.hide_comments
    )


def require_comments_visible(content, viewer_id: int | None) -> None:
    """When comments are hidden (globally or on this reel), only the owner can
    read the thread."""
    if comments_hidden(content) and viewer_id != content.user_id:
        kind = "reel" if isinstance(content, models.Reel) else "post"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=f"Comments are hidden on this {kind}"
        )


def likes_hidden_from(content, viewer_id: int | None) -> bool:
    """True when `viewer_id` must not be shown this post/reel's like count / likers."""
    return like_count_hidden(content) and viewer_id != content.user_id


_AGE_18_PLUS = {"18_plus", "18plus", "18", "adult", "adults", "18_and_above"}
_AGE_ALL = {"below_18", "all_ages", "allages", "all", "all_age"}


def normalize_age_restriction(raw):
    """
    Map client wording to the stored value. The UI shows "18+" and "All ages";
    the API stores 18_plus and below_18 ("All ages"). Accepts e.g. "18+",
    "18_plus", "All ages", "all_ages", "below_18". None / "" -> None.
    Unknown values are returned unchanged so the normal validation rejects them.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        return getattr(raw, "value", raw)
    key = raw.strip().lower().replace("+", "_plus").replace("-", "_").replace(" ", "_")
    key = key.replace("18_plus", "18_plus")
    if key == "":
        return None
    if key in _AGE_18_PLUS:
        return "18_plus"
    if key in _AGE_ALL:
        return "below_18"
    return raw


# ---------------------------------------------------------------------------
# Long videos (models.Video): collaborators and revenue split
# ---------------------------------------------------------------------------
# Long videos have no reel_collaborators / reel_revenue_shares rows (those
# tables point at reels.id). Their per-video settings already live in the
# existing upload_uid_settings JSON row (content_type="video"), written by
# /api/videos/uid/{video_uid}/... — collaborators and the revenue split are
# kept there too, so no new table is needed.

def long_video_settings(db: Session, video: models.Video) -> dict:
    row = (
        db.query(models.UploadUIDSettings)
        .filter_by(content_type="video", content_id=video.id)
        .first()
    )
    return dict(row.settings or {}) if row is not None else {}


def save_long_video_setting(db: Session, video: models.Video, key: str, value) -> dict:
    row = (
        db.query(models.UploadUIDSettings)
        .filter_by(content_type="video", content_id=video.id)
        .first()
    )
    if row is None:
        row = models.UploadUIDSettings(content_type="video", content_id=video.id, settings={})
        db.add(row)
    data = dict(row.settings or {})
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    row.settings = data  # reassign so the JSON change is persisted
    db.commit()
    return data


def long_video_collaborator_ids(db: Session, video: models.Video) -> list[int]:
    ids = long_video_settings(db, video).get("collaborators") or []
    return [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]


def long_video_revenue_split(db: Session, video: models.Video) -> list[dict]:
    splits = long_video_settings(db, video).get("revenue_split") or []
    return [
        {"user_id": s["user_id"], "percentage": s["percentage"]}
        for s in splits
        if isinstance(s, dict) and "user_id" in s and "percentage" in s
    ]


def replace_long_video_revenue_split(db: Session, video: models.Video, splits) -> list[dict]:
    """Same rules as the reel revenue split: only the creator or one of the
    video's collaborators may get a share (the request schema already checks
    "each user once" and "sums to 100"). Replaces the whole split."""
    allowed = set(long_video_collaborator_ids(db, video)) | {video.user_id}
    for entry in splits:
        if entry.user_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"User {entry.user_id} must be the creator or a tagged "
                    "collaborator before getting a revenue share"
                ),
            )
    value = [{"user_id": e.user_id, "percentage": e.percentage} for e in splits]
    save_long_video_setting(db, video, "revenue_split", value)
    return value

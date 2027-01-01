import enum
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import expression

from app.database import Base


class OTPChannel(str, enum.Enum):
    phone = "phone"
    email = "email"


class OTPPurpose(str, enum.Enum):
    signup = "signup"
    login = "login"
    reset_password = "reset_password"
    change_phone = "change_phone"
    change_email = "change_email"
    delete_account = "delete_account"


class Gender(str, enum.Enum):
    male = "male"
    female = "female"
    non_binary = "non_binary"
    prefer_not_to_say = "prefer_not_to_say"
    other = "other"


class MediaType(str, enum.Enum):
    image = "image"
    video = "video"
    audio = "audio"


class StoryVisibility(str, enum.Enum):
    public = "public"
    close_friends = "close_friends"


class LikeTargetType(str, enum.Enum):
    post = "post"
    reel = "reel"
    comment = "comment"


class ShareContentType(str, enum.Enum):
    post = "post"
    reel = "reel"
    # Long-form Video (models.Video). Added for POST /api/share/internal;
    # existing MySQL `shares.content_type` ENUMs are widened at startup by
    # app/schema_sync.py.
    video = "video"


class SavedItemType(str, enum.Enum):
    """What a bookmark points at — powers the Saved tab's category filter
    (All / Posts / Reels / Audio / Series)."""
    post = "post"
    reel = "reel"
    audio = "audio"
    series = "series"
    # Long-form videos keep their bookmarks in the existing
    # `video_saved_items` table (POST /api/videos/uid/{video_uid}/save). This value is
    # only used by the API layer to route `/api/saved` reads/writes there;
    # it is never written into `saved_items.target_type`.
    video = "video"


class NotificationType(str, enum.Enum):
    like = "like"
    comment = "comment"
    follow = "follow"
    follow_request = "follow_request"
    mention = "mention"
    share = "share"
    message = "message"
    # Creator-to-creator collaboration lifecycle (see
    # app/services/collaboration_service.py). Kept as three distinct values
    # rather than one so the client can dispatch on them directly, the same
    # way `follow` and `follow_request` are separate above.
    collaboration_request = "collaboration_request"
    collaboration_accepted = "collaboration_accepted"
    collaboration_rejected = "collaboration_rejected"
    collaboration_cancelled = "collaboration_cancelled"
    moderation_warning = "moderation_warning"
    # Brand (paid-partnership) collaboration lifecycle — same three-value
    # shape as the creator_collaboration_* values above, for the same
    # reason (see app/services/brand_collaboration_service.py).
    brand_collaboration_offer = "brand_collaboration_offer"
    brand_collaboration_accepted = "brand_collaboration_accepted"
    brand_collaboration_rejected = "brand_collaboration_rejected"
    # Someone tagged you in a post/reel/story ("tag"), or wants to and is
    # waiting on your approval because you have "approve tags manually" on
    # ("tag_request") — see app/services/tag_service.py.
    tag = "tag"
    tag_request = "tag_request"
    other = "other"


class TagPermission(str, enum.Enum):
    """Who is allowed to tag a user — models.UserTagSettings.allow_tags_from."""
    everyone = "everyone"
    following = "following"  # only people this user follows
    no_one = "no_one"


class MembershipInterval(str, enum.Enum):
    monthly = "monthly"
    yearly = "yearly"


class MembershipStatus(str, enum.Enum):
    active = "active"
    canceled = "canceled"
    expired = "expired"
    past_due = "past_due"


class PaymentProvider(str, enum.Enum):
    razorpay = "razorpay"
    stripe = "stripe"


class PaymentStatus(str, enum.Enum):
    created = "created"
    paid = "paid"
    failed = "failed"
    refunded = "refunded"


class DevicePlatform(str, enum.Enum):
    ios = "ios"
    android = "android"
    web = "web"


class ParticipantStatus(str, enum.Enum):
    """A conversation participant's status re: message requests. `pending`
    means the conversation is sitting in that participant's Message
    Requests (see chat_routes.get_message_requests) rather than their main
    inbox, until they accept or decline it."""
    accepted = "accepted"
    pending = "pending"


class AccountType(str, enum.Enum):
    """Personal vs. business profile — drives the auto-intro DM sent the
    first time someone messages this user (see chat_routes.create_conversation)."""
    personal = "personal"
    business = "business"


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    # Chosen during signup, must be globally unique — checked ahead of time via
    # /check-username, same pattern as Instagram's signup flow.
    username = Column(String(30), unique=True, index=True, nullable=False)
    phone_number = Column(String(20), unique=True, index=True, nullable=True)
    email = Column(String(255), unique=True, index=True, nullable=True)
    # Nullable: users who only ever sign in via phone/email OTP have no password set.
    hashed_password = Column(String(255), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    gender = Column(Enum(Gender), nullable=True)
    # Profile fields (displayed on the profile page, editable via PUT /api/users/:id)
    full_name = Column(String(100), nullable=True)
    bio = Column(String(150), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    is_private = Column(Boolean, default=False, nullable=False)
    is_phone_verified = Column(Boolean, default=False, nullable=False)
    is_email_verified = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    # Business-profile fields — only meaningful when account_type is
    # business. business_name/business_category surface on the profile;
    # business_description feeds the auto-intro DM's body text.
    account_type = Column(Enum(AccountType), default=AccountType.personal, nullable=False)
    business_name = Column(String(100), nullable=True)
    business_category = Column(String(100), nullable=True)
    business_description = Column(String(500), nullable=True)
    # New, additive — see add_user_admin_columns migration. Neither has any
    # UI to self-toggle; is_admin is set directly in the DB by whoever
    # provisions staff accounts, is_suspended only via
    # PUT /api/admin/reports/{id} (action=suspend_user).
    is_admin = Column(Boolean, default=False, nullable=False)
    is_suspended = Column(Boolean, default=False, nullable=False)
    # Per-user chat display-font preference — PUT /api/chat/settings/font.
    # Nullable/free-form on purpose: the client owns the list of valid font
    # names, same way it owns theme names, so the API doesn't hardcode one.
    chat_font = Column(String(50), nullable=True)
    # Preferred UI/content translation language (BCP-47-style short code).
    preferred_language = Column(String(10), nullable=False, default="en", server_default="en")
    # GLOBAL engagement switches (GET/PUT /api/users/me/engagement-settings):
    # they apply to every post and reel this user owns, on top of any
    # per-reel setting (Reel.hide_like_count / Reel.hide_comments) — either one
    # being on is enough to hide.
    hide_like_count = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    hide_comments = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    hide_share_count = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    hide_saved_count = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    # Updated when the user's chat WebSocket connects/disconnects. Only ever
    # shown to other people through chat_read_service.presence_for, which
    # applies the "Show activity status" privacy setting. NULL = never seen.
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    refresh_tokens = relationship(
        "RefreshToken", back_populates="user", cascade="all, delete-orphan"
    )
    posts = relationship("Post", back_populates="user", cascade="all, delete-orphan")
    reels = relationship("Reel", back_populates="user", cascade="all, delete-orphan")
    stories = relationship("Story", back_populates="user", cascade="all, delete-orphan")
    highlights = relationship(
        "Highlight", back_populates="user", cascade="all, delete-orphan"
    )
    snaps = relationship("Snap", back_populates="user", cascade="all, delete-orphan")
    device_tokens = relationship(
        "DeviceToken", back_populates="user", cascade="all, delete-orphan"
    )


class PendingSignup(Base):
    """
    Holds a signup's username/password/DOB after /register but before the OTP
    step confirms it. The real User row is only created once /verify-otp
    succeeds for purpose=signup — this keeps unverified identifiers/usernames
    from permanently reserving a spot, matching Instagram's "you're not
    signed up until you enter the code" behavior.

    The step-by-step signup (app/services/signup_service.py) uses the same row:
    it starts with only the identifier, and the other fields follow after the
    OTP. Only those rows have `session_expires_at`.
    """

    __tablename__ = "pending_signups"

    id = Column(Integer, primary_key=True, index=True)
    # One pending signup per identifier; a repeat /register call overwrites it.
    identifier = Column(String(255), unique=True, index=True, nullable=False)
    channel = Column(Enum(OTPChannel), nullable=False)
    username = Column(String(30), nullable=True)
    hashed_password = Column(String(255), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    gender = Column(Enum(Gender), nullable=True)
    full_name = Column(String(100), nullable=True)
    bio = Column(String(150), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    session_expires_at = Column(DateTime(timezone=True), nullable=True)
    session_token_hash = Column(String(255), unique=True, index=True, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class OTP(Base):
    __tablename__ = "otp_codes"

    id = Column(Integer, primary_key=True, index=True)
    # Phone number (E.164) or email address, depending on `channel`.
    identifier = Column(String(255), index=True, nullable=False)
    channel = Column(Enum(OTPChannel), nullable=False)
    purpose = Column(Enum(OTPPurpose), nullable=False)
    otp_hash = Column(String(255), nullable=False)
    attempts = Column(Integer, default=0, nullable=False)
    is_used = Column(Boolean, default=False, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # Only a hash of the refresh token is stored — the raw value is returned to
    # the client once and never persisted, same pattern as the OTP hashing.
    token_hash = Column(String(255), unique=True, index=True, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="refresh_tokens")


class Follow(Base):
    """
    A directed edge: `follower_id` follows `following_id`. For a private
    account, this row only gets created once the target accepts the
    corresponding FollowRequest below — a public account still goes
    straight to a Follow row with no approval step, same as before.
    """

    __tablename__ = "follows"
    __table_args__ = (
        UniqueConstraint("follower_id", "following_id", name="uq_follow_pair"),
    )

    id = Column(Integer, primary_key=True, index=True)
    follower_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    following_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    follower = relationship("User", foreign_keys=[follower_id])
    following = relationship("User", foreign_keys=[following_id])


class UserPrivacySettings(Base):
    """Per-account activity/discovery preferences. Visibility remains canonical
    on users.is_private so existing profile/feed authorization keeps applying.
    A missing row uses the documented defaults and is created on first PATCH.
    """
    __tablename__ = "user_privacy_settings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    show_activity_status = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    show_follower_list = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    show_online_status = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    account_suggestions = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PrivacySettingsAudit(Base):
    """Server-side audit trail for account privacy preference changes."""
    __tablename__ = "privacy_settings_audit"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    changed_fields = Column(JSON, nullable=False)
    old_values = Column(JSON, nullable=False)
    new_values = Column(JSON, nullable=False)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class UserMessageSettings(Base):
    """Per-user messaging permissions and preferences."""
    __tablename__ = "user_message_settings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    allow_messages_from = Column(
        String(20), nullable=False, default="everyone",
        server_default="everyone"
    )
    read_receipts = Column(
        Boolean, nullable=False, default=True,
        server_default=expression.true()
    )
    activity_status = Column(
        Boolean, nullable=False, default=False,
        server_default=expression.false()
    )
    filter_message_requests = Column(
        Boolean, nullable=False, default=True,
        server_default=expression.true()
    )
    group_add_permission = Column(
        String(20), nullable=False, default="following",
        server_default="following"
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now()
    )


class MessageSettingsAudit(Base):
    """Audit trail for messaging preference changes."""
    __tablename__ = "message_settings_audit"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    changed_fields = Column(JSON, nullable=False)
    old_values = Column(JSON, nullable=False)
    new_values = Column(JSON, nullable=False)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(500), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False
    )



class UserContentCategory(Base):
    """The authenticated user's single selected content category."""
    __tablename__ = "user_content_categories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    category = Column(String(40), nullable=False)
    custom_category = Column(String(60), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ContentCategoryAudit(Base):
    """Server-side audit history for content-category changes."""
    __tablename__ = "content_category_audit"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    old_category = Column(String(40), nullable=True)
    new_category = Column(String(40), nullable=False)
    old_custom_category = Column(String(60), nullable=True)
    new_custom_category = Column(String(60), nullable=True)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserSocialLink(Base):
    """A user's public social/profile links, managed by /api/users/{id}/social-links."""
    __tablename__ = "user_social_links"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_user_social_link_platform"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(40), nullable=False)
    url = Column(String(1000), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    user = relationship("User")


class FollowRequest(Base):
    """
    A pending follow request to a private account. Only pending requests
    are stored here — accepting one deletes the row and creates the real
    Follow row instead; rejecting just deletes the row. There's
    deliberately no `status` column: a row existing at all means pending.
    """

    __tablename__ = "follow_requests"
    __table_args__ = (
        UniqueConstraint("requester_id", "target_id", name="uq_follow_request_pair"),
    )

    id = Column(Integer, primary_key=True, index=True)
    requester_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    target_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    requester = relationship("User", foreign_keys=[requester_id])
    target = relationship("User", foreign_keys=[target_id])


# ==========================================================================
# Privacy: block / restrict / mute
# ==========================================================================

class UserBlock(Base):
    """`blocker_id` has blocked `blocked_id` — symmetric in effect (neither
    can see the other's public content, message each other, etc; see
    app/services/privacy_service.py) even though the row itself is
    directional. Blocking also tears down any Follow/FollowRequest rows
    between the two in both directions — see privacy_routes.block_user."""

    __tablename__ = "user_blocks"
    __table_args__ = (
        UniqueConstraint("blocker_id", "blocked_id", name="uq_user_block"),
    )

    id = Column(Integer, primary_key=True, index=True)
    blocker_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    blocked_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    blocker = relationship("User", foreign_keys=[blocker_id])
    blocked = relationship("User", foreign_keys=[blocked_id])


class UserRestrict(Base):
    """`restricter_id` has restricted `restricted_id` — one-directional and
    silent (the restricted user is never told). Effect: restricted_id's
    comments on restricter_id's posts are only visible to the two of them
    (see comment_routes.get_comments), and DMs from restricted_id land as
    message requests (see chat_routes) — same as real Instagram Restrict."""

    __tablename__ = "user_restricts"
    __table_args__ = (
        UniqueConstraint("restricter_id", "restricted_id", name="uq_user_restrict"),
    )

    id = Column(Integer, primary_key=True, index=True)
    restricter_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    restricted_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    restricter = relationship("User", foreign_keys=[restricter_id])
    restricted = relationship("User", foreign_keys=[restricted_id])


class UserMute(Base):
    """`muter_id` has muted `muted_id`'s posts and/or stories from their own
    Home/Story feed — independent toggles, same as Instagram's two separate
    "Mute Posts" / "Mute Stories" switches. Muting is silent, doesn't touch
    the Follow relationship, and doesn't affect explore/hashtag/search
    results — only the follows-scoped feeds (see content_routes.get_home_feed,
    get_reels_home_feed, story_routes.get_story_feed)."""

    __tablename__ = "user_mutes"
    __table_args__ = (
        UniqueConstraint("muter_id", "muted_id", name="uq_user_mute"),
    )

    id = Column(Integer, primary_key=True, index=True)
    muter_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    muted_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    mute_posts = Column(Boolean, default=True, nullable=False)
    mute_stories = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    muter = relationship("User", foreign_keys=[muter_id])
    muted = relationship("User", foreign_keys=[muted_id])


class CloseFriend(Base):
    """`owner_id` has added `friend_id` to their Close Friends list — a
    one-directional, silent allow-list (the added user is never told).
    Effect: a story created with visibility=close_friends is only shown to
    the owner and the users in this list (see story_routes.py); nothing
    else in the app reads this table."""

    __tablename__ = "close_friends"
    __table_args__ = (
        UniqueConstraint("owner_id", "friend_id", name="uq_close_friend"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    friend_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    owner = relationship("User", foreign_keys=[owner_id])
    friend = relationship("User", foreign_keys=[friend_id])


class ConversationMute(Base):
    """`user_id` has muted notifications for `conversation_id` — the DM
    thread stays fully visible/usable, it just stops generating
    Notification rows / push notifications for that user (see
    chat_routes.send_message)."""

    __tablename__ = "conversation_mutes"
    __table_args__ = (
        UniqueConstraint("user_id", "conversation_id", name="uq_conversation_mute"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False, index=True)
    # Independent per-user notification preferences for this conversation.
    # Existing rows are migrated with mute_messages=True for backwards compatibility.
    mute_messages = Column(Boolean, nullable=False, default=False, server_default="0")
    mute_calls = Column(Boolean, nullable=False, default=False, server_default="0")
    hide_message_previews = Column(Boolean, nullable=False, default=False, server_default="0")
    # Mute notifications screen: how long (1h | 8h | 1w | always) and until
    # when (NULL = until turned back on), and whether Shot alerts are silenced.
    mute_duration = Column(String(10), nullable=True)
    muted_until = Column(DateTime(timezone=True), nullable=True)
    mute_shot_sounds = Column(Boolean, nullable=True)
    # Notifications screen (NULL = default: shown, on lock screen, name and
    # message preview, default sound, vibrate on).
    show_notifications = Column(Boolean, nullable=True)
    show_on_lock_screen = Column(Boolean, nullable=True)
    preview_mode = Column(String(20), nullable=True)   # name_and_message | name_only | nothing
    notification_sound = Column(String(30), nullable=True)
    vibrate = Column(Boolean, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class Post(Base):
    __tablename__ = "posts"

    id = Column(Integer, primary_key=True, index=True)
    # Stable public identifier used by the /api/posts/uid/... endpoints (same
    # role as Reel.video_uid / Video.video_uid). Every new post gets one from
    # the default below; rows that predate the column are backfilled by
    # app.schema_sync on boot. Numeric `id` stays the primary key and every
    # existing /api/posts/{post_id} route keeps working unchanged.
    post_uid = Column(
        String(36), unique=True, nullable=True, index=True,
        default=lambda: str(uuid.uuid4()),
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    caption = Column(Text, nullable=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Post-detail extras — Add Music / Add Location. Both are optional and
    # inherently one-per-post, so plain nullable columns (not a separate
    # table) keep a post fetch to a single row read.
    music_title = Column(String(150), nullable=True)
    music_artist = Column(String(150), nullable=True)
    music_url = Column(String(500), nullable=True)
    music_start_seconds = Column(Integer, nullable=True)

    location_name = Column(String(150), nullable=True)
    location_latitude = Column(Float, nullable=True)
    location_longitude = Column(Float, nullable=True)
    # Richer location record (address/city/state/country/place_id) — new,
    # additive alongside the flat columns above, which stay populated too
    # for any existing code path that still reads them directly. Nullable:
    # a post can have no location, or (for posts created before this
    # existed) only the flat columns and no Location row.
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)

    # Accessibility text read out by screen readers — Instagram's "Alt text".
    alt_text = Column(String(1000), nullable=True)
    # "AI info" disclosure label — whether the post's media was created or
    # edited with AI (Instagram's "AI-generated content" toggle).
    ai_generated = Column(Boolean, default=False, nullable=False)
    # The client editor's complete state (trim/crop/zoom/rotation/filters/
    # effects/text/stickers/media position & shape...). Opaque to the server:
    # stored and returned verbatim. JSON on MySQL, JSON-as-text on SQLite.
    editor_state = Column(JSON(none_as_null=True), nullable=True)

    user = relationship("User", back_populates="posts")
    saves = relationship("SavedPost", back_populates="post", cascade="all, delete-orphan")
    tag_rows = relationship("PostTag", back_populates="post", cascade="all, delete-orphan")
    member_rows = relationship("PostMember", back_populates="post", cascade="all, delete-orphan")
    location = relationship("Location", foreign_keys=[location_id])
    media_items = relationship(
        "PostMedia",
        back_populates="post",
        cascade="all, delete-orphan",
        order_by="PostMedia.position",
    )
    hashtag_rows = relationship(
        "PostHashtag", back_populates="post", cascade="all, delete-orphan"
    )


class PostMedia(Base):
    """One item of a post's media carousel. `media_url`/`media_type` on Post
    itself stay populated too (mirroring item 0) so any existing reader of
    those flat columns keeps working unchanged — this table is purely
    additive, for posts that carry more than one photo/video."""

    __tablename__ = "post_media"

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=False, index=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    position = Column(Integer, default=0, nullable=False)
    caption = Column(Text, nullable=True)
    thumbnail_url = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    post = relationship("Post", back_populates="media_items")


class Hashtag(Base):
    """A distinct #tag, deduped case-insensitively (stored lowercase).
    Populated by parsing post captions on create/update — see
    app/services/hashtag_service.py — rather than typed in directly."""

    __tablename__ = "hashtags"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(140), nullable=False, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PostHashtag(Base):
    """Join row linking a Post to a Hashtag parsed out of its caption."""

    __tablename__ = "post_hashtags"
    __table_args__ = (
        UniqueConstraint("post_id", "hashtag_id", name="uq_post_hashtag"),
    )

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=False, index=True)
    hashtag_id = Column(Integer, ForeignKey("hashtags.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    post = relationship("Post", back_populates="hashtag_rows")
    hashtag = relationship("Hashtag")


class PostTag(Base):
    """A user tagged in a post's media — powers POST /api/posts/:id/tags.
    x_position/y_position are optional normalized (0.0-1.0) coordinates for
    placing the tag bubble on the image, same idea as Instagram's tap-to-tag."""

    __tablename__ = "post_tags"
    __table_args__ = (
        UniqueConstraint("post_id", "user_id", name="uq_post_tag"),
    )

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    x_position = Column(Float, nullable=True)
    y_position = Column(Float, nullable=True)
    tagged_at = Column(DateTime(timezone=True), server_default=func.now())
    # False while waiting on the tagged user's approval (they have "approve
    # tags manually" on) — a pending tag isn't shown on the post to anyone but
    # the owner and the tagged user. Existing rows read as approved.
    is_approved = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    # The tagged user hid this from their profile's Tagged tab; the tag itself
    # stays on the post.
    hidden_from_profile = Column(Boolean, default=False, nullable=False, server_default=expression.false())

    post = relationship("Post", back_populates="tag_rows")
    user = relationship("User", foreign_keys=[user_id])


class PostMember(Base):
    """A user added as a member/co-author on a post — powers
    POST /api/posts/:id/members. Same pattern as ReelCollaborator below,
    just for posts."""

    __tablename__ = "post_members"
    __table_args__ = (
        UniqueConstraint("post_id", "user_id", name="uq_post_member"),
    )

    id = Column(Integer, primary_key=True, index=True)
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    post = relationship("Post", back_populates="member_rows")
    user = relationship("User", foreign_keys=[user_id])


class ReelVisibility(str, enum.Enum):
    """Who may view a reel/video (PUT /api/videos/:id/visibility).

    `members` is stored and validated, but the app has no creator-scoped
    membership relation yet (UserMembership is a platform subscription, not
    "subscribed to creator X"), so until one exists only the owner and
    credited collaborators can open a members-only reel — it fails closed.
    See app/services/video_settings_service.viewer_is_member.
    """

    public = "public"
    private = "private"
    members = "members"


class ReelAudience(str, enum.Enum):
    """Who can view a reel; independent from age categorisation."""

    everyone = "everyone"
    followers = "followers"
    close_friends = "close_friends"


class ReelAgeRestriction(str, enum.Enum):
    """Age category supplied by the client. This label alone does not verify age."""

    adult = "18_plus"
    below_18 = "below_18"


class Reel(Base):
    __tablename__ = "reels"

    id = Column(Integer, primary_key=True, index=True)
    # Stable public identifier for the complete upload/publish lifecycle.
    video_uid = Column(String(36), unique=True, nullable=True, index=True)
    upload_status = Column(String(20), nullable=False, default="PUBLISHED", server_default="PUBLISHED")
    upload_progress = Column(Integer, nullable=False, default=100, server_default="100")
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    caption = Column(Text, nullable=True)
    # Separate from `caption` — metadata endpoints (PUT /api/videos/:id/metadata)
    # treat title/description as distinct fields; caption doubles as description.
    title = Column(String(150), nullable=True)
    video_url = Column(String(500), nullable=True)
    thumbnail_url = Column(String(500), nullable=True)
    duration_seconds = Column(Float, nullable=True)
    # How the creator supplied this reel: gallery selection or in-app camera recording.
    source = Column(String(20), nullable=False, default="gallery", server_default="gallery")
    # Deliberately NOT a ForeignKey: a real FK with the default RESTRICT
    # behavior would block deleting an original reel once anything remixes
    # its audio. This is an informal reference to reels.id instead — a
    # remix that outlives its original just keeps a dangling id.
    remixed_from_id = Column(Integer, nullable=True, index=True)
    # Remix camera metadata (NULL on reels that aren't remixes). Allowed
    # values live in app/services/remix_service.py (REMIX_SPEEDS / _FILTERS)
    # and are returned to the camera in the audio's remix_options.
    # remix_layout: legacy column kept so existing rows are not touched; remix
    # layouts were removed, nothing writes, returns or renders it any more.
    remix_layout = Column(String(20), nullable=True)
    remix_speed = Column(Float, nullable=True)         # 0.5 | 1 | 2
    remix_filter = Column(String(20), nullable=True)   # natural | warm | neon | raw
    audio_start_seconds = Column(Float, nullable=True) # where in the audio the clip starts
    remix_seconds = Column(Float, nullable=True)       # clip length picked on the Remix screen
    remix_max_duration_seconds = Column(Integer, nullable=True)  # recording limit the Remix screen used
    # The sound this reel uses — set directly on creation ("use this audio")
    # or copied from the original when remixing (see
    # content_routes.remix_reel_audio). SET NULL rather than a hard FK
    # delete so removing an Audio row doesn't cascade-delete every reel
    # that used it.
    audio_id = Column(
        Integer,
        ForeignKey("audio_tracks.id", ondelete="SET NULL", use_alter=True, name="fk_reels_audio"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Same shape as Post's location fields above — flat columns stay
    # populated for simple readers, location_id points at the richer
    # Location row when one was resolved/attached.
    location_name = Column(String(150), nullable=True)
    location_latitude = Column(Float, nullable=True)
    location_longitude = Column(Float, nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)

    # ---- Upload-page settings (Phase 1 of the video upload flow) ----
    # Every column is additive and defaults so rows created before this
    # existed keep behaving exactly as they did: public, comments on, no
    # schedule. language/audience stay NULL = "never set".
    language = Column(String(50), nullable=True)
    ai_generated = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    comments_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    hide_like_count = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    hide_comments = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    audience = Column(String(20), nullable=False, default=ReelAudience.everyone.value, server_default=ReelAudience.everyone.value)
    age_restriction = Column(String(20), nullable=True)
    hashtags = Column(JSON, nullable=True, default=list)
    remixing_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    downloads_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    visibility = Column(
        String(20), default=ReelVisibility.public.value, nullable=False,
        server_default=ReelVisibility.public.value, index=True,
    )
    schedule_enabled = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    # Stored as a naive UTC datetime (see video_settings_service.to_storage_utc).
    scheduled_at = Column(DateTime, nullable=True, index=True)
    # Same opaque editor blob as Post.editor_state.
    editor_state = Column(JSON(none_as_null=True), nullable=True)

    user = relationship("User", back_populates="reels")
    location = relationship("Location", foreign_keys=[location_id])
    audio = relationship("Audio", foreign_keys=[audio_id])
    collaborators = relationship(
        "ReelCollaborator", back_populates="reel", cascade="all, delete-orphan"
    )
    revenue_splits = relationship(
        "ReelRevenueShare", back_populates="reel", cascade="all, delete-orphan"
    )
    watch_time_splits = relationship(
        "ReelWatchTimeShare", back_populates="reel", cascade="all, delete-orphan"
    )


class ReelCaptionTrack(Base):
    """Uploaded subtitle/caption file for a reel (SRT or WebVTT)."""
    __tablename__ = "reel_caption_tracks"
    __table_args__ = (UniqueConstraint("reel_id", "language", name="uq_reel_caption_language"),)

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id", ondelete="CASCADE"), nullable=False, index=True)
    language = Column(String(50), nullable=False)
    format = Column(String(8), nullable=False)
    file_url = Column(String(500), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReelCommentDMAutomation(Base):
    """Per-reel comment-to-DM configuration. Dispatch is intentionally separate."""
    __tablename__ = "reel_comment_dm_automations"

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    enabled = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    greeting = Column(String(500), nullable=True)
    message = Column(Text, nullable=True)
    link_url = Column(String(1000), nullable=True)
    button_label = Column(String(80), nullable=True)
    button_url = Column(String(1000), nullable=True)
    follow_gate_enabled = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    follow_message = Column(Text, nullable=True)
    follow_link_url = Column(String(1000), nullable=True)
    follow_button_label = Column(String(80), nullable=True)
    follow_button_url = Column(String(1000), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReelDraft(Base):
    """Unpublished reel draft; it is separate from reels so normal feeds never expose it."""
    __tablename__ = "reel_drafts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    video_url = Column(String(500), nullable=False)
    thumbnail_url = Column(String(500), nullable=True)
    title = Column(String(150), nullable=True)
    caption = Column(Text, nullable=True)
    language = Column(String(50), nullable=True)
    ai_generated = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    audience = Column(String(20), nullable=False, default=ReelAudience.everyone.value, server_default=ReelAudience.everyone.value)
    age_restriction = Column(String(20), nullable=True)
    visibility = Column(String(20), nullable=False, default=ReelVisibility.public.value, server_default=ReelVisibility.public.value)
    comments_enabled = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    hide_like_count = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    hide_comments = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    remixing_enabled = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    downloads_enabled = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    editor_state = Column(JSON(none_as_null=True), nullable=True)
    # ---- Share Reel screen (additive, all nullable; added on existing DBs by
    # app/schema_sync.py). Copied onto the reel by POST /api/videos/drafts/{id}/publish.
    hashtags = Column(JSON, nullable=True)
    tag_user_ids = Column(JSON, nullable=True)        # tagged people (user ids)
    location_name = Column(String(150), nullable=True)
    location_id = Column(Integer, nullable=True)      # locations.id (validated in the route)
    scheduled_at = Column(DateTime, nullable=True)    # naive UTC, like Reel.scheduled_at
    # Selected sound (same meaning as Reel.audio_id / audio_start_seconds):
    # copied onto the reel and rendered into the video on publish.
    audio_id = Column(Integer, ForeignKey("audio_tracks.id", ondelete="SET NULL"), nullable=True)
    audio_start_seconds = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    @property
    def schedule_enabled(self) -> bool:
        return self.scheduled_at is not None


class ReelCollaborator(Base):
    """A user tagged as a co-creator on a reel — powers POST /api/videos/:id/collaborators."""

    __tablename__ = "reel_collaborators"
    __table_args__ = (
        UniqueConstraint("reel_id", "user_id", name="uq_reel_collaborator"),
    )

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    reel = relationship("Reel", back_populates="collaborators")
    user = relationship("User", foreign_keys=[user_id])


class ReelTag(Base):
    """A user tagged in a reel's video — powers POST /api/reels/:id/tags.
    Same shape/purpose as PostTag, just scoped to reels instead of posts:
    this is "I appear in this video" (tap-to-tag), not a co-creator credit
    (that's ReelCollaborator)."""

    __tablename__ = "reel_tags"
    __table_args__ = (
        UniqueConstraint("reel_id", "user_id", name="uq_reel_tag"),
    )

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    x_position = Column(Float, nullable=True)
    y_position = Column(Float, nullable=True)
    tagged_at = Column(DateTime(timezone=True), server_default=func.now())
    # Same meaning as PostTag.is_approved / hidden_from_profile.
    is_approved = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    hidden_from_profile = Column(Boolean, default=False, nullable=False, server_default=expression.false())

    reel = relationship("Reel", foreign_keys=[reel_id])
    user = relationship("User", foreign_keys=[user_id])


class StoryTag(Base):
    """A user tagged on a story with a tap-to-tag bubble (position optional,
    same 0.0-1.0 convention as PostTag). Distinct from StoryMention, which is
    an @mention parsed out of the story caption. Rows go away with the story
    (ORM cascade on Story.tag_rows)."""

    __tablename__ = "story_tags"
    __table_args__ = (
        UniqueConstraint("story_id", "user_id", name="uq_story_tag"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    x_position = Column(Float, nullable=True)
    y_position = Column(Float, nullable=True)
    tagged_at = Column(DateTime(timezone=True), server_default=func.now())
    is_approved = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    hidden_from_profile = Column(Boolean, default=False, nullable=False, server_default=expression.false())

    story = relationship("Story", back_populates="tag_rows")
    user = relationship("User", foreign_keys=[user_id])


class UserTagSettings(Base):
    """Per-user tag controls (GET/PUT /api/tags/settings). No row = defaults:
    anyone can tag you and tags go live without approval. Created lazily on
    first update, same pattern as NotificationPreference."""

    __tablename__ = "user_tag_settings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    approve_tags_manually = Column(Boolean, default=False, nullable=False)
    allow_tags_from = Column(
        Enum(TagPermission), default=TagPermission.everyone, nullable=False
    )
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReelRevenueShare(Base):
    """
    One row per (reel, user) revenue share. All rows for a given reel are
    validated (in the schema layer) to sum to 100 before being written —
    PUT /api/videos/:id/revenue-split replaces the full set atomically.
    """

    __tablename__ = "reel_revenue_shares"
    __table_args__ = (
        UniqueConstraint("reel_id", "user_id", name="uq_reel_revenue_share"),
    )

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    percentage = Column(Integer, nullable=False)  # whole percent, 0-100

    reel = relationship("Reel", back_populates="revenue_splits")
    user = relationship("User", foreign_keys=[user_id])


class ReelWatchTimeShare(Base):
    """
    One row per (reel, user) watch-time share. Same rules as ReelRevenueShare:
    the full set for a reel sums to 100 and is replaced atomically by
    PUT /api/videos/:id/watch-time-split.
    """

    __tablename__ = "reel_watch_time_shares"
    __table_args__ = (
        UniqueConstraint("reel_id", "user_id", name="uq_reel_watch_time_share"),
    )

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    percentage = Column(Integer, nullable=False)  # whole percent, 0-100

    reel = relationship("Reel", back_populates="watch_time_splits")
    user = relationship("User", foreign_keys=[user_id])


class WatchSession(Base):
    """
    One row per start/end cycle of a user watching a single reel — this is
    what makes "actual watch time" possible instead of just app-open time.

    `active_owner_id` mirrors `user_id` while the session is open (started
    but not yet ended) and is set back to NULL the moment it ends or is
    auto-closed by a later /watch/start. MySQL allows multiple NULLs through
    a unique index, so the UniqueConstraint below enforces "at most one open
    session per user" at the database level — the same trick used for
    partial unique indexes in Postgres, adapted for MySQL. This closes the
    race window that an application-level check alone would leave open
    between two near-simultaneous /watch/start calls.
    """

    __tablename__ = "watch_sessions"
    __table_args__ = (
        UniqueConstraint("active_owner_id", name="uq_watch_session_active_owner"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)

    started_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    watch_seconds = Column(Integer, nullable=True)

    # NULL once ended; see class docstring for why this exists.
    active_owner_id = Column(Integer, nullable=True, index=True)

    # Sessions under the "ignore short sessions" floor are kept for audit
    # (bot/abuse analysis) but excluded from history + stats via this flag
    # rather than being deleted outright.
    is_valid = Column(Boolean, default=True, nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    reel = relationship("Reel", foreign_keys=[reel_id])


class SavedPost(Base):
    """
    Legacy post-only bookmark table. Superseded by SavedItem below, which
    covers posts/reels/audio/series in one place — kept only so
    old rows aren't lost; see add_saved_items_tables.py for the one-time
    copy into saved_items. Nothing writes new rows here anymore.
    """

    __tablename__ = "saved_posts"
    __table_args__ = (
        UniqueConstraint("user_id", "post_id", name="uq_saved_post"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    post = relationship("Post", back_populates="saves")


class Series(Base):
    """
    A creator-authored ordered set of reels ("episodes") — e.g. a recipe
    series or a multi-part story — separate from bookmarking. Users can
    then save the whole series via SavedItem(target_type=series).

    ASSUMPTION: "Series" wasn't an existing concept anywhere in this
    codebase, so this is a best guess at what it means (a reel playlist
    authored by its creator). Flag if the product intent is different.
    """

    __tablename__ = "series"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(150), nullable=False)
    cover_url = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    reels = relationship(
        "SeriesReel", back_populates="series", cascade="all, delete-orphan",
        order_by="SeriesReel.position",
    )


class SeriesReel(Base):
    """One reel's position within a Series (its "episode" order)."""

    __tablename__ = "series_reels"
    __table_args__ = (
        UniqueConstraint("series_id", "reel_id", name="uq_series_reel"),
    )

    id = Column(Integer, primary_key=True, index=True)
    series_id = Column(Integer, ForeignKey("series.id"), nullable=False, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=False, index=True)
    position = Column(Integer, nullable=False, default=0)

    series = relationship("Series", back_populates="reels")
    reel = relationship("Reel", foreign_keys=[reel_id])


class Audio(Base):
    """
    A saveable "sound" — title/artist/audio_url, optionally traced back to
    the post or reel it was first used on. Posts/reels don't reference this
    table for their own playback (they keep their own music_* columns /
    audio, same as today) — this table only exists so a sound can be
    bookmarked and reused independently of the post it came from, same as
    Instagram's "Save Audio".

    ASSUMPTION: there was no Audio/Sound entity anywhere in this codebase
    before now — flag if "Audio" in the Saved tab was meant to mean
    something else.
    """

    __tablename__ = "audio_tracks"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(150), nullable=False)
    artist = Column(String(150), nullable=True)
    audio_url = Column(String(500), nullable=False, unique=True)
    source_post_id = Column(Integer, ForeignKey("posts.id"), nullable=True)
    source_reel_id = Column(Integer, ForeignKey("reels.id"), nullable=True)
    # New, additive — POST /api/audio (register/upload a sound). Nullable:
    # rows created before this endpoint existed (e.g. back-filled from a
    # reel remix) have no explicit duration/uploader.
    duration_seconds = Column(Integer, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    # Where the sound came from (additive, NULL on older rows — see
    # `audio_source` below for how NULL is read):
    #   library  - uploaded with POST /api/audio
    #   original - a reel's / long video's own soundtrack, extracted with FFmpeg
    #   voice    - a voice recording (POST /api/audio/voice), private to its
    #              owner until it is used on a published reel / long video
    source_type = Column(String(20), nullable=True)
    # Long video an original audio was extracted from. Informal reference
    # (no FK), same reasoning as Reel.remixed_from_id; cleared when the
    # video is deleted.
    source_video_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    created_by = relationship("User", foreign_keys=[created_by_user_id])

    @property
    def audio_source(self) -> str:
        """library | original | voice. Rows created before source_type
        existed: traced back to a reel/post -> original, else library."""
        if self.source_type in ("library", "original", "voice"):
            return self.source_type
        if self.source_reel_id or self.source_post_id or self.source_video_id:
            return "original"
        return "library"


class AudioWaveform(Base):
    """Peaks (floats 0..1) for an audio's waveform player, computed once with
    FFmpeg (app/services/remix_service.py). Its own table so audio_tracks
    needs no ALTER; created by create_all at startup."""

    __tablename__ = "audio_waveforms"

    audio_id = Column(Integer, ForeignKey("audio_tracks.id", ondelete="CASCADE"), primary_key=True)
    peaks = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ContentAudioTrack(Base):
    """A dubbed / translated soundtrack of a reel or long video, one per
    language. The video file and its own sound are never changed; the original
    language is Reel.language / the long video's `language` setting. Files and
    playlist: app/services/content_audio_service.py ("language tracks")."""

    __tablename__ = "content_audio_tracks"
    __table_args__ = (
        UniqueConstraint("content_type", "content_id", "language_code", name="uq_content_audio_language"),
    )

    id = Column(Integer, primary_key=True, index=True)
    track_uid = Column(String(36), nullable=False, unique=True, index=True)
    content_type = Column(String(10), nullable=False)  # reel | video
    content_id = Column(Integer, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    language_code = Column(String(10), nullable=False)
    file_name = Column(String(255), nullable=False)
    mime_type = Column(String(100), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    duration_seconds = Column(Float, nullable=True)
    status = Column(String(20), nullable=False, default="PROCESSING", server_default="PROCESSING")  # PROCESSING | READY | FAILED
    error_code = Column(String(40), nullable=True)
    error_message = Column(String(300), nullable=True)
    source_url = Column(String(500), nullable=True)    # the uploaded file, until it is processed
    audio_url = Column(String(500), nullable=True)     # AAC, exactly as long as the video
    hls_url = Column(String(500), nullable=True)       # playlist with the video and all ready languages
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SavedCollection(Base):
    """A user-created named folder for organizing saved items (Instagram
    'Collections'). A saved item can live in any number of collections."""

    __tablename__ = "saved_collections"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    cover_url = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    items = relationship(
        "SavedCollectionItem", back_populates="collection", cascade="all, delete-orphan"
    )


class SavedItem(Base):
    """
    Unified bookmark row covering posts, reels, audio, and series in one
    table via target_type/target_id — same discriminator pattern as
    LikeTargetType/ShareContentType above. Replaces SavedPost.
    """

    __tablename__ = "saved_items"
    __table_args__ = (
        UniqueConstraint("user_id", "target_type", "target_id", name="uq_saved_item"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    target_type = Column(Enum(SavedItemType), nullable=False)
    target_id = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    collections = relationship(
        "SavedCollectionItem", back_populates="saved_item", cascade="all, delete-orphan"
    )


class SavedCollectionItem(Base):
    """One saved item's membership in one collection folder."""

    __tablename__ = "saved_collection_items"
    __table_args__ = (
        UniqueConstraint("collection_id", "saved_item_id", name="uq_saved_collection_item"),
    )

    id = Column(Integer, primary_key=True, index=True)
    collection_id = Column(Integer, ForeignKey("saved_collections.id"), nullable=False, index=True)
    saved_item_id = Column(Integer, ForeignKey("saved_items.id"), nullable=False, index=True)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    collection = relationship("SavedCollection", back_populates="items")
    saved_item = relationship("SavedItem", back_populates="collections")


class Comment(Base):
    """
    Comments live on posts or reels — exactly one of post_id/reel_id is set
    per row. `parent_id` set means this row is a reply — replies are one
    level deep, matching how POST /api/comments/:id/reply and
    GET /api/posts/:postId/comments / GET /api/reels/:reelId/comments
    (which only return top-level comments) are implemented.
    """

    __tablename__ = "comments"

    id = Column(Integer, primary_key=True, index=True)
    # Exactly one of post_id / reel_id is set.
    post_id = Column(Integer, ForeignKey("posts.id"), nullable=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    parent_id = Column(Integer, ForeignKey("comments.id"), nullable=True, index=True)
    content = Column(String(2200), nullable=False)
    media_url = Column(String(1000), nullable=True)
    media_type = Column(String(20), nullable=True)  # photo or gif
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # Set when the author edits the text (PATCH /api/comments/{comment_id}); NULL = never edited.
    edited_at = Column(DateTime(timezone=True), nullable=True)

    post = relationship("Post", foreign_keys=[post_id])
    user = relationship("User", foreign_keys=[user_id])
    parent = relationship("Comment", remote_side=[id], foreign_keys=[parent_id])


class Like(Base):
    """
    A single generic like table for posts, reels, and comments — `target_type`
    + `target_id` say what was liked instead of three separate like tables.
    `target_id` is intentionally not a ForeignKey since it points at three
    different tables depending on `target_type`; the routers validate the
    target exists before inserting.
    """

    __tablename__ = "likes"
    __table_args__ = (
        UniqueConstraint("user_id", "target_type", "target_id", name="uq_like_target"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    target_type = Column(Enum(LikeTargetType), nullable=False, index=True)
    target_id = Column(Integer, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class Location(Base):
    """
    A reusable, shareable place — attached optionally to Posts and/or
    Stories via location_id. Not user-location tracking: a row here only
    ever exists because someone explicitly attached it to a piece of
    content (via POST /api/locations or inline at post/story creation), and
    no history of where a user has been is kept anywhere.

    Multiple posts/stories can point at the same Location row — see
    app.services.location_service.find_or_create_location, which dedupes by
    place_id (when the client has one from a places provider) or by
    name+coordinates (for manual entries), so "Charminar" tagged by 50
    different posts is one row, not 50.
    """

    __tablename__ = "locations"
    __table_args__ = (
        Index("ix_locations_city", "city"),
        Index("ix_locations_lat_lng", "latitude", "longitude"),
    )

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, index=True)
    address = Column(String(500), nullable=True)
    city = Column(String(100), nullable=True)
    state = Column(String(100), nullable=True)
    country = Column(String(100), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    # Opaque id from an external places/geocoding provider (Google Places,
    # Mapbox, etc), when the client has one — used to dedupe more reliably
    # than name+coordinates. Nullable/free-form since this app doesn't
    # require a specific provider.
    place_id = Column(String(255), nullable=True, unique=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ProfileView(Base):
    """A profile visit event. The profile owner can inspect their own viewers."""
    __tablename__ = "profile_views"
    id = Column(Integer, primary_key=True, index=True)
    profile_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    viewer_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    profile_user = relationship("User", foreign_keys=[profile_user_id])
    viewer_user = relationship("User", foreign_keys=[viewer_user_id])


class Story(Base):
    """
    Stories are ephemeral (default 24h). `expires_at` is set at creation time
    and every read query filters on it, so an expired story disappears from
    the API immediately even before the cleanup job removes the row.

    Actual deletion of expired rows is handled out-of-band by a scheduled job
    (RDS/cron) that runs `app/cleanup_expired_stories.py` — see that file.
    """

    __tablename__ = "stories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    caption = Column(String(280), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    # New, additive — see Post.location_id for the same pattern/rationale.
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)
    # 'public' (default, visible per normal follow/privacy rules) or
    # 'close_friends' (visible only to the owner and users in the owner's
    # CloseFriend list — see story_routes._viewer_can_see_story). New,
    # additive column; every pre-existing row reads as 'public'.
    visibility = Column(
        Enum(StoryVisibility), default=StoryVisibility.public, nullable=False
    )
        # Camera/editor metadata; NULL for stories created before this feature.
    editor_state = Column(JSON(none_as_null=True), nullable=True)
    # Original story id when this story was created with "Add to your story".
    source_story_id = Column(Integer, nullable=True, index=True)
    user = relationship("User", back_populates="stories")
    views = relationship("StoryView", back_populates="story", cascade="all, delete-orphan")
    reactions = relationship("StoryReaction", back_populates="story", cascade="all, delete-orphan")
    location = relationship("Location", foreign_keys=[location_id])
    mentions = relationship("StoryMention", back_populates="story", cascade="all, delete-orphan")
    tag_rows = relationship("StoryTag", back_populates="story", cascade="all, delete-orphan")
    poll = relationship(
        "StoryPoll", back_populates="story", uselist=False, cascade="all, delete-orphan"
    )
    question = relationship(
        "StoryQuestion", back_populates="story", uselist=False, cascade="all, delete-orphan"
    )


class StoryDraft(Base):
    """A story saved before publishing — no expires_at, never shown in any
    feed/viewers/archive endpoint until POST /{draft_id}/publish turns it
    into a real Story row (at which point this row is deleted).

    ASSUMPTION: scoped to the core story fields (media/caption/location/
    close_friends_only) and not the sticker extras (mentions, poll,
    question) that live on Story — a draft is "finish this later", not a
    parallel copy of every attachable extra. Flag if drafts should carry
    those too.

    `editor_state` is the one exception to "core fields only": it is an
    opaque JSON blob owned by the client's story editor (background, media
    shape, text layers, positions, effects, stickers, filters, ...) so the
    editor can be reopened exactly as it was left. The backend stores and
    returns it verbatim and never interprets it. NULL for drafts created
    before the column existed. It is NOT carried over to the Story row on
    publish — the published story is the flattened media.
    """

    __tablename__ = "story_drafts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    caption = Column(String(280), nullable=True)
    location_name = Column(String(150), nullable=True)
    location_latitude = Column(Float, nullable=True)
    location_longitude = Column(Float, nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)
    close_friends_only = Column(Boolean, default=False, nullable=False)
    # JSON on MySQL (native JSON type), JSON-as-text on SQLite (tests).
    # none_as_null=True: Python None is stored as SQL NULL, not the JSON
    # literal `null`, so "no editor state" is one thing in the database.
    editor_state = Column(JSON(none_as_null=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    location = relationship("Location", foreign_keys=[location_id])


class StoryView(Base):
    """Records that `viewer_id` has seen `story_id` — powers the viewers list / view count."""

    __tablename__ = "story_views"
    __table_args__ = (
        UniqueConstraint("story_id", "viewer_id", name="uq_story_view"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    viewer_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    viewed_at = Column(DateTime(timezone=True), server_default=func.now())

    story = relationship("Story", back_populates="views")
    viewer = relationship("User", foreign_keys=[viewer_id])


class StoryReaction(Base):
    """
    A single emoji reaction from `user_id` on `story_id` — one per (story, user),
    tapping a new emoji just replaces the previous one, same as Instagram.
    """

    __tablename__ = "story_reactions"
    __table_args__ = (
        UniqueConstraint("story_id", "user_id", name="uq_story_reaction"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    emoji = Column(String(16), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    story = relationship("Story", back_populates="reactions")
    user = relationship("User", foreign_keys=[user_id])


class StoryMention(Base):
    """A user tagged in a story (Instagram's "@mention" sticker) — powers
    a "mentioned in stories" notification/list for `user_id`, parsed out of
    the story's caption the same way post hashtags are (see
    app/services/story_mention_service.py)."""

    __tablename__ = "story_mentions"
    __table_args__ = (
        UniqueConstraint("story_id", "user_id", name="uq_story_mention"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    story = relationship("Story", back_populates="mentions")
    user = relationship("User", foreign_keys=[user_id])


class StoryPoll(Base):
    """One poll sticker on a story — at most one per story (see
    __table_args__ uniqueness on story_id). Options are a separate table
    (StoryPollOption) rather than a fixed two-column pair so a poll isn't
    hardcoded to exactly two choices, even though the create-story
    endpoint currently only accepts two (matching Instagram's UI)."""

    __tablename__ = "story_polls"
    __table_args__ = (
        UniqueConstraint("story_id", name="uq_story_poll_one_per_story"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    question = Column(String(150), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    story = relationship("Story", back_populates="poll")
    options = relationship(
        "StoryPollOption", back_populates="poll", cascade="all, delete-orphan",
        order_by="StoryPollOption.position",
    )


class StoryPollOption(Base):
    __tablename__ = "story_poll_options"

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey("story_polls.id"), nullable=False, index=True)
    text = Column(String(60), nullable=False)
    position = Column(Integer, default=0, nullable=False)

    poll = relationship("StoryPoll", back_populates="options")
    votes = relationship("StoryPollVote", back_populates="option", cascade="all, delete-orphan")


class StoryPollVote(Base):
    """One vote per (poll, user) — re-voting for a different option
    replaces it, same convention as StoryReaction/MessageReaction."""

    __tablename__ = "story_poll_votes"
    __table_args__ = (
        UniqueConstraint("poll_id", "user_id", name="uq_story_poll_vote"),
    )

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey("story_polls.id"), nullable=False, index=True)
    option_id = Column(Integer, ForeignKey("story_poll_options.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    option = relationship("StoryPollOption", back_populates="votes")
    user = relationship("User", foreign_keys=[user_id])


class StoryQuestion(Base):
    """One question sticker on a story ("Ask me anything") — at most one
    per story. Each viewer's answer is a separate, freeform
    StoryQuestionResponse row (unlike a poll, there's no fixed option set)."""

    __tablename__ = "story_questions"
    __table_args__ = (
        UniqueConstraint("story_id", name="uq_story_question_one_per_story"),
    )

    id = Column(Integer, primary_key=True, index=True)
    story_id = Column(Integer, ForeignKey("stories.id"), nullable=False, index=True)
    prompt = Column(String(150), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    story = relationship("Story", back_populates="question")
    responses = relationship(
        "StoryQuestionResponse", back_populates="question", cascade="all, delete-orphan"
    )


class StoryQuestionResponse(Base):
    """A single freeform answer from `user_id` to a story's question
    sticker. Unlike a poll vote, a user can respond more than once (no
    uniqueness constraint) — same as Instagram, where each submission sends
    a fresh reply."""

    __tablename__ = "story_question_responses"

    id = Column(Integer, primary_key=True, index=True)
    question_id = Column(Integer, ForeignKey("story_questions.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    response_text = Column(String(500), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    question = relationship("StoryQuestion", back_populates="responses")
    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Story Highlights
# ==========================================================================

class Highlight(Base):
    """A named, non-expiring collection of story snapshots pinned to a profile."""

    __tablename__ = "highlights"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(50), nullable=False)
    cover_url = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="highlights")
    items = relationship(
        "HighlightItem",
        back_populates="highlight",
        cascade="all, delete-orphan",
        order_by="HighlightItem.added_at",
    )


class HighlightItem(Base):
    """
    A snapshot of a story's media copied into a highlight at add-time. Copying
    (rather than pointing at the Story row) is deliberate: stories expire and
    get cleaned up after STORY_LIFETIME_HOURS, but a highlight is meant to
    outlive that — so it keeps its own independent copy of the media.
    """

    __tablename__ = "highlight_items"

    id = Column(Integer, primary_key=True, index=True)
    highlight_id = Column(Integer, ForeignKey("highlights.id"), nullable=False, index=True)
    # Informal reference only (like Reel.remixed_from_id) — the source story
    # may have expired and been deleted by the time this is read.
    source_story_id = Column(Integer, nullable=True, index=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    caption = Column(String(280), nullable=True)
    added_at = Column(DateTime(timezone=True), server_default=func.now())

    highlight = relationship("Highlight", back_populates="items")


# ==========================================================================
# Share
# ==========================================================================

class Share(Base):
    """
    A record of a post/reel being sent to another user in-app, powering
    POST /api/share/internal. `content_id` is intentionally not a ForeignKey
    since it points at either posts or reels depending on `content_type`,
    same pattern as Like.target_id.
    """

    __tablename__ = "shares"

    id = Column(Integer, primary_key=True, index=True)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    recipient_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    content_type = Column(Enum(ShareContentType), nullable=False)
    content_id = Column(Integer, nullable=False, index=True)
    message = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    sender = relationship("User", foreign_keys=[sender_id])
    recipient = relationship("User", foreign_keys=[recipient_id])


# ==========================================================================
# Snap / Camera & Filters
# ==========================================================================

class Snap(Base):
    """
    A filter-tagged camera capture, powering POST /api/snaps. The catalog of
    AR filters (GET /api/filters) is a small static list served straight from
    the router rather than a DB table, so `filter_id` is stored as a plain
    string id from that catalog instead of a ForeignKey.
    """

    __tablename__ = "snaps"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    media_url = Column(String(500), nullable=False)
    media_type = Column(Enum(MediaType), default=MediaType.image, nullable=False)
    filter_id = Column(String(50), nullable=True)
    caption = Column(String(280), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="snaps")


# ==========================================================================
# Chat
# ==========================================================================

class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    is_group = Column(Boolean, default=False, nullable=False)
    # Only meaningful for group conversations; 1:1 chats derive their display
    # name client-side from the other participant.
    title = Column(String(100), nullable=True)
    # Group-only profile fields (PATCH /api/chat/conversations/{id},
    # POST /api/chat/conversations/{id}/avatar). NULL for 1:1 chats and for
    # groups created before these columns existed.
    description = Column(String(500), nullable=True)
    avatar_url = Column(String(500), nullable=True)
    # Who created the group. NULL for 1:1 chats and pre-existing groups.
    # SET NULL so deleting the creator's account never deletes the group.
    created_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    participants = relationship(
        "ConversationParticipant", back_populates="conversation", cascade="all, delete-orphan"
    )
    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.created_at",
    )


class ConversationParticipant(Base):
    __tablename__ = "conversation_participants"
    __table_args__ = (
        UniqueConstraint("conversation_id", "user_id", name="uq_conversation_participant"),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    joined_at = Column(DateTime(timezone=True), server_default=func.now())
    # Read-receipt watermark: the highest Message.id this participant has
    # seen in this conversation. NULL means nothing read yet.
    last_read_message_id = Column(Integer, nullable=True)
    # Message requests: 'pending' until this participant accepts/declines
    # (see chat_routes.accept_conversation / decline_conversation). The
    # conversation creator's own row is always 'accepted' — see
    # chat_routes.create_conversation for who gets 'pending'.
    status = Column(Enum(ParticipantStatus), default=ParticipantStatus.accepted, nullable=False)
    # Group role: "admin" or "member". Plain string (not a MySQL ENUM) so
    # adding a role later needs no ALTER. NULL reads as "member" — every row
    # that existed before this column. See chat_read_service.effective_admin_ids
    # for how a legacy group with no admin at all is handled.
    role = Column(String(20), nullable=True, default="member")
    # 1:1 "delete chat" (for me only): the row is kept so the other person
    # still sees who they're talking to; messages with id <= this are hidden
    # from this participant, and the chat reappears for them when a newer
    # message arrives. NULL = never deleted.
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    cleared_before_message_id = Column(Integer, nullable=True)
    # Group "delete chat" (for me only): still a member, history kept. The
    # group is not in this participant's chat list until a message with a
    # higher id arrives. NULL = never deleted.
    list_hidden_until_message_id = Column(Integer, nullable=True)
    # Disappearing Messages: this participant's own ON/OFF preference. The
    # chat is in disappearing mode only when EVERY participant's preference
    # is ON (1:1 chat: user_a_enabled AND user_b_enabled); one OFF = regular.
    # NULL = never set = ON (disappearing is the product default). See
    # chat_conversation_settings_routes.effective_chat_mode.
    disappearing_enabled = Column(Boolean, nullable=True)
    # Clear Saved Chat History "Saved messages only": media up to this id
    # stays in the Media tab. NULL = same as cleared_before_message_id.
    media_cleared_before_message_id = Column(Integer, nullable=True)

    conversation = relationship("Conversation", back_populates="participants")
    user = relationship("User", foreign_keys=[user_id])

class ConversationDisappearingSetting(Base):
    __tablename__ = "conversation_disappearing_settings"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id",
            name="uq_conversation_disappearing_setting",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    duration_seconds = Column(Integer, nullable=False, default=0)
    # Effective mode, kept in sync with the participants' preferences
    # (ConversationParticipant.disappearing_enabled) on every change.
    chat_mode = Column(String(20), nullable=False, default="disappearing", server_default="disappearing")
    # Highest Message.id that existed when the chat last switched from
    # regular to disappearing. POST .../leave clears only messages newer than
    # this, so switching modes never deletes messages sent in regular mode.
    # NULL = the chat has never been regular -> every message is disappearing.
    disappearing_since_message_id = Column(Integer, nullable=True)
    # Shot Replay Allowance: how many times a photo / video shot sent in this
    # chat can be replayed by the receiver (NULL = default, see
    # chat_conversation_settings_routes.DEFAULT_SHOT_REPLAYS).
    shot_replay_allowance = Column(Integer, nullable=True)
    updated_by = Column(
        Integer,
        ForeignKey("users.id"),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class ConversationThemePreference(Base):
    __tablename__ = "conversation_theme_preferences"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id",
            "user_id",
            name="uq_conversation_theme_user",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    theme = Column(String(30), nullable=False, default="default")
    # ---- other per-user chat preferences (all NULL = not set) ----
    # Chat Wallpaper: a preset key (WALLPAPER_PRESETS) or an uploaded image.
    wallpaper_preset = Column(String(40), nullable=True)
    wallpaper_url = Column(String(500), nullable=True)
    # Media Visibility: save this chat's media to the phone gallery
    # ("default" follows the app setting, "on", "off").
    media_visibility = Column(String(10), nullable=True)
    # Chat Lock, synced across the user's devices (the PIN / biometric check
    # itself happens on the device).
    is_locked = Column(Boolean, nullable=True, default=False)
    lock_updated_at = Column(DateTime(timezone=True), nullable=True)
    # Encryption Verify: the safety number this user marked as verified.
    verified_safety_number = Column(String(80), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    # Chat theme screen: tint key (CHAT_TINTS) and wallpaper type
    # (default | solid | preset | photo). NULL = default.
    tint = Column(String(20), nullable=True)
    wallpaper_type = Column(String(10), nullable=True)
    # Text & Font screen. NULL = system / medium.
    font_style = Column(String(20), nullable=True)
    font_size = Column(String(10), nullable=True)
    # Chat Lock "When locked" options (only apply while is_locked).
    lock_hide_from_list = Column(Boolean, nullable=True)
    lock_hide_notification_content = Column(Boolean, nullable=True)
    # Shot Replays "Tell me when they replay". NULL = on.
    shot_replay_alerts = Column(Boolean, nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class MessageReplay(Base):
    """How many times one recipient has replayed one Shot (a photo / video
    message). Limited by the chat's Shot Replays setting."""

    __tablename__ = "message_replays"
    __table_args__ = (UniqueConstraint("message_id", "user_id", name="uq_message_replay_user"),)

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    replay_count = Column(Integer, nullable=False, default=0)
    last_replayed_at = Column(DateTime(timezone=True), nullable=True)


class MessageDeletion(Base):
    """One user's "delete for me" on one message: hidden from them only. The
    message itself stays, so everyone else still sees it."""

    __tablename__ = "message_deletions"
    __table_args__ = (UniqueConstraint("message_id", "user_id", name="uq_message_deletion_user"),)

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserIdentityKey(Base):
    """A user's public identity key for chat encryption verification (safety
    numbers / key fingerprints). Only the public key is ever stored."""

    __tablename__ = "user_identity_keys"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    public_key = Column(Text, nullable=False)          # base64
    fingerprint = Column(String(64), nullable=False)   # sha256 hex of the key bytes
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ChatExport(Base):
    """A ZIP export of one user's view of a conversation (messages + media),
    downloadable by that user only until expires_at."""

    __tablename__ = "chat_exports"

    id = Column(Integer, primary_key=True, index=True)
    export_uid = Column(String(36), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    file_name = Column(String(255), nullable=False)
    size_bytes = Column(Integer, nullable=False, default=0)
    message_count = Column(Integer, nullable=False, default=0)
    media_count = Column(Integer, nullable=False, default=0)
    include_media = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)


class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False, index=True)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # Nullable now: a media-only message (image/video/voice note, no
    # caption) has no text content — see chat_routes.send_message /
    # send_media_message, which enforce "at least one of content/media_url"
    # at the request layer since the DB alone can't express that OR.
    forwarded_from_message_id = Column(Integer, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True, index=True)
    content = Column(String(2200), nullable=True)
    media_url = Column(String(500), nullable=True)
    media_type = Column(Enum(MediaType), nullable=True)
    message_type = Column(String(20), nullable=False, default="text", server_default="text")
    sticker_id = Column(Integer, ForeignKey("stickers.id", ondelete="SET NULL"), nullable=True, index=True)
    # Reply-to-another-message (distinct from reply_to_story_id below, which
    # is specifically "this DM was sent by tapping reply on a story"). SET
    # NULL so deleting/unsending the original doesn't break the reply chain.
    reply_to_message_id = Column(
        Integer, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Set when this message is a "story reply" (tapping reply on someone's
    # story sends a DM). SET NULL on delete so replying to a story that later
    # expires/gets removed doesn't wipe out the DM history.
    reply_to_story_id = Column(
        Integer, ForeignKey("stories.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Set when this message is a shared reel (Instagram-style share card in
    # chat, instead of pasting a reel URL as text); `content` then holds the
    # optional note sent along with it. Deliberately NOT a ForeignKey, same
    # reasoning as Reel.remixed_from_id: a real FK would block deleting the
    # reel, and SET NULL would turn the message into a blank text bubble.
    # Instead the message keeps its id and the API reports the reel as
    # unavailable once it's gone (see chat_routes._build_shared_reel_out).
    shared_reel_id = Column(Integer, nullable=True, index=True)
    # Same idea as shared_reel_id above, but for a shared post (Instagram's
    # "Send" on a feed post, instead of a reel). Also deliberately not a
    # ForeignKey, same reasoning. Only one of shared_reel_id / shared_post_id
    # is ever set on a given message — enforced in schemas.MessageCreate.
    shared_post_id = Column(Integer, nullable=True, index=True)
    # Shared long-form Video card (POST /api/share/internal with
    # content_type="video"). Not a ForeignKey — same reasoning as
    # shared_reel_id. Mutually exclusive with shared_reel_id/shared_post_id.
    shared_video_id = Column(Integer, nullable=True, index=True)
    # Story mention / story-share card in chat; intentionally not a FK so the
    # conversation history survives story expiry/deletion.
    shared_story_id = Column(Integer, nullable=True, index=True)
    # Structured chat attachment (gallery album, location, contact, document,
    # poll, gif) — see app/routers/chat_attachment_routes.py. NULL on every
    # ordinary text / media / share message.
    attachment = Column(JSON(none_as_null=True), nullable=True)
    # True for the one-time auto-intro DM sent on a brand-new 1:1
    # conversation (see chat_routes.create_conversation) — lets a client
    # style/skip it differently from a message the sender actually typed.
    is_auto_message = Column(Boolean, default=False, nullable=False)
    edited_at = Column(DateTime(timezone=True), nullable=True)
    # Soft delete — the row (and its history) stays for moderation/audit,
    # but the API never returns `content` once this is set; see
    # chat_routes._to_message_out. Keeps other participants' message
    # ordering/reply context intact instead of leaving a hole. This is also
    # what "unsend" (DELETE /api/chat/messages/:id) uses — same mechanism.
    is_deleted = Column(Boolean, default=False, nullable=False)
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="messages")
    sender = relationship("User", foreign_keys=[sender_id])
    reply_to_message = relationship(
        "Message",
        foreign_keys=[reply_to_message_id],
        remote_side=[id]
    )
    reactions = relationship(
        "MessageReaction", back_populates="message", cascade="all, delete-orphan"
    )
    statuses = relationship(
        "MessageStatus", back_populates="message", cascade="all, delete-orphan"
    )
    options = relationship(
        "ChatMessageOption",
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="ChatMessageOption.display_order, ChatMessageOption.id",
    )


class ChatMessageOption(Base):
    """One clickable quick-reply button attached to a chat message (WhatsApp
    Business style). Only Business / active-Premium senders can create them —
    see services/chat_option_service.py. A message has at most
    MAX_OPTIONS_PER_MESSAGE; display_order is the left-to-right / top-to-bottom
    order the client renders them in."""

    __tablename__ = "chat_message_options"
    __table_args__ = (
        UniqueConstraint("message_id", "action", name="uq_chat_option_message_action"),
    )

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(24), nullable=False)
    action = Column(String(50), nullable=False)
    # Optional link: a URL button opens this instead of posting a choice
    # (used by Comment-to-DM automation CTA buttons). NULL = quick reply.
    url = Column(String(1000), nullable=True)
    display_order = Column(Integer, default=0, nullable=False)
    is_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    message = relationship("Message", back_populates="options")
    selections = relationship(
        "ChatMessageOptionSelection", back_populates="option", cascade="all, delete-orphan"
    )


class ChatDefaultMenu(Base):
    """A Business / Premium account's saved quick-reply menu. When a customer
    messages them and the conversation has been inactive (see
    chat_option_service.DEFAULT_MENU_INACTIVITY_HOURS), the backend sends
    `greeting` from the business automatically with `options` attached as
    ordinary message options. One row per account. `options` is a JSON list of
    {"title", "action"} in display order (max MAX_OPTIONS_PER_MESSAGE)."""

    __tablename__ = "chat_default_menus"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    is_enabled = Column(Boolean, default=False, nullable=False, server_default=expression.false())
    greeting = Column(String(1000), nullable=True)  # NULL = DEFAULT_GREETING
    options = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])


class ChatMessageOptionSelection(Base):
    """A user tapping an option — one row per (option, user): tapping the same
    option again is a no-op, so selection counts are unique users."""

    __tablename__ = "chat_message_option_selections"
    __table_args__ = (
        UniqueConstraint("option_id", "user_id", name="uq_chat_option_selection"),
    )

    id = Column(Integer, primary_key=True, index=True)
    option_id = Column(
        Integer, ForeignKey("chat_message_options.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    selected_at = Column(DateTime(timezone=True), server_default=func.now())

    option = relationship("ChatMessageOption", back_populates="selections")
    user = relationship("User", foreign_keys=[user_id])


class MessageFavorite(Base):
    """A message saved to one user's favourites."""
    __tablename__ = "message_favorites"
    __table_args__ = (UniqueConstraint("message_id", "user_id", name="uq_message_favorite"),)

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PinnedMessage(Base):
    """A message pinned in a conversation, with the participant who pinned it."""
    __tablename__ = "pinned_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "message_id", name="uq_pinned_conversation_message"),)

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, index=True)
    pinned_by = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class MessageReaction(Base):
    """A single emoji reaction from `user_id` on `message_id` — one per
    (message, user); re-tapping replaces the emoji, same convention as
    StoryReaction."""

    __tablename__ = "message_reactions"
    __table_args__ = (
        UniqueConstraint("message_id", "user_id", name="uq_message_reaction"),
    )

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    emoji = Column(String(16), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    message = relationship("Message", back_populates="reactions")
    user = relationship("User", foreign_keys=[user_id])


class MessageStatus(Base):
    """
    Per-recipient delivery/read tracking for one message — one row per
    (message, recipient). Powers the sent/delivered/read indicator:
    a message with no rows yet (or none delivered) is "sent"; once every
    recipient's row has delivered_at it's "delivered"; once every
    recipient's row has read_at it's "read". The sender doesn't get a row
    for their own message.
    """

    __tablename__ = "message_statuses"
    __table_args__ = (
        UniqueConstraint("message_id", "user_id", name="uq_message_status"),
    )

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)

    message = relationship("Message", back_populates="statuses")
    user = relationship("User", foreign_keys=[user_id])


class ChatStreak(Base):
    """Daily shot streak between the two people in one 1:1 conversation.

    A "shot" is a photo or video successfully sent through
    POST /api/chat/conversations/{id}/media. A streak day counts once both
    people have sent at least one shot that day; days are calendar days in
    the STREAK_TIMEZONE env var (default UTC) — see chat_streak_service.

    user_low_id < user_high_id always, so each pair has exactly one row per
    conversation. Every write goes through conditional UPDATE statements in
    chat_streak_service.record_shot, which makes concurrent and duplicate
    sends safe without application-level locks.
    """

    __tablename__ = "chat_streaks"
    __table_args__ = (
        UniqueConstraint("conversation_id", name="uq_chat_streak_conversation"),
        Index("ix_chat_streaks_low_last_day", "user_low_id", "last_streak_day"),
        Index("ix_chat_streaks_high_last_day", "user_high_id", "last_streak_day"),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_low_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    user_high_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Last streak day each person sent a qualifying shot.
    user_low_last_shot_day = Column(Date, nullable=True)
    user_high_last_shot_day = Column(Date, nullable=True)
    # Consecutive mutual days ending at last_streak_day.
    current_count = Column(Integer, nullable=False, default=0, server_default="0")
    longest_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_streak_day = Column(Date, nullable=True)
    started_on = Column(Date, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ==========================================================================
# Notifications
# ==========================================================================

class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        # one row per recipient and event, also when a request is repeated
        Index("uq_notifications_user_dedupe", "user_id", "dedupe_key", unique=True),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    type = Column(Enum(NotificationType), default=NotificationType.other, nullable=False)
    message = Column(String(500), nullable=False)
    # Informal reference to the post/reel/comment/etc. this notification is
    # about, same pattern as Like.target_id — not a ForeignKey since it can
    # point at different tables depending on `type`.
    target_type = Column(String(20), nullable=True)
    target_id = Column(Integer, nullable=True)
    is_read = Column(Boolean, default=False, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # What exactly happened (post_like, new_reel, group_mention ... - see
    # notification_service.EVENTS); `type` is the broad kind. NULL on rows
    # saved before this column existed.
    event = Column(String(40), nullable=True)
    # Ids the app needs to open the right screen (comment_id, content_uid ...).
    data = Column(JSON(none_as_null=True), nullable=True)
    dedupe_key = Column(String(120), nullable=True)
    # "asha and 4 others liked your post": actor_id is the latest of them.
    actor_count = Column(Integer, nullable=False, default=1, server_default="1")
    actor_ids = Column(JSON(none_as_null=True), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    actor = relationship("User", foreign_keys=[actor_id])


class DeviceToken(Base):
    """An FCM push-notification device token registered to a user."""

    __tablename__ = "device_tokens"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    token = Column(String(255), unique=True, index=True, nullable=False)
    platform = Column(Enum(DevicePlatform), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="device_tokens")


class PushDelivery(Base):
    """One push of one notification to one device: what was sent, the result,
    and when to try again. Never holds the device token itself."""

    __tablename__ = "push_deliveries"
    __table_args__ = (
        # the same notification is never sent twice to a device
        UniqueConstraint("notification_id", "device_token_id", name="uq_push_notification_device"),
        Index("ix_push_status_next", "status", "next_attempt_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    # Kept when the user deletes the notification or the device is removed.
    notification_id = Column(Integer, ForeignKey("notifications.id", ondelete="SET NULL"), nullable=True, index=True)
    device_token_id = Column(Integer, ForeignKey("device_tokens.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(10), nullable=True)
    # pending (being sent) | retry | sent (accepted by FCM) | failed | skipped
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    error_code = Column(String(60), nullable=True)
    error_message = Column(String(300), nullable=True)
    provider_message_id = Column(String(255), nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    # pending: another worker may take over after this time; retry: next try
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    # title / body / data, only until the push is finished
    payload = Column(JSON(none_as_null=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ==========================================================================
# Membership & Payments
# ==========================================================================

class MembershipPlan(Base):
    __tablename__ = "membership_plans"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    description = Column(String(500), nullable=True)
    # Smallest currency unit (e.g. paise/cents) to avoid float rounding issues.
    price_amount = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default="INR")
    interval = Column(Enum(MembershipInterval), nullable=False, default=MembershipInterval.monthly)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    memberships = relationship("UserMembership", back_populates="plan")


class UserMembership(Base):
    """A user's current/most-recent subscription to a MembershipPlan.

    One row per user is kept up to date in place (status flips to canceled/
    expired/past_due rather than deleting rows), so `.../status` always has
    something to read even after a cancellation.
    """

    __tablename__ = "user_memberships"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    plan_id = Column(Integer, ForeignKey("membership_plans.id"), nullable=False, index=True)
    status = Column(Enum(MembershipStatus), nullable=False, default=MembershipStatus.active)
    current_period_start = Column(DateTime(timezone=True), server_default=func.now())
    current_period_end = Column(DateTime(timezone=True), nullable=True)
    # Set once the subscribing payment order is confirmed paid.
    payment_order_id = Column(Integer, ForeignKey("payment_orders.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    plan = relationship("MembershipPlan", back_populates="memberships")


class PaymentOrder(Base):
    """A single payment-provider order/intent. Created by
    POST /api/payments/create-order, then flipped to paid/failed by
    POST /api/payments/webhook when the provider confirms it.
    """

    __tablename__ = "payment_orders"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    plan_id = Column(Integer, ForeignKey("membership_plans.id"), nullable=True, index=True)
    provider = Column(Enum(PaymentProvider), nullable=False, default=PaymentProvider.razorpay)
    provider_order_id = Column(String(100), unique=True, index=True, nullable=False)
    amount = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default="INR")
    status = Column(Enum(PaymentStatus), nullable=False, default=PaymentStatus.created)
    receipt = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    paid_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    plan = relationship("MembershipPlan")


# ==========================================================================
# Discord Integration
# ==========================================================================

class DiscordLink(Base):
    """Links a platform user to their Discord account (one-to-one)."""

    __tablename__ = "discord_links"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False, index=True)
    discord_user_id = Column(String(32), unique=True, index=True, nullable=False)
    discord_username = Column(String(100), nullable=True)
    linked_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Creator monetization: earnings ledger, creator-to-creator collaboration
# requests, and brand (paid-partnership) collaboration offers.
#
# Reuses everything that already existed for reel monetization/collab
# instead of duplicating it:
#   - Watch-time eligibility: WatchSession + monetization_service (unchanged)
#   - Ad-hoc reel tagging + revenue split: ReelCollaborator/ReelRevenueShare
#     (unchanged) — the CreatorCollaborationRequest below is the *proposal*
#     workflow (invite -> accept/reject) that precedes tagging someone as a
#     ReelCollaborator; it doesn't replace that table.
# Nothing here alters an existing table/column, so create_all() picks these
# up as brand-new tables with no migration needed for existing databases.
# ==========================================================================

class EarningSourceType(str, enum.Enum):
    """What generated a CreatorEarning row."""
    brand_collaboration = "brand_collaboration"
    creator_collaboration = "creator_collaboration"
    ad_revenue = "ad_revenue"
    watch_time = "watch_time"
    other = "other"


class CreatorEarning(Base):
    """
    One ledger entry crediting a creator with an amount (smallest currency
    unit, same convention as PaymentOrder.amount) from a specific source.
    Rows are only ever inserted by the system in response to a real event
    (a brand deal or creator-collab being accepted, etc.) — there is no
    endpoint that lets a client credit itself directly.

    `source_id` is an informal reference (like Like.target_id) into
    whichever table `source_type` implies (brand_collaborations,
    creator_collaboration_requests, ...), not a ForeignKey, since it can
    point at different tables.
    """

    __tablename__ = "creator_earnings"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    source_type = Column(Enum(EarningSourceType), nullable=False, index=True)
    source_id = Column(Integer, nullable=True)
    amount_cents = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default="INR")
    description = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class CollaborationStatus(str, enum.Enum):
    pending = "pending"
    accepted = "accepted"
    rejected = "rejected"
    cancelled = "cancelled"


class CreatorCollaborationRequest(Base):
    """
    A creator-to-creator collaboration *proposal* — the invite/accept step
    that happens before (optionally) tagging someone as a ReelCollaborator.
    `reel_id` is optional: a request can reference a specific existing reel
    the requester owns ("collab with me on this reel") or stand alone as a
    general collaboration proposal with no reel yet.

    On acceptance (see app.services.collaboration_service), if `reel_id` is
    set the partner is automatically added as a ReelCollaborator on that
    reel (idempotent — reuses the existing table rather than duplicating
    it), and if `proposed_amount_cents` is set a CreatorEarning row is
    credited to the partner.
    """

    __tablename__ = "creator_collaboration_requests"

    id = Column(Integer, primary_key=True, index=True)
    requester_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    partner_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id"), nullable=True, index=True)
    message = Column(String(500), nullable=True)
    # What the requester is offering the partner, if anything — a revenue
    # share on the referenced reel's future ad revenue, and/or a flat
    # one-time payout credited as a CreatorEarning on acceptance.
    proposed_revenue_share_percentage = Column(Integer, nullable=True)
    proposed_amount_cents = Column(Integer, nullable=True)
    # Optional per-collaborator watch-time allocation and its expiry.
    watch_time_share_percentage = Column(Integer, nullable=True)
    watch_time_expires_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(Enum(CollaborationStatus), nullable=False, default=CollaborationStatus.pending, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    responded_at = Column(DateTime(timezone=True), nullable=True)

    requester = relationship("User", foreign_keys=[requester_id])
    partner = relationship("User", foreign_keys=[partner_id])
    reel = relationship("Reel", foreign_keys=[reel_id])


class BrandCollaborationStatus(str, enum.Enum):
    pending = "pending"
    accepted = "accepted"
    rejected = "rejected"
    completed = "completed"
    cancelled = "cancelled"


class BrandCollaboration(Base):
    """
    A brand's paid-partnership offer to a creator (Instagram's "Paid
    partnership" / YouTube's brand deals). There's no separate authenticated
    "brand" actor anywhere in this codebase (no Brand login/User subtype),
    so an offer is created by whichever authenticated user is acting as the
    brand's representative (typically a business account, see
    User.account_type) and identifies the brand via brand_name/contact
    fields rather than a foreign key to a brand-user row. The targeted
    creator then accepts/declines like any other request in this module.
    """

    __tablename__ = "brand_collaborations"

    id = Column(Integer, primary_key=True, index=True)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    creator_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    brand_name = Column(String(150), nullable=False)
    brand_contact_email = Column(String(255), nullable=True)
    campaign_title = Column(String(150), nullable=False)
    campaign_description = Column(String(1000), nullable=True)
    offer_amount_cents = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default="INR")
    deliverables = Column(String(1000), nullable=True)
    status = Column(Enum(BrandCollaborationStatus), nullable=False, default=BrandCollaborationStatus.pending, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    responded_at = Column(DateTime(timezone=True), nullable=True)

    created_by = relationship("User", foreign_keys=[created_by_id])
    creator = relationship("User", foreign_keys=[creator_id])


# ==========================================================================
# Ads
# ==========================================================================

class AdImpression(Base):
    """One recorded ad impression, used for backend delivery analytics only.

    Ads are served client-side by Google AdMob; this table never stores
    revenue/earnings (AdMob reports those itself). `ad_id` is an optional
    client-supplied identifier and `ad_unit_id` the AdMob unit that rendered.
    """

    __tablename__ = "ad_impressions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    ad_id = Column(String(100), nullable=True, index=True)
    placement = Column(String(50), nullable=True, index=True)
    platform = Column(String(10), nullable=True)
    ad_unit_id = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class AdClick(Base):
    """One recorded ad click. Same shape as AdImpression, analytics only."""

    __tablename__ = "ad_clicks"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    ad_id = Column(String(100), nullable=True, index=True)
    placement = Column(String(50), nullable=True, index=True)
    platform = Column(String(10), nullable=True)
    ad_unit_id = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Live
# ==========================================================================
#
# Metadata-only: no streaming infra here (see live_routes.py docstring) —
# this just tracks who's live, who's watching, and the comments/likes on
# it, the same way the rest of this codebase stores social-graph state
# around content rather than the media pipeline itself.

class LiveStatus(str, enum.Enum):
    live = "live"
    ended = "ended"


class LiveSession(Base):
    __tablename__ = "live_sessions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    title = Column(String(150), nullable=True)
    status = Column(Enum(LiveStatus), default=LiveStatus.live, nullable=False, index=True)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    viewers = relationship("LiveViewer", back_populates="live", cascade="all, delete-orphan")
    comments = relationship("LiveComment", back_populates="live", cascade="all, delete-orphan")
    likes = relationship("LiveLike", back_populates="live", cascade="all, delete-orphan")


class LiveViewer(Base):
    """One row per join. A viewer who leaves and rejoins gets a second row
    (left_at set on the first) — this is a join/leave log, not just a
    membership flag, so "duplicate active viewer" only means "already has a
    row with left_at IS NULL", checked in live_routes.join_live rather than
    enforced as a DB constraint (SQLite/MySQL partial-unique-index support
    isn't consistent enough across this project's two backends to rely on
    one here — same reasoning as the application-level dedup checks used
    elsewhere in this codebase, e.g. content_routes.tag_reel_people)."""

    __tablename__ = "live_viewers"

    id = Column(Integer, primary_key=True, index=True)
    live_id = Column(Integer, ForeignKey("live_sessions.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    joined_at = Column(DateTime(timezone=True), server_default=func.now())
    left_at = Column(DateTime(timezone=True), nullable=True)

    live = relationship("LiveSession", back_populates="viewers")
    user = relationship("User", foreign_keys=[user_id])


class LiveComment(Base):
    __tablename__ = "live_comments"

    id = Column(Integer, primary_key=True, index=True)
    live_id = Column(Integer, ForeignKey("live_sessions.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    content = Column(String(500), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    live = relationship("LiveSession", back_populates="comments")
    user = relationship("User", foreign_keys=[user_id])


class LiveLike(Base):
    __tablename__ = "live_likes"
    __table_args__ = (
        UniqueConstraint("live_id", "user_id", name="uq_live_like"),
    )

    id = Column(Integer, primary_key=True, index=True)
    live_id = Column(Integer, ForeignKey("live_sessions.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    live = relationship("LiveSession", back_populates="likes")
    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Saved Audio ("Save Audio" — separate from a post/reel using a sound)
# ==========================================================================

class SavedAudio(Base):
    __tablename__ = "saved_audio"
    __table_args__ = (
        UniqueConstraint("user_id", "audio_id", name="uq_saved_audio"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    audio_id = Column(Integer, ForeignKey("audio_tracks.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    audio = relationship("Audio", foreign_keys=[audio_id])


# ==========================================================================
# Reports / Moderation
# ==========================================================================

class ReportTargetType(str, enum.Enum):
    user = "user"
    post = "post"
    reel = "reel"
    comment = "comment"
    story = "story"
    message = "message"


class ReportReason(str, enum.Enum):
    spam = "spam"
    nudity_or_sexual_content = "nudity_or_sexual_content"
    hate_speech_or_symbols = "hate_speech_or_symbols"
    harassment_or_bullying = "harassment_or_bullying"
    violence_or_dangerous_content = "violence_or_dangerous_content"
    false_information = "false_information"
    intellectual_property = "intellectual_property"
    self_injury = "self_injury"
    impersonation = "impersonation"   # "Pretending to be someone else"
    other = "other"


class ReportStatus(str, enum.Enum):
    pending = "pending"
    reviewing = "reviewing"
    resolved = "resolved"
    rejected = "rejected"


class ReportAction(str, enum.Enum):
    """What an admin did when closing out a report. dismiss/resolve are
    pure status transitions; remove_content/warn_user/suspend_user have a
    real side effect (see moderation_service.apply_action). There's no
    "restore_content" — remove_content hard-deletes the target row, same
    as this codebase's other delete endpoints (e.g. DELETE /api/posts/:id),
    so there's nothing to restore from; flag if soft-delete is wanted
    instead, which would need its own migration across every content
    type."""

    dismiss = "dismiss"
    resolve = "resolve"
    remove_content = "remove_content"
    warn_user = "warn_user"
    suspend_user = "suspend_user"


class Report(Base):
    """target_id is intentionally not a ForeignKey, same reasoning as
    Like.target_id — it points at one of six different tables depending on
    target_type; report_routes.py validates the target exists before
    inserting."""

    __tablename__ = "reports"

    id = Column(Integer, primary_key=True, index=True)
    reporter_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    target_type = Column(Enum(ReportTargetType), nullable=False, index=True)
    target_id = Column(Integer, nullable=False, index=True)
    reason = Column(Enum(ReportReason), nullable=False)
    description = Column(String(1000), nullable=True)
    status = Column(Enum(ReportStatus), default=ReportStatus.pending, nullable=False, index=True)
    action = Column(Enum(ReportAction), nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    reporter = relationship("User", foreign_keys=[reporter_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_id])


# ==========================================================================
# Hashtag follow
# ==========================================================================

class HashtagFollow(Base):
    __tablename__ = "hashtag_follows"
    __table_args__ = (
        UniqueConstraint("user_id", "hashtag_id", name="uq_hashtag_follow"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    hashtag_id = Column(Integer, ForeignKey("hashtags.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    hashtag = relationship("Hashtag", foreign_keys=[hashtag_id])


# ==========================================================================
# Recent search
# ==========================================================================

class RecentSearch(Base):
    """One row per saved search-bar entry. Exactly one of query_text /
    target_user_id is set: a free-text search ("sunset photography") saves
    query_text; tapping a specific person in the results saves
    target_user_id instead (Instagram's "recents" mixes both kinds), so a
    client can render either a plain text chip or a tappable profile
    row."""

    __tablename__ = "recent_searches"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    query_text = Column(String(150), nullable=True)
    target_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
    target_user = relationship("User", foreign_keys=[target_user_id])


# ==========================================================================
# Notification preferences
# ==========================================================================

class NotificationPreference(Base):
    """One row per user, created lazily on first read/write (see
    notification_routes._get_or_create_preferences) rather than at signup
    — every pre-existing user just gets the all-True defaults the first
    time this is touched. push_enabled is the master switch for device
    push (see push_service.py); the rest gate which notifications get
    written/pushed at all (see notification_service.notify_user)."""

    __tablename__ = "notification_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False, index=True)
    likes_enabled = Column(Boolean, default=True, nullable=False)
    comments_enabled = Column(Boolean, default=True, nullable=False)
    follows_enabled = Column(Boolean, default=True, nullable=False)
    mentions_enabled = Column(Boolean, default=True, nullable=False)
    messages_enabled = Column(Boolean, default=True, nullable=False)
    collaboration_requests_enabled = Column(Boolean, default=True, nullable=False)
    push_enabled = Column(Boolean, default=True, nullable=False)
    # Story notifications (story likes / replies / mentions / tags / question
    # answers — anything with target_type "story").
    stories_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    # New posts and reels of people you follow.
    posts_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    shares_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    # Group chats; one-to-one chats and requests stay under messages_enabled.
    groups_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    polls_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    remixes_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    # Saves and other engagement.
    engagement_enabled = Column(Boolean, default=True, nullable=False, server_default=expression.true())

    user = relationship("User", foreign_keys=[user_id])


# ==========================================================================
# Mentions (posts / reels / comments — stories already have their own
# StoryMention, left as-is)
# ==========================================================================

class MentionTargetType(str, enum.Enum):
    post = "post"
    reel = "reel"
    comment = "comment"


class Mention(Base):
    """@username parsed out of a post caption, reel caption, or comment —
    same generic target_type/target_id shape as Like/Report, and the same
    reason: one table instead of three near-identical ones. See
    app/services/mention_service.py (sync_mentions, called from
    content_routes.create_post/update_post/create_reel and
    comment_routes.create_comment)."""

    __tablename__ = "mentions"
    __table_args__ = (
        UniqueConstraint("target_type", "target_id", "user_id", name="uq_mention_target"),
    )

    id = Column(Integer, primary_key=True, index=True)
    target_type = Column(Enum(MentionTargetType), nullable=False, index=True)
    target_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class CallStatus(str, enum.Enum):
    ringing = "ringing"
    accepted = "accepted"
    rejected = "rejected"
    ended = "ended"
    missed = "missed"


class Call(Base):
    __tablename__ = "calls"

    id = Column(Integer, primary_key=True, index=True)
    caller_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    receiver_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    call_type = Column(String(10), nullable=False)  # audio or video
    status = Column(Enum(CallStatus), nullable=False, default=CallStatus.ringing, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    answered_at = Column(DateTime(timezone=True), nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)

    caller = relationship("User", foreign_keys=[caller_id])
    receiver = relationship("User", foreign_keys=[receiver_id])


class NotInterested(Base):
    __tablename__ = "not_interested"
    __table_args__ = (UniqueConstraint("user_id", "content_type", "content_id", name="uq_not_interested_user_content"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    content_type = Column(String(10), nullable=False)  # post or reel
    content_id = Column(Integer, nullable=False)
    reason = Column(String(30), nullable=False, default="not_relevant", server_default="not_relevant")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserThemePreference(Base):
    __tablename__ = "user_theme_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    theme = Column(String(20), nullable=False, default="system", server_default="system")
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)



class UserCommentSettings(Base):
    __tablename__ = "user_comment_settings"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    allow_comments_from = Column(String(40), nullable=False, default="everyone", server_default="everyone")
    allow_story_comments_from = Column(String(30), nullable=False, default="people_you_follow", server_default="people_you_follow")
    allow_gif_comments = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    allow_photo_comments = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    filter_offensive_comments = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    manual_filter_enabled = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class UserCommentBlock(Base):
    """Accounts whose comments are blocked on this user's content."""
    __tablename__ = "user_comment_blocks"
    __table_args__ = (UniqueConstraint("owner_id", "blocked_user_id", name="uq_user_comment_block"),)
    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    blocked_user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserMentionSettings(Base):
    __tablename__ = "user_mention_settings"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False, index=True)
    allow_mentions_from = Column(String(20), nullable=False, default="everyone", server_default="everyone")
    allow_story_mention_boost = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class UserHiddenWord(Base):
    __tablename__ = "user_hidden_words"
    __table_args__ = (UniqueConstraint("user_id", "word", name="uq_user_hidden_word"),)
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    word = Column(String(100), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class UserScreenTimeSession(Base):
    __tablename__ = "user_screen_time_sessions"
    __table_args__ = (UniqueConstraint("user_id", "client_session_id", name="uq_user_screen_session"),)
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    client_session_id = Column(String(100), nullable=False)
    duration_seconds = Column(Integer, nullable=False)
    session_date = Column(Date, nullable=False, index=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ReelInsightEvent(Base):
    __tablename__ = "reel_insight_events"
    __table_args__ = (
        UniqueConstraint(
            "reel_id", "viewer_id", "client_event_id",
            name="uq_reel_insight_client_event",
        ),
        Index("ix_reel_insight_reel_created", "reel_id", "created_at"),
        Index(
            "ix_reel_insight_reel_audience_created",
            "reel_id", "audience_type", "created_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    reel_id = Column(Integer, ForeignKey("reels.id", ondelete="CASCADE"), nullable=False, index=True)
    viewer_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String(24), nullable=False, index=True)
    audience_type = Column(String(20), nullable=False, index=True)
    source = Column(String(24), nullable=True, index=True)
    watched_seconds = Column(Float, nullable=True)
    progress_percent = Column(Float, nullable=True)
    client_event_id = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class KPPApplication(Base):
    """A creator's single KPP application and its eligibility snapshot."""
    __tablename__ = "kpp_applications"
    __table_args__ = (UniqueConstraint("user_id", name="uq_kpp_application_user"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(24), nullable=False, default="submitted", server_default="submitted", index=True)
    eligibility_snapshot = Column(JSON, nullable=False)
    submitted_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", foreign_keys=[user_id])

# ======================================================================
# User stickers (private by default; public stickers require moderation)
# ======================================================================
class Sticker(Base):
    __tablename__ = "stickers"
    __table_args__ = (
        Index("ix_stickers_visibility_approval", "visibility", "approval_status"),
    )

    id = Column(Integer, primary_key=True, index=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    name = Column(String(100), nullable=False)
    sticker_url = Column(String(500), nullable=False)
    thumbnail_url = Column(String(500), nullable=True)
    mime_type = Column(String(100), nullable=False)
    visibility = Column(String(20), nullable=False, default="private", server_default="private")
    approval_status = Column(String(20), nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class StickerFavorite(Base):
    __tablename__ = "sticker_favorites"
    __table_args__ = (UniqueConstraint("user_id", "sticker_id", name="uq_sticker_favorite"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    sticker_id = Column(Integer, ForeignKey("stickers.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class StickerUsage(Base):
    __tablename__ = "sticker_usage"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    sticker_id = Column(Integer, ForeignKey("stickers.id", ondelete="CASCADE"), nullable=False, index=True)
    used_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class Video(Base):
    """Independent long-form video entity; deliberately separate from Reel."""
    __tablename__ = "videos"

    id = Column(Integer, primary_key=True, index=True)
    # Stable public identifier for the complete upload/publish lifecycle.
    video_uid = Column(String(36), unique=True, nullable=True, index=True)
    upload_status = Column(String(20), nullable=False, default="PUBLISHED", server_default="PUBLISHED")
    upload_progress = Column(Integer, nullable=False, default=100, server_default="100")
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(150), nullable=True)
    description = Column(Text, nullable=True)
    video_url = Column(String(500), nullable=True)
    thumbnail_url = Column(String(500), nullable=True)
    mime_type = Column(String(100), nullable=True)
    file_size = Column(Integer, nullable=False, default=0)
    duration_seconds = Column(Float, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    aspect_ratio = Column(String(20), nullable=True)
    orientation = Column(String(20), nullable=False, default="horizontal", server_default="horizontal")
    age_restriction = Column(String(20), nullable=True)
    visibility = Column(String(20), nullable=False, default="public", server_default="public", index=True)
    allow_comments = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    allow_sharing = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    location = Column(String(150), nullable=True)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True, index=True)
    location_name = Column(String(150), nullable=True)
    location_latitude = Column(Float, nullable=True)
    location_longitude = Column(Float, nullable=True)
    category = Column(String(80), nullable=True)
    tags = Column(JSON, nullable=False, default=list)
    # Long-video editor metadata (kept separate from Reel fields).
    editor_state = Column(JSON, nullable=True)
    audio_id = Column(Integer, ForeignKey("audio_tracks.id"), nullable=True)
    recording_duration_seconds = Column(Float, nullable=True)
    timer_duration_seconds = Column(Float, nullable=True)
    filter_id = Column(String(50), nullable=True)
    playback_speed = Column(Float, nullable=True)
    audio_start_seconds = Column(Float, nullable=True)
    tag_user_ids = Column(JSON, nullable=False, default=list)
    source = Column(String(30), nullable=True)
    # Scheduled publishing (naive UTC, like Reel.scheduled_at). NULL = no
    # schedule. While it is in the future the video is visible only to its
    # owner (see app/services/long_video_visibility.py).
    scheduled_at = Column(DateTime, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    user = relationship("User", foreign_keys=[user_id])
    audio = relationship("Audio", foreign_keys=[audio_id])


# ---------------------------------------------------------------------------
# Long-form Video parity models. Kept separate from Reel tables by design.
# ---------------------------------------------------------------------------
class VideoComment(Base):
    __tablename__ = "video_comments"
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    content = Column(Text, nullable=False)
    # Photo/GIF comments (POST /api/videos/uid/{video_uid}/comments/media).
    # Both stay NULL for ordinary text comments.
    media_url = Column(String(1000), nullable=True)
    media_type = Column(String(20), nullable=True)  # photo or gif
    # Reply thread (one level, like post / reel comments): NULL for a
    # top-level comment, else the id of the top-level comment replied to.
    parent_id = Column(Integer, ForeignKey("video_comments.id", ondelete="CASCADE"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # Set when the author edits the text (PATCH .../comments/{comment_id}); NULL = never edited.
    edited_at = Column(DateTime(timezone=True), nullable=True)


class VideoLike(Base):
    __tablename__ = "video_likes"
    __table_args__ = (UniqueConstraint("video_id", "user_id", name="uq_video_like_user"),)
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class VideoSavedItem(Base):
    __tablename__ = "video_saved_items"
    __table_args__ = (UniqueConstraint("video_id", "user_id", name="uq_video_saved_user"),)
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class VideoTag(Base):
    __tablename__ = "video_tags"
    __table_args__ = (UniqueConstraint("video_id", "user_id", name="uq_video_tag_user"),)
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    x_position = Column(Float, nullable=True)
    y_position = Column(Float, nullable=True)
    tagged_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    is_approved = Column(Boolean, default=True, nullable=False, server_default=expression.true())
    hidden_from_profile = Column(Boolean, default=False, nullable=False, server_default=expression.false())


class VideoInsightEvent(Base):
    __tablename__ = "video_insight_events"
    __table_args__ = (
        UniqueConstraint("video_id", "viewer_id", "client_event_id", name="uq_video_insight_client_event"),
        Index("ix_video_insight_video_created", "video_id", "created_at"),
    )
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    viewer_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String(24), nullable=False, index=True)
    source = Column(String(24), nullable=True, index=True)
    watched_seconds = Column(Float, nullable=True)
    progress_percent = Column(Float, nullable=True)
    client_event_id = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class VideoAudioRemix(Base):
    __tablename__ = "video_audio_remixes"
    __table_args__ = (UniqueConstraint("video_id", "user_id", name="uq_video_audio_remix_user"),)
    id = Column(Integer, primary_key=True, index=True)
    video_id = Column(Integer, ForeignKey("videos.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    audio_id = Column(Integer, ForeignKey("audio_tracks.id", ondelete="CASCADE"), nullable=False, index=True)
    # Which of the three sources the remixer picked: library | original |
    # voice. NULL on rows created before this column (= library).
    audio_source = Column(String(20), nullable=True)
    audio_start_seconds = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class ContentInteractionEvent(Base):
    __tablename__ = "content_interaction_events"
    id = Column(Integer, primary_key=True, index=True)
    content_type = Column(String(20), nullable=False, index=True)
    content_id = Column(Integer, nullable=False, index=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String(24), nullable=False, index=True)
    watched_seconds = Column(Float, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)



class UploadUIDSettings(Base):
    """Settings saved against a pending Reel/Video upload UID before publish."""
    __tablename__ = "upload_uid_settings"
    id = Column(Integer, primary_key=True, index=True)
    content_type = Column(String(10), nullable=False, index=True)
    content_id = Column(Integer, nullable=False, index=True)
    settings = Column(JSON, nullable=False, default=dict)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    __table_args__ = (UniqueConstraint("content_type", "content_id", name="uq_upload_uid_settings_content"),)


class MediaVariant(Base):
    """A real, FFmpeg-transcoded rendition (144p..720p) of a Reel or a
    long-form Video. One table for both content types (content_type +
    content_id, same discriminator pattern as UploadUIDSettings) so the two
    entities share one transcoding pipeline — see
    app/services/video_quality_service.py.

    A row only exposes a URL once status == "ready"; "processing" rows are
    in-flight jobs and "failed" rows are never returned as playable.
    `source_url` records which upload the rendition was made from, so
    replacing a video's media invalidates its old renditions."""

    __tablename__ = "media_variants"
    __table_args__ = (
        UniqueConstraint("content_type", "content_id", "quality", name="uq_media_variant_quality"),
        Index("ix_media_variant_content", "content_type", "content_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    content_type = Column(String(10), nullable=False)  # "reel" | "video"
    content_id = Column(Integer, nullable=False)
    quality = Column(String(10), nullable=False)  # "144p" .. "720p"
    status = Column(String(20), nullable=False, default="processing", server_default="processing")
    source_url = Column(String(500), nullable=False)
    url = Column(String(500), nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    bitrate_kbps = Column(Integer, nullable=True)
    file_size = Column(Integer, nullable=True)
    error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ---------------------------------------------------------------------------
# Comment-to-DM automation (Reply -> Keyword -> Hook -> Preview flow).
# Runs inside this app: a matching comment on the owner's post/reel/video
# gets a public reply and an in-app DM with a reaction button; tapping that
# button sends the "hook" DM with CTA link buttons. See
# app/services/comment_automation_service.py.
# ---------------------------------------------------------------------------
class CommentDMAutomation(Base):
    __tablename__ = "comment_dm_automations"
    __table_args__ = (Index("ix_cdm_owner_status", "user_id", "status"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=True)
    status = Column(String(20), nullable=False, default="draft", server_default="draft")  # draft|active|paused
    # Scope: one post / reel / video of the owner, or NULL+NULL = all of the
    # owner's posts, reels and videos.
    content_type = Column(String(10), nullable=True)
    content_id = Column(Integer, nullable=True, index=True)
    # Step 1 — Reply
    reply_enabled = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    reply_message = Column(String(140), nullable=True)
    # Step 2 — Keyword (keywords in their own table), opening DM + reaction button
    dm_message = Column(Text, nullable=True)
    reaction_label = Column(String(24), nullable=True)
    # Step 3 — Hook (CTA buttons in their own table)
    hook_message = Column(Text, nullable=True)
    # Only DM each commenter once per automation.
    once_per_user = Column(Boolean, nullable=False, default=True, server_default=expression.true())
    activated_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", foreign_keys=[user_id])
    keywords = relationship(
        "CommentDMAutomationKeyword", cascade="all, delete-orphan",
        order_by="CommentDMAutomationKeyword.id", back_populates="automation",
    )
    buttons = relationship(
        "CommentDMAutomationButton", cascade="all, delete-orphan",
        order_by="CommentDMAutomationButton.position", back_populates="automation",
    )


class CommentDMAutomationKeyword(Base):
    __tablename__ = "comment_dm_automation_keywords"
    __table_args__ = (UniqueConstraint("automation_id", "keyword", name="uq_cdm_keyword"),)

    id = Column(Integer, primary_key=True, index=True)
    automation_id = Column(Integer, ForeignKey("comment_dm_automations.id", ondelete="CASCADE"), nullable=False, index=True)
    keyword = Column(String(50), nullable=False)  # stored upper-case
    automation = relationship("CommentDMAutomation", back_populates="keywords")


class CommentDMAutomationButton(Base):
    __tablename__ = "comment_dm_automation_buttons"

    id = Column(Integer, primary_key=True, index=True)
    automation_id = Column(Integer, ForeignKey("comment_dm_automations.id", ondelete="CASCADE"), nullable=False, index=True)
    label = Column(String(24), nullable=False)
    url = Column(String(1000), nullable=False)
    position = Column(Integer, nullable=False, default=0)
    automation = relationship("CommentDMAutomation", back_populates="buttons")


class CommentDMAutomationExecution(Base):
    """Execution log, one row per (automation, comment). `event_key` is
    unique, so the same comment can never be processed twice (retries,
    double submits, concurrent workers)."""
    __tablename__ = "comment_dm_automation_executions"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_cdm_execution_event"),
        Index("ix_cdm_exec_automation_created", "automation_id", "created_at"),
        Index("ix_cdm_exec_automation_commenter", "automation_id", "commenter_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    automation_id = Column(Integer, ForeignKey("comment_dm_automations.id", ondelete="CASCADE"), nullable=False, index=True)
    event_key = Column(String(100), nullable=False)
    is_test = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    commenter_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    content_type = Column(String(10), nullable=True)
    content_id = Column(Integer, nullable=True)
    comment_id = Column(Integer, nullable=True)
    comment_text = Column(String(2200), nullable=True)
    matched_keyword = Column(String(50), nullable=True)
    # processing | completed | skipped | failed | dry_run
    status = Column(String(20), nullable=False, default="processing", server_default="processing")
    skip_reason = Column(String(100), nullable=True)
    error = Column(String(500), nullable=True)
    reply_comment_id = Column(Integer, nullable=True)
    conversation_id = Column(Integer, nullable=True)
    dm_message_id = Column(Integer, nullable=True)
    hook_message_id = Column(Integer, nullable=True)
    reaction_tapped_at = Column(DateTime(timezone=True), nullable=True)
    hook_sent_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class UploadSession(Base):
    """One background upload (POST /api/uploads): its files go straight from
    the app to private object storage, then a MediaProcessingJob publishes
    them. `client_upload_id` is the app's own id, so a repeated create call
    returns this row instead of starting a second upload."""

    __tablename__ = "upload_sessions"
    __table_args__ = (
        UniqueConstraint("user_id", "client_upload_id", name="uq_upload_session_client"),
        Index("ix_upload_sessions_user_status", "user_id", "status"),
        Index("ix_upload_sessions_status_expires", "status", "expires_at"),
        Index("ix_upload_sessions_content", "content_type", "content_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    upload_uid = Column(String(36), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    client_upload_id = Column(String(100), nullable=False)
    content_type = Column(String(10), nullable=False)  # post | reel | video | story
    # CREATED UPLOADING UPLOADED PROCESSING READY FAILED REJECTED CANCELLED EXPIRED
    status = Column(String(20), nullable=False, default="CREATED", server_default="CREATED")
    # while PROCESSING: validating | compressing | moderating | publishing | rendering | retrying
    step = Column(String(20), nullable=True)
    # the create endpoint's own form fields (caption, title, editor_state, ...)
    content_metadata = Column(JSON, nullable=True)
    # the published post / reel / video / story (numeric, internal only)
    content_id = Column(Integer, nullable=True)
    error_code = Column(String(40), nullable=True)
    error_message = Column(String(500), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)     # an unfinished upload ends here
    finished_at = Column(DateTime(timezone=True), nullable=True)
    raw_deleted_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    files = relationship("UploadSessionFile", back_populates="session", order_by="UploadSessionFile.id",
                         cascade="all, delete-orphan")


class UploadSessionFile(Base):
    """One file of an UploadSession: a carousel item, a video, or a cover."""

    __tablename__ = "upload_files"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("upload_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    file_uid = Column(String(36), nullable=False, unique=True, index=True)
    role = Column(String(10), nullable=False, default="media")  # media | cover
    position = Column(Integer, nullable=False, default=0)
    file_name = Column(String(255), nullable=False)
    mime_type = Column(String(100), nullable=False)
    size_bytes = Column(BigInteger, nullable=False)
    part_size = Column(Integer, nullable=False)
    storage_key = Column(String(300), nullable=False)
    multipart_id = Column(String(500), nullable=True)
    uploaded_bytes = Column(BigInteger, nullable=False, default=0, server_default="0")
    is_complete = Column(Boolean, nullable=False, default=False, server_default="0")

    session = relationship("UploadSession", back_populates="files")


class MediaProcessingJob(Base):
    """Durable media-processing queue (FFmpeg probe, thumbnail, quality
    renditions) so upload requests can return as soon as the original file
    is stored. Workers claim rows with an atomic UPDATE, so any number of
    API processes / `python -m app.media_worker` instances can share it.

    `upload_id` is the public id returned with HTTP 202 and polled at
    GET /api/media/jobs/{upload_id}."""

    __tablename__ = "media_processing_jobs"
    __table_args__ = (
        Index("ix_media_jobs_status_next", "status", "next_attempt_at"),
        Index("ix_media_jobs_target", "target_type", "target_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    upload_id = Column(String(36), nullable=False, unique=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    target_type = Column(String(10), nullable=False)  # reel | video
    target_id = Column(Integer, nullable=False)
    # reel_create | video_create | lifecycle_upload | render (editor
    # settings + audio applied with FFmpeg; source_url = the original upload)
    kind = Column(String(30), nullable=False)
    # queued | processing | completed | failed
    status = Column(String(20), nullable=False, default="queued", server_default="queued")
    progress = Column(Integer, nullable=False, default=0, server_default="0")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    max_attempts = Column(Integer, nullable=False, default=3, server_default="3")
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    locked_at = Column(DateTime(timezone=True), nullable=True)
    locked_by = Column(String(64), nullable=True)
    source_url = Column(String(500), nullable=False)
    # Thumbnail the client uploaded (never regenerated / deleted by cleanup).
    custom_thumbnail_url = Column(String(500), nullable=True)
    error = Column(String(500), nullable=True)
    result = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)


# ---------------------------------------------------------------------------
# Chat attachments: polls and GIF favourites (POST /api/chat/conversations/
# {id}/attachments/..., /api/chat/messages/{id}/poll, /api/chat/gifs/...).
# Story polls (story_polls) are tied to stories, so chat polls get their own
# tables; the poll is anchored to its chat message (one poll per message).
# ---------------------------------------------------------------------------
class ChatPoll(Base):
    __tablename__ = "chat_polls"

    id = Column(Integer, primary_key=True, index=True)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    creator_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    question = Column(String(300), nullable=False)
    allow_multiple_answers = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    is_closed = Column(Boolean, nullable=False, default=False, server_default=expression.false())
    closed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    options = relationship(
        "ChatPollOption", back_populates="poll", cascade="all, delete-orphan",
        order_by="ChatPollOption.position, ChatPollOption.id",
    )


class ChatPollOption(Base):
    __tablename__ = "chat_poll_options"

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey("chat_polls.id", ondelete="CASCADE"), nullable=False, index=True)
    text = Column(String(100), nullable=False)
    position = Column(Integer, nullable=False, default=0)

    poll = relationship("ChatPoll", back_populates="options")


class ChatPollVote(Base):
    __tablename__ = "chat_poll_votes"
    __table_args__ = (UniqueConstraint("option_id", "user_id", name="uq_chat_poll_vote_option_user"),)

    id = Column(Integer, primary_key=True, index=True)
    poll_id = Column(Integer, ForeignKey("chat_polls.id", ondelete="CASCADE"), nullable=False, index=True)
    option_id = Column(Integer, ForeignKey("chat_poll_options.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class GifFavorite(Base):
    """A GIPHY / Tenor GIF a user starred in the chat GIF picker. The GIF
    itself stays on the provider; only the resolved URLs are kept."""
    __tablename__ = "gif_favorites"
    __table_args__ = (UniqueConstraint("user_id", "provider", "gif_id", name="uq_gif_favorite_user_gif"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(10), nullable=False)
    gif_id = Column(String(100), nullable=False)
    url = Column(String(1000), nullable=False)
    preview_url = Column(String(1000), nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    title = Column(String(200), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

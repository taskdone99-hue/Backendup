"""Idempotent, additive schema sync run at startup (after create_all).

`Base.metadata.create_all()` creates missing *tables* but never alters an
existing one. Every time a column was added to an existing model, the
project shipped a one-off `python -m app.add_*` script that had to be run
by hand on each environment. When that step is skipped, the ORM selects /
inserts a column the database does not have and the endpoint fails with
HTTP 500 — which is exactly what happened to
POST /api/videos/uid/{video_uid}/comments/media: `VideoComment.media_url`
and `.media_type` were added in the model plus a manual script
(app/add_video_comment_media_columns.py), but the existing staging
`video_comments` table never got the columns.

This module closes that gap for the columns this code depends on. It only
ever ADDs nullable columns / widens an ENUM / drops a NOT NULL, never drops or rewrites data,
and is safe to run on every boot (each step checks the live schema first).
It can also be run by hand:

    python -m app.schema_sync
"""
from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

logger = logging.getLogger("schema_sync")

# table -> [(column, DDL type)]
_REQUIRED_COLUMNS: dict[str, list[tuple[str, str]]] = {
    # Post / reel comment edits (PATCH /api/comments/{comment_id}).
    "comments": [
        ("edited_at", "DATETIME NULL"),
    ],
    # Notification settings: Stories toggle.
    "notification_preferences": [
        ("stories_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("posts_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("shares_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("groups_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("polls_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("remixes_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
        ("engagement_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
    ],
    # Exact event, deep-link ids, duplicate protection and grouping.
    "notifications": [
        ("event", "VARCHAR(40) NULL"),
        ("data", "JSON NULL"),
        ("dedupe_key", "VARCHAR(120) NULL"),
        ("actor_count", "INTEGER NOT NULL DEFAULT 1"),
        ("actor_ids", "JSON NULL"),
    ],
    # Chat settings: Shot Replay Allowance (shared per chat).
    "conversation_disappearing_settings": [
        ("shot_replay_allowance", "INTEGER NULL"),
        # Disappearing Messages: last message id before the chat (re)entered
        # disappearing mode; .../leave only clears messages after it.
        ("disappearing_since_message_id", "INTEGER NULL"),
    ],
    # Per-user chat preferences: wallpaper, media visibility, chat lock,
    # encryption verification.
    "conversation_theme_preferences": [
        ("wallpaper_preset", "VARCHAR(40) NULL"),
        ("wallpaper_url", "VARCHAR(500) NULL"),
        ("media_visibility", "VARCHAR(10) NULL"),
        ("is_locked", "BOOLEAN NULL"),
        ("lock_updated_at", "DATETIME NULL"),
        ("verified_safety_number", "VARCHAR(80) NULL"),
        ("verified_at", "DATETIME NULL"),
        ("tint", "VARCHAR(20) NULL"),
        ("wallpaper_type", "VARCHAR(10) NULL"),
        ("font_style", "VARCHAR(20) NULL"),
        ("font_size", "VARCHAR(10) NULL"),
        ("lock_hide_from_list", "BOOLEAN NULL"),
        ("lock_hide_notification_content", "BOOLEAN NULL"),
        ("shot_replay_alerts", "BOOLEAN NULL"),
    ],
    # Mute notifications + Notifications screens.
    "conversation_mutes": [
        ("mute_duration", "VARCHAR(10) NULL"),
        ("muted_until", "DATETIME NULL"),
        ("mute_shot_sounds", "BOOLEAN NULL"),
        ("show_notifications", "BOOLEAN NULL"),
        ("show_on_lock_screen", "BOOLEAN NULL"),
        ("preview_mode", "VARCHAR(20) NULL"),
        ("notification_sound", "VARCHAR(30) NULL"),
        ("vibrate", "BOOLEAN NULL"),
    ],
    # Remix camera metadata (Audio & Remixes hub / Remix Camera screens).
    # NULL on every reel that isn't a remix.
    "reels": [
        ("remix_layout", "VARCHAR(20) NULL"),
        ("remix_speed", "FLOAT NULL"),
        ("remix_filter", "VARCHAR(20) NULL"),
        ("audio_start_seconds", "FLOAT NULL"),
        # Remix screen `seconds` / `max_duration_seconds`.
        ("remix_seconds", "FLOAT NULL"),
        ("remix_max_duration_seconds", "INTEGER NULL"),
    ],
    # Share Reel screen on drafts: hashtags, tagged people, location, schedule.
    "reel_drafts": [
        ("hashtags", "JSON NULL"),
        ("tag_user_ids", "JSON NULL"),
        ("location_name", "VARCHAR(150) NULL"),
        ("location_id", "INTEGER NULL"),
        ("scheduled_at", "DATETIME NULL"),
        # Selected sound kept with the draft (rendered on publish).
        ("audio_id", "INTEGER NULL"),
        ("audio_start_seconds", "FLOAT NULL"),
    ],
    # Long-video scheduled publishing (PUT /api/videos/uid/{video_uid}/schedule).
    "videos": [
        ("scheduled_at", "DATETIME NULL"),
    ],
    "video_comments": [
        ("media_url", "VARCHAR(1000) NULL"),
        ("media_type", "VARCHAR(20) NULL"),
        # Replies (POST /api/videos/uid/{video_uid}/comments/{comment_id}/reply).
        ("parent_id", "INTEGER NULL"),
        # Edits (PATCH /api/videos/uid/{video_uid}/comments/{comment_id}).
        ("edited_at", "DATETIME NULL"),
    ],
    "messages": [
        ("shared_video_id", "INTEGER NULL"),
        # Chat attachments (location, contact, document, poll, gif, gallery).
        ("attachment", "JSON NULL"),
    ],
    # Audio sources: library / original (FFmpeg-extracted) / voice recording.
    "audio_tracks": [
        ("source_type", "VARCHAR(20) NULL"),
        ("source_video_id", "INTEGER NULL"),
    ],
    # Long video remix: which audio source the remixer picked.
    "video_audio_remixes": [
        ("audio_source", "VARCHAR(20) NULL"),
        ("audio_start_seconds", "FLOAT NULL"),
    ],
    "chat_message_options": [
        ("url", "VARCHAR(1000) NULL"),
    ],
    # Group profile + creator (GET/PATCH /api/chat/conversations/{id}).
    "conversations": [
        ("description", "VARCHAR(500) NULL"),
        ("avatar_url", "VARCHAR(500) NULL"),
        ("created_by_id", "INTEGER NULL"),
    ],
    # Group admin/member role. NULL = member (all pre-existing rows).
    "conversation_participants": [
        ("role", "VARCHAR(20) NULL"),
        # 1:1 delete-for-me (row kept; history before this id hidden)
        ("deleted_at", "DATETIME NULL"),
        ("cleared_before_message_id", "INTEGER NULL"),
        # group delete-for-me (still a member, only hidden from the list)
        ("list_hidden_until_message_id", "INTEGER NULL"),
        ("media_cleared_before_message_id", "INTEGER NULL"),
        # Disappearing Messages: this participant's own ON/OFF preference
        # (NULL = ON). Chat mode = AND of all participants' preferences.
        ("disappearing_enabled", "BOOLEAN NULL"),
    ],
    # Step-by-step signup (app/services/signup_service.py).
    "pending_signups": [
        ("full_name", "VARCHAR(100) NULL"),
        ("bio", "VARCHAR(150) NULL"),
        ("avatar_url", "VARCHAR(500) NULL"),
        ("session_expires_at", "DATETIME NULL"),
        ("session_token_hash", "VARCHAR(255) NULL"),
    ],
    # Chat presence "last seen" (privacy-gated on read).
    "users": [
        ("last_seen_at", "DATETIME NULL"),
    ],
    # Public post identifier for the /api/posts/uid/... endpoints.
    # Backfilled below; unique index added via _REQUIRED_UNIQUE_INDEXES.
    "posts": [
        ("post_uid", "VARCHAR(36) NULL"),
    ],
}

_REQUIRED_INDEXES: list[tuple[str, str, str]] = [
    ("messages", "ix_messages_shared_video_id", "shared_video_id"),
    ("videos", "ix_videos_scheduled_at", "scheduled_at"),
    ("audio_tracks", "ix_audio_tracks_source_video_id", "source_video_id"),
    ("video_comments", "ix_video_comments_parent_id", "parent_id"),
]

# Same name SQLAlchemy gives `Column(unique=True, index=True)` on create_all,
# so fresh and migrated databases end up with an identical index.
_REQUIRED_UNIQUE_INDEXES: list[tuple[str, str, str]] = [
    ("posts", "ix_posts_post_uid", "post_uid"),
    ("notifications", "uq_notifications_user_dedupe", "user_id, dedupe_key"),
    ("pending_signups", "ix_pending_signups_session_token_hash", "session_token_hash"),
]

# NOT NULL columns that became optional (MySQL only).
_NOW_NULLABLE: list[tuple[str, str, str]] = [
    # A step-by-step signup starts with only the phone number / email.
    ("pending_signups", "username", "VARCHAR(30)"),
    ("pending_signups", "hashed_password", "VARCHAR(255)"),
    ("pending_signups", "date_of_birth", "DATE"),
]

# Run once, right after the column was added to an existing table.
_AFTER_ADDING: dict[tuple[str, str], str] = {
    # Group chats used to follow the Messages toggle: whoever had it off
    # must not start getting group notifications.
    ("notification_preferences", "groups_enabled"):
        "UPDATE notification_preferences SET groups_enabled = 0 WHERE messages_enabled = 0",
}

# MySQL native ENUM columns whose value set grew in models.py.
_REQUIRED_ENUMS: dict[tuple[str, str], tuple[list[str], bool]] = {
    ("shares", "content_type"): (["post", "reel", "video"], False),
    # Long videos in saved collections (a collection row points at saved_items).
    ("saved_items", "target_type"): (["post", "reel", "audio", "series", "video"], False),
    # Report screen: "Pretending to be someone else".
    ("reports", "reason"): ([
        "spam", "nudity_or_sexual_content", "hate_speech_or_symbols", "harassment_or_bullying",
        "violence_or_dangerous_content", "false_information", "intellectual_property", "self_injury",
        "impersonation", "other",
    ], False),
    ("users", "gender"): (["male", "female", "non_binary", "prefer_not_to_say", "other"], True),
    ("pending_signups", "gender"): (["male", "female", "non_binary", "prefer_not_to_say", "other"], True),
}


def sync_schema(engine: Engine) -> list[str]:
    """Apply any missing additive changes. Returns the DDL statements run."""
    applied: list[str] = []
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
    except Exception as exc:  # DB unreachable at import time — don't block boot
        logger.warning("schema_sync skipped: %s", exc)
        return applied

    def run(ddl: str) -> None:
        try:
            with engine.begin() as conn:
                conn.execute(text(ddl))
            applied.append(ddl)
            logger.info("schema_sync applied: %s", ddl)
        except Exception as exc:  # concurrent worker already applied it, etc.
            msg = str(exc).lower()
            if "duplicate" in msg or "already exists" in msg:
                return
            logger.error("schema_sync failed for %r: %s", ddl, exc)
            raise

    for table, columns in _REQUIRED_COLUMNS.items():
        if table not in tables:
            continue  # create_all() will have created it with every column
        existing = {c["name"] for c in inspector.get_columns(table)}
        for name, ddl_type in columns:
            if name not in existing:
                run(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}")
                if (table, name) in _AFTER_ADDING:
                    run(_AFTER_ADDING[table, name])

    inspector = inspect(engine)  # refresh after ALTERs
    for table, index_name, column in _REQUIRED_INDEXES:
        if table not in tables:
            continue
        names = {ix["name"] for ix in inspector.get_indexes(table)}
        if index_name not in names:
            run(f"CREATE INDEX {index_name} ON {table} ({column})")

    # Backfill BEFORE the unique index so pre-existing NULL rows are filled
    # with distinct UUIDs first (NULLs are allowed in a UNIQUE index on both
    # MySQL and SQLite, but filling first keeps the order obvious).
    if "posts" in tables:
        applied.extend(_backfill_post_uids(engine))
    if {"conversation_participants", "conversation_disappearing_settings"} <= tables:
        applied.extend(_backfill_disappearing_preferences(engine))
    for table, index_name, column in _REQUIRED_UNIQUE_INDEXES:
        if table not in tables:
            continue
        names = {ix["name"] for ix in inspector.get_indexes(table)}
        if index_name not in names:
            run(f"CREATE UNIQUE INDEX {index_name} ON {table} ({column})")

    if engine.dialect.name == "mysql":
        for (table, column), (values, nullable) in _REQUIRED_ENUMS.items():
            if table not in tables:
                continue
            col = next((c for c in inspector.get_columns(table) if c["name"] == column), None)
            if col is None:
                continue
            current = list(getattr(col["type"], "enums", []) or [])
            if current and not set(values) <= set(current):
                # Keep the existing order and only append: MySQL then changes
                # the definition alone instead of rewriting every row.
                merged = list(dict.fromkeys([*current, *values]))
                enum_sql = ",".join(f"'{v}'" for v in merged)
                null_sql = "NULL" if nullable else "NOT NULL"
                run(f"ALTER TABLE {table} MODIFY COLUMN {column} ENUM({enum_sql}) {null_sql}")

        for table, column, ddl_type in _NOW_NULLABLE:
            if table in tables and any(
                    c["name"] == column and not c["nullable"] for c in inspector.get_columns(table)):
                run(f"ALTER TABLE {table} MODIFY COLUMN {column} {ddl_type} NULL")

    if "reels" in tables:
        applied.extend(_backfill_reel_uids(engine))
    return applied


def _backfill_reel_uids(engine: Engine) -> list[str]:
    """Reels created by POST /api/reels before it assigned a video_uid have
    NULL there, so the /api/reels/uid/... endpoints can't reach them. Give
    each one a fresh UUID (idempotent: only touches NULL rows)."""
    import uuid

    with engine.begin() as conn:
        ids = [r[0] for r in conn.execute(text("SELECT id FROM reels WHERE video_uid IS NULL"))]
        for reel_id in ids:
            conn.execute(text("UPDATE reels SET video_uid = :u WHERE id = :i AND video_uid IS NULL"),
                         {"u": str(uuid.uuid4()), "i": reel_id})
    if ids:
        logger.info("schema_sync: assigned video_uid to %s reel(s)", len(ids))
        return [f"backfilled video_uid for {len(ids)} reel(s)"]
    return []


def _backfill_post_uids(engine: Engine) -> list[str]:
    """Posts created before `posts.post_uid` existed have NULL there, so the
    /api/posts/uid/... endpoints can't reach them. Give each one a fresh
    UUID (idempotent: only touches NULL rows)."""
    import uuid

    with engine.begin() as conn:
        ids = [r[0] for r in conn.execute(text("SELECT id FROM posts WHERE post_uid IS NULL"))]
        for post_id in ids:
            conn.execute(text("UPDATE posts SET post_uid = :u WHERE id = :i AND post_uid IS NULL"),
                         {"u": str(uuid.uuid4()), "i": post_id})
    if ids:
        logger.info("schema_sync: assigned post_uid to %s post(s)", len(ids))
        return [f"backfilled post_uid for {len(ids)} post(s)"]
    return []


def _backfill_disappearing_preferences(engine: Engine) -> list[str]:
    """Before per-user preferences existed, one participant could switch a
    whole chat to 'regular' (stored in conversation_disappearing_settings.
    chat_mode). Record that as the switching participant's preference being
    OFF so the chat stays regular under the new rule (mode = AND of all
    participants' preferences). If the recorded switcher is no longer a
    participant, every participant without a preference is set OFF.
    Idempotent: only participants with no preference (NULL) are touched."""
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT conversation_id, updated_by FROM conversation_disappearing_settings "
            "WHERE chat_mode = 'regular'"
        )).all()
        changed = 0
        for conversation_id, updated_by in rows:
            prefs = conn.execute(text(
                "SELECT user_id, disappearing_enabled FROM conversation_participants "
                "WHERE conversation_id = :c"), {"c": conversation_id}).all()
            if any(enabled is not None and not enabled for _, enabled in prefs):
                continue  # someone is already OFF -> already regular under the new rule
            member_ids = {uid for uid, _ in prefs}
            if updated_by in member_ids:
                result = conn.execute(text(
                    "UPDATE conversation_participants SET disappearing_enabled = :f "
                    "WHERE conversation_id = :c AND user_id = :u AND disappearing_enabled IS NULL"),
                    {"f": False, "c": conversation_id, "u": updated_by})
            else:
                result = conn.execute(text(
                    "UPDATE conversation_participants SET disappearing_enabled = :f "
                    "WHERE conversation_id = :c AND disappearing_enabled IS NULL"),
                    {"f": False, "c": conversation_id})
            changed += result.rowcount or 0
    if changed:
        logger.info("schema_sync: kept %s regular chat preference(s)", changed)
        return [f"backfilled disappearing_enabled=false for {changed} participant(s) of regular chats"]
    return []


if __name__ == "__main__":
    from app.database import engine as _engine

    logging.basicConfig(level=logging.INFO)
    done = sync_schema(_engine)
    print("schema_sync: " + ("; ".join(done) if done else "schema already up to date"))
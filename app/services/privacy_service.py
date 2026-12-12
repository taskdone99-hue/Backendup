"""
Privacy: block, restrict, and mute — the DB-facing helpers shared by
privacy_routes.py and the read/write paths elsewhere in the app that need
to respect them (content_routes, story_routes, comment_routes, chat_routes).

These three are deliberately different shapes, matching real Instagram:
  - block:   symmetric effect, silent to nobody (both sides know — the
             blocked user just can't find/interact with the blocker).
  - restrict: one-directional and silent (the restricted user is never
             told). Narrow effect: their comments become restricter-only
             visible, their DMs become message requests.
  - mute:    one-directional, silent, and *only* affects the muter's own
             follows-scoped feeds (Home feed, Home reels, story tray) —
             explore/hashtag/search results are unaffected, same as
             Instagram.
"""

from sqlalchemy.orm import Session

from app import models


# ---- block ----

def is_blocked(db: Session, user_a_id: int, user_b_id: int) -> bool:
    """True if either has blocked the other."""
    return (
        db.query(models.UserBlock)
        .filter(
            models.UserBlock.blocker_id.in_([user_a_id, user_b_id]),
            models.UserBlock.blocked_id.in_([user_a_id, user_b_id]),
        )
        .first()
        is not None
    )


def blocked_user_ids(db: Session, user_id: int) -> list[int]:
    """Everyone `user_id` has blocked OR who has blocked `user_id` —
    the full exclusion set for "don't show me this person / don't show
    them me", used by content_routes._visible_authors_clause."""
    blocked_by_me = {
        row[0]
        for row in db.query(models.UserBlock.blocked_id)
        .filter(models.UserBlock.blocker_id == user_id)
        .all()
    }
    blocked_me = {
        row[0]
        for row in db.query(models.UserBlock.blocker_id)
        .filter(models.UserBlock.blocked_id == user_id)
        .all()
    }
    return list(blocked_by_me | blocked_me)


# ---- restrict ----

def is_restricted(db: Session, restricter_id: int, restricted_id: int) -> bool:
    """True if `restricter_id` has specifically restricted `restricted_id`
    (one-directional — restricted_id restricting restricter_id back, if
    they even know to, doesn't count here)."""
    return (
        db.query(models.UserRestrict)
        .filter(
            models.UserRestrict.restricter_id == restricter_id,
            models.UserRestrict.restricted_id == restricted_id,
        )
        .first()
        is not None
    )


def restricted_by_ids(db: Session, restricted_id: int) -> list[int]:
    """Everyone who has restricted `restricted_id` — used to decide whether
    a given viewer should see a restricted user's comment on THAT viewer's
    own post (see comment_routes.get_comments)."""
    return [
        row[0]
        for row in db.query(models.UserRestrict.restricter_id)
        .filter(models.UserRestrict.restricted_id == restricted_id)
        .all()
    ]


def restricted_user_ids(db: Session, restricter_id: int) -> list[int]:
    """Everyone `restricter_id` has restricted — used to hide their
    comments from other viewers of restricter_id's own posts/reels (see
    comment_routes.get_comments / get_reel_comments)."""
    return [
        row[0]
        for row in db.query(models.UserRestrict.restricted_id)
        .filter(models.UserRestrict.restricter_id == restricter_id)
        .all()
    ]


# ---- mute ----

def muted_user_ids(db: Session, muter_id: int, *, for_stories: bool = False) -> list[int]:
    """Who `muter_id` has muted, for posts (default) or stories."""
    column = models.UserMute.mute_stories if for_stories else models.UserMute.mute_posts
    return [
        row[0]
        for row in db.query(models.UserMute.muted_id)
        .filter(models.UserMute.muter_id == muter_id, column.is_(True))
        .all()
    ]


def get_mute(db: Session, muter_id: int, muted_id: int) -> models.UserMute | None:
    return (
        db.query(models.UserMute)
        .filter(models.UserMute.muter_id == muter_id, models.UserMute.muted_id == muted_id)
        .first()
    )


# ---- conversation mute ----

def mute_active_clause():
    """SQL: a mute row whose duration hasn't run out (muted_until NULL =
    until turned back on)."""
    from datetime import datetime, timezone
    from sqlalchemy import or_
    return or_(models.ConversationMute.muted_until.is_(None),
               models.ConversationMute.muted_until > datetime.now(timezone.utc))


def is_conversation_muted(db: Session, user_id: int, conversation_id: int) -> bool:
    """Return whether this user has message notifications muted for a thread
    (a timed mute counts only until it runs out)."""
    return (
        db.query(models.ConversationMute)
        .filter(
            models.ConversationMute.user_id == user_id,
            models.ConversationMute.conversation_id == conversation_id,
            models.ConversationMute.mute_messages.is_(True),
            mute_active_clause(),
        )
        .first()
        is not None
    )


# ---- close friends ----

def is_close_friend(db: Session, owner_id: int, friend_id: int) -> bool:
    """True if `owner_id` has added `friend_id` to their Close Friends list
    — used to gate visibility of a close_friends-only story (see
    story_routes._viewer_can_see_story)."""
    return (
        db.query(models.CloseFriend)
        .filter(models.CloseFriend.owner_id == owner_id, models.CloseFriend.friend_id == friend_id)
        .first()
        is not None
    )


def hidden_words_pattern(words: list[str]) -> str | None:
    """One case-insensitive regex for all of the owner's Hidden Words.

    - case-insensitive: ``(?i)`` works the same in MySQL 8 (ICU), SQLite
      (Python ``re`` via SQLAlchemy) and PostgreSQL;
    - whole words / phrases: "ass" must not hide "class"; a word edge is only
      enforced on a side that is itself a word character, so "#ad" still
      matches "nice #ad";
    - phrases: any run of whitespace between the words matches, so
      "spoiler alert" hides "SPOILER   alert!".
    """
    import re

    parts = []
    for word in words:
        tokens = word.split()
        if not tokens:
            continue
        body = r"\s+".join(re.escape(t) for t in tokens)
        if re.match(r"\w", tokens[0]):
            body = r"(?<!\w)" + body
        if re.search(r"\w$", tokens[-1]):
            body = body + r"(?!\w)"
        parts.append(body)
    if not parts:
        return None
    return "(?i)(?:" + "|".join(parts) + ")"


def hidden_words_clause(
    db: Session,
    owner_id: int,
    viewer_id: int | None,
    content_col,
    author_col,
):
    """Hidden Words: while the owner's filter is on, comments by OTHER
    accounts that contain one of the owner's hidden words are hidden from
    everyone except the comment's author. The owner's own comments are never
    filtered. Returns a SQL condition, or None when nothing is hidden."""
    from sqlalchemy import func, not_, or_

    settings = db.query(models.UserCommentSettings).filter_by(user_id=owner_id).first()
    if settings is None or not settings.manual_filter_enabled:
        return None

    words = [
        w.word.strip()
        for w in db.query(models.UserHiddenWord).filter_by(user_id=owner_id).all()
        if w.word and w.word.strip()
    ]
    pattern = hidden_words_pattern(words)
    if pattern is None:
        return None

    has_hidden_word = func.coalesce(content_col, "").regexp_match(pattern)
    keep = [not_(has_hidden_word), author_col == owner_id]
    if viewer_id is not None:
        keep.append(author_col == viewer_id)
    return or_(*keep)


def filter_visible_comments(
    db: Session,
    query,
    owner_id: int,
    viewer_id: int | None,
    content_col,
    author_col,
):
    """Every comment list AND every comment count goes through this, so the
    `total`, the pages and the `comments_count` / `replies_count` a viewer
    sees always agree. Applies Hidden Words, then Restrict (restricted
    commenters are visible only to the owner and to themselves)."""
    from sqlalchemy import or_

    hidden = hidden_words_clause(db, owner_id, viewer_id, content_col, author_col)
    if hidden is not None:
        query = query.filter(hidden)
    if viewer_id == owner_id:
        return query
    restricted_ids = restricted_user_ids(db, owner_id)
    if not restricted_ids:
        return query
    return query.filter(or_(author_col.notin_(restricted_ids), author_col == viewer_id))


def can_mention(db: Session, author_id: int, target: models.User) -> bool:
    """Check whether the target allows this user to mention them."""

    if target.id == author_id:
        return False

    if is_blocked(db, author_id, target.id):
        return False

    row = (
        db.query(models.UserMentionSettings)
        .filter_by(user_id=target.id)
        .first()
    )

    audience = row.allow_mentions_from if row else "everyone"

    if audience == "no_one":
        return False

    if audience == "people_you_follow":
        return (
            db.query(models.Follow)
            .filter_by(
                follower_id=target.id,
                following_id=author_id,
            )
            .first()
            is not None
        )

    return True
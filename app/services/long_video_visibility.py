"""Who may see a long video (models.Video) in lists and single-video reads.

A video is visible to someone other than its owner only when it is public AND
published. Upload-lifecycle drafts (POST /api/videos/initiate ... before
POST /api/videos/{uid}/publish) have upload_status PENDING / UPLOADING /
PROCESSING / READY / FAILED and must stay private to the owner. Rows created
before upload_status existed default to "PUBLISHED", so they are unaffected.
The owner always sees their own videos, drafts included.

Scheduled publishing: a published video whose `scheduled_at` (naive UTC) is
still in the future stays private to its owner and goes live by itself the
moment that time passes (checked on every read, so no worker is needed and
it survives restarts). Same approach as reels (video_settings_service).
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import and_, or_

from app import models

PUBLISHED = "PUBLISHED"


def _now_naive_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def is_schedule_pending(video: models.Video, now: datetime | None = None) -> bool:
    """True while the video waits for its scheduled publish time."""
    scheduled_at = getattr(video, "scheduled_at", None)
    if scheduled_at is None:
        return False
    return _as_naive_utc(scheduled_at) > (now or _now_naive_utc())


def visible_videos_clause(viewer_id: int | None):
    """SQL filter for list endpoints."""
    public_and_published = and_(
        models.Video.visibility == "public",
        models.Video.upload_status == PUBLISHED,
        or_(models.Video.scheduled_at.is_(None), models.Video.scheduled_at <= _now_naive_utc()),
    )
    if viewer_id is None:
        return public_and_published
    return or_(public_and_published, models.Video.user_id == viewer_id)


def can_view_video(video: models.Video | None, viewer_id: int | None) -> bool:
    """Python twin of visible_videos_clause for single-video endpoints."""
    if video is None:
        return False
    if viewer_id is not None and video.user_id == viewer_id:
        return True
    return (
        video.visibility == "public"
        and (video.upload_status or PUBLISHED).upper() == PUBLISHED
        and not is_schedule_pending(video)
    )

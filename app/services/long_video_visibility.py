"""Who may see a long video (models.Video) in lists and single-video reads.

A video is visible to someone other than its owner only when it is public AND
published. Upload-lifecycle drafts (POST /api/videos/initiate ... before
POST /api/videos/{uid}/publish) have upload_status PENDING / UPLOADING /
PROCESSING / READY / FAILED and must stay private to the owner. Rows created
before upload_status existed default to "PUBLISHED", so they are unaffected.
The owner always sees their own videos, drafts included.
"""
from __future__ import annotations

from sqlalchemy import and_, or_

from app import models

PUBLISHED = "PUBLISHED"


def visible_videos_clause(viewer_id: int | None):
    """SQL filter for list endpoints."""
    public_and_published = and_(
        models.Video.visibility == "public",
        models.Video.upload_status == PUBLISHED,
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
    return video.visibility == "public" and (video.upload_status or PUBLISHED).upper() == PUBLISHED

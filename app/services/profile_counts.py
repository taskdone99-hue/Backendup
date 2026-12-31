"""The numbers on a profile. Every endpoint that shows them uses this module,
so the same account has the same post count wherever, and by whomever, it is read.

posts_count = the account's posts + its published reels that are open to
everyone. It doesn't depend on the viewer, so it leaves out everything that
not everybody may open: private, members-only, followers-only and
close-friends reels, reels waiting for their schedule, and uploads that are
unfinished or failed. Drafts are in a table of their own and deleted content
has no row. Long videos have their own section and aren't posts.

reels_count = the published reels of this account that the viewer can open.
"""
from typing import NamedTuple

from sqlalchemy.orm import Session

from app import models
from app.services.video_settings_service import visible_reels_clause


class ProfileCounts(NamedTuple):
    posts: int
    reels: int
    followers: int
    following: int


def _reels(db: Session, user_id: int, viewer_id: int | None) -> int:
    # No joins: visible_reels_clause uses subqueries, so a reel counts once
    # however many collaborators, tags or followers it has.
    return db.query(models.Reel).filter(
        models.Reel.user_id == user_id,
        models.Reel.upload_status == "PUBLISHED",
        models.Reel.video_url.isnot(None),
        visible_reels_clause(db, viewer_id),
    ).count()


def profile_counts(db: Session, user_id: int, viewer_id: int | None = None) -> ProfileCounts:
    posts = db.query(models.Post).filter(models.Post.user_id == user_id).count()
    open_reels = _reels(db, user_id, None)
    return ProfileCounts(
        posts=posts + open_reels,
        reels=open_reels if viewer_id is None else _reels(db, user_id, viewer_id),
        followers=db.query(models.Follow).filter(models.Follow.following_id == user_id).count(),
        following=db.query(models.Follow).filter(models.Follow.follower_id == user_id).count(),
    )

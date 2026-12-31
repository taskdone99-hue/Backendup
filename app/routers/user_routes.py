from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.auth import get_current_user, get_current_user_optional
from app.services import engagement, notification_events
from app.services.media_service import delete_media_file, save_upload_file
from app.services.notification_service import notify_user
from app.services.privacy_service import is_blocked
from app.routers.content_routes import _to_post_detail
from app.services.video_settings_service import visible_reels_clause

router = APIRouter(tags=["users"])


# ---- internal helpers ----


def _get_user_or_404(db: Session, user_id: int) -> models.User:
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


def _is_following(db: Session, follower_id: int, following_id: int) -> bool:
    return (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == follower_id,
            models.Follow.following_id == following_id,
        )
        .first()
        is not None
    )


def _require_content_visible(db: Session, target: models.User, viewer_id: int | None) -> None:
    """
    Enforces account privacy for a target user's posts/reels/followers/
    following lists. Public accounts (is_private=False) are visible to
    everyone, including anonymous viewers. Private accounts are only
    visible to the owner themselves or to users who already follow them
    (follows are effective immediately in this app — see models.Follow).
    Anyone else, including anonymous viewers, gets a 403. A block in either
    direction hides the lists completely (404).
    """
    if viewer_id is not None and viewer_id != target.id and is_blocked(db, viewer_id, target.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not target.is_private:
        return
    if viewer_id is not None and (
        viewer_id == target.id or _is_following(db, viewer_id, target.id)
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="This account is private",
    )


def _to_summary(db: Session, user: models.User, viewer_id: int | None) -> schemas.UserSummaryOut:
    summary = schemas.UserSummaryOut.model_validate(user)
    if viewer_id is not None and viewer_id != user.id:
        summary.is_following = _is_following(db, viewer_id, user.id)
    return summary


def _content_counts(
    db: Session, user_id: int, viewer_id: int | None = None
) -> tuple[int, int, int, int]:
    """Returns (posts_count, reels_count, followers_count, following_count).
    posts_count is total content — normal posts + reels — matching how a
    profile's post count is usually shown on Instagram (reels count toward
    the grid total too); reels_count stays as just reels, for whatever
    surface shows that separately (e.g. a Reels tab count)."""
    normal_posts_count = db.query(models.Post).filter(models.Post.user_id == user_id).count()
    # Only reels this viewer could actually open — a private, members-only or
    # not-yet-published reel must not show up in someone else's count.
    reels_count = (
        db.query(models.Reel)
        .filter(models.Reel.user_id == user_id, visible_reels_clause(db, viewer_id))
        .count()
    )
    posts_count = normal_posts_count + reels_count
    followers_count = (
        db.query(models.Follow).filter(models.Follow.following_id == user_id).count()
    )
    following_count = (
        db.query(models.Follow).filter(models.Follow.follower_id == user_id).count()
    )
    return posts_count, reels_count, followers_count, following_count


# ==========================================================================
# 2. User Profile
# ==========================================================================

@router.get(
    "/api/users/me/engagement-settings",
    response_model=schemas.UserEngagementSettingsOut,
    summary="Get my global like-count / comments hiding settings",
)
def get_my_engagement_settings(current_user: models.User = Depends(get_current_user)):
    """
    Your **global** engagement switches. Requires authentication.

    They apply to *every* post and reel you own (not a single one), and add to
    any per-reel setting from `PUT /api/videos/{id}/engagement-settings` —
    if either is on, it's hidden. Both default to `false`.
    """
    return schemas.UserEngagementSettingsOut(
        hide_like_count=current_user.hide_like_count, hide_comments=current_user.hide_comments,
        hide_share_count=current_user.hide_share_count,
        hide_save_count=current_user.hide_saved_count,
        hide_saved_count=current_user.hide_saved_count,
    )


@router.put(
    "/api/users/me/engagement-settings",
    response_model=schemas.UserEngagementSettingsOut,
    summary="Hide like counts / comments on all my posts and reels",
    responses={400: {"description": "Neither field sent, or a field is null / not a boolean"}},
)
def update_my_engagement_settings(
    payload: schemas.UserEngagementSettingsUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Send either or both fields; omitted ones keep their value. Takes effect
    immediately on every existing and future post and reel of yours.

    - `hide_like_count: true` — other users see `likes_count: null` (and
      `like_count_hidden: true`) on your posts and reels, get `null` back when
      they like one, and get 403 from `GET /api/posts|reels/{id}/likes`.
    - `hide_comments: true` — other users get 403 from the comment list and
      replies endpoints of your posts and reels (`comments_hidden: true`).
      New comments are still accepted; use the per-reel
      `comments_enabled` switch to stop those.

    You, the owner, always see everything.
    """
    updates = payload.model_dump(exclude_unset=True)
    for field in ("hide_like_count", "hide_comments", "hide_share_count", "hide_saved_count"):
        if field in updates:
            setattr(current_user, field, updates[field])
    if "hide_save_count" in updates:
        current_user.hide_saved_count = updates["hide_save_count"]
    db.commit()
    db.refresh(current_user)
    return schemas.UserEngagementSettingsOut(
        hide_like_count=current_user.hide_like_count, hide_comments=current_user.hide_comments,
        hide_share_count=current_user.hide_share_count,
        hide_save_count=current_user.hide_saved_count,
        hide_saved_count=current_user.hide_saved_count,
    )


@router.get("/api/users/blocked", response_model=schemas.PaginatedUsersResponse)
def get_my_blocked_users(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """List accounts blocked by the authenticated user."""
    query = (
        db.query(models.User)
        .join(models.UserBlock, models.UserBlock.blocked_id == models.User.id)
        .filter(models.UserBlock.blocker_id == current_user.id)
    )
    total = query.count()
    users = query.order_by(models.UserBlock.created_at.desc()).offset(offset).limit(limit).all()
    return schemas.PaginatedUsersResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[schemas.UserSummaryOut.model_validate(user) for user in users],
    )


@router.get("/api/users/me/interactions")
def get_my_interactions(
    content_type: str | None = Query(None, pattern="^(post|reel|video)$"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """List interaction events made by the authenticated user on content."""
    query = db.query(models.ContentInteractionEvent).filter(
        models.ContentInteractionEvent.actor_id == current_user.id
    )
    if content_type is not None:
        query = query.filter(models.ContentInteractionEvent.content_type == content_type)
    total = query.count()
    rows = (
        query.order_by(
            models.ContentInteractionEvent.created_at.desc(),
            models.ContentInteractionEvent.id.desc(),
        )
        .offset(offset)
        .limit(limit)
        .all()
    )
    # Reels and long videos are referenced by UID (one query each for the page).
    refs = engagement.public_ids(db, [(r.content_type, r.content_id) for r in rows])
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": row.id,
                "content_type": row.content_type,
                ("content_id" if row.content_type == "post" else "content_uid"):
                    refs[(row.content_type, row.content_id)],
                "event_type": row.event_type,
                "watched_seconds": row.watched_seconds,
                "created_at": row.created_at,
            }
            for row in rows
        ],
    }


@router.get("/api/users/{user_id}", response_model=schemas.UserProfileOut)
def get_user_profile(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    user = _get_user_or_404(db, user_id)
    if current_user is not None and db.query(models.UserBlock.id).filter_by(
            blocker_id=user_id, blocked_id=current_user.id).first() is not None:
        # Only this way round: whoever blocked someone can still open the profile to unblock.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if current_user is not None and current_user.id != user_id:
        # Deduplicate repeated profile refreshes within a 24-hour window.
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        recent = db.query(models.ProfileView).filter(
            models.ProfileView.profile_user_id == user_id,
            models.ProfileView.viewer_user_id == current_user.id,
            models.ProfileView.created_at >= since,
        ).first()
        if recent is None:
            db.add(models.ProfileView(
                profile_user_id=user_id, viewer_user_id=current_user.id
            ))
            db.commit()
    profile = schemas.UserProfileOut.model_validate(user)
    (
        profile.posts_count,
        profile.reels_count,
        profile.followers_count,
        profile.following_count,
    ) = _content_counts(db, user_id, current_user.id if current_user else None)
    if current_user is not None and current_user.id != user_id:
        profile.is_following = _is_following(db, current_user.id, user_id)
        profile.is_followed_by = _is_following(db, user_id, current_user.id)
        profile.request_pending = (
            db.query(models.FollowRequest)
            .filter(
                models.FollowRequest.requester_id == current_user.id,
                models.FollowRequest.target_id == user_id,
            )
            .first()
            is not None
        )
    return profile


@router.get("/api/users/me/profile-views", response_model=schemas.ProfileViewsResponse)
def get_my_profile_views(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Return authenticated viewers of the current user's profile."""
    query = db.query(models.ProfileView).filter(
        models.ProfileView.profile_user_id == current_user.id
    )
    total = query.count()
    rows = query.order_by(models.ProfileView.created_at.desc()).offset(offset).limit(limit).all()
    return schemas.ProfileViewsResponse(
        total=total, limit=limit, offset=offset,
        items=[
            schemas.ProfileViewItemOut(
                viewer=schemas.UserSummaryOut.model_validate(row.viewer_user),
                viewed_at=row.created_at,
            )
            for row in rows
        ],
    )


@router.get(
    "/v1/me/personal-details",
    response_model=schemas.PersonalDetailsOut,
)
def get_my_personal_details(
    current_user: models.User = Depends(get_current_user),
):
    """Return DOB and gender for the authenticated user only."""
    return current_user


@router.patch(
    "/v1/me/personal-details",
    response_model=schemas.PersonalDetailsUpdateOut,
)
def update_my_personal_details(
    payload: schemas.PersonalDetailsPatch,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Update DOB and/or gender for the authenticated user only."""
    updates = payload.model_dump(exclude_unset=True)

    for field, value in updates.items():
        setattr(current_user, field, value)

    db.commit()
    db.refresh(current_user)

    return {
        "message": "Personal details updated successfully",
        "date_of_birth": current_user.date_of_birth,
        "gender": current_user.gender,
    }


@router.put("/api/users/{user_id}", response_model=schemas.UserProfileOut)
def update_user_profile(
    user_id: int,
    payload: schemas.UserProfileUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update your own profile",
        )

    updates = payload.model_dump(exclude_unset=True)

    # Name is mandatory. Creating a profile (an account that has no name
    # yet) must send one; an account that already has a valid name can keep
    # patching other fields without resending it. Blank values are already
    # rejected by schemas.validate_profile_name.
    resulting_name = updates.get("full_name", current_user.full_name)
    if not (resulting_name or "").strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=schemas.PROFILE_NAME_REQUIRED
        )

    if "username" in updates and updates["username"] != current_user.username:
        taken = (
            db.query(models.User)
            .filter(models.User.username == updates["username"], models.User.id != current_user.id)
            .first()
            is not None
        )
        if taken:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Username is already taken"
            )

    for field, value in updates.items():
        setattr(current_user, field, value)

    db.commit()
    db.refresh(current_user)
    return current_user


@router.post("/api/users/{user_id}/avatar", response_model=schemas.AvatarUploadResponse)
def upload_avatar(
    user_id: int,
    file: UploadFile,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update your own avatar",
        )

    old_url = current_user.avatar_url
    url, _kind = save_upload_file(file, "avatars", allow_video=False)

    current_user.avatar_url = url
    db.commit()
    if old_url:
        delete_media_file(old_url)

    return schemas.AvatarUploadResponse(message="Avatar updated", avatar_url=url)


@router.delete("/api/users/{user_id}/avatar", response_model=schemas.MessageResponse)
def delete_avatar(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Removes the avatar, reverting to no profile photo (Instagram's 'Remove Current Photo')."""
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update your own avatar",
        )

    old_url = current_user.avatar_url
    current_user.avatar_url = None
    db.commit()
    if old_url:
        delete_media_file(old_url)

    return schemas.MessageResponse(message="Avatar removed")


@router.get("/api/users/{user_id}/posts", response_model=schemas.PaginatedPostDetailResponse)
def get_user_posts(
    user_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    target = _get_user_or_404(db, user_id)
    viewer_id = current_user.id if current_user else None
    _require_content_visible(db, target, viewer_id)

    query = db.query(models.Post).filter(models.Post.user_id == user_id)
    total = query.count()
    posts = (
        query.order_by(models.Post.created_at.desc()).offset(offset).limit(limit).all()
    )
    items = [_to_post_detail(db, p, viewer_id) for p in posts]
    return schemas.PaginatedPostDetailResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/api/users/{user_id}/reels", response_model=schemas.PaginatedUserReelResponse)
def get_user_reels(
    user_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    target = _get_user_or_404(db, user_id)
    viewer_id = current_user.id if current_user else None
    _require_content_visible(db, target, viewer_id)

    from app.routers.content_routes import _to_reel_detail

    # Own reels plus any reel where this user is a credited collaborator
    # (from an accepted creator-collaboration request or a direct
    # POST /api/videos/:id/collaborators add) — a collab reel should show
    # up on both profiles, same as Instagram.
    collab_reel_ids = db.query(models.ReelCollaborator.reel_id).filter(
        models.ReelCollaborator.user_id == user_id
    )
    query = db.query(models.Reel).filter(
        or_(models.Reel.user_id == user_id, models.Reel.id.in_(collab_reel_ids)),
        visible_reels_clause(db, viewer_id),
        # Same rule as /api/reels/feed: an upload that isn't published yet has
        # no video_url and can't be serialized (it used to 500 the profile).
        models.Reel.upload_status == "PUBLISHED",
        models.Reel.video_url.isnot(None),
    )
    total = query.count()
    reels = (
        query.order_by(models.Reel.created_at.desc()).offset(offset).limit(limit).all()
    )
    items = []
    for r in reels:
        detail = _to_reel_detail(db, r, viewer_id)
        # This list returns the reel's UID as `reel_uid` (same value), not
        # `video_uid`. Built from the detail's own (already validated)
        # values: a dump-and-revalidate round trip fails on nested objects
        # that hide fields when serialized (e.g. audio.created_at).
        fields = {k: getattr(detail, k) for k in type(detail).model_fields}
        items.append(schemas.UserReelOut.model_construct(**fields, reel_uid=detail.video_uid))
    return schemas.PaginatedUserReelResponse(total=total, limit=limit, offset=offset, items=items)


@router.get(
    "/api/users/{user_id}/saved/reels", response_model=schemas.PaginatedReelDetailResponse
)
def get_saved_reels(
    user_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Flat list of the logged-in user's saved reels — same response shape as
    GET /api/users/:id/reels (their own posted reels), so a profile screen
    can render both with the same reel-grid component. For the mixed
    all/posts/reels/audio/series view, use GET /api/users/:id/saved instead.
    """
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view your own saved reels",
        )

    from app.routers.content_routes import _to_reel_detail

    query = (
        db.query(models.Reel, models.SavedItem.created_at)
        .join(
            models.SavedItem,
            (models.SavedItem.target_type == models.SavedItemType.reel)
            & (models.SavedItem.target_id == models.Reel.id),
        )
        .filter(models.SavedItem.user_id == user_id)
        .filter(visible_reels_clause(db, current_user.id))
    )
    total = query.count()
    rows = query.order_by(models.SavedItem.created_at.desc()).offset(offset).limit(limit).all()

    items = [_to_reel_detail(db, reel, current_user.id) for reel, _saved_at in rows]
    return schemas.PaginatedReelDetailResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/api/users/{user_id}/saved", response_model=schemas.PaginatedSavedResponse)
def get_saved_posts(
    user_id: int,
    category: str = Query(
        "all",
        pattern="^(all|posts|reels|audio|series)$",
        description="all | posts | reels | audio | series",
    ),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # Saved posts are private — Instagram only ever shows them to their owner.
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view your own saved posts",
        )

    # Same underlying data/logic as GET /api/saved — kept here too since
    # this is the pre-existing spec'd path.
    from app.routers.saved_routes import get_saved_items

    return get_saved_items(
        category=category, limit=limit, offset=offset, db=db, current_user=current_user
    )


@router.get("/api/users/{user_id}/stats", response_model=schemas.UserStatsOut)
def get_user_stats(user_id: int, db: Session = Depends(get_db)):
    _get_user_or_404(db, user_id)

    posts_count, reels_count, followers_count, following_count = _content_counts(db, user_id)

    return schemas.UserStatsOut(
        user_id=user_id,
        posts_count=posts_count,
        reels_count=reels_count,
        followers_count=followers_count,
        following_count=following_count,
    )


# ==========================================================================
# 3. Follow System
# ==========================================================================

@router.post("/api/follow/{user_id}", response_model=schemas.FollowStatusResponse)
async def follow_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="You can't follow yourself"
        )
    target = _get_user_or_404(db, user_id)
    if is_blocked(db, current_user.id, target.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can't follow this user")

    existing = (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == current_user.id,
            models.Follow.following_id == target.id,
        )
        .first()
    )
    if existing is not None:
        return schemas.FollowStatusResponse(
            message=f"Already following {target.username}", following=True
        )

    if target.is_private:
        # Private account: sits pending until the target accepts it via
        # POST /api/follow-requests/{id}/accept — see FollowRequest model.
        existing_request = (
            db.query(models.FollowRequest)
            .filter(
                models.FollowRequest.requester_id == current_user.id,
                models.FollowRequest.target_id == target.id,
            )
            .first()
        )
        if existing_request is None:
            follow_request = models.FollowRequest(
                requester_id=current_user.id, target_id=target.id
            )
            db.add(follow_request)
            db.commit()
            db.refresh(follow_request)
            await notify_user(
                db,
                user_id=target.id,
                actor=current_user,
                notif_type=models.NotificationType.follow_request,
                message=f"{current_user.username} requested to follow you",
                target_type="follow_request",
                target_id=follow_request.id,
                event="follow_request",
                dedupe_key=f"follow_request:{current_user.id}",
                quiet=notification_events.FOLLOW_QUIET,
            )
        return schemas.FollowStatusResponse(
            message=f"Follow request sent to {target.username}",
            following=False,
            request_pending=True,
        )

    db.add(models.Follow(follower_id=current_user.id, following_id=target.id))
    db.commit()
    await notify_user(
        db,
        user_id=target.id,
        actor=current_user,
        notif_type=models.NotificationType.follow,
        message=f"{current_user.username} started following you",
        target_type="user",
        target_id=current_user.id,
        event="new_follower",
        dedupe_key=f"new_follower:{current_user.id}",
        quiet=notification_events.FOLLOW_QUIET,
    )
    return schemas.FollowStatusResponse(message=f"Now following {target.username}", following=True)


@router.delete("/api/follow/{user_id}", response_model=schemas.FollowStatusResponse)
def unfollow_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    target = _get_user_or_404(db, user_id)

    existing = (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == current_user.id,
            models.Follow.following_id == target.id,
        )
        .first()
    )
    if existing is not None:
        db.delete(existing)
        db.commit()

    # Also cancels a pending request, if that's what "unfollow" meant here
    # — matches Instagram's "Requested" button doubling as a cancel action.
    pending = (
        db.query(models.FollowRequest)
        .filter(
            models.FollowRequest.requester_id == current_user.id,
            models.FollowRequest.target_id == target.id,
        )
        .first()
    )
    if pending is not None:
        db.delete(pending)
        db.commit()

    return schemas.FollowStatusResponse(
        message=f"Unfollowed {target.username}", following=False
    )


@router.get("/api/follow-requests", response_model=schemas.FollowRequestsResponse)
def get_follow_requests(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Pending requests from people who want to follow the current user."""
    requests = (
        db.query(models.FollowRequest)
        .filter(models.FollowRequest.target_id == current_user.id)
        .order_by(models.FollowRequest.created_at.desc())
        .all()
    )
    items = []
    for r in requests:
        requester_summary = schemas.UserSummaryOut.model_validate(r.requester)
        # Independent lookups, both directions — is_following (viewer ->
        # requester) and is_followed_by (requester -> viewer) — so the
        # frontend can tell Follow / Follow Back / Following apart.
        requester_summary.is_following = _is_following(db, current_user.id, r.requester_id)
        requester_summary.is_followed_by = _is_following(db, r.requester_id, current_user.id)
        items.append(
            schemas.FollowRequestOut(
                id=r.id,
                requester=requester_summary,
                created_at=r.created_at,
            )
        )
    return schemas.FollowRequestsResponse(items=items)


@router.get("/api/follow-requests/sent", response_model=schemas.SentFollowRequestsResponse)
def get_sent_follow_requests(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Pending requests the current user has sent to private accounts."""
    requests = (
        db.query(models.FollowRequest)
        .filter(models.FollowRequest.requester_id == current_user.id)
        .order_by(models.FollowRequest.created_at.desc())
        .all()
    )
    items = []
    for r in requests:
        target_summary = schemas.UserSummaryOut.model_validate(r.target)
        target_summary.is_following = _is_following(db, current_user.id, r.target_id)
        target_summary.is_followed_by = _is_following(db, r.target_id, current_user.id)
        items.append(
            schemas.SentFollowRequestOut(
                id=r.id, target=target_summary, created_at=r.created_at
            )
        )
    return schemas.SentFollowRequestsResponse(items=items)


def _get_follow_request_or_404(db: Session, request_id: int) -> models.FollowRequest:
    req = db.query(models.FollowRequest).filter(models.FollowRequest.id == request_id).first()
    if req is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Follow request not found"
        )
    return req


@router.post("/api/follow-requests/{request_id}/accept", response_model=schemas.FollowStatusResponse)
async def accept_follow_request(
    request_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    req = _get_follow_request_or_404(db, request_id)
    if req.target_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only respond to your own follow requests",
        )

    requester_id = req.requester_id
    existing = (
        db.query(models.Follow)
        .filter(
            models.Follow.follower_id == requester_id,
            models.Follow.following_id == current_user.id,
        )
        .first()
    )
    if existing is None:
        db.add(models.Follow(follower_id=requester_id, following_id=current_user.id))
    db.delete(req)
    db.commit()

    requester = db.query(models.User).filter(models.User.id == requester_id).first()
    if requester is not None:
        await notify_user(
            db,
            user_id=requester_id,
            actor=current_user,
            notif_type=models.NotificationType.follow,
            message=f"{current_user.username} accepted your follow request",
            target_type="user",
            target_id=current_user.id,
            event="follow_accepted",
            dedupe_key=f"follow_accepted:{current_user.id}",
            quiet=notification_events.FOLLOW_QUIET,
        )

    return schemas.FollowStatusResponse(message="Follow request accepted", following=True)


@router.delete("/api/follow-requests/{request_id}", response_model=schemas.MessageResponse)
def cancel_follow_request(
    request_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Cancel a follow request the current user sent (the requester only)."""
    req = _get_follow_request_or_404(db, request_id)
    if req.requester_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only cancel your own follow requests",
        )
    db.delete(req)
    db.commit()
    return schemas.MessageResponse(message="Follow request cancelled")


@router.post("/api/follow-requests/{request_id}/reject", response_model=schemas.MessageResponse)
def reject_follow_request(
    request_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Rejecting sends no notification to the requester — matches
    Instagram's silent decline."""
    req = _get_follow_request_or_404(db, request_id)
    if req.target_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only respond to your own follow requests",
        )

    db.delete(req)
    db.commit()
    return schemas.MessageResponse(message="Follow request rejected")


@router.get("/api/users/{user_id}/followers", response_model=schemas.PaginatedUsersResponse)
def get_followers(
    user_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    """Users who follow :id."""
    target = _get_user_or_404(db, user_id)
    viewer_id = viewer.id if viewer else None
    _require_content_visible(db, target, viewer_id)

    query = (
        db.query(models.User)
        .join(models.Follow, models.Follow.follower_id == models.User.id)
        .filter(models.Follow.following_id == user_id)
    )
    total = query.count()
    users = (
        query.order_by(models.Follow.created_at.desc()).offset(offset).limit(limit).all()
    )
    items = [_to_summary(db, u, viewer_id) for u in users]
    return schemas.PaginatedUsersResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/api/users/{user_id}/following", response_model=schemas.PaginatedUsersResponse)
def get_following(
    user_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    viewer: models.User | None = Depends(get_current_user_optional),
):
    """Users that :id follows."""
    target = _get_user_or_404(db, user_id)
    viewer_id = viewer.id if viewer else None
    _require_content_visible(db, target, viewer_id)

    query = (
        db.query(models.User)
        .join(models.Follow, models.Follow.following_id == models.User.id)
        .filter(models.Follow.follower_id == user_id)
    )
    total = query.count()
    users = (
        query.order_by(models.Follow.created_at.desc()).offset(offset).limit(limit).all()
    )
    items = [_to_summary(db, u, viewer_id) for u in users]
    return schemas.PaginatedUsersResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/api/users/{user_id}/suggested", response_model=schemas.PaginatedUsersResponse)
def get_suggested_users(
    user_id: int,
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Simple suggestion strategy: "people followed by people you follow"
    (2nd-degree connections), excluding yourself and anyone you already
    follow. Falls back to newest active users if that set is empty (e.g. for
    brand-new accounts with nothing to base suggestions on).
    """
    if current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view your own suggestions",
        )

    following_ids_subq = (
        db.query(models.Follow.following_id)
        .filter(models.Follow.follower_id == current_user.id)
    )
    following_ids = [row[0] for row in following_ids_subq.all()]
    exclude_ids = set(following_ids) | {current_user.id}

    suggestions: list[models.User] = []
    if following_ids:
        second_degree = (
            db.query(models.User)
            .join(models.Follow, models.Follow.following_id == models.User.id)
            .filter(
                models.Follow.follower_id.in_(following_ids),
                ~models.User.id.in_(exclude_ids),
            )
            .distinct()
            .limit(limit + offset)
            .all()
        )
        suggestions = second_degree

    if len(suggestions) <= offset:
        # Not enough 2nd-degree connections — fill with newest active users.
        already = exclude_ids | {u.id for u in suggestions}
        fallback = (
            db.query(models.User)
            .filter(models.User.is_active == True, ~models.User.id.in_(already))
            .order_by(models.User.created_at.desc())
            .limit(limit + offset)
            .all()
        )
        suggestions.extend(fallback)

    page = suggestions[offset: offset + limit]
    items = [_to_summary(db, u, current_user.id) for u in page]
    return schemas.PaginatedUsersResponse(
        total=len(suggestions), limit=limit, offset=offset, items=items
    )


# ==========================================================================
# Follower management extras
# ==========================================================================

@router.delete("/api/followers/{user_id}", response_model=schemas.MessageResponse)
def remove_follower(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Removes `user_id` from the *current user's own* followers list —
    different from DELETE /api/follow/{user_id}, which is the current user
    unfollowing someone else. This deletes the Follow row the other
    direction: follower_id=user_id, following_id=current_user.id."""
    row = (
        db.query(models.Follow)
        .filter(models.Follow.follower_id == user_id, models.Follow.following_id == current_user.id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This user doesn't follow you")

    db.delete(row)
    db.commit()
    return schemas.MessageResponse(message="Follower removed")


@router.get("/api/users/{user_id}/follow-status", response_model=schemas.FollowStatusOut)
def get_follow_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Lightweight standalone version of the is_following/is_followed_by/
    request_pending fields already embedded in the full profile
    (GET /api/users/{user_id}) — for a client that just wants to poll
    relationship status without fetching the whole profile payload."""
    _get_user_or_404(db, user_id)

    request_pending = (
        db.query(models.FollowRequest)
        .filter(
            models.FollowRequest.requester_id == current_user.id,
            models.FollowRequest.target_id == user_id,
        )
        .first()
        is not None
    )

    return schemas.FollowStatusOut(
        is_following=_is_following(db, current_user.id, user_id),
        is_followed_by=_is_following(db, user_id, current_user.id),
        request_pending=request_pending,
    )
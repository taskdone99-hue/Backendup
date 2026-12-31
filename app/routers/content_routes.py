"""
Posts and Reels: creation, CRUD, feeds, and reel-audio remixing.

Comments and likes for these live in comment_routes.py; the "video upload /
thumbnail / metadata / collaborators / revenue-split" flow lives in
video_routes.py (it operates on the same Reel rows created here, since this
app has a rom asingle video-content type).
"""
import asyncio
import functools
import json
import uuid

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import anyio.from_thread
from pydantic import ValidationError

from app.database import get_db
from app import models, schemas
from app.auth import get_current_user, get_current_user_optional
from app.form_fields import OptionalFloatForm, OptionalIntForm
from app.services import media_jobs
from app.services.long_video_visibility import can_view_video
from app.services import clip_service, content_audio_service, editor_filters, video_render_service
from app.routers.media_job_routes import accepted_upload_response
from app.services.media_service import (
    delete_media_file,
    generate_video_thumbnail,
    get_video_duration,
    save_upload_file,
)
from app.services import editor_state_service, engagement, tag_service
from app.services.video_settings_service import (
    as_utc,
    comments_hidden,
    like_count_hidden,
    likes_hidden_from,
    require_reel_viewable,
    visible_reels_clause,
)
from app.services.location_service import resolve_location_from_form, find_or_create_location
from app.services.hashtag_service import extract_hashtags, register_hashtags, sync_post_hashtags
from app.services.mention_service import sync_mentions
from app.services import remix_rules, remix_service
from app.services import clip_service, content_audio_service, editor_filters, video_render_service
from app.services.notification_service import notify_user
from app.services.privacy_service import blocked_user_ids, muted_user_ids, is_blocked

router = APIRouter(prefix="/api/posts", tags=["posts"])
reels_router = APIRouter(prefix="/api/reels", tags=["reels"])
video_uid_remix_router = APIRouter(prefix="/api/videos/uid", tags=["Videos"])
videos_feed_router = APIRouter(prefix="/api/videos", tags=["Videos"])


# ---- internal helpers ----

def _to_post_detail(
    db: Session, post: models.Post, viewer_id: int | None
) -> schemas.PostDetailOut:
    detail = schemas.PostDetailOut.model_validate(post)
    detail.user = schemas.UserSummaryOut.model_validate(post.user)
    detail.likes_count = (
        None
        if likes_hidden_from(post, viewer_id)
        else engagement.likes_count(db, models.LikeTargetType.post, post.id)
    )
    detail.like_count_hidden = like_count_hidden(post)
    detail.comments_hidden = comments_hidden(post)
    detail.comments_count = engagement.comments_count(db, post.id, owner_id=post.user_id, viewer_id=viewer_id)
    detail.share_count = engagement.shares_count(db, models.ShareContentType.post, post.id)
    detail.hashtags = extract_hashtags(post.caption)
    if post.media_items:
        detail.media = [
            schemas.MediaItemOut.model_validate(m) for m in post.media_items
        ]
        # Backwards-friendly top-level thumbnail: first video item's thumbnail.
        detail.thumbnail_url = next(
            (item.thumbnail_url for item in detail.media if item.media_type == models.MediaType.video and item.thumbnail_url),
            None,
        )
    else:
        # Legacy post created before the post_media table existed — synthesize
        # a single-item list from the flat columns so `media` is never empty.
        detail.media = [
            schemas.MediaItemOut(
                id=post.id, media_url=post.media_url, media_type=post.media_type, position=0,
                caption=post.caption, thumbnail_url=None,
            )
        ]
        detail.thumbnail_url = None
    detail.media_count = len(detail.media)
    detail.like_id = engagement.get_like_id(
        db, viewer_id, models.LikeTargetType.post, post.id
    )
    detail.is_liked = detail.like_id is not None
    detail.is_saved = engagement.is_saved_by(
        db, viewer_id, post.id, models.SavedItemType.post
    )
    if post.music_url:
        detail.music = schemas.MusicOut(
            title=post.music_title,
            artist=post.music_artist,
            audio_url=post.music_url,
            start_seconds=post.music_start_seconds or 0,
        )
    if post.location_id and post.location is not None:
        detail.location = schemas.LocationOut.model_validate(post.location)
    elif post.location_name:
        # Pre-Location-table posts (or ones only given flat fields) —
        # same fallback shape as before, just with the new optional fields
        # left null.
        detail.location = schemas.LocationOut(
            name=post.location_name,
            latitude=post.location_latitude,
            longitude=post.location_longitude,
        )
    # Pending (not-yet-approved) tags aren't on the post yet — see tag_service.
    post_tags = tag_service.approved_tags(db, "post", post.id)
    detail.tags_count = len(post_tags)
    detail.members_count = (
        db.query(models.PostMember).filter(models.PostMember.post_id == post.id).count()
    )
    detail.tags = [schemas.UserSummaryOut.model_validate(t.user) for t in post_tags]
    detail.members = [
        schemas.UserSummaryOut.model_validate(m.user)
        for m in db.query(models.PostMember).filter(models.PostMember.post_id == post.id).all()
    ]
    return detail


def _parse_ids(raw: str | None, field_name: str) -> list[int]:
    """Multipart form fields can't carry lists, so ids arrive as "12,15,20"."""
    if not raw or not raw.strip():
        return []
    try:
        return [int(x.strip()) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_name} must be comma-separated integers, e.g. '12,15,20'",
        )


def _replace_post_tags(
    db: Session, post: models.Post, user_ids: list[int], tagger: models.User
) -> list[models.PostTag]:
    """Full replace: tags the given users (through the same block / tag
    setting / visibility checks as POST /api/posts/:id/tags), untags anyone
    left off the list. Returns newly created tags to notify after commit."""
    return tag_service.replace_post_tags(db, post, user_ids, tagger)


def _replace_post_members(db: Session, post: models.Post, user_ids: list[int]) -> None:
    """Full replace of the post's collaborators/members list."""
    user_ids = list(dict.fromkeys(user_ids))
    if user_ids:
        found = db.query(models.User.id).filter(models.User.id.in_(user_ids)).all()
        found_ids = {row[0] for row in found}
        missing = set(user_ids) - found_ids
        if missing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User id(s) not found: {sorted(missing)}",
            )

    existing = {
        m.user_id: m
        for m in db.query(models.PostMember).filter(models.PostMember.post_id == post.id).all()
    }
    for uid in set(existing) - set(user_ids):
        db.delete(existing[uid])
    for uid in user_ids:
        if uid not in existing:
            db.add(models.PostMember(post_id=post.id, user_id=uid))


def _to_reel_detail(
    db: Session, reel: models.Reel, viewer_id: int | None
) -> schemas.ReelDetailOut:
    detail = schemas.ReelDetailOut.model_validate(reel)
    detail.user = schemas.UserSummaryOut.model_validate(reel.user)
    detail.likes_count = (
        None
        if likes_hidden_from(reel, viewer_id)
        else engagement.likes_count(db, models.LikeTargetType.reel, reel.id)
    )
    detail.scheduled_at = as_utc(reel.scheduled_at)
    detail.like_count_hidden = like_count_hidden(reel)
    detail.comments_hidden = comments_hidden(reel)
    detail.like_id = engagement.get_like_id(db, viewer_id, models.LikeTargetType.reel, reel.id)
    detail.is_liked = detail.like_id is not None
    detail.comments_count = engagement.comments_count(db, reel_id=reel.id, owner_id=reel.user_id, viewer_id=viewer_id)
    detail.is_saved = engagement.is_saved_by(
        db, viewer_id, reel.id, models.SavedItemType.reel
    )
    if reel.location_id and reel.location is not None:
        detail.location = schemas.LocationOut.model_validate(reel.location)
    elif reel.location_name:
        detail.location = schemas.LocationOut(
            name=reel.location_name,
            latitude=reel.location_latitude,
            longitude=reel.location_longitude,
        )
    # Collaborators tagged via POST /api/videos/:id/collaborators (and, since
    # accept_request in collaboration_service.py writes to the same table,
    # anyone who came in through an accepted creator-collaboration request)
    # weren't previously surfaced here at all — a client had no way to know
    # a reel had a co-creator without a separate call.
    detail.collaborators = [
        schemas.CollaboratorOut.model_validate(c) for c in reel.collaborators
    ]
    reel_tags = tag_service.approved_tags(db, "reel", reel.id)
    detail.tags_count = len(reel_tags)
    detail.tags = [schemas.UserSummaryOut.model_validate(t.user) for t in reel_tags]
    if reel.audio_id and reel.audio is not None:
        detail.audio = schemas.AudioOut.model_validate(reel.audio)
        detail.audio_source = reel.audio.audio_source
    if reel.remixed_from_id is not None:
        original = db.get(models.Reel, reel.remixed_from_id)
        detail.remixed_from_uid = original.video_uid if original is not None else None
    detail.remix_of = _remix_original_out(db, reel, viewer_id)
    return detail


def _remix_original_out(db: Session, reel: models.Reel, viewer_id: int | None):
    """Attribution for a remix: the original reel and its creator, if the
    viewer can still see it (deleted / private / blocked -> None)."""
    if reel.remixed_from_id is None:
        return None
    original = db.get(models.Reel, reel.remixed_from_id)
    if original is None or original.user is None:
        return None
    try:
        remix_rules.require_author_visible(db, original.user, viewer_id)
        require_reel_viewable(db, original, viewer_id)
    except HTTPException:
        return None
    return schemas.RemixOriginalOut(
        video_uid=original.video_uid, title=original.title, caption=original.caption,
        thumbnail_url=original.thumbnail_url, user=schemas.UserSummaryOut.model_validate(original.user))


def _get_post_or_404(db: Session, post_id: int) -> models.Post:
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


def _get_post_by_uid_or_404(db: Session, post_uid: str) -> models.Post:
    """Resolve a post by its public `post_uid` (see models.Post.post_uid)."""
    uid = (post_uid or "").strip()
    post = db.query(models.Post).filter(models.Post.post_uid == uid).first() if uid else None
    if post is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Post not found")
    return post


def _get_reel_or_404(db: Session, reel_id: int) -> models.Reel:
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reel not found")
    return reel


def _get_reel_by_video_uid_or_404(db: Session, video_uid: str) -> models.Reel:
    """Resolve the shared Reel/video-content row by its public UID."""
    reel = db.query(models.Reel).filter(models.Reel.video_uid == video_uid).first()
    if reel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reel not found")
    return reel


def _following_ids(db: Session, user_id: int) -> list[int]:
    return [
        row[0]
        for row in db.query(models.Follow.following_id)
        .filter(models.Follow.follower_id == user_id)
        .all()
    ]


def _visible_authors_clause(db: Session, viewer_id: int | None):
    """
    Filter clause for discovery-style feeds (explore, global reels feed,
    trending) that queries across all accounts rather than a specific
    profile: excludes content from private accounts unless the viewer is
    the author themselves or already follows them, AND excludes content
    from anyone blocked in either direction (see
    app/services/privacy_service.blocked_user_ids) — block is a full,
    symmetric exclusion, unlike mute, which only touches follows-scoped
    feeds (see get_home_feed / get_reels_home_feed below). Requires the
    query to be joined to models.User on the content's user_id first, e.g.:
        query.join(models.User, models.Post.user_id == models.User.id)
             .filter(_visible_authors_clause(db, viewer_id))
    """
    if viewer_id is None:
        return models.User.is_private == False
    base = or_(
        models.User.is_private == False,
        models.User.id == viewer_id,
        models.User.id.in_(_following_ids(db, viewer_id)),
    )
    blocked_ids = blocked_user_ids(db, viewer_id)
    if blocked_ids:
        return and_(base, models.User.id.notin_(blocked_ids))
    return base


def _exclude_not_interested(query, db: Session, viewer_id: int | None, content_type: str, content_id_column):
    """Hide content the authenticated viewer marked as not interested.

    Anonymous feed requests are unchanged. Applying this to the SQL query
    (before count/order/pagination) keeps totals and page boundaries correct.
    """
    if viewer_id is None:
        return query

    excluded = (
        db.query(models.NotInterested.id)
        .filter(
            models.NotInterested.user_id == viewer_id,
            models.NotInterested.content_type == content_type,
            models.NotInterested.content_id == content_id_column,
        )
        .exists()
    )
    return query.filter(~excluded)


def _require_author_visible(db: Session, author: models.User, viewer_id: int | None) -> None:
    """Same rule as _visible_authors_clause, but for a single already-fetched
    item (a specific post/reel by id) rather than a list query. A block
    (either direction) hides the item entirely — 404, not 403, same as if
    it never existed for this viewer — checked before the private-account
    rule below since it's the stricter case."""
    if viewer_id is not None and viewer_id != author.id and is_blocked(db, viewer_id, author.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if not author.is_private:
        return
    if viewer_id is not None and (
        viewer_id == author.id or author.id in _following_ids(db, viewer_id)
    ):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This account is private")


# ==========================================================================
# Posts
# ==========================================================================

@router.post("", response_model=schemas.PostDetailOut, status_code=status.HTTP_201_CREATED)
async def create_post(
    file: UploadFile | None = File(
        default=None,
        description="Single-photo/video post. Keep using this field name for "
        "existing single-upload clients — unchanged from before.",
    ),
    files: list[UploadFile] | None = File(
        default=None,
        description="Carousel post: send 2+ files under this field name "
        "instead of `file` to attach multiple photos/videos to one post. "
        "The response's `media` array lists all of them, in upload order.",
    ),
    caption: str | None = Form(default=None),
    media_captions: list[str] | None = Form(default=None, description="One caption per uploaded file, in the same order; trailing captions may be omitted."),
    alt_text: str | None = Form(default=None),
    ai_generated: bool = Form(default=False),
    music_title: str | None = Form(default=None),
    music_artist: str | None = Form(default=None),
    music_url: str | None = Form(default=None),
    music_start_seconds: int = Form(default=0),
    location_name: str | None = Form(default=None),
    location_latitude: float | None = Form(default=None),
    location_longitude: float | None = Form(default=None),
    location_id: int | None = Form(
        default=None, description="Attach an already-saved location (see POST /api/locations) by id"
    ),
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),
    location_place_id: str | None = Form(default=None),
    tag_user_ids: str | None = Form(
        default=None, description="Comma-separated user ids, e.g. '12,15,20'"
    ),
    member_user_ids: str | None = Form(
        default=None, description="Comma-separated user ids, e.g. '12,15,20'"
    ),
    editor_state: str | None = Form(
        default=None, description=editor_state_service.EDITOR_STATE_FORM_DESCRIPTION
    ),
    recording_duration_seconds: float | None = Form(default=None, ge=0, le=600),
    timer_duration_seconds: int | None = Form(default=None, ge=0, le=10),
    filter_id: str | None = Form(default=None, max_length=100),
    playback_speed: int | None = Form(default=None, description="Allowed values: 1, 2, or 3"),
    audio_start_seconds: int | None = Form(default=None, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Everything a post can carry is settable at creation time now — music,
    location, alt_text, ai_generated, tags, and collaborators/members — so
    a client doesn't need a create-then-PUT round trip. All of these stay
    optional and settable later too, either via PUT /api/posts/{id} (JSON)
    or the individual post-details endpoints (/tags, /music, /location,
    etc) if you'd rather set them one at a time or after the fact.
    Hashtags aren't a separate field — they're parsed out of `caption`
    automatically (see hashtags in the response), and persisted so they're
    browsable via GET /api/hashtags/{name}/posts and /api/hashtags/trending.
    For media, send one file under `file` (unchanged, single-photo/video
    post) or two-or-more under `files` (carousel post) — not both. The
    response's `media` list has one entry per attached file, in order;
    `media_url`/`media_type` keep mirroring the first item for any existing
    client that only reads those flat fields.
    tag_user_ids / member_user_ids are multipart form fields, so they're
    plain comma-separated strings here rather than JSON arrays (multipart
    can't carry nested types) — e.g. "12,15,20".
    """
    # Accept either the original single-file field or the new multi-file
    # one, but not neither/both — keeps the multipart contract unambiguous
    # while leaving existing single-`file` clients untouched.
    upload_files = [f for f in (files or []) if f is not None and f.filename]
    if file is not None and file.filename:
        upload_files = [file] + upload_files
    if not upload_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Attach at least one file via `file` (single) or `files` (multiple)",
        )
    if media_captions is not None and len(media_captions) > len(upload_files):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="media_captions cannot contain more captions than uploaded files",
        )

    tag_ids = _parse_ids(tag_user_ids, "tag_user_ids")
    member_ids = _parse_ids(member_user_ids, "member_user_ids")
    # Reject un-taggable users up front, before any file is saved or the post
    # row exists — otherwise a 403 here would leave an untagged post behind.
    # (The post doesn't exist yet, so only its owner matters for the checks.)
    if tag_ids:
        tag_service.assert_can_tag(
            db, current_user, "post", SimpleNamespace(user=current_user), tag_ids
        )

    if location_latitude is not None and not (-90 <= location_latitude <= 90):
        raise HTTPException(status_code=400, detail="location_latitude must be between -90 and 90")
    if location_longitude is not None and not (-180 <= location_longitude <= 180):
        raise HTTPException(status_code=400, detail="location_longitude must be between -180 and 180")

    try:
        location = resolve_location_from_form(
            db,
            location_id=location_id,
            location_name=location_name,
            location_address=location_address,
            location_city=location_city,
            location_state=location_state,
            location_country=location_country,
            location_latitude=location_latitude,
            location_longitude=location_longitude,
            location_place_id=location_place_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Validate editor settings before writing any media.
    parsed_editor_state = editor_state_service.parse_form_value(editor_state)
    if playback_speed is not None and playback_speed not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="playback_speed must be 1, 2, or 3")

    camera_settings = {
        "recording_duration_seconds": recording_duration_seconds,
        "timer_duration_seconds": timer_duration_seconds,
        "filter_id": filter_id,
        "playback_speed": playback_speed,
        "audio_start_seconds": audio_start_seconds,
    }
    camera_settings = {k: v for k, v in camera_settings.items() if v is not None}
    if audio_start_seconds is not None and not (
        music_title or music_url
    ):
        raise HTTPException(
            status_code=400,
            detail="audio_start_seconds requires music_title or music_url",
        )
    if music_url is not None and music_url.strip():
        # Same rule as PUT /api/posts/{id}/music (schemas._clean_music_audio_url).
        try:
            music_url = schemas._clean_music_audio_url(music_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    if camera_settings:
        parsed_editor_state = {
            **(parsed_editor_state or {}),
            **camera_settings,
        }
        editor_state_service.check_object(parsed_editor_state)

    saved = [await run_in_threadpool(save_upload_file, f, "posts", allow_video=True, playable=True)
             for f in upload_files]
    first_url, first_kind = saved[0]
    post = models.Post(
        user_id=current_user.id,
        editor_state=parsed_editor_state,
        caption=caption,
        media_url=first_url,
        media_type=models.MediaType.video if first_kind == "video" else models.MediaType.image,
        alt_text=alt_text,
        ai_generated=ai_generated,
        music_title=music_title,
        music_artist=music_artist,
        music_url=music_url,
        music_start_seconds=music_start_seconds if music_title or music_url else None,
        # Flat columns stay populated for any existing reader of them
        # directly, alongside the richer Location row (location_id) below.
        location_name=location.name if location else location_name,
        location_latitude=location.latitude if location else location_latitude,
        location_longitude=location.longitude if location else location_longitude,
        location_id=location.id if location else None,
    )
    db.add(post)
    db.flush()

    for position, (url, kind) in enumerate(saved):
        media_kind = models.MediaType.video if kind == "video" else models.MediaType.image
        thumbnail_url = generate_video_thumbnail(url) if media_kind == models.MediaType.video else None
        db.add(models.PostMedia(
            post_id=post.id,
            media_url=url,
            media_type=media_kind,
            position=position,
            caption=media_captions[position] if media_captions and position < len(media_captions) else None,
            thumbnail_url=thumbnail_url,
        ))

    sync_post_hashtags(db, post, caption)

    newly_mentioned = sync_mentions(db, models.MentionTargetType.post, post.id, caption, current_user.id)
    for user in newly_mentioned:
        await notify_user(
            db,
            user_id=user.id,
            actor=current_user,
            notif_type=models.NotificationType.mention,
            message=f"{current_user.username} mentioned you in a post",
            target_type="post",
            target_id=post.id,
        )

    new_tags = _replace_post_tags(db, post, tag_ids, current_user) if tag_ids else []
    if member_ids:
        _replace_post_members(db, post, member_ids)

    db.commit()
    await tag_service.notify_new_tags(db, "post", post.id, current_user, new_tags)
    db.refresh(post)
    return _to_post_detail(db, post, current_user.id)


# NOTE: /feed and /explore must be registered before the /{post_id} routes
# below — Starlette matches routes in registration order, so a literal path
# declared after a "/{post_id}" pattern would never be reached.

@router.get("/feed", response_model=schemas.PaginatedPostDetailResponse)
def get_home_feed(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Posts from public accounts, people the current user follows, and their
    own posts — newest first. A private account's posts only show up here
    once the viewer is an approved follower (a pending FollowRequest does
    not count — see _visible_authors_clause / models.FollowRequest).
    """
    query = db.query(models.Post).join(models.User, models.Post.user_id == models.User.id)
    query = query.filter(_visible_authors_clause(db, current_user.id))
    muted_ids = muted_user_ids(db, current_user.id, for_stories=False)
    if muted_ids:
        query = query.filter(models.Post.user_id.notin_(muted_ids))
    query = _exclude_not_interested(
        query, db, current_user.id, "post", models.Post.id
    )
    total = query.count()
    posts = query.order_by(models.Post.created_at.desc()).offset(offset).limit(limit).all()
    items = [_to_post_detail(db, p, current_user.id) for p in posts]
    return schemas.PaginatedPostDetailResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/explore", response_model=schemas.PaginatedPostDetailResponse)
def get_explore_feed(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    days: int = Query(30, ge=1, le=90, description="Engagement window used for ranking, in days"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Posts from accounts the current user doesn't already follow (all
    posts, if logged out), ranked by recent engagement (likes + comments in
    the trailing `days` window) rather than plain recency — same idea as
    GET /api/reels/trending, just without the score>0 filter, so posts with
    no engagement yet still show up (ordered after everything that has some,
    newest first).

    The "don't already follow" narrowing is a personalization heuristic on
    top of the privacy rules, not a privacy rule itself — a logged-in user
    who already follows every author currently eligible for Explore (a
    brand-new account that followed a handful of people, a small install
    with few users, etc.) should still see the same publicly-visible feed
    an anonymous viewer would, just without their own posts. So if
    excluding followed authors would leave the feed empty, that exclusion
    is dropped and Explore falls back to every visible post except the
    viewer's own — privacy/visibility (_visible_authors_clause: private
    accounts, blocks) is enforced in both the personalized and fallback
    query and is never loosened.
    """
    viewer_id = current_user.id if current_user else None
    since = datetime.now(timezone.utc) - timedelta(days=days)

    likes_subq = (
        db.query(
            models.Like.target_id.label("post_id"),
            func.count(models.Like.id).label("like_score"),
        )
        .filter(
            models.Like.target_type == models.LikeTargetType.post,
            models.Like.created_at >= since,
        )
        .group_by(models.Like.target_id)
        .subquery()
    )
    comments_subq = (
        db.query(
            models.Comment.post_id.label("post_id"),
            func.count(models.Comment.id).label("comment_score"),
        )
        .filter(models.Comment.created_at >= since)
        .group_by(models.Comment.post_id)
        .subquery()
    )
    score = func.coalesce(likes_subq.c.like_score, 0) + func.coalesce(comments_subq.c.comment_score, 0)

    def _base_query():
        return (
            db.query(models.Post, score.label("score"))
            .join(models.User, models.Post.user_id == models.User.id)
            .outerjoin(likes_subq, models.Post.id == likes_subq.c.post_id)
            .outerjoin(comments_subq, models.Post.id == comments_subq.c.post_id)
            .filter(_visible_authors_clause(db, viewer_id))
        )

    # Apply this to the shared base query so both the personalized Explore
    # query and its fallback exclude the viewer's hidden posts.
    base_query = _base_query()
    query = _exclude_not_interested(
        base_query, db, viewer_id, "post", models.Post.id
    )

    if current_user is not None:
        excluded_ids = _following_ids(db, current_user.id) + [current_user.id]
        personalized_query = query.filter(models.Post.user_id.notin_(excluded_ids))
        if personalized_query.count() > 0:
            query = personalized_query
        else:
            # Nothing left once followed accounts are excluded — fall back
            # to every visible post except the viewer's own, rather than
            # showing an empty Explore feed.
            query = query.filter(models.Post.user_id != current_user.id)
    query = query.order_by(score.desc(), models.Post.created_at.desc())

    total = query.count()
    rows = query.offset(offset).limit(limit).all()
    items = [_to_post_detail(db, p, viewer_id) for p, _score in rows]
    return schemas.PaginatedPostDetailResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/{post_id}", response_model=schemas.PostDetailOut)
def get_post(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    post = _get_post_or_404(db, post_id)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, post.user, viewer_id)
    return _to_post_detail(db, post, viewer_id)


@router.get("/uid/{post_uid}", response_model=schemas.PostDetailOut)
def get_post_by_uid(
    post_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Single post by its public `post_uid`: same response body and the same
    visibility rules (blocked -> 404, private account you don't follow ->
    403) as GET /api/posts/{post_id}."""
    post = _get_post_by_uid_or_404(db, post_uid)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, post.user, viewer_id)
    return _to_post_detail(db, post, viewer_id)


@router.put("/{post_id}", response_model=schemas.PostDetailOut)
async def update_post(
    post_id: int,
    payload: schemas.PostUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_or_404(db, post_id)
    if post.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only update your own posts"
        )

    updates = payload.model_dump(exclude_unset=True)
    # Before anything is changed: the mention notifications below commit.
    own_media = {item.id for item in post.media_items}
    for media_update in updates.get("media") or []:
        if media_update["id"] not in own_media:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Media item {media_update['id']} was not found on this post",
            )

    if "caption" in updates:
        post.caption = updates["caption"]
        db.flush()  # post.id already exists (update, not create), but keep
        # ordering explicit: hashtag sync reads/writes rows keyed on it.
        sync_post_hashtags(db, post, post.caption)
        newly_mentioned = sync_mentions(
            db, models.MentionTargetType.post, post.id, post.caption, current_user.id
        )
        for user in newly_mentioned:
            await notify_user(
                db,
                user_id=user.id,
                actor=current_user,
                notif_type=models.NotificationType.mention,
                message=f"{current_user.username} mentioned you in a post",
                target_type="post",
                target_id=post.id,
            )

    if "media" in updates and updates["media"] is not None:
        # Apply captions only to matching media rows; omitted items stay unchanged.
        media_by_id = {item.id: item for item in post.media_items}
        for media_update in updates["media"]:
            media_item = media_by_id[media_update["id"]]
            if "caption" in media_update:
                media_item.caption = media_update["caption"]

    if "alt_text" in updates:
        post.alt_text = updates["alt_text"]

    if "ai_generated" in updates and updates["ai_generated"] is not None:
        post.ai_generated = updates["ai_generated"]

    if "editor_state" in updates:
        post.editor_state = editor_state_service.check_object(updates["editor_state"])

    if "music" in updates:
        music = updates["music"]
        if music is None:
            post.music_title = None
            post.music_artist = None
            post.music_url = None
            post.music_start_seconds = None
        else:
            post.music_title = music["title"]
            post.music_artist = music.get("artist")
            post.music_url = music["audio_url"]
            post.music_start_seconds = music.get("start_seconds", 0)

    if "location" in updates:
        location = updates["location"]
        if location is None:
            post.location_name = None
            post.location_latitude = None
            post.location_longitude = None
            post.location_id = None
        else:
            loc_row = find_or_create_location(
                db,
                name=location["name"],
                latitude=location.get("latitude"),
                longitude=location.get("longitude"),
            )
            post.location_name = loc_row.name
            post.location_latitude = loc_row.latitude
            post.location_longitude = loc_row.longitude
            post.location_id = loc_row.id

    new_tags = []
    if updates.get("tag_user_ids") is not None:
        new_tags = _replace_post_tags(db, post, updates["tag_user_ids"], current_user)

    if updates.get("member_user_ids") is not None:
        _replace_post_members(db, post, updates["member_user_ids"])

    db.commit()
    await tag_service.notify_new_tags(db, "post", post.id, current_user, new_tags)
    db.refresh(post)
    return _to_post_detail(db, post, current_user.id)


@router.put("/{post_id}/media", response_model=schemas.PostDetailOut)
def update_post_media(
    post_id: int,
    file: UploadFile | None = File(default=None, description="Replace with a single file (unchanged behavior)."),
    files: list[UploadFile] | None = File(
        default=None, description="Replace with 2+ files instead, for a carousel post."
    ),
    media_captions: list[str] | None = Form(
        default=None, description="One caption per uploaded file, in the same order; trailing captions may be omitted."
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Replace all of a post's media in one shot. Separate from PUT /:id
    because this needs multipart, not JSON. Full replace, same as before:
    whatever files are sent here become the post's entire media set —
    anything previously attached is deleted (DB rows and files on disk)."""
    post = _get_post_or_404(db, post_id)
    if post.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only update your own posts"
        )

    upload_files = [f for f in (files or []) if f is not None and f.filename]
    if file is not None and file.filename:
        upload_files = [file] + upload_files
    if not upload_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Attach at least one file via `file` (single) or `files` (multiple)",
        )
    if media_captions is not None and len(media_captions) > len(upload_files):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="media_captions cannot contain more captions than uploaded files",
        )

    old_urls = [post.media_url] + [m.media_url for m in post.media_items]
    old_urls = list(dict.fromkeys(old_urls))  # de-dupe (media_items[0] often == media_url)

    saved = [save_upload_file(f, "posts", allow_video=True, playable=True) for f in upload_files]
    first_url, first_kind = saved[0]
    post.media_url = first_url
    post.media_type = models.MediaType.video if first_kind == "video" else models.MediaType.image

    for m in list(post.media_items):
        db.delete(m)
    db.flush()
    for position, (url, kind) in enumerate(saved):
        media_kind = models.MediaType.video if kind == "video" else models.MediaType.image
        thumbnail_url = generate_video_thumbnail(url) if media_kind == models.MediaType.video else None
        db.add(models.PostMedia(
            post_id=post.id,
            media_url=url,
            media_type=media_kind,
            position=position,
            caption=media_captions[position] if media_captions and position < len(media_captions) else None,
            thumbnail_url=thumbnail_url,
        ))

    db.commit()
    db.refresh(post)
    for old_url in old_urls:
        delete_media_file(old_url)
    return _to_post_detail(db, post, current_user.id)


@router.delete("/{post_id}", response_model=schemas.MessageResponse)
def delete_post(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_or_404(db, post_id)
    if post.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own posts"
        )

    # Comments and likes reference this post by plain id (not a SQLAlchemy
    # ForeignKey/relationship — see models.Comment / models.Like), so the
    # ORM can't cascade-delete them automatically the way it does for
    # `saves` below. Clean them up explicitly.
    comment_ids = [
        row[0]
        for row in db.query(models.Comment.id).filter(models.Comment.post_id == post_id).all()
    ]
    if comment_ids:
        db.query(models.Like).filter(
            models.Like.target_type == models.LikeTargetType.comment,
            models.Like.target_id.in_(comment_ids),
        ).delete(synchronize_session=False)
        # Replies first, then top-level comments: comments.parent_id is a
        # self-referencing FK with no ON DELETE CASCADE, and MySQL/MariaDB
        # check it row by row, so one `DELETE ... WHERE post_id = ?` fails
        # (error 1451 -> HTTP 500) when a parent row is removed before its
        # reply. Same order as delete_reel / delete_comment.
        db.query(models.Comment).filter(
            models.Comment.post_id == post_id, models.Comment.parent_id.isnot(None)
        ).delete(synchronize_session=False)
        db.query(models.Comment).filter(models.Comment.post_id == post_id).delete(
            synchronize_session=False
        )

    db.query(models.Like).filter(
        models.Like.target_type == models.LikeTargetType.post,
        models.Like.target_id == post_id,
    ).delete(synchronize_session=False)
    # Out of everyone's saved lists and collections, as for a deleted reel.
    engagement.drop_saved_rows(db, models.SavedItemType.post, post_id)
    # Audio.source_post_id is a nullable FK to posts (no cascade): keep the
    # sound, drop the reference — same as Audio.source_reel_id in delete_reel.
    db.query(models.Audio).filter(models.Audio.source_post_id == post_id).update(
        {models.Audio.source_post_id: None}, synchronize_session=False
    )

    media_urls = list(dict.fromkeys([post.media_url] + [m.media_url for m in post.media_items]))
    db.delete(post)  # cascades saved_posts/media_items/hashtag_rows via the ORM relationship
    db.commit()
    for url in media_urls:
        delete_media_file(url)
    return schemas.MessageResponse(message="Post deleted")


def _save_target(
    db: Session, user_id: int, target_type: models.SavedItemType, target_id: int
) -> None:
    from app.routers.saved_routes import _save
    _save(db, user_id, target_type, target_id)


def _unsave_target(
    db: Session, user_id: int, target_type: models.SavedItemType, target_id: int
) -> None:
    from app.routers.saved_routes import _unsave
    _unsave(db, user_id, target_type, target_id)


@router.post("/{post_id}/save", response_model=schemas.MessageResponse)
def save_post(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    post = _get_post_or_404(db, post_id)
    # Same rule as opening / liking it: blocked 404, private not followed 403.
    _require_author_visible(db, post.user, current_user.id)
    _save_target(db, current_user.id, models.SavedItemType.post, post_id)
    return schemas.MessageResponse(message="Post saved")


@router.delete("/{post_id}/save", response_model=schemas.MessageResponse)
def unsave_post(
    post_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _unsave_target(db, current_user.id, models.SavedItemType.post, post_id)
    return schemas.MessageResponse(message="Post unsaved")


# ==========================================================================
# Reels
# ==========================================================================

@reels_router.post("", response_model=schemas.ReelDetailOut, status_code=status.HTTP_201_CREATED)
async def create_reel(
    file: UploadFile | None = File(default=None, description="The video. Required unless `clips` is sent."),
    clips: list[UploadFile] | None = File(
        default=None, description="Multi-clip editor: 2-10 video files joined in this order (instead of `file`).",
    ),
    clip_settings: str | None = Form(
        default=None, description=clip_service.CLIP_SETTINGS_DESCRIPTION,
    ),
    title: str | None = Form(default=None, description="Required (max 150 characters)"),
    caption: str | None = Form(default=None),
    thumbnail: UploadFile | None = File(default=None),
    source: str = Form(default="gallery", description="gallery or camera; camera means recorded in-app"),
    location_name: str | None = Form(default=None),
    location_latitude: OptionalFloatForm(
        description="Optional. Leave unset (or blank) for no coordinates."
    ) = None,
    location_longitude: OptionalFloatForm(
        description="Optional. Leave unset (or blank) for no coordinates."
    ) = None,
    location_id: OptionalIntForm(
        description="Optional. Attach an already-saved location (see POST /api/locations) by id. "
        "Leave unset (or blank) if you're not tagging an existing saved location."
    ) = None,
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),
    location_place_id: str | None = Form(default=None),
    audio_id: OptionalIntForm(
        description="Optional. Use an existing saved sound (see GET /api/audio/{id}) as this "
        "reel's audio track. Leave unset for a reel with its own original audio."
    ) = None,
    editor_state: str | None = Form(
        default=None, description=editor_state_service.EDITOR_STATE_FORM_DESCRIPTION
    ),
    recording_duration_seconds: float | None = Form(
        default=None, ge=0, le=600,
        description="Optional actual recording duration in seconds (0–600). Metadata only; video duration is measured from the uploaded file.",
    ),
    timer_duration_seconds: int | None = Form(
        default=None, ge=0, le=10,
        description="Optional pre-recording countdown duration in seconds (0–10).",
    ),
    filter_id: str | None = Form(
        default=None, max_length=100,
        description="Optional editor filter: numeric id from GET /api/filters (editor_filters). "
        "Applied to the video by the server renderer. Unknown ids answer 400.",
    ),
    playback_speed: float | None = Form(
        default=None, description="Optional playback speed: 1, 2, or 3. Applied to the video on the server.",
    ),
    audio_start_seconds: float | None = Form(
        default=None, ge=0,
        description="Optional offset in seconds (decimals allowed) into the selected audio track; "
        "the server mixes the track into the video from this point.",
    ),
    tag_user_ids: str | None = Form(
        default=None, description="Comma-separated user ids to tag, e.g. '12,15,20'"
    ),
    language: str | None = Form(default=None, max_length=50, description="Optional spoken language of the video: name or code"),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    **Fast path (recommended):** send header `Prefer: respond-async` (or
    `?processing=async`). The original file is stored and the request
    answers **202** right away with an `upload_id`; duration, thumbnail and
    quality renditions are produced in the background. Poll
    GET /api/media/jobs/{upload_id}. The reel stays out of feeds
    (upload_status PROCESSING) until processing finishes, then becomes
    PUBLISHED. Without the header the old inline behavior (201) is kept,
    unless the server sets MEDIA_ASYNC_PROCESSING=1.

    `tag_user_ids` tags people as the reel is created (same rules as POST
    /api/reels/{id}/tags: no blocked users, respects each person's "who can
    tag me" / approve-manually settings, they get notified). The whole
    request is rejected up front if anyone can't be tagged, so no reel is
    created. To place a tag at a position on the video, or to add/remove
    tags later, use POST/DELETE /api/reels/{id}/tags.

    `thumbnail` is optional — send a poster-frame image alongside the video
    in the same multipart request and it's used as thumbnail_url as-is.
    If you don't send one, the backend automatically extracts a frame from
    the uploaded video itself (via ffmpeg) and uses that instead — you
    don't need to generate or upload a thumbnail on the frontend at all
    unless you want to override the auto-generated one. If ffmpeg isn't
    available on the server or the video can't be read, thumbnail_url
    just comes back null (never blocks the reel from being created); you
    can still call POST /api/videos/{id}/thumbnail afterward to attach one.

    Location works the same as POST /api/posts: pass an existing
    `location_id`, or `location_name`/the other `location_*` fields to
    resolve-or-create one, or leave all of them unset for no location.
    Changeable afterward too, via PUT /api/videos/{id}/metadata.
    """
    if location_latitude is not None and not (-90 <= location_latitude <= 90):
        raise HTTPException(status_code=400, detail="location_latitude must be between -90 and 90")
    if location_longitude is not None and not (-180 <= location_longitude <= 180):
        raise HTTPException(status_code=400, detail="location_longitude must be between -180 and 180")

    spoken_language = content_audio_service.track_language(language)["language"] if language and language.strip() else None
    clean_title = require_title(title)   # mandatory, before anything is saved
    file, clip_files, clip_specs = clip_service.pick_upload(file, clips, clip_settings)
    tag_ids = _parse_ids(tag_user_ids, "tag_user_ids")
    if tag_ids:
        # Before anything is saved: the reel doesn't exist yet, so only its
        # owner matters for the visibility checks.
        tag_service.assert_can_tag(
            db, current_user, "reel", SimpleNamespace(user=current_user), tag_ids
        )

    audio = None
    if audio_id is not None:
        audio = db.query(models.Audio).filter(models.Audio.id == audio_id).first()
        if audio is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio not found")
        # library / original sounds as before; voice recordings: your own, or
        # one already used on its owner's published content
        content_audio_service.require_audio_usable(db, audio, current_user.id)

    try:
        location = resolve_location_from_form(
            db,
            location_id=location_id,
            location_name=location_name,
            location_address=location_address,
            location_city=location_city,
            location_state=location_state,
            location_country=location_country,
            location_latitude=location_latitude,
            location_longitude=location_longitude,
            location_place_id=location_place_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Validate editing metadata before any media is written. The server
    # renders them into the published file (video_render_service): trim,
    # crop, zoom, rotation, filters, effects, text, speed and the sound.
    parsed_editor_state = editor_state_service.parse_form_value(editor_state)
    editor_filters.require_valid(filter_id)  # Validate, but preserve the submitted value.  # 400 on unknown ids
    if playback_speed is not None and playback_speed not in (1, 2, 3):
        raise HTTPException(status_code=400, detail="playback_speed must be one of 1, 2, or 3")
    if playback_speed is not None:
        playback_speed = int(playback_speed)  # stored as before (1 / 2 / 3)
    if audio_start_seconds is not None and float(audio_start_seconds).is_integer():
        audio_start_seconds = int(audio_start_seconds)
    if audio_start_seconds is not None and audio_id is None:
        raise HTTPException(status_code=400, detail="audio_start_seconds requires audio_id")
    if audio is not None and audio_start_seconds is not None and audio.duration_seconds is not None:
        if audio_start_seconds > audio.duration_seconds:
            raise HTTPException(status_code=400, detail="audio_start_seconds cannot exceed audio duration")

    editing_fields = {
        "recording_duration_seconds": recording_duration_seconds,
        "timer_duration_seconds": timer_duration_seconds,
        "filter_id": filter_id,
        "playback_speed": playback_speed,
        "audio_start_seconds": audio_start_seconds,
    }
    editing_fields = {key: value for key, value in editing_fields.items() if value is not None}
    if editing_fields:
        parsed_editor_state = {**(parsed_editor_state or {}), **editing_fields}
        # Reuse the editor-state size/JSON validation for the merged object.
        parsed_editor_state = editor_state_service.check_object(parsed_editor_state)
    # A filter the renderer can't apply answers 400 here (it used to be
    # skipped and the reel was published without it).
    video_render_service.require_supported_filters(parsed_editor_state)

    process_async = request is not None and media_jobs.wants_async(request)

    # Disk writes and FFmpeg are blocking: run them in the threadpool so this
    # async handler never stalls the event loop for other requests.
    if clip_files:
        # Multi-clip editor: join the clips into one source file; from here on
        # it is handled exactly like a single uploaded `file`.
        joined = await run_in_threadpool(
            lambda: clip_service.store_and_join(clip_files, clip_specs, "reels", editor_state=parsed_editor_state,
                                                max_total_seconds=clip_service.REEL_MAX_SECONDS))
        url = joined["video_url"]
        parsed_editor_state = editor_state_service.check_object(
            clip_service.state_with_clips(parsed_editor_state, joined))
    else:
        url, kind = await run_in_threadpool(save_upload_file, file, "reels", allow_video=True)
        if kind != "video":
            await run_in_threadpool(delete_media_file, url)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Reels must be a video file"
            )

    thumbnail_url = None
    custom_thumbnail = False
    if thumbnail is not None and thumbnail.filename:
        thumbnail_url, thumb_kind = await run_in_threadpool(
            save_upload_file, thumbnail, "thumbnails", allow_video=False
        )
        if thumb_kind != "image":
            await run_in_threadpool(delete_media_file, url)
            await run_in_threadpool(delete_media_file, thumbnail_url)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Thumbnail must be an image file"
            )
        custom_thumbnail = True

    duration_seconds = None
    if not process_async:
        # Extract and store the real video duration. This is used by
        # WatchSession validation so a viewer cannot accumulate more watch
        # time than the reel actually contains.
        duration_seconds = await run_in_threadpool(get_video_duration, url)
        if not custom_thumbnail:
            thumbnail_url = await run_in_threadpool(generate_video_thumbnail, url)

    reel = models.Reel(
        video_uid=str(uuid.uuid4()),
        upload_status="PROCESSING" if process_async else "PUBLISHED",
        user_id=current_user.id,
        editor_state=parsed_editor_state,
        title=clean_title,
        caption=caption,
        video_url=url,
        thumbnail_url=thumbnail_url,
        duration_seconds=duration_seconds,
        source=source,
        language=spoken_language,
        location_name=location.name if location else location_name,
        location_latitude=location.latitude if location else location_latitude,
        location_longitude=location.longitude if location else location_longitude,
        location_id=location.id if location else None,
        audio_id=audio.id if audio else None,
        audio_start_seconds=float(audio_start_seconds) if audio is not None and audio_start_seconds is not None else None,
    )
    db.add(reel)
    register_hashtags(db, None, caption)
    db.commit()
    db.refresh(reel)

    if not process_async:
        # Apply the editor settings + selected sound now (the async path does
        # it in the media job). A failed render creates nothing.
        try:
            await run_in_threadpool(video_render_service.render_now, db, reel,
                                    regenerate_thumbnail=not custom_thumbnail)
        except video_render_service.RenderError as exc:
            for leftover in {url, reel.video_url, None if custom_thumbnail else reel.thumbnail_url,
                             thumbnail_url if custom_thumbnail else None} - {None}:
                await run_in_threadpool(delete_media_file, leftover)
            db.query(models.MediaProcessingJob).filter_by(target_type="reel", target_id=reel.id).delete()
            db.delete(reel)
            db.commit()
            raise HTTPException(status_code=422, detail=f"Video could not be rendered: {exc}")
        db.refresh(reel)

    newly_mentioned = sync_mentions(db, models.MentionTargetType.reel, reel.id, caption, current_user.id)
    for user in newly_mentioned:
        await notify_user(
            db,
            user_id=user.id,
            actor=current_user,
            notif_type=models.NotificationType.mention,
            message=f"{current_user.username} mentioned you in a reel",
            target_type="reel",
            target_id=reel.id,
        )

    new_tags = (
        tag_service.add_tags(
            db, "reel", reel, current_user, [(uid, None, None) for uid in tag_ids]
        )
        if tag_ids
        else []
    )
    db.commit()
    await tag_service.notify_new_tags(db, "reel", reel.id, current_user, new_tags)

    if process_async:
        job = media_jobs.enqueue(
            db, user_id=current_user.id, target_type="reel", target_id=reel.id,
            kind="reel_create", source_url=url,
            custom_thumbnail_url=thumbnail_url if custom_thumbnail else None,
        )
        return accepted_upload_response(db, job, reel=_to_reel_detail(db, reel, current_user.id))
    return _to_reel_detail(db, reel, current_user.id)


# NOTE: /feed and /trending must stay registered before /{reel_id} for the
# same route-ordering reason as posts above.

@reels_router.get("/home", response_model=schemas.PaginatedReelDetailResponse)
def get_reels_home_feed(
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Reels from people the current user follows, plus their own — the
    reel-equivalent of GET /api/posts/feed, for surfacing a user's reel on
    the Home page. GET /api/reels/feed (below) stays as the global,
    Explore-style reel feed — this is the follows-scoped one.
    """
    author_ids = _following_ids(db, current_user.id) + [current_user.id]
    muted_ids = set(muted_user_ids(db, current_user.id, for_stories=False))
    author_ids = [uid for uid in author_ids if uid not in muted_ids]
    query = db.query(models.Reel).filter(
    models.Reel.user_id.in_(author_ids),
    visible_reels_clause(db, current_user.id),
    models.Reel.upload_status == "PUBLISHED",
    models.Reel.video_url.isnot(None),
)
    query = _exclude_not_interested(
        query, db, current_user.id, "reel", models.Reel.id
    )
    total = query.count()
    reels = query.order_by(models.Reel.created_at.desc()).offset(offset).limit(limit).all()
    items = [_to_reel_detail(db, r, current_user.id) for r in reels]
    return schemas.PaginatedReelDetailResponse(total=total, limit=limit, offset=offset, items=items)


@reels_router.get("/feed", response_model=schemas.PaginatedReelDetailResponse)
def get_reels_feed(
    limit: int = Query(10, ge=1, le=50),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """
    Infinite-scroll reel feed. Reverse-chronological with limit/offset —
    the same pagination style used everywhere else in this API — so the
    client advances `offset` by `limit` each time it scrolls to the next page.
    """
    viewer_id = current_user.id if current_user else None
    query = db.query(models.Reel).join(models.User, models.Reel.user_id == models.User.id)
    query = query.filter(_visible_authors_clause(db, viewer_id))
    query = query.filter(
        visible_reels_clause(db, viewer_id),
        models.Reel.upload_status == "PUBLISHED",
        models.Reel.video_url.isnot(None),
    )
    query = _exclude_not_interested(
        query, db, viewer_id, "reel", models.Reel.id
    )
    total = query.count()
    reels = query.order_by(models.Reel.created_at.desc()).offset(offset).limit(limit).all()
    items = [_to_reel_detail(db, r, viewer_id) for r in reels]
    return schemas.PaginatedReelDetailResponse(total=total, limit=limit, offset=offset, items=items)


@reels_router.get("/trending", response_model=schemas.PaginatedReelDetailResponse)
def get_trending_reels(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    days: int = Query(7, ge=1, le=90, description="Trending window, in days"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """
    Ranked by an engagement score (likes + valid watch sessions) within the
    trailing `days` window, rather than raw like count alone — a reel that
    gets watched heavily but isn't liked much can still surface, and vice versa.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)

    likes_subq = (
        db.query(
            models.Like.target_id.label("reel_id"),
            func.count(models.Like.id).label("like_score"),
        )
        .filter(
            models.Like.target_type == models.LikeTargetType.reel,
            models.Like.created_at >= since,
        )
        .group_by(models.Like.target_id)
        .subquery()
    )
    watch_subq = (
        db.query(
            models.WatchSession.reel_id.label("reel_id"),
            func.count(models.WatchSession.id).label("watch_score"),
        )
        .filter(
            models.WatchSession.is_valid.is_(True),
            models.WatchSession.started_at >= since,
        )
        .group_by(models.WatchSession.reel_id)
        .subquery()
    )

    score = func.coalesce(likes_subq.c.like_score, 0) + func.coalesce(watch_subq.c.watch_score, 0)

    viewer_id = current_user.id if current_user else None

    query = (
        db.query(models.Reel, score.label("score"))
        .join(models.User, models.Reel.user_id == models.User.id)
        .outerjoin(likes_subq, models.Reel.id == likes_subq.c.reel_id)
        .outerjoin(watch_subq, models.Reel.id == watch_subq.c.reel_id)
        .filter(score > 0)
.filter(_visible_authors_clause(db, viewer_id))
.filter(
    visible_reels_clause(db, viewer_id),
    models.Reel.upload_status == "PUBLISHED",
    models.Reel.video_url.isnot(None),
)
        .order_by(score.desc(), models.Reel.created_at.desc())
    )
    query = _exclude_not_interested(
        query, db, viewer_id, "reel", models.Reel.id
    )

    total = query.count()
    rows = query.offset(offset).limit(limit).all()
    items = [_to_reel_detail(db, reel, viewer_id) for reel, _score in rows]
    return schemas.PaginatedReelDetailResponse(total=total, limit=limit, offset=offset, items=items)


def get_reel_audience_options(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Choices used by the Share Reel audience picker."""
    reel = db.query(models.Reel).filter(models.Reel.id == reel_id).first()
    if reel is None:
        raise HTTPException(status_code=404, detail="Reel not found")
    if reel.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only manage your own reels")
    return {
        "audiences": [
            {"value": "everyone", "label": "Everyone"},
            {"value": "followers", "label": "Followers"},
            {"value": "close_friends", "label": "Close Friends"},
        ],
        "age_restrictions": [
            {"value": "below_18", "label": "All ages"},
            {"value": "18_plus", "label": "18+"},
        ],
    }


def get_reel(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    reel = _get_reel_or_404(db, reel_id)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    return _to_reel_detail(db, reel, viewer_id)


@reels_router.get("/uid/{reel_uid}", response_model=schemas.ReelDetailOut)
def get_reel_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Single reel by its public video_uid: same response and visibility
    rules as GET /api/reels/{reel_id}."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    return _to_reel_detail(db, reel, viewer_id)


def _validate_collaborator_ids(db: Session, owner: models.User, ids: list[int]) -> list[int]:
    """Collaborators must exist, not be the creator, and have no block with
    the creator either way (shown as not found). Returns ids de-duplicated."""
    ids = list(dict.fromkeys(ids))
    if len(ids) > MAX_REMIX_COLLABORATORS:
        raise HTTPException(status_code=400, detail=f"A maximum of {MAX_REMIX_COLLABORATORS} collaborators is allowed")
    if owner.id in ids:
        raise HTTPException(status_code=400, detail="The creator doesn't need to be added as a collaborator")
    if ids:
        found = {u.id for u in db.query(models.User.id).filter(
            models.User.id.in_(ids), models.User.is_active.is_(True)).all()}
        for uid in ids:
            if uid not in found or is_blocked(db, owner.id, uid):
                raise HTTPException(status_code=404, detail=f"User not found: {uid}")
    return ids


REMIX_EDIT_FIELDS = ("layout", "speed", "filter", "seconds", "max_duration_seconds", "audio_start_seconds")


def _apply_remix_edit(reel: models.Reel, edit: dict) -> None:
    """Remix editing: re-validate the Remix screen fields with the same rules
    as publishing (remix_service) and store them. Fields not sent keep their
    saved value; null resets to the default. Metadata only — the video file
    is not re-rendered. On a reel that isn't a remix these keys are ignored,
    exactly as before they existed, so existing Edit Info payloads keep
    working."""
    if reel.remixed_from_id is None:
        return
    remix_service.reject_layout(edit.get("layout"))   # remix layouts were removed
    audio_duration = reel.audio.duration_seconds if reel.audio is not None else None
    speed, filter_name, start = remix_service.validate_remix_params(
        edit.get("speed", reel.remix_speed),
        edit.get("filter", reel.remix_filter),
        edit.get("audio_start_seconds", reel.audio_start_seconds),
        audio_duration,
    )
    seconds, max_duration = remix_service.validate_remix_timing(
        edit.get("seconds", reel.remix_seconds),
        edit.get("max_duration_seconds", reel.remix_max_duration_seconds),
        audio_duration, start,
    )
    if reel.duration_seconds and reel.duration_seconds > max_duration + remix_service.DURATION_TOLERANCE_SECONDS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"This remix is {reel.duration_seconds:.1f}s, longer than max_duration_seconds {max_duration}")
    reel.remix_speed, reel.remix_filter = speed, filter_name
    reel.audio_start_seconds = start
    reel.remix_seconds = seconds if seconds is not None else (
        round(float(reel.duration_seconds), 2) if reel.duration_seconds else None)
    reel.remix_max_duration_seconds = max_duration


def _apply_reel_updates(
    db: Session, reel: models.Reel, updates: dict, current_user: models.User
) -> list:
    """Apply ReelUpdate fields (model_dump(exclude_unset=True)) to a reel.
    Shared by PUT /api/reels/{id} (Edit Info screen) and the remix publish
    caption screen. Does not commit; returns the new ReelTag rows to notify."""
    if "audio_id" in updates:
        audio_id = updates["audio_id"]
        if audio_id is not None:
            audio = db.query(models.Audio).filter(models.Audio.id == audio_id).first()
            if audio is None:
                raise HTTPException(status_code=404, detail="Audio not found")
            if audio_id != reel.audio_id:  # keeping the sound it already has is always fine
                content_audio_service.require_audio_usable(db, audio, current_user.id)
        reel.audio_id = audio_id

    if "caption" in updates:
        reel.caption = updates["caption"]
    if "title" in updates:
        reel.title = updates["title"]
    if "source" in updates and updates["source"] is not None:
        reel.source = updates["source"]

    if "language" in updates:
        language = updates["language"]
        reel.language = language.strip() if language else None

    if "hashtags" in updates:
        reel.hashtags = updates["hashtags"]
    if ("hashtags" in updates or "caption" in updates) and (
        (reel.upload_status or "PUBLISHED").upper() == "PUBLISHED"
    ):
        register_hashtags(db, reel.hashtags, reel.caption)

    if "ai_generated" in updates and updates["ai_generated"] is not None:
        reel.ai_generated = updates["ai_generated"]

    enum_fields = {
        "audience": "audience",
        "age_restriction": "age_restriction",
        "visibility": "visibility",
    }
    for payload_field, model_field in enum_fields.items():
        if payload_field in updates and updates[payload_field] is not None:
            reel_value = updates[payload_field]
            setattr(reel, model_field, reel_value.value)

    boolean_fields = (
        "comments_enabled",
        "hide_like_count",
        "hide_comments",
        "remixing_enabled",
        "downloads_enabled",
    )
    for field in boolean_fields:
        if field in updates and updates[field] is not None:
            setattr(reel, field, updates[field])

    if "editor_state" in updates:
        reel.editor_state = clip_service.keep_clips(
            reel.editor_state, editor_state_service.check_object(updates["editor_state"]))
        video_render_service.require_supported_filters(reel.editor_state)  # 400 before the commit

    if updates.get("location_id") is not None:
        loc_row = db.get(models.Location, updates["location_id"])
        if loc_row is None:
            raise HTTPException(status_code=404, detail=f"Location {updates['location_id']} not found")
        reel.location_name = loc_row.name
        reel.location_latitude = loc_row.latitude
        reel.location_longitude = loc_row.longitude
        reel.location_id = loc_row.id
    elif "location" in updates or "location_id" in updates:
        location = updates.get("location")
        if location is None:
            reel.location_name = None
            reel.location_latitude = None
            reel.location_longitude = None
            reel.location_id = None
        else:
            loc_row = find_or_create_location(
                db,
                name=location["name"],
                address=location.get("address"),
                city=location.get("city"),
                state=location.get("state"),
                country=location.get("country"),
                latitude=location.get("latitude"),
                longitude=location.get("longitude"),
                place_id=location.get("place_id"),
            )
            reel.location_name = loc_row.name
            reel.location_latitude = loc_row.latitude
            reel.location_longitude = loc_row.longitude
            reel.location_id = loc_row.id

    new_tags = []
    if updates.get("tag_user_ids") is not None:
        ids = list(dict.fromkeys(updates["tag_user_ids"]))
        existing = {
            tag.user_id: tag
            for tag in db.query(models.ReelTag).filter(models.ReelTag.reel_id == reel.id).all()
        }
        new_tags = tag_service.add_tags(
            db, "reel", reel, current_user, [(uid, None, None) for uid in ids]
        )
        for uid in set(existing) - set(ids):
            db.delete(existing[uid])

    if updates.get("collaborator_user_ids") is not None:
        ids = _validate_collaborator_ids(db, reel.user or current_user, updates["collaborator_user_ids"])
        current = {
            row.user_id: row
            for row in db.query(models.ReelCollaborator).filter(models.ReelCollaborator.reel_id == reel.id).all()
        }
        removed = set(current) - set(ids)
        if removed and db.query(models.ReelRevenueShare.id).filter(
            models.ReelRevenueShare.reel_id == reel.id, models.ReelRevenueShare.user_id.in_(removed)
        ).first() is not None:
            # revenue shares are never deleted implicitly
            raise HTTPException(status_code=409, detail="Update the revenue split before removing a collaborator who has a share")
        for uid in ids:
            if uid not in current:
                db.add(models.ReelCollaborator(reel_id=reel.id, user_id=uid))
        for uid in removed:
            db.delete(current[uid])

    return new_tags


async def update_reel(
    reel_id: int,
    payload: schemas.ReelUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Update the editable fields shown on the Reel Edit Info screen.

    Only the owner can edit. Omitted fields are preserved; nullable fields
    such as audio_id and location can be sent as null to clear them.
    Video/thumbnail file replacement remains handled by dedicated endpoints.
    """
    reel = _get_reel_or_404(db, reel_id)
    if reel.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update your own reels",
        )

    updates = payload.model_dump(exclude_unset=True)
    remix_edit = {key: updates.pop(key) for key in REMIX_EDIT_FIELDS if key in updates}
    if remix_edit:
        _apply_remix_edit(reel, remix_edit)
    new_tags = _apply_reel_updates(db, reel, updates, current_user)

    db.commit()
    if remix_edit or {"editor_state", "audio_id"} & set(updates):
        # Editing a published reel's edits / sound re-renders its file.
        await run_in_threadpool(video_render_service.refresh_after_edit, db, reel)
    await tag_service.notify_new_tags(db, "reel", reel.id, current_user, new_tags)
    if "caption" in updates and (reel.upload_status or "PUBLISHED").upper() == "PUBLISHED":
        # @mentions in an edited caption are recorded + notified (newly mentioned only)
        for user in sync_mentions(db, models.MentionTargetType.reel, reel.id, reel.caption, current_user.id):
            await notify_user(
                db, user_id=user.id, actor=current_user, notif_type=models.NotificationType.mention,
                message=f"{current_user.username} mentioned you in a reel", target_type="reel", target_id=reel.id,
            )
    db.refresh(reel)
    return _to_reel_detail(db, reel, current_user.id)


@reels_router.put("/uid/{reel_uid}/metadata", response_model=schemas.ReelDetailOut)
async def update_reel_metadata_by_uid(
    reel_uid: str,
    payload: schemas.ReelUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Update editable Reel fields using its public UID."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)

    if reel.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only update your own reels",
        )

    return await update_reel(reel.id, payload, db, current_user)


def delete_reel(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_or_404(db, reel_id)
    if reel.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only delete your own reels"
        )

    db.query(models.Like).filter(
        models.Like.target_type == models.LikeTargetType.reel,
        models.Like.target_id == reel_id,
    ).delete(synchronize_session=False)

    # Remove reel comments and their comment likes before deleting the reel.
    reel_comment_ids = [
        row[0] for row in db.query(models.Comment.id)
        .filter(models.Comment.reel_id == reel_id).all()
    ]
    if reel_comment_ids:
        db.query(models.Like).filter(
            models.Like.target_type == models.LikeTargetType.comment,
            models.Like.target_id.in_(reel_comment_ids),
        ).delete(synchronize_session=False)
        db.query(models.Comment).filter(
            models.Comment.parent_id.in_(reel_comment_ids)
        ).delete(synchronize_session=False)
        db.query(models.Comment).filter(
            models.Comment.id.in_(reel_comment_ids)
        ).delete(synchronize_session=False)

    # WatchSession.reel_id and SeriesReel.reel_id are real foreign keys
    # with no ON DELETE CASCADE — deleting a reel that anyone has ever
    # watched (very likely, since watch tracking is used throughout the
    # app) or that's part of a Series would otherwise hit a foreign key
    # violation on MySQL/InnoDB and 500. Clear them explicitly first, the
    # same way Like is handled above.
    db.query(models.WatchSession).filter(models.WatchSession.reel_id == reel_id).delete(
        synchronize_session=False
    )
    db.query(models.SeriesReel).filter(models.SeriesReel.reel_id == reel_id).delete(
        synchronize_session=False
    )
    # People tagged in the reel (reel_tags.reel_id is a RESTRICT foreign key):
    # any reel or remix with a tagged user used to answer 409 here.
    db.query(models.ReelTag).filter(models.ReelTag.reel_id == reel_id).delete(
        synchronize_session=False
    )
    # Audio.source_reel_id is nullable and only an optional "traced back
    # to" reference — null it out rather than deleting the Audio row
    # itself, since a bookmarked sound should survive its source reel
    # being removed.
    db.query(models.Audio).filter(models.Audio.source_reel_id == reel_id).update(
        {models.Audio.source_reel_id: None}, synchronize_session=False
    )

    # CreatorCollaborationRequest.reel_id is the last real foreign key into
    # reels, and the one that was still 500ing here: a reel that's ever been
    # the subject of a collaboration proposal couldn't be deleted at all.
    # The rows aren't dropped, because an accepted request may already have
    # paid out a CreatorEarning and that audit trail has to survive. Instead
    # the reel reference is nulled (the column is nullable by design — a
    # request can always stand alone as a general proposal), and anything
    # still pending is cancelled, since the reel it was proposing work on no
    # longer exists and accepting it would tag a collaborator onto nothing.
    db.query(models.CreatorCollaborationRequest).filter(
        models.CreatorCollaborationRequest.reel_id == reel_id,
        models.CreatorCollaborationRequest.status == models.CollaborationStatus.pending,
    ).update(
        {
            models.CreatorCollaborationRequest.status: models.CollaborationStatus.cancelled,
            models.CreatorCollaborationRequest.responded_at: datetime.now(timezone.utc),
        },
        synchronize_session=False,
    )
    db.query(models.CreatorCollaborationRequest).filter(
        models.CreatorCollaborationRequest.reel_id == reel_id
    ).update({models.CreatorCollaborationRequest.reel_id: None}, synchronize_session=False)

    # Bookmarks point at the reel informally (target_type/target_id), so
    # they don't raise a foreign key error — they just rot into entries that
    # render as blanks in GET /api/saved. Drop the SavedItem rows and their
    # collection memberships. Shares are deliberately left alone: a share is
    # a historical record of "I sent you this", not a live pointer.
    engagement.drop_saved_rows(db, models.SavedItemType.reel, reel_id)
    content_audio_service.drop_language_tracks(db, "reel", reel)

    video_url, thumbnail_url = reel.video_url, reel.thumbnail_url
    try:
        db.delete(reel)  # cascades collaborators + revenue splits via the ORM relationship
        db.commit()
    except IntegrityError:
        # Something still references the reel. Roll back so the cleanup
        # above doesn't get half-committed, leaving a reel that's had its
        # likes and comments stripped but is still there.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This reel can't be deleted because other records still reference it",
        )

    # Only unlink the media once the row is actually gone — deleting the
    # file first would leave a playable-looking reel with a dead video URL
    # if the commit failed.
    delete_media_file(video_url)
    if thumbnail_url:
        delete_media_file(thumbnail_url)
    return schemas.MessageResponse(message="Reel deleted")


# ---- Remix caption screen (the "New reel" screen after the Remix Camera):
# the same fields the normal reel upload / Edit Info screen supports.
REMIX_DETAIL_FIELDS = (
    "title", "hashtags", "tag_user_ids", "collaborator_user_ids",
    "location_id", "location_name", "location_address", "location_city", "location_state",
    "location_country", "location_latitude", "location_longitude", "location_place_id",
    "audience", "visibility", "age_restriction", "language", "ai_generated",
    "comments_enabled", "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled",
    "editor_state",
)
MAX_REMIX_COLLABORATORS = 10


def _remix_details_form(
    title: str | None = Form(default=None, description="Max 150 chars"),
    hashtags: str | None = Form(default=None, description='"travel,food" or JSON ["travel","food"] (max 30)'),
    tag_user_ids: str | None = Form(default=None, description='People tagged: "12,15" or JSON [12,15]'),
    collaborator_user_ids: str | None = Form(default=None, description='Collaborators: "12,15" or JSON [12,15] (max 10)'),
    location_id: str | None = Form(default=None, description="Saved location id (from location search)"),
    location_name: str | None = Form(default=None, description="Or a new location by name (+ fields below)"),
    location_address: str | None = Form(default=None),
    location_city: str | None = Form(default=None),
    location_state: str | None = Form(default=None),
    location_country: str | None = Form(default=None),
    location_latitude: str | None = Form(default=None, description="-90..90"),
    location_longitude: str | None = Form(default=None, description="-180..180"),
    location_place_id: str | None = Form(default=None),
    audience: str | None = Form(default=None, description="Same values as PUT /api/reels/uid/{reel_uid}/metadata"),
    visibility: str | None = Form(default=None, description="Same values as PUT /api/reels/uid/{reel_uid}/metadata"),
    age_restriction: str | None = Form(default=None, description="Same values as PUT /api/reels/uid/{reel_uid}/metadata"),
    language: str | None = Form(default=None, description="Max 50 chars"),
    ai_generated: str | None = Form(default=None, description="true | false"),
    comments_enabled: str | None = Form(default=None, description="true | false"),
    hide_like_count: str | None = Form(default=None, description="true | false"),
    hide_comments: str | None = Form(default=None, description="true | false"),
    remixing_enabled: str | None = Form(default=None, description="true | false"),
    downloads_enabled: str | None = Form(default=None, description="true | false"),
    editor_state: str | None = Form(default=None, description="JSON object (text overlays, stickers, ...)"),
) -> dict:
    """Optional caption-screen fields for the audio-remix publish endpoints."""
    values = dict(locals())
    return {k: v for k, v in values.items() if k in REMIX_DETAIL_FIELDS}


def require_title(value: str | None) -> str:
    """Reel titles are mandatory on every new reel (upload, draft publish,
    remix publish). Older reels without a title keep working."""
    title = (value or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title is required")
    if len(title) > 150:
        raise HTTPException(status_code=400, detail="title must be at most 150 characters")
    return title


def _form_id_list(raw: str | None, field_name: str) -> list[int]:
    """'12,15' or JSON [12, 15] -> [12, 15] (duplicates removed, order kept)."""
    if raw is not None and raw.strip().startswith("["):
        try:
            values = json.loads(raw)
        except ValueError:
            values = None
        if not isinstance(values, list) or any(isinstance(v, bool) or not isinstance(v, int) for v in values):
            raise HTTPException(status_code=400, detail=f"{field_name} must be a list of user ids, e.g. [12, 15]")
        ids = values
    else:
        ids = _parse_ids(raw, field_name)
    if any(i < 1 for i in ids):
        raise HTTPException(status_code=400, detail=f"{field_name} must contain positive user ids")
    return list(dict.fromkeys(ids))


def _form_hashtags(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    if raw.strip().startswith("["):
        try:
            values = json.loads(raw)
        except ValueError:
            values = None
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise HTTPException(status_code=400, detail='hashtags must be a JSON list of strings, e.g. ["travel","food"]')
        return values
    return [part for part in raw.replace(" ", ",").split(",") if part.strip()]


def _form_float(raw: str | None, field_name: str, low: float, high: float) -> float | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        value = float(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field_name} must be a number")
    if not low <= value <= high:
        raise HTTPException(status_code=400, detail=f"{field_name} must be between {low:g} and {high:g}")
    return value


def _validate_remix_details(
    db: Session, current_user: models.User, caption: str | None, raw: dict | None
) -> dict:
    """Validate every caption-screen field before the video is saved, so a bad
    field never leaves an orphan reel or file behind. Returns what
    _apply_remix_details needs after the reel exists."""
    raw = {k: (v.strip() if isinstance(v, str) else v) for k, v in (raw or {}).items()}
    raw = {k: v for k, v in raw.items() if v not in (None, "")}
    raw["title"] = require_title(raw.get("title"))
    data: dict = {}
    if caption is not None:
        data["caption"] = caption
    for key in ("title", "language", "audience", "visibility", "age_restriction", "ai_generated",
                "comments_enabled", "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled"):
        if key in raw:
            data[key] = raw[key]
    hashtags = _form_hashtags(raw.get("hashtags"))
    if hashtags is not None:
        data["hashtags"] = hashtags
    if "editor_state" in raw:
        data["editor_state"] = editor_state_service.parse_form_value(raw["editor_state"])
    tag_ids = _form_id_list(raw.get("tag_user_ids"), "tag_user_ids")
    if tag_ids:
        data["tag_user_ids"] = tag_ids
    try:
        updates = schemas.ReelUpdate(**data).model_dump(exclude_unset=True)
    except ValidationError as exc:
        err = exc.errors()[0]
        field = ".".join(str(part) for part in err.get("loc", ())) or "value"
        raise HTTPException(status_code=400, detail=f"{field}: {err.get('msg', 'invalid value')}")
    if "editor_state" in updates:
        updates["editor_state"] = editor_state_service.check_object(updates["editor_state"])
        video_render_service.require_supported_filters(updates["editor_state"])

    if tag_ids:
        # The remix doesn't exist yet, so only its owner matters for visibility.
        tag_service.assert_can_tag(db, current_user, "reel", SimpleNamespace(user=current_user), tag_ids)

    collaborator_ids = _validate_collaborator_ids(
        db, current_user, _form_id_list(raw.get("collaborator_user_ids"), "collaborator_user_ids"))

    location_id = None
    if "location_id" in raw:
        try:
            location_id = int(raw["location_id"])
        except ValueError:
            raise HTTPException(status_code=400, detail="location_id must be an integer")
    latitude = _form_float(raw.get("location_latitude"), "location_latitude", -90, 90)
    longitude = _form_float(raw.get("location_longitude"), "location_longitude", -180, 180)
    if len(raw.get("location_name", "")) > 255:
        raise HTTPException(status_code=400, detail="location_name must be at most 255 characters")
    location = None
    if location_id is not None or raw.get("location_name"):
        try:
            location = resolve_location_from_form(
                db, location_id=location_id, location_name=raw.get("location_name"),
                location_address=raw.get("location_address"), location_city=raw.get("location_city"),
                location_state=raw.get("location_state"), location_country=raw.get("location_country"),
                location_latitude=latitude, location_longitude=longitude,
                location_place_id=raw.get("location_place_id"),
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
    return {"updates": updates, "collaborator_ids": collaborator_ids, "location": location}


def _run_async(fn, *args, **kwargs) -> None:
    """Await a notification coroutine from the sync remix handlers (they run in
    FastAPI's worker threads)."""
    call = functools.partial(fn, *args, **kwargs)
    try:
        anyio.from_thread.run(call)
    except RuntimeError:  # not inside a worker thread (direct call)
        asyncio.run(call())


def _apply_remix_details(db: Session, remix: models.Reel, details: dict, current_user: models.User) -> None:
    """Store the validated caption-screen fields on the new remix, then send
    tag / mention notifications."""
    location = details.get("location")
    if location is not None:
        remix.location_id = location.id
        remix.location_name = location.name
        remix.location_latitude = location.latitude
        remix.location_longitude = location.longitude
    new_tags = _apply_reel_updates(db, remix, details.get("updates") or {}, current_user)
    for uid in details.get("collaborator_ids") or []:
        db.add(models.ReelCollaborator(reel_id=remix.id, user_id=uid))
    db.commit()
    newly_mentioned = sync_mentions(db, models.MentionTargetType.reel, remix.id, remix.caption, current_user.id)
    for user in newly_mentioned:
        _run_async(notify_user, db, user_id=user.id, actor=current_user,
                   notif_type=models.NotificationType.mention,
                   message=f"{current_user.username} mentioned you in a reel",
                   target_type="reel", target_id=remix.id)
    if new_tags:
        _run_async(tag_service.notify_new_tags, db, "reel", remix.id, current_user, new_tags)


def remix_reel_audio(
    reel_id: int,
    file: UploadFile,
    caption: str | None = Form(default=None),
    thumbnail: UploadFile | None = File(default=None),
    layout: str | None = Form(default=None, description="Removed: remix layouts are not supported (sending one answers 400)"),
    speed: float | None = Form(default=None, description="Recording speed: 0.5 | 1 (default) | 2"),
    filter: str | None = Form(default=None, description="Camera filter: natural (default) | warm | neon | raw"),
    audio_start_seconds: float | None = Form(default=None, description="Where in the track the clip starts (default 0)"),
    seconds: float | None = Form(default=None, description="Clip length picked on the Remix screen (default: the uploaded clip's length)"),
    max_duration_seconds: int | None = Form(default=None, description="Recording limit the Remix screen used (default: the track limit from remix_options)"),
    audio_source: str | None = Form(default=None, description="original (default: the original reel's sound) | library | voice"),
    audio_id: int | None = Form(default=None, gt=0, description="library: the sound's id. voice: your voice recording's id (or send voice_file)"),
    voice_file: UploadFile | None = File(default=None, description="voice: record / upload a voice clip (audio file, max 25 MB, 10 min)"),
    voice_title: str | None = Form(default=None, max_length=150),
    details: dict = Depends(_remix_details_form),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Creates a new reel that reuses an existing reel's audio — new visuals
    (the uploaded file), paired with the original via `remixed_from_id`,
    the same shape as a "use this audio" remix.
    """
    original = _get_reel_or_404(db, reel_id)
    return _create_audio_remix(db, original, file, caption, current_user, thumbnail,
                               layout=layout, speed=speed, filter_name=filter,
                               audio_start_seconds=audio_start_seconds, seconds=seconds,
                               max_duration_seconds=max_duration_seconds, details=details,
                               audio_source=audio_source, audio_id=audio_id,
                               voice_file=voice_file, voice_title=voice_title)


def get_reel_remixes(
    reel_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """All reels remixed from this one (models.Reel.remixed_from_id), newest
    first — the "N remixes" list a client shows under a reel's audio/remix
    button."""
    original = _get_reel_or_404(db, reel_id)
    viewer_id = current_user.id if current_user else None
    return _get_remixes_for_original(db, original, limit, offset, viewer_id)


def _create_audio_remix(
    db: Session,
    original: models.Reel,
    file: UploadFile,
    caption: str | None,
    current_user: models.User,
    thumbnail: UploadFile | None = None,
    *,
    layout: str | None = None,
    speed: float | None = None,
    filter_name: str | None = None,
    audio_start_seconds: float | None = None,
    seconds: float | None = None,
    max_duration_seconds: int | float | None = None,
    details: dict | None = None,
    audio_source: str | None = None,
    audio_id: int | None = None,
    voice_file: UploadFile | None = None,
    voice_title: str | None = None,
) -> schemas.ReelDetailOut:
    """Shared implementation for numeric and UID audio-remix endpoints.

    Audio source (`audio_source`, default `original` = the behaviour before
    this field existed):
      * original - the original reel's sound (its own soundtrack is
                   extracted with FFmpeg the first time it is remixed)
      * library  - `audio_id` of any sound you may use
      * voice    - your voice recording: `voice_file` upload, or `audio_id`
                   of one from POST /api/audio/voice
    Whatever the sound, the remix keeps `remixed_from_id` -> the original
    reel, so the original creator stays credited (remix_of).

    Remix Camera metadata: speed / filter / audio_start_seconds are
    validated against remix_service (the same lists the camera gets in the
    audio's remix_options) and stored on the new reel. The clip must fit in
    what's left of the track after audio_start_seconds (1s tolerance).

    The new reel gets its own video_uid and a thumbnail: the uploaded
    `thumbnail` image if sent, else a frame grabbed by FFmpeg, else the
    original reel's thumbnail (so the card is never blank). The owner can
    replace it later with POST /api/reels/uid/{video_uid}/thumbnail."""
    # Remix layouts were removed: a request that still sends one is refused
    # before anything is uploaded or saved.
    remix_service.reject_layout(layout)
    # Private account you don't follow -> 403, blocked -> 404 (checked
    # before anything else, so nothing is created or uploaded).
    remix_rules.require_author_visible(db, original.user, current_user.id)
    require_reel_viewable(db, original, current_user.id)
    remix_rules.require_reel_remixable(original, current_user.id)
    source = content_audio_service.normalize_source(audio_source, default="original")
    if source == "original" and (audio_id is not None or (voice_file is not None and voice_file.filename)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="audio_id / voice_file need audio_source=library or voice")
    if source == "library" and voice_file is not None and voice_file.filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="voice_file needs audio_source=voice")

    new_voice = None  # a voice clip uploaded with this request (removed again on failure)
    if source == "original":
        if original.audio_id is not None:
            # a remix of a remix: the sound's source reel may have remixing off
            content_audio_service.require_audio_usable(db, original.audio, current_user.id)
        else:
            # First remix of this reel: its own soundtrack becomes the
            # "Original Audio" sound (FFmpeg; falls back to the video file).
            created = content_audio_service.get_or_create_original_audio(db, reel=original, strict=False)
            original.audio_id = created.id
            db.add(original)
        audio = db.get(models.Audio, original.audio_id)
    else:
        audio = content_audio_service.resolve_audio(
            db, current_user, source, audio_id=audio_id, voice_file=voice_file, voice_title=voice_title)
        if source == "voice" and voice_file is not None and voice_file.filename:
            new_voice = audio

    def _discard_new_voice():
        if new_voice is not None:
            voice_url = new_voice.audio_url
            db.query(models.AudioWaveform).filter(models.AudioWaveform.audio_id == new_voice.id).delete()
            db.delete(new_voice)
            db.commit()
            delete_media_file(voice_url)

    try:
        remix_service.ensure_audio_media_info(db, audio)  # track length + waveform (commits)
        speed, filter_name, start = remix_service.validate_remix_params(
            speed, filter_name, audio_start_seconds, audio.duration_seconds
        )
        seconds, max_duration = remix_service.validate_remix_timing(
            seconds, max_duration_seconds, audio.duration_seconds, start
        )
        # Caption screen fields (title, hashtags, location, tags, collaborators,
        # settings): all validated before the upload is written.
        validated = _validate_remix_details(db, current_user, caption, details)
    except HTTPException:
        _discard_new_voice()
        raise
    caption = validated["updates"].get("caption", caption)

    url, kind = save_upload_file(file, "reels", allow_video=True)
    if kind != "video":
        delete_media_file(url)  # the file just sent in this request, not stored content
        _discard_new_voice()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Reels must be a video file"
        )
    duration_seconds = get_video_duration(url)
    try:
        remix_service.validate_clip_duration(duration_seconds, audio.duration_seconds, start)
        if duration_seconds is not None and duration_seconds > max_duration + remix_service.DURATION_TOLERANCE_SECONDS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Remix is {duration_seconds:.1f}s but max_duration_seconds is {max_duration}",
            )
    except HTTPException:
        delete_media_file(url)  # the file just sent in this request
        _discard_new_voice()
        raise
    if seconds is None and duration_seconds is not None:
        seconds = round(float(duration_seconds), 2)

    thumbnail_url = None
    if thumbnail is not None and thumbnail.filename:
        thumbnail_url, thumb_kind = save_upload_file(thumbnail, "thumbnails", allow_video=False)
        if thumb_kind != "image":
            delete_media_file(url)
            delete_media_file(thumbnail_url)
            _discard_new_voice()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Thumbnail must be an image file"
            )
    custom_thumbnail = thumbnail_url is not None
    if thumbnail_url is None:
        thumbnail_url = generate_video_thumbnail(url) or original.thumbnail_url

    remix = models.Reel(
        video_uid=str(uuid.uuid4()),
        upload_status="PUBLISHED",
        user_id=current_user.id,
        caption=caption,
        video_url=url,
        thumbnail_url=thumbnail_url,
        duration_seconds=duration_seconds,
        remixed_from_id=original.id,
        audio_id=audio.id,
        remix_speed=speed,
        remix_filter=filter_name,
        audio_start_seconds=start,
        remix_seconds=seconds,
        remix_max_duration_seconds=max_duration,
    )
    db.add(remix)
    db.flush()
    # Render the remix: the remixer's clip with speed, filter, the editor
    # state sent on the caption screen and the chosen sound (no layout).
    # Nothing is kept if FFmpeg can't produce it.
    remix.editor_state = (validated.get("updates") or {}).get("editor_state")
    try:
        render = video_render_service.apply_to_row(
            db, remix, source_url=url,
            regenerate_thumbnail=not custom_thumbnail and thumbnail_url != original.thumbnail_url)
    except video_render_service.RenderError as exc:
        db.rollback()
        delete_media_file(url)
        if custom_thumbnail or thumbnail_url != original.thumbnail_url:
            delete_media_file(thumbnail_url)
        _discard_new_voice()
        raise HTTPException(status_code=422, detail=f"Remix could not be rendered: {exc}")
    _apply_remix_details(db, remix, validated, current_user)  # commits
    if render is not None:
        video_render_service.record_job(db, remix, source_url=url, status="completed", result=render)
        db.commit()
    db.refresh(remix)
    return _to_reel_detail(db, remix, current_user.id)


def _get_remixes_for_original(
    db: Session,
    original: models.Reel,
    limit: int,
    offset: int,
    viewer_id: int | None,
) -> schemas.PaginatedReelDetailResponse:
    _require_author_visible(db, original.user, viewer_id)  # private / blocked original
    require_reel_viewable(db, original, viewer_id)
    query = db.query(models.Reel).join(models.User, models.Reel.user_id == models.User.id).filter(
        _visible_authors_clause(db, viewer_id),
        models.Reel.remixed_from_id == original.id,
        visible_reels_clause(db, viewer_id),
    )
    total = query.count()
    reels = query.order_by(models.Reel.created_at.desc()).offset(offset).limit(limit).all()
    items = [_to_reel_detail(db, reel, viewer_id) for reel in reels]
    return schemas.PaginatedReelDetailResponse(
        total=total, limit=limit, offset=offset, items=items
    )


@reels_router.post(
    "/uid/{reel_uid}/audio-remix",
    response_model=schemas.ReelDetailOut,
    status_code=status.HTTP_201_CREATED,
)
def remix_reel_audio_by_uid(
    reel_uid: str,
    file: UploadFile,
    caption: str | None = Form(default=None),
    thumbnail: UploadFile | None = File(default=None),
    layout: str | None = Form(default=None, description="Removed: remix layouts are not supported (sending one answers 400)"),
    speed: float | None = Form(default=None, description="Recording speed: 0.5 | 1 (default) | 2"),
    filter: str | None = Form(default=None, description="Camera filter: natural (default) | warm | neon | raw"),
    audio_start_seconds: float | None = Form(default=None, description="Where in the track the clip starts (default 0)"),
    seconds: float | None = Form(default=None, description="Clip length picked on the Remix screen (default: the uploaded clip's length)"),
    max_duration_seconds: int | None = Form(default=None, description="Recording limit the Remix screen used (default: the track limit from remix_options)"),
    audio_source: str | None = Form(default=None, description="original (default: the original reel's sound) | library | voice"),
    audio_id: int | None = Form(default=None, gt=0, description="library: the sound's id. voice: your voice recording's id (or send voice_file)"),
    voice_file: UploadFile | None = File(default=None, description="voice: record / upload a voice clip (audio file, max 25 MB, 10 min)"),
    voice_title: str | None = Form(default=None, max_length=150),
    details: dict = Depends(_remix_details_form),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Create a reel remix using the original reel's public video UID."""
    original = _get_reel_by_video_uid_or_404(db, reel_uid)
    return _create_audio_remix(db, original, file, caption, current_user, thumbnail,
                               layout=layout, speed=speed, filter_name=filter,
                               audio_start_seconds=audio_start_seconds, seconds=seconds,
                               max_duration_seconds=max_duration_seconds, details=details,
                               audio_source=audio_source, audio_id=audio_id,
                               voice_file=voice_file, voice_title=voice_title)


@reels_router.get(
    "/uid/{reel_uid}/remixes",
    response_model=schemas.PaginatedReelDetailResponse,
)
def get_reel_remixes_by_uid(
    reel_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """List remixes for a reel identified by its public video UID."""
    original = _get_reel_by_video_uid_or_404(db, reel_uid)
    viewer_id = current_user.id if current_user else None
    return _get_remixes_for_original(db, original, limit, offset, viewer_id)


@reels_router.get("/uid/{reel_uid}/remix-info")
def get_reel_remix_info_by_uid(
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Everything the Remix button needs for one reel, by UID: whether the
    viewer may remix it right now (and why not), how many visible remixes it
    has, and — when this reel is itself a remix — which reel it came from.

    Uses the same rules as POST /api/reels/uid/{reel_uid}/audio-remix
    (app/services/remix_rules.py) so `can_remix: true` here means that call
    will not be refused for permission reasons. Blocked -> 404, private
    account you don't follow -> 403, exactly like GET /api/reels/uid/{reel_uid}."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)

    can_remix, reason = True, None
    if viewer_id is None:
        can_remix, reason = False, "Login required to remix"
    else:
        try:
            remix_rules.require_reel_remixable(reel, viewer_id)
            if reel.audio_id is not None:
                remix_rules.require_audio_reusable(db, reel.audio, viewer_id)
        except HTTPException as exc:
            can_remix, reason = False, exc.detail

    remix_count = (
        db.query(func.count(models.Reel.id))
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(
            _visible_authors_clause(db, viewer_id),
            models.Reel.remixed_from_id == reel.id,
            visible_reels_clause(db, viewer_id),
        )
        .scalar()
        or 0
    )
    detail = _to_reel_detail(db, reel, viewer_id)
    return {
        "reel_uid": reel.video_uid,
        "remixing_enabled": bool(reel.remixing_enabled),
        "can_remix": can_remix,
        "reason": reason,
        "remix_count": int(remix_count),
        "is_remix": reel.remixed_from_id is not None,
        "remix_of": detail.remix_of.model_dump() if detail.remix_of else None,
        "audio_id": reel.audio_id,
        # Remix preview: same lists as before plus the track limit and
        # defaults (additive keys). The track is this reel's sound, or the
        # reel's own length when it has no sound yet (a first remix creates
        # the sound from it).
        "remix_options": _remix_preview_options(reel),
        # The saved Remix screen fields when this reel is a remix, else null.
        "remix_settings": _remix_settings(reel) if reel.remixed_from_id is not None else None,
    }


def _remix_preview_options(reel: models.Reel) -> dict:
    if reel.audio is not None:
        track = reel.audio.duration_seconds
    else:
        track = max(1, round(reel.duration_seconds)) if reel.duration_seconds else None
    return {
        "speeds": list(remix_service.REMIX_SPEEDS),
        "filters": list(remix_service.REMIX_FILTERS),
        "max_duration_seconds": remix_service.track_max_seconds(track),
        "track_duration_seconds": track,
        "default_speed": remix_service.DEFAULT_SPEED,
        "default_filter": remix_service.DEFAULT_FILTER,
    }


def _remix_settings(reel: models.Reel) -> dict:
    """The Remix screen fields as saved on a remix reel, in the screen's
    own field names (speed, seconds, ...)."""
    return {
        "speed": reel.remix_speed,
        "seconds": reel.remix_seconds,
        "max_duration_seconds": reel.remix_max_duration_seconds,
        "filter": reel.remix_filter,
        "audio_start_seconds": reel.audio_start_seconds,
        "thumbnail_url": reel.thumbnail_url,
        "caption": reel.caption,
    }


@reels_router.delete("/uid/{reel_uid}", response_model=schemas.MessageResponse)
def delete_reel_by_uid(
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """UID twin of DELETE /api/reels/{reel_id} — also how a creator deletes
    one of their remixes (a remix is a reel). Owner only (403 otherwise);
    same cleanup of likes, comments, saves etc. as the numeric route. The
    original reel of a remix is never touched."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    return delete_reel(reel.id, db, current_user)


# /api/videos/uid/{video_uid}/audio-remix and /remixes serve BOTH:
#   * a long video (models.Video) with that video_uid -> long-video audio remix
#     (JSON {"audio_id": n}; records which audio a user used on the video), and
#   * a reel with that video_uid -> the original reel remix behaviour (multipart
#     file + caption, creates a new reel), kept for existing clients.
# Reel and long-video UIDs are independent random ids, so one UID never
# matches both; the long video is checked first.

_VIDEO_UID_REMIX_DOC = {
    "requestBody": {
        "content": {
            "application/json": {
                "schema": {
                    "type": "object", "required": ["audio_id"],
                    "properties": {"audio_id": {"type": "integer", "minimum": 1}},
                },
                "example": {"audio_id": 12},
            },
            "multipart/form-data": {
                "schema": {
                    "type": "object", "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "thumbnail": {"type": "string", "format": "binary"},
                        "caption": {"type": "string"},
                        **{name: {"type": "string"} for name in (
                            "speed", "filter", "audio_start_seconds", "seconds",
                            "max_duration_seconds", "title", "hashtags",
                            "tag_user_ids", "collaborator_user_ids", "location_id", "location_name",
                            "location_address", "location_city", "location_state", "location_country",
                            "location_latitude", "location_longitude", "location_place_id", "audience",
                            "visibility", "age_restriction", "language", "ai_generated", "comments_enabled",
                            "hide_like_count", "hide_comments", "remixing_enabled", "downloads_enabled",
                            "editor_state")},
                    },
                },
            },
        },
        "description": "Long video UID: JSON {audio_id}. Reel UID (legacy alias): form-data file + caption.",
    }
}


def _long_video_remix_out(row, video, db: Session | None = None) -> dict:
    out = {"id": row.id, "video_uid": video.video_uid, "user_id": row.user_id,
           "audio_id": row.audio_id, "created_at": row.created_at,
           # additive: which source was picked (older rows: library)
           "audio_source": getattr(row, "audio_source", None) or "library",
           "audio_start_seconds": getattr(row, "audio_start_seconds", None)}
    if db is not None:
        out["audio"] = content_audio_service.audio_summary(db, db.get(models.Audio, row.audio_id))
        # attribution: the video stays its owner's; the remix is the remixer's
        remixer = db.get(models.User, row.user_id)
        owner = db.get(models.User, video.user_id)
        out["user"] = schemas.UserSummaryOut.model_validate(remixer).model_dump() if remixer else None
        out["original"] = {"video_uid": video.video_uid, "title": video.title,
                           "thumbnail_url": video.thumbnail_url,
                           "user": schemas.UserSummaryOut.model_validate(owner).model_dump() if owner else None}
    return out


def _visible_long_video_by_uid(db: Session, video_uid: str, viewer_id: int | None):
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if video is not None and not can_view_video(video, viewer_id):
        # Private / unpublished long videos look like they don't exist.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    return video


def _reel_for_video_uid_path_or_404(db: Session, video_uid: str) -> models.Reel:
    """Reel fallback for the /api/videos/uid/... remix paths: neither a long
    video nor a reel has this UID -> 404 "Video not found" (it's a video URL)."""
    reel = db.query(models.Reel).filter(models.Reel.video_uid == video_uid).first()
    if reel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    return reel


async def _long_video_audio_remix(db: Session, video: models.Video, request: Request,
                                  current_user: models.User) -> models.VideoAudioRemix:
    """Long video remix with any of the three audio sources.

    JSON (unchanged contract): {"audio_id": n} = library sound, plus the
    optional {"audio_source": "library" | "original" | "voice",
    "audio_start_seconds": s}. `original` = this video's own soundtrack
    (extracted with FFmpeg, credited to the video's creator); `voice` =
    audio_id of your voice recording. multipart/form-data takes the same
    fields plus `voice_file` to record / upload the voice clip in one call."""
    content_type = (request.headers.get("content-type") or "").lower()
    voice_file = None
    if content_type.startswith("multipart/form-data") or content_type.startswith("application/x-www-form-urlencoded"):
        form = await request.form()
        payload = {k: v for k, v in form.items() if isinstance(v, str) and v.strip() != ""}
        candidate = form.get("voice_file")
        voice_file = None if candidate is None or isinstance(candidate, str) else candidate
        if "audio_id" in payload:
            try:
                payload["audio_id"] = int(payload["audio_id"])
            except ValueError:
                payload["audio_id"] = None
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="audio_id must be a positive integer")
    else:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = None
        if not isinstance(payload, dict):
            payload = {}

    source = content_audio_service.normalize_source(payload.get("audio_source"), default="library")
    audio_id = payload.get("audio_id")
    if source == "library" or (source == "voice" and voice_file is None):
        if isinstance(audio_id, bool) or not isinstance(audio_id, int) or audio_id < 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="audio_id is required and must be a positive integer")
    elif source == "original" and audio_id is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="audio_id is not used with audio_source=original")
    if is_blocked(db, current_user.id, video.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    remix_rules.require_author_visible(db, video.user, current_user.id)

    def _work():
        audio = content_audio_service.resolve_audio(
            db, current_user, source, audio_id=audio_id if source != "original" else None,
            voice_file=voice_file, voice_title=payload.get("voice_title"), original_video=video,
        )
        try:
            start = content_audio_service.validate_start(audio, payload.get("audio_start_seconds"))
        except HTTPException:
            db.rollback()
            if voice_file is not None:
                delete_media_file(audio.audio_url)
            raise
        row = db.query(models.VideoAudioRemix).filter_by(video_id=video.id, user_id=current_user.id).first()
        if row is None:
            row = models.VideoAudioRemix(video_id=video.id, user_id=current_user.id, audio_id=audio.id)
            db.add(row)
        else:
            row.audio_id = audio.id
        row.audio_source = source
        row.audio_start_seconds = start
        db.commit()
        db.refresh(row)
        return row

    return await run_in_threadpool(_work)


@video_uid_remix_router.post(
    "/{video_uid}/audio-remix",
    status_code=status.HTTP_201_CREATED,
    summary="Long video: use an audio track (JSON). Reel UID: create a reel remix (form-data)",
    openapi_extra=_VIDEO_UID_REMIX_DOC,
)
async def remix_video_audio_by_uid(
    video_uid: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """**Long video UID** — body `{"audio_id": n}`: records that you used that
    audio on the video (one per user per video; calling again replaces it).
    Only for long videos you can see (public + published, or your own).

    **Reel UID** (legacy alias of POST /api/reels/uid/{reel_uid}/audio-remix) —
    form-data `file` (+ optional `caption`): creates a new reel that uses the
    original reel's sound."""
    video = _visible_long_video_by_uid(db, video_uid, current_user.id)
    if video is not None:
        row = await _long_video_audio_remix(db, video, request, current_user)
        return JSONResponse(status_code=status.HTTP_201_CREATED,
                            content=jsonable_encoder(_long_video_remix_out(row, video, db)))

    original = _reel_for_video_uid_path_or_404(db, video_uid)
    form = await request.form()
    file = form.get("file")
    if file is None or isinstance(file, str):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="file is required (form-data)")
    caption = form.get("caption")
    thumb = form.get("thumbnail")
    voice = form.get("voice_file")

    def _text(name):
        value = form.get(name)
        return value if isinstance(value, str) and value.strip() != "" else None

    def _number(name):
        value = _text(name)
        if value is None:
            return None
        try:
            return float(value)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{name} must be a number")

    def _int(name):
        value = _text(name)
        if value is None:
            return None
        try:
            number = int(value)
        except ValueError:
            number = 0
        if number < 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{name} must be a positive integer")
        return number

    remix = await run_in_threadpool(
        lambda: _create_audio_remix(
            db, original, file, caption if isinstance(caption, str) else None, current_user,
            None if thumb is None or isinstance(thumb, str) else thumb,
            layout=_text("layout"), speed=_number("speed"), filter_name=_text("filter"),
            audio_start_seconds=_number("audio_start_seconds"),
            seconds=_number("seconds"), max_duration_seconds=_number("max_duration_seconds"),
            details={name: _text(name) for name in REMIX_DETAIL_FIELDS},
            audio_source=_text("audio_source"), audio_id=_int("audio_id"),
            voice_file=None if voice is None or isinstance(voice, str) else voice,
            voice_title=_text("voice_title"),
        )
    )
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=jsonable_encoder(remix))


@video_uid_remix_router.delete(
    "/{video_uid}/audio-remix",
    summary="Long video: remove your audio remix",
)
def delete_video_audio_remix_by_uid(
    video_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Removes YOUR audio remix of this long video. Only the person who made
    a remix can remove it; the original video is never changed."""
    video = db.query(models.Video).filter(models.Video.video_uid == video_uid).first()
    if video is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Video not found")
    row = db.query(models.VideoAudioRemix).filter_by(video_id=video.id, user_id=current_user.id).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="You haven't remixed this video")
    db.delete(row)
    db.commit()
    return {"message": "Remix removed", "video_uid": video_uid}


@video_uid_remix_router.get(
    "/{video_uid}/remixes",
    summary="Long video: audio remixes. Reel UID: reels remixed from it",
)
def get_video_remixes_by_uid(
    video_uid: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """**Long video UID**: who used which audio on this video, newest first
    (`{total, limit, offset, items}`). Only for long videos you can see.

    **Reel UID** (legacy alias of GET /api/reels/uid/{reel_uid}/remixes):
    the reels remixed from it."""
    viewer_id = current_user.id if current_user else None
    video = _visible_long_video_by_uid(db, video_uid, viewer_id)
    if video is not None:
        q = db.query(models.VideoAudioRemix).filter_by(video_id=video.id)
        total = q.count()
        rows = q.order_by(models.VideoAudioRemix.created_at.desc(), models.VideoAudioRemix.id.desc()) \
            .offset(offset).limit(limit).all()
        return {"total": total, "limit": limit, "offset": offset,
                "items": [_long_video_remix_out(r, video, db) for r in rows]}
    original = _reel_for_video_uid_path_or_404(db, video_uid)
    return _get_remixes_for_original(db, original, limit, offset, viewer_id)


def save_reel(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_or_404(db, reel_id)
    require_reel_viewable(db, reel, current_user.id)
    _save_target(db, current_user.id, models.SavedItemType.reel, reel_id)
    return schemas.MessageResponse(message="Reel saved")


def unsave_reel(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    _unsave_target(db, current_user.id, models.SavedItemType.reel, reel_id)
    return schemas.MessageResponse(message="Reel unsaved")


# ==========================================================================
# Reel Tags — "I appear in this video" (tap-to-tag), same shape as Tag
# People on posts (post_details_routes.py) but scoped to reels via
# models.ReelTag. Not to be confused with ReelCollaborator (a co-creator
# credit, managed via POST /api/videos/:id/collaborators) — a reel can have
# both a tagged friend and a credited collaborator, and they're unrelated.
# ==========================================================================

def _all_reel_tags(db: Session, reel_id: int) -> list[models.ReelTag]:
    return (
        db.query(models.ReelTag)
        .filter(models.ReelTag.reel_id == reel_id)
        .order_by(models.ReelTag.tagged_at)
        .all()
    )


async def tag_reel_people(
    reel_id: int,
    payload: schemas.TagPeopleRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Same rules as tagging people on a post — see tag_service."""
    reel = _get_reel_or_404(db, reel_id)
    if reel.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can only tag people on your own reels"
        )

    created = tag_service.add_tags(
        db, "reel", reel, current_user,
        [(t.user_id, t.x_position, t.y_position) for t in payload.tags],
    )
    db.commit()
    await tag_service.notify_new_tags(db, "reel", reel.id, current_user, created)

    return schemas.ReelTagsResponse(message="Tagged", tags=_all_reel_tags(db, reel_id))


def get_reel_tags(
    reel_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    reel = _get_reel_or_404(db, reel_id)
    viewer_id = current_user.id if current_user else None
    _require_author_visible(db, reel.user, viewer_id)
    require_reel_viewable(db, reel, viewer_id)
    return schemas.ReelTagsResponse(
        message="", tags=tag_service.visible_tags(db, "reel", reel, viewer_id)
    )


def remove_reel_tag(
    reel_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_or_404(db, reel_id)
    tag = (
        db.query(models.ReelTag)
        .filter(models.ReelTag.reel_id == reel_id, models.ReelTag.user_id == user_id)
        .first()
    )
    if tag is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tag not found")

    # Same rule as post tags: the reel owner can remove any tag, and a
    # tagged person can untag themselves.
    if current_user.id != reel.user_id and current_user.id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the reel owner or the tagged user can remove this tag",
        )

    db.delete(tag)
    db.commit()
    return schemas.MessageResponse(message="Tag removed")

# Long-video feed/save/unsave/delete are implemented in video_parity_routes.py.
# Keep video_uid_remix_router here only for Reel audio-remix aliases.


# UID-based Reel save/unsave endpoints
@reels_router.post("/uid/{reel_uid}/save", response_model=schemas.MessageResponse)
def save_reel_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    _require_author_visible(db, reel.user, current_user.id)
    require_reel_viewable(db, reel, current_user.id)
    _save_target(db, current_user.id, models.SavedItemType.reel, reel.id)
    return schemas.MessageResponse(message="Reel saved")


@reels_router.delete("/uid/{reel_uid}/save", response_model=schemas.MessageResponse)
def unsave_reel_by_uid(
    reel_uid: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    require_reel_viewable(db, reel, current_user.id)
    _unsave_target(db, current_user.id, models.SavedItemType.reel, reel.id)
    return schemas.MessageResponse(message="Reel unsaved")


# UID routes for reel tags and the Share Reel audience picker (23 Dec): the
# numeric /api/reels/{reel_id}/... routes were removed — reels are addressed
# by video_uid only. Same rules and response formats as before.

@reels_router.get("/uid/{reel_uid}/audience-options")
def get_reel_audience_options_by_uid(
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Choices for the Share Reel audience picker. Owner only (403)."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    return get_reel_audience_options(reel.id, db, current_user)


@reels_router.post(
    "/uid/{reel_uid}/tags", response_model=schemas.ReelTagsResponse, status_code=status.HTTP_201_CREATED
)
async def tag_reel_people_by_uid(
    payload: schemas.TagPeopleRequest,
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Tag people on your reel (`{"tags": [{"user_id", "x_position", "y_position"}]}`).
    Same rules as tagging people on a post — see tag_service."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    return await tag_reel_people(reel.id, payload, db, current_user)


@reels_router.get("/uid/{reel_uid}/tags", response_model=schemas.ReelTagsResponse)
def get_reel_tags_by_uid(
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """People tagged on a reel the viewer can see."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    return get_reel_tags(reel.id, db, current_user)


@reels_router.delete("/uid/{reel_uid}/tags/{user_id}", response_model=schemas.MessageResponse)
def remove_reel_tag_by_uid(
    user_id: int = Path(..., gt=0),
    reel_uid: str = Path(..., min_length=1, max_length=64),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Remove a tag: the reel owner can remove any tag, a tagged user can untag themselves."""
    reel = _get_reel_by_video_uid_or_404(db, reel_uid)
    return remove_reel_tag(reel.id, user_id, db, current_user)
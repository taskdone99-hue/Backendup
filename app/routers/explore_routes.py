"""Explore search — the Explore screen: search box, tabs All / Accounts /
Videos / Posts / Reels, and the Filter & Sort sheet (Sort by: Top, Most
Viewed, Most Liked, Latest; Upload time: All Time, Today, Week, Month, Year).

GET /api/explore/search

Reuses the existing visibility rules (blocks / private accounts:
content_routes._visible_authors_clause; reel audience & schedule:
visible_reels_clause; long videos: visible_videos_clause) and the existing
engagement data (likes, video_likes, comments, video_comments, reel / video
"view" insight events, follows, profile_views). Different from
GET /api/search (search-bar dropdown: users / songs / places / hashtags) and
GET /api/content/search (your own content only); both are unchanged.
"""
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, case, cast, func, literal, or_, select
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user_optional
from app.database import get_db
from app.routers.content_routes import _visible_authors_clause
from app.services import remix_service
from app.services.long_video_visibility import visible_videos_clause
from app.services.privacy_service import blocked_user_ids
from app.services.video_settings_service import visible_reels_clause

router = APIRouter(prefix="/api/explore", tags=["Explore"])

Tab = Literal["all", "accounts", "videos", "posts", "reels"]
Sort = Literal["top", "most_viewed", "most_liked", "latest"]
UploadTime = Literal["all_time", "today", "week", "month", "year"]
# rolling windows ("Today" = last 24 hours)
WINDOWS = {"today": timedelta(days=1), "week": timedelta(days=7), "month": timedelta(days=30),
           "year": timedelta(days=365)}
# "Top" = engagement score: a comment counts more than a like, a like more than a view
W_VIEW, W_LIKE, W_COMMENT = 1, 3, 5


def _since(upload_time: str):
    window = WINDOWS.get(upload_time)
    return datetime.now(timezone.utc) - window if window else None


def _pattern(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _count_sq(column, group_col, *where, label="n"):
    return select(group_col.label("key"), func.count(column).label(label)).where(*where).group_by(group_col).subquery()


def _n(sq, name="n"):
    return func.coalesce(getattr(sq.c, name), 0)


def _page(query, page: int, limit: int):
    return query.offset((page - 1) * limit).limit(limit)


def _user_summary(user: models.User) -> schemas.UserSummaryOut:
    return schemas.UserSummaryOut.model_validate(user)


# ---------------------------------------------------------------- accounts

def _accounts_query(db: Session, q: str | None, viewer_id: int | None):
    U = models.User
    query = db.query(U).filter(U.is_active.is_(True), U.is_suspended.is_(False))
    if q:
        pat = _pattern(q)
        query = query.filter(or_(U.username.ilike(pat, escape="\\"), U.full_name.ilike(pat, escape="\\")))
    if viewer_id is not None:
        hidden = blocked_user_ids(db, viewer_id)
        if hidden:
            query = query.filter(U.id.notin_(hidden))
    return query


def _accounts(db, q, sort, page, limit, viewer_id, sort_basis):
    U = models.User
    base = _accounts_query(db, q, viewer_id)
    total = base.count()
    followers = _count_sq(models.Follow.id, models.Follow.following_id)
    views = _count_sq(models.ProfileView.id, models.ProfileView.profile_user_id)
    query = base.outerjoin(followers, followers.c.key == U.id).outerjoin(views, views.c.key == U.id) \
        .add_columns(_n(followers).label("followers"))
    if sort == "latest":
        query = query.order_by(U.created_at.desc(), U.id.desc())
    elif sort == "most_viewed":
        sort_basis["accounts"] = "profile_views"
        query = query.order_by(_n(views).desc(), _n(followers).desc(), U.id.asc())
    else:
        if sort == "most_liked":
            sort_basis["accounts"] = "followers"  # accounts aren't liked; most followed first
        relevance = literal(0)
        if q:
            ql = q.lower()
            relevance = case((func.lower(U.username) == ql, 0),
                             (func.lower(U.username).like(f"{_pattern(ql)[1:]}", escape="\\"), 1), else_=2)
        query = query.order_by(relevance.asc(), _n(followers).desc(), U.id.asc())
    rows = _page(query, page, limit).all()
    users = [u for u, _ in rows]
    ids = [u.id for u in users]
    following = set()
    if viewer_id is not None and ids:
        following = {r[0] for r in db.query(models.Follow.following_id).filter(
            models.Follow.follower_id == viewer_id, models.Follow.following_id.in_(ids)).all()}
    verified = remix_service.verified_user_ids(db, ids)
    categories = {c.user_id: c for c in db.query(models.UserContentCategory).filter(
        models.UserContentCategory.user_id.in_(ids)).all()} if ids else {}
    items = []
    for user, n_followers in rows:
        cat = categories.get(user.id)
        category = (cat.custom_category or cat.category) if cat is not None else user.business_category
        items.append(schemas.ExploreAccountOut(
            id=user.id, username=user.username, full_name=user.full_name, avatar_url=user.avatar_url,
            category=category, is_verified=user.id in verified, is_private=bool(user.is_private),
            followers_count=n_followers, is_following=user.id in following,
        ))
    return schemas.ExploreAccountsSection(total=total, has_more=page * limit < total, items=items)


# ---------------------------------------------------------------- reels

def _reels_query(db, q, since, viewer_id):
    R, U = models.Reel, models.User
    query = (
        db.query(R).join(U, R.user_id == U.id)
        .filter(_visible_authors_clause(db, viewer_id), visible_reels_clause(db, viewer_id))
        .filter(or_(R.upload_status.is_(None), func.upper(R.upload_status) == "PUBLISHED"))
        .filter(U.is_active.is_(True), U.is_suspended.is_(False))
    )
    if q:
        pat = _pattern(q)
        query = query.filter(or_(R.caption.ilike(pat, escape="\\"), R.title.ilike(pat, escape="\\"),
                                 U.username.ilike(pat, escape="\\"), U.full_name.ilike(pat, escape="\\")))
    if since is not None:
        query = query.filter(R.created_at >= since)
    return query


def _reels(db, q, since, sort, page, limit, viewer_id):
    R, E, L, C = models.Reel, models.ReelInsightEvent, models.Like, models.Comment
    base = _reels_query(db, q, since, viewer_id)
    total = base.count()
    views = _count_sq(E.id, E.reel_id, E.event_type == "view")
    likes = _count_sq(L.id, L.target_id, L.target_type == models.LikeTargetType.reel)
    comments = _count_sq(C.id, C.reel_id, C.reel_id.isnot(None))
    query = base.outerjoin(views, views.c.key == R.id).outerjoin(likes, likes.c.key == R.id) \
        .outerjoin(comments, comments.c.key == R.id) \
        .add_columns(_n(views).label("v"), _n(likes).label("l"), _n(comments).label("c"))
    order = {
        "latest": [R.created_at.desc()],
        "most_viewed": [_n(views).desc(), R.created_at.desc()],
        "most_liked": [_n(likes).desc(), R.created_at.desc()],
        "top": [(W_VIEW * _n(views) + W_LIKE * _n(likes) + W_COMMENT * _n(comments)).desc(), R.created_at.desc()],
    }[sort]
    rows = _page(query.order_by(*order, R.id.desc()), page, limit).all()
    items = [schemas.ExploreReelOut(
        id=r.id, video_uid=r.video_uid, thumbnail_url=r.thumbnail_url, video_url=r.video_url, caption=r.caption,
        duration_seconds=r.duration_seconds, created_at=r.created_at, user=_user_summary(r.user),
        views_count=v, likes_count=l, comments_count=c) for r, v, l, c in rows]
    return schemas.ExploreReelsSection(total=total, has_more=page * limit < total, items=items)


# ---------------------------------------------------------------- posts

def _posts_query(db, q, since, viewer_id):
    P, U = models.Post, models.User
    query = db.query(P).join(U, P.user_id == U.id).filter(
        _visible_authors_clause(db, viewer_id), U.is_active.is_(True), U.is_suspended.is_(False))
    if q:
        pat = _pattern(q)
        tagged = (select(models.PostHashtag.post_id).join(models.Hashtag, models.Hashtag.id == models.PostHashtag.hashtag_id)
                  .where(models.Hashtag.name.ilike(_pattern(q.lstrip("#")), escape="\\")))
        query = query.filter(or_(P.caption.ilike(pat, escape="\\"), U.username.ilike(pat, escape="\\"),
                                 U.full_name.ilike(pat, escape="\\"), P.id.in_(tagged)))
    if since is not None:
        query = query.filter(P.created_at >= since)
    return query


def _posts(db, q, since, sort, page, limit, viewer_id, sort_basis):
    P, L, C, M = models.Post, models.Like, models.Comment, models.PostMedia
    base = _posts_query(db, q, since, viewer_id)
    total = base.count()
    likes = _count_sq(L.id, L.target_id, L.target_type == models.LikeTargetType.post)
    comments = _count_sq(C.id, C.post_id, C.post_id.isnot(None))
    media = _count_sq(M.id, M.post_id)
    query = base.outerjoin(likes, likes.c.key == P.id).outerjoin(comments, comments.c.key == P.id) \
        .outerjoin(media, media.c.key == P.id) \
        .add_columns(_n(likes).label("l"), _n(comments).label("c"), _n(media).label("m"))
    engagement = (W_LIKE * _n(likes) + W_COMMENT * _n(comments)).desc()
    if sort == "most_viewed":
        sort_basis["posts"] = "engagement"  # posts have no view tracking
    order = {"latest": [P.created_at.desc()], "most_liked": [_n(likes).desc(), P.created_at.desc()],
             "most_viewed": [engagement, P.created_at.desc()], "top": [engagement, P.created_at.desc()]}[sort]
    rows = _page(query.order_by(*order, P.id.desc()), page, limit).all()
    items = [schemas.ExplorePostOut(
        id=p.id, media_url=p.media_url, media_type=getattr(p.media_type, "value", p.media_type),
        media_count=max(1, m), caption=p.caption, created_at=p.created_at, user=_user_summary(p.user),
        likes_count=l, comments_count=c) for p, l, c, m in rows]
    return schemas.ExplorePostsSection(total=total, has_more=page * limit < total, items=items)


# ---------------------------------------------------------------- long videos

def _videos_query(db, q, since, viewer_id):
    Vd, U = models.Video, models.User
    query = db.query(Vd).join(U, Vd.user_id == U.id).filter(
        visible_videos_clause(viewer_id), _visible_authors_clause(db, viewer_id),
        U.is_active.is_(True), U.is_suspended.is_(False))
    if q:
        pat = _pattern(q)
        query = query.filter(or_(Vd.title.ilike(pat, escape="\\"), Vd.description.ilike(pat, escape="\\"),
                                 cast(Vd.tags, String).ilike(pat, escape="\\"), U.username.ilike(pat, escape="\\"),
                                 U.full_name.ilike(pat, escape="\\")))
    if since is not None:
        query = query.filter(Vd.created_at >= since)
    return query


def _videos(db, q, since, sort, page, limit, viewer_id):
    Vd, E, L, C = models.Video, models.VideoInsightEvent, models.VideoLike, models.VideoComment
    base = _videos_query(db, q, since, viewer_id)
    total = base.count()
    views = _count_sq(E.id, E.video_id, E.event_type == "view")
    likes = _count_sq(L.id, L.video_id)
    comments = _count_sq(C.id, C.video_id)
    query = base.outerjoin(views, views.c.key == Vd.id).outerjoin(likes, likes.c.key == Vd.id) \
        .outerjoin(comments, comments.c.key == Vd.id) \
        .add_columns(_n(views).label("v"), _n(likes).label("l"), _n(comments).label("c"))
    order = {
        "latest": [Vd.created_at.desc()],
        "most_viewed": [_n(views).desc(), Vd.created_at.desc()],
        "most_liked": [_n(likes).desc(), Vd.created_at.desc()],
        "top": [(W_VIEW * _n(views) + W_LIKE * _n(likes) + W_COMMENT * _n(comments)).desc(), Vd.created_at.desc()],
    }[sort]
    rows = _page(query.order_by(*order, Vd.id.desc()), page, limit).all()
    items = [schemas.ExploreVideoOut(
        id=v.id, video_uid=v.video_uid, title=v.title, thumbnail_url=v.thumbnail_url,
        duration_seconds=v.duration_seconds, created_at=v.created_at, user=_user_summary(v.user),
        views_count=nv, likes_count=nl, comments_count=nc) for v, nv, nl, nc in rows]
    return schemas.ExploreVideosSection(total=total, has_more=page * limit < total, items=items)


# ---------------------------------------------------------------- endpoint

@router.get("/search", response_model=schemas.ExploreSearchResponse)
def explore_search(
    q: str | None = Query(None, max_length=100, description="Search text. Empty = browse Explore with the filters"),
    tab: Tab = Query("all", description="all | accounts | videos | posts | reels"),
    sort: Sort = Query("top", description="top (engagement) | most_viewed | most_liked | latest"),
    upload_time: UploadTime = Query("all_time", description="all_time | today (24h) | week | month | year"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=50, description="Items per section"),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Explore screen search and Filter & Sort.

    - tab=all: every section (accounts, videos, posts, reels), each paged by
      page / limit. A specific tab returns only that section.
    - sort / upload_time apply to videos, posts and reels. Accounts aren't
      uploads, so upload_time doesn't filter them; their sort is: top =
      best name match then most followers, most_viewed = profile views,
      most_liked = most followers, latest = newest accounts (see sort_basis).
    - counts: matches per tab with the same q / upload_time (for tab badges).
    - Visibility: blocked users, private accounts you don't follow, reel
      audience / schedule settings and unpublished or private videos are
      never shown. Public; send a token for Follow / Following state.
    """
    viewer_id = current_user.id if current_user else None
    q = (q or "").strip() or None
    since = _since(upload_time)
    sort_basis: dict[str, str] = {}
    out = schemas.ExploreSearchResponse(
        query=q, tab=tab, sort=sort, upload_time=upload_time, page=page, limit=limit,
        counts=schemas.ExploreCounts(
            accounts=_accounts_query(db, q, viewer_id).count(),
            videos=_videos_query(db, q, since, viewer_id).count(),
            posts=_posts_query(db, q, since, viewer_id).count(),
            reels=_reels_query(db, q, since, viewer_id).count(),
        ),
    )
    if tab in ("all", "accounts"):
        out.accounts = _accounts(db, q, sort, page, limit, viewer_id, sort_basis)
    if tab in ("all", "videos"):
        out.videos = _videos(db, q, since, sort, page, limit, viewer_id)
    if tab in ("all", "posts"):
        out.posts = _posts(db, q, since, sort, page, limit, viewer_id, sort_basis)
    if tab in ("all", "reels"):
        out.reels = _reels(db, q, since, sort, page, limit, viewer_id)
    out.sort_basis = sort_basis
    return out

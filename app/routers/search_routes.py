"""
Instagram-style unified search — GET /api/search?q=...&type=....

Searches across users (username/user id), songs (Audio title/artist),
locations (Location name/city/address, via the existing
location_service.search_locations) and hashtags (Hashtag name, the same
rows hashtag_routes serves) in one call. `type=all` returns all four
groups (capped to `limit` items each, for a search-bar dropdown);
`type=users|songs|locations|hashtags` returns one fully paginated list.
"""

from typing import Literal, Union

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.auth import get_current_user
from app.routers.user_routes import _is_following, _get_user_or_404
from app.services.hashtag_service import hashtag_posts_count
from app.services.location_service import search_locations
from app.services.search_service import search_hashtags, search_songs, search_users

router = APIRouter(prefix="/api/search", tags=["search"])


def _hashtag_items(db: Session, rows) -> list[schemas.HashtagOut]:
    """Same shape (and same post-count source) as GET /api/hashtags/following."""
    return [
        schemas.HashtagOut(name=h.name, posts_count=hashtag_posts_count(db, h)) for h in rows
    ]


@router.get(
    "",
    response_model=Union[
        schemas.SearchAllResult,
        schemas.PaginatedSearchUsersResponse,
        schemas.PaginatedSearchSongsResponse,
        schemas.PaginatedLocationSearchResponse,
        schemas.PaginatedHashtagsResponse,
    ],
)
def search(
    q: str = Query(..., min_length=1, description="Search text"),
    type: Literal["all", "users", "songs", "locations", "hashtags"] = Query(
        "all", description="Which category to search"
    ),
    limit: int = Query(10, ge=1, le=50, description="Max results per category"),
    offset: int = Query(0, ge=0, description="Ignored when type=all"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Case-insensitive substring search.

    - `type=all` (default): grouped `{"users": [...], "songs": [...],
      "locations": [...], "hashtags": [...]}`, each capped to `limit` (no
      `offset` — meant for a live search-bar dropdown, not a paginated
      results page).
    - `type=users` / `type=songs` / `type=locations` / `type=hashtags`: one
      fully paginated list for that category, with `total`/`limit`/`offset`.
      Hashtag items are `{name, posts_count}` (a leading '#' in `q` is
      ignored); posts for a hashtag are at GET /api/hashtags/{name}/posts.
    """
    if type == "users":
        total, rows = search_users(db, q, limit, offset)
        items = []
        for user in rows:
            out = schemas.SearchUserOut.model_validate(user)
            if user.id != current_user.id:
                out.is_following = _is_following(db, current_user.id, user.id)
            items.append(out)
        return schemas.PaginatedSearchUsersResponse(total=total, limit=limit, offset=offset, items=items)

    if type == "songs":
        total, rows = search_songs(db, q, limit, offset, viewer_id=current_user.id)
        items = [_song_out(db, *r) for r in rows]
        return schemas.PaginatedSearchSongsResponse(total=total, limit=limit, offset=offset, items=items)

    if type == "locations":
        total, rows = search_locations(db, q, limit, offset)
        items = [schemas.LocationOut.model_validate(r) for r in rows]
        return schemas.PaginatedLocationSearchResponse(total=total, limit=limit, offset=offset, items=items)

    if type == "hashtags":
        total, rows = search_hashtags(db, q, limit, offset)
        return schemas.PaginatedHashtagsResponse(
            total=total, limit=limit, offset=offset, items=_hashtag_items(db, rows)
        )

    # type == "all": grouped, capped to `limit` each, no offset.
    _, user_rows = search_users(db, q, limit, 0)
    _, song_rows = search_songs(db, q, limit, 0, viewer_id=current_user.id)
    _, location_rows = search_locations(db, q, limit, 0)
    _, hashtag_rows = search_hashtags(db, q, limit, 0)

    user_items = []
    for user in user_rows:
        out = schemas.SearchUserOut.model_validate(user)
        if user.id != current_user.id:
            out.is_following = _is_following(db, current_user.id, user.id)
        user_items.append(out)

    return schemas.SearchAllResult(
        users=user_items,
        songs=[_song_out(db, *r) for r in song_rows],
        locations=[schemas.LocationOut.model_validate(r) for r in location_rows],
        hashtags=_hashtag_items(db, hashtag_rows),
    )


def _song_out(db: Session, audio: models.Audio, can_use, reason) -> schemas.SearchSongOut:
    out = schemas.SearchSongOut.model_validate(audio)
    out.audio_source = audio.audio_source
    out.can_use, out.unavailable_reason = can_use, reason
    if audio.audio_source in ("original", "voice"):
        owner = audio.created_by
        reel = db.get(models.Reel, audio.source_reel_id) if audio.source_reel_id else None
        if owner is None and reel is not None:
            owner = reel.user
        if owner is not None:
            out.owner_id, out.owner_username = owner.id, owner.username
        if reel is not None:
            out.original_reel_uid = reel.video_uid
    return out


# ==========================================================================
# Recent search — the search bar's "Recent" list. Capped per user so it
# can't grow forever; oldest entries fall off once the cap is hit (see
# MAX_RECENT_SEARCHES below), same idea as hashtag_service's
# MAX_HASHTAGS_PER_POST cap.
# ==========================================================================

MAX_RECENT_SEARCHES = 50


@router.get("/recent", response_model=schemas.PaginatedRecentSearchResponse)
def get_recent_searches(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.RecentSearch).filter(models.RecentSearch.user_id == current_user.id)
    total = query.count()
    rows = (
        query.order_by(models.RecentSearch.created_at.desc(), models.RecentSearch.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    items = [schemas.RecentSearchOut.model_validate(r) for r in rows]
    return schemas.PaginatedRecentSearchResponse(total=total, limit=limit, offset=offset, items=items)


@router.post("/recent", response_model=schemas.RecentSearchOut, status_code=status.HTTP_201_CREATED)
def add_recent_search(
    payload: schemas.RecentSearchCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if payload.target_user_id is not None:
        _get_user_or_404(db, payload.target_user_id)
        existing = (
            db.query(models.RecentSearch)
            .filter(
                models.RecentSearch.user_id == current_user.id,
                models.RecentSearch.target_user_id == payload.target_user_id,
            )
            .first()
        )
    else:
        existing = (
            db.query(models.RecentSearch)
            .filter(
                models.RecentSearch.user_id == current_user.id,
                models.RecentSearch.query_text == payload.query_text,
            )
            .first()
        )

    if existing is not None:
        # Bump it to the top instead of leaving a stale duplicate — same
        # "re-searching something moves it back to the top" behavior as
        # Instagram's own recents list.
        db.delete(existing)
        db.commit()

    entry = models.RecentSearch(
        user_id=current_user.id,
        query_text=payload.query_text,
        target_user_id=payload.target_user_id,
    )
    db.add(entry)
    db.commit()

    oldest_ids = [
        row.id
        for row in db.query(models.RecentSearch.id)
        .filter(models.RecentSearch.user_id == current_user.id)
        .order_by(models.RecentSearch.created_at.desc(), models.RecentSearch.id.desc())
        .offset(MAX_RECENT_SEARCHES)
        .all()
    ]
    if oldest_ids:
        db.query(models.RecentSearch).filter(models.RecentSearch.id.in_(oldest_ids)).delete(
            synchronize_session=False
        )
        db.commit()

    db.refresh(entry)
    return schemas.RecentSearchOut.model_validate(entry)


@router.delete("/recent", response_model=schemas.MessageResponse)
def clear_recent_searches(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    db.query(models.RecentSearch).filter(models.RecentSearch.user_id == current_user.id).delete()
    db.commit()
    return schemas.MessageResponse(message="Recent searches cleared")
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user, get_current_user_optional
from app.database import get_db
from app.services import geocoding_service, location_service
from app.services.location_service import search_locations
from app.services.video_settings_service import visible_reels_clause
from app.services.geocoding_service import (
    GeocodingError,
    GeocodingNotConfigured,
)

router = APIRouter(
    prefix="/api/locations",
    tags=["Locations"],
)


def _place_to_dict(place):
    return {
        "place_id": place.place_id,
        "name": place.name,
        "address": place.address,
        "city": place.city,
        "state": place.state,
        "country": place.country,
        "latitude": place.latitude,
        "longitude": place.longitude,
        "provider": place.provider,
    }


def _location_to_dict(location):
    return {
        "id": location.id,
        "place_id": location.place_id,
        "name": location.name,
        "address": location.address,
        "city": location.city,
        "state": location.state,
        "country": location.country,
        "latitude": location.latitude,
        "longitude": location.longitude,
    }


# -------------------------------------------------------------------
# Nearby saved locations
# Public endpoint: nearby tests and location discovery do not require
# the user to be logged in.
# -------------------------------------------------------------------

@router.get("/nearby")
def get_nearby_locations(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(5, gt=0, le=500),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    total, rows = location_service.find_nearby_locations(
        db,
        latitude=latitude,
        longitude=longitude,
        radius_km=radius_km,
        limit=limit,
        offset=offset,
    )

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                **_location_to_dict(location),
                "distance_km": round(distance_km, 4),
            }
            for location, distance_km in rows
        ],
    }


# -------------------------------------------------------------------
# Search locations already saved in this app (restored).
# Public, like /nearby. This is the ONLY route here that uses
# search_locations; /places/search below never touches it.
# -------------------------------------------------------------------

@router.get("/search", summary="Search locations already saved in this app")
def search_saved_locations(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """Matches saved locations by name, city or address. For real-world
    places that may not be saved yet, use /places/search."""
    total, rows = search_locations(db, q.strip(), limit, offset)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_location_to_dict(location) for location in rows],
    }


# -------------------------------------------------------------------
# Search real-world places through Google or OpenStreetMap Nominatim
# (external provider only — never the saved-locations search above)
# -------------------------------------------------------------------

@router.get("/places/search")
def search_real_world_places(
    q: str = Query(..., min_length=2, max_length=200),
    latitude: float | None = Query(None, ge=-90, le=90),
    longitude: float | None = Query(None, ge=-180, le=180),
    limit: int = Query(5, ge=1, le=20),
    current_user: models.User = Depends(get_current_user),
):
    query = q.strip()

    if not query:
        raise HTTPException(
            status_code=400,
            detail="Search query cannot be empty",
        )

    if (latitude is None) != (longitude is None):
        raise HTTPException(
            status_code=400,
            detail="Latitude and longitude must be provided together",
        )

    try:
        places = geocoding_service.search_places(
            query,
            latitude=latitude,
            longitude=longitude,
            limit=limit,
        )

        return {
            "total": len(places),
            "items": [_place_to_dict(place) for place in places],
        }

    except GeocodingNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc

    except GeocodingError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# -------------------------------------------------------------------
# Reverse geocoding
# Does not save the returned place in the database.
# -------------------------------------------------------------------

@router.get("/reverse-geocode")
def reverse_geocode_location(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    current_user: models.User = Depends(get_current_user),
):
    try:
        place = geocoding_service.reverse_geocode(
            latitude,
            longitude,
        )

        if place is None:
            raise HTTPException(
                status_code=404,
                detail="No address found for these coordinates",
            )

        return _place_to_dict(place)

    except GeocodingNotConfigured as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc

    except GeocodingError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# -------------------------------------------------------------------
# Save a selected provider result as an app location.
# Duplicate provider place_ids return the existing location.
# -------------------------------------------------------------------

@router.post("", status_code=status.HTTP_201_CREATED)
def create_location(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    name = payload.get("name")

    if not isinstance(name, str) or not name.strip():
        raise HTTPException(
            status_code=400,
            detail="Location name is required",
        )

    name = name.strip()

    def optional_text(field, max_length):
        value = payload.get(field)
        if value is None:
            return None
        if not isinstance(value, str):
            raise HTTPException(
                status_code=400,
                detail=f"{field} must be a string",
            )
        value = value.strip()
        return value[:max_length] or None

    def optional_coordinate(field, minimum, maximum):
        value = payload.get(field)
        if value is None:
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail=f"{field} must be a valid number",
            )
        if not minimum <= value <= maximum:
            raise HTTPException(
                status_code=400,
                detail=f"{field} is out of range",
            )
        return value

    latitude = optional_coordinate("latitude", -90, 90)
    longitude = optional_coordinate("longitude", -180, 180)

    if (latitude is None) != (longitude is None):
        raise HTTPException(
            status_code=400,
            detail="Latitude and longitude must be provided together",
        )

    place_id = optional_text("place_id", 255)

    try:
        location = location_service.find_or_create_location(
            db,
            name=name,
            address=optional_text("address", 500),
            city=optional_text("city", 100),
            state=optional_text("state", 100),
            country=optional_text("country", 100),
            latitude=latitude,
            longitude=longitude,
            place_id=place_id,
        )

        return _location_to_dict(location)

    except Exception:
        db.rollback()
        raise


# -------------------------------------------------------------------
# Existing location reels endpoint — preserved
# -------------------------------------------------------------------

@router.get("/{location_id}/reels")
def get_location_reels(
    location_id: int,
    limit: int | None = Query(None, ge=1, le=100, description="Optional page size; omit for all"),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Reels tagged at a location. Public: works logged out (public
    accounts' public reels only). Logged in, you also see reels you may see
    through follows, close friends or ownership. Private accounts you don't
    follow, blocked users, private/members-only, audience-restricted and
    scheduled-but-unpublished reels are excluded — the same rules as other
    reel lists (visible_reels_clause)."""
    # Local import: content_routes is large and imports location services,
    # so importing it at module load risks a cycle.
    from app.routers.content_routes import _visible_authors_clause

    location = (
        db.query(models.Location)
        .filter(models.Location.id == location_id)
        .first()
    )

    if location is None:
        raise HTTPException(
            status_code=404,
            detail="Location not found",
        )

    viewer_id = current_user.id if current_user is not None else None
    query = (
        db.query(models.Reel)
        .join(models.User, models.Reel.user_id == models.User.id)
        .filter(
            models.Reel.location_id == location_id,
            _visible_authors_clause(db, viewer_id),
            visible_reels_clause(db, viewer_id),
        )
    )
    total = query.count()
    query = query.order_by(models.Reel.created_at.desc(), models.Reel.id.desc()).offset(offset)
    if limit is not None:
        query = query.limit(limit)
    reels = query.all()

    return {
        "location_id": location.id,
        "location_name": location.name,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "video_uid": reel.video_uid,
                "user_id": reel.user_id,
                "location_id": reel.location_id,
                "visibility": reel.visibility,
                "created_at": reel.created_at,
            }
            for reel in reels
        ],
    }


# -------------------------------------------------------------------
# Location detail + posts/stories tagged at a location (restored; these
# were dropped by an earlier rewrite of this module). Public, optional
# auth, same visibility rules as the rest of the app. Declared after
# /search, /nearby, /places/search and /reverse-geocode so those static
# paths are matched first.
# -------------------------------------------------------------------

def _location_or_404(db: Session, location_id: int) -> models.Location:
    location = location_service.get_location_or_404(db, location_id)
    if location is None:
        raise HTTPException(status_code=404, detail="Location not found")
    return location


@router.get("/{location_id}", summary="Get a saved location")
def get_location(location_id: int, db: Session = Depends(get_db)):
    return _location_to_dict(_location_or_404(db, location_id))


@router.get(
    "/{location_id}/posts",
    response_model=schemas.PaginatedPostDetailResponse,
    summary="Posts tagged at a location",
)
def get_location_posts(
    location_id: int,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Private accounts' posts only for their followers (a pending follow
    request is not enough); blocked users excluded both ways."""
    from app.routers.content_routes import _to_post_detail, _visible_authors_clause

    _location_or_404(db, location_id)
    viewer_id = current_user.id if current_user is not None else None
    query = (
        db.query(models.Post)
        .join(models.User, models.Post.user_id == models.User.id)
        .filter(models.Post.location_id == location_id, _visible_authors_clause(db, viewer_id))
    )
    total = query.count()
    posts = query.order_by(models.Post.created_at.desc(), models.Post.id.desc()).offset(offset).limit(limit).all()
    return schemas.PaginatedPostDetailResponse(
        total=total, limit=limit, offset=offset,
        items=[_to_post_detail(db, p, viewer_id) for p in posts],
    )


@router.get(
    "/{location_id}/stories",
    response_model=schemas.MyStoriesResponse,
    summary="Active stories tagged at a location",
)
def get_location_stories(
    location_id: int,
    db: Session = Depends(get_db),
    current_user: models.User | None = Depends(get_current_user_optional),
):
    """Unexpired stories only. Close-friends-only stories are shown only to
    the owner and people on the owner's Close Friends list."""
    from app.routers.content_routes import _visible_authors_clause
    from app.routers.story_routes import _active_story_query, _to_story_out, _viewer_can_see_story

    _location_or_404(db, location_id)
    viewer_id = current_user.id if current_user is not None else None
    stories = (
        _active_story_query(db)
        .join(models.User, models.Story.user_id == models.User.id)
        .filter(models.Story.location_id == location_id, _visible_authors_clause(db, viewer_id))
        .order_by(models.Story.created_at.desc(), models.Story.id.desc())
        .all()
    )
    if viewer_id is None:
        visible = [s for s in stories if s.visibility != models.StoryVisibility.close_friends]
    else:
        visible = [s for s in stories if _viewer_can_see_story(db, s, viewer_id)]
    return schemas.MyStoriesResponse(items=[_to_story_out(s, viewer_id) for s in visible])

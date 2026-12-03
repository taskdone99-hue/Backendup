from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import geocoding_service, location_service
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
# Search real-world places through Google or OpenStreetMap Nominatim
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
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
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

    reels = (
        db.query(models.Reel)
        .filter(
            models.Reel.location_id == location_id,
            or_(
                models.Reel.visibility == "public",
                models.Reel.user_id == current_user.id,
            ),
        )
        .order_by(models.Reel.created_at.desc())
        .all()
    )

    return {
        "location_id": location.id,
        "location_name": location.name,
        "total": len(reels),
        "items": [
            {
                "id": reel.id,
                "user_id": reel.user_id,
                "location_id": reel.location_id,
                "visibility": reel.visibility,
                "created_at": reel.created_at,
            }
            for reel in reels
        ],
    }


from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.database import get_db
from app.services import geocoding_service
from app.services.geocoding_service import (
    GeocodingError,
    GeocodingNotConfigured,
)

router = APIRouter(
    prefix="/api/locations",
    tags=["Locations"],
)


@router.get("/reverse-geocode")
def reverse_geocode_location(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    current_user: models.User = Depends(get_current_user),
):
    """
    Convert latitude and longitude into a readable address.
    """

    try:
        place = geocoding_service.reverse_geocode(
            latitude,
            longitude,
        )

        if place is None:
            return {
                "message": "No address found for these coordinates",
                "place": None,
            }

        return {
            "message": "Reverse geocoding successful",
            "place": {
                "place_id": place.place_id,
                "name": place.name,
                "address": place.address,
                "city": place.city,
                "state": place.state,
                "country": place.country,
                "latitude": place.latitude,
                "longitude": place.longitude,
                "provider": place.provider,
            },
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


@router.get("/{location_id}/reels")
def get_location_reels(
    location_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Get public reels and the current user's own reels
    for a particular location.
    """

    # Verify that the location exists.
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

    # Return public reels and the current user's own reels.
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

"""
Revenue split + watch-time split for Reels (and a reel's UID before publish).

  PUT/GET /api/videos/{id}/watch-time-split
  PUT/GET /api/videos/uid/{video_uid}/watch-time-split
  PUT/GET /api/reels/{reel_uid}/revenue-split       (new: reel UID, pre/post publish)
  PUT/GET /api/reels/{reel_uid}/watch-time-split
  GET     /api/videos/{id}/revenue-split            (PUT already lives in video_routes)
  GET     /api/videos/uid/{video_uid}/revenue-split

Rules (same for both splits): only the creator or a collaborator may get a
share, each user at most once, percentages must sum to exactly 100. The whole
split is replaced atomically on every PUT.

Collaborators added before publish are kept in the upload-UID settings JSON
(not in reel_collaborators), so both sources are honoured.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.routers.video_routes import (
    _get_owned_long_video_by_uid,
    _get_owned_video_by_uid_or_404,
    _get_owned_video_or_404,
)
from app.services import video_settings_service as vss

router = APIRouter(tags=["Reel split settings"])


def _allowed_user_ids(db: Session, reel: models.Reel) -> set[int]:
    ids = {
        row[0]
        for row in db.query(models.ReelCollaborator.user_id)
        .filter(models.ReelCollaborator.reel_id == reel.id)
        .all()
    }
    pending = (
        db.query(models.UploadUIDSettings)
        .filter_by(content_type="reel", content_id=reel.id)
        .first()
    )
    if pending:
        ids |= {
            i for i in (pending.settings or {}).get("collaborators", [])
            if isinstance(i, int)
        }
    ids.add(reel.user_id)
    return ids


def _read(db: Session, model, reel: models.Reel) -> list[schemas.RevenueShareOut]:
    rows = db.query(model).filter(model.reel_id == reel.id).order_by(model.id).all()
    return [schemas.RevenueShareOut(user_id=r.user_id, percentage=r.percentage) for r in rows]


def _replace(db: Session, model, reel: models.Reel, splits) -> list[schemas.RevenueShareOut]:
    allowed = _allowed_user_ids(db, reel)
    for entry in splits:
        if entry.user_id not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"User {entry.user_id} must be the creator or a tagged "
                    "collaborator before getting a share"
                ),
            )
    db.query(model).filter(model.reel_id == reel.id).delete(synchronize_session=False)
    for entry in splits:
        db.add(model(reel_id=reel.id, user_id=entry.user_id, percentage=entry.percentage))
    db.commit()
    return _read(db, model, reel)


def _reel_by_uid(db: Session, uid: str, user: models.User) -> models.Reel:
    return _get_owned_video_by_uid_or_404(db, uid, user)


def _reel_or_long_video_by_uid(db: Session, uid: str, user: models.User):
    """/api/videos/uid/{video_uid}/revenue-split: a reel UID, else a long video UID."""
    if db.query(models.Reel.id).filter(models.Reel.video_uid == uid).first():
        return _get_owned_video_by_uid_or_404(db, uid, user)
    video = _get_owned_long_video_by_uid(db, uid, user)
    return video if video is not None else _get_owned_video_by_uid_or_404(db, uid, user)


def _reel_by_id(db: Session, reel_id: int, user: models.User) -> models.Reel:
    return _get_owned_video_or_404(db, reel_id, user)


def _register(path: str, param: str, resolve, model, request_schema, response_schema, label: str,
              with_put: bool = True):
    """Register GET (and optionally PUT) for one path. `param` is the path-parameter name."""

    def _key(request: Request):
        value = request.path_params[param]
        if param == "video_id":
            try:
                return int(value)
            except ValueError:
                raise HTTPException(status_code=422, detail="video_id must be an integer")
        return value

    def _get(request: Request, db: Session = Depends(get_db),
             user: models.User = Depends(get_current_user)):
        reel = resolve(db, _key(request), user)
        if isinstance(reel, models.Video):  # long video: kept with its settings
            splits = [schemas.RevenueShareOut(**s) for s in vss.long_video_revenue_split(db, reel)]
            return response_schema(message=f"{label} fetched", splits=splits)
        return response_schema(message=f"{label} fetched", splits=_read(db, model, reel))

    def _put(request: Request, payload: request_schema, db: Session = Depends(get_db),
             user: models.User = Depends(get_current_user)):
        reel = resolve(db, _key(request), user)
        return response_schema(message=f"{label} updated",
                               splits=_replace(db, model, reel, payload.splits))

    slug = path.strip("/").replace("/", "_").replace("{", "").replace("}", "")
    router.add_api_route(path, _get, methods=["GET"], response_model=response_schema,
                         name=f"get_{slug}")
    if with_put:
        router.add_api_route(path, _put, methods=["PUT"], response_model=response_schema,
                             name=f"put_{slug}")


_WT = dict(model=models.ReelWatchTimeShare,
           request_schema=schemas.WatchTimeSplitUpdateRequest,
           response_schema=schemas.WatchTimeSplitResponse,
           label="Watch-time split")
_REV = dict(model=models.ReelRevenueShare,
            request_schema=schemas.RevenueSplitUpdateRequest,
            response_schema=schemas.RevenueSplitResponse,
            label="Revenue split")

# Watch-time split: numeric id, published UID, reel UID.
_register("/api/videos/{video_id}/watch-time-split", "video_id", _reel_by_id, **_WT)
_register("/api/videos/uid/{video_uid}/watch-time-split", "video_uid", _reel_by_uid, **_WT)
_register("/api/reels/{reel_uid}/watch-time-split", "reel_uid", _reel_by_uid, **_WT)

# Revenue split: reel UID (PUT+GET); GET only for the routes whose PUT is in video_routes.
_register("/api/reels/{reel_uid}/revenue-split", "reel_uid", _reel_by_uid, **_REV)
_register("/api/videos/{video_id}/revenue-split", "video_id", _reel_by_id, with_put=False, **_REV)
_register("/api/videos/uid/{video_uid}/revenue-split", "video_uid", _reel_or_long_video_by_uid,
          with_put=False, **_REV)

"""Background uploads: the app sends files straight to private storage, the
server publishes them. The work is done in app.services.media_jobs.

    POST   /api/uploads                        start (or find again) an upload
    GET    /api/uploads                        my uploads (?status=active|READY|...)
    GET    /api/uploads/{upload_id}            status, uploaded and missing parts
    POST   /api/uploads/{upload_id}/parts      signed URLs for the missing parts
    POST   /api/uploads/{upload_id}/complete   all parts sent: queue the processing
    POST   /api/uploads/{upload_id}/retry      re-run a failed upload
    DELETE /api/uploads/{upload_id}            cancel
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.services import media_jobs

router = APIRouter(prefix="/api/uploads", tags=["Background uploads"])


@router.post("", status_code=201, summary="Start a background upload",
             responses={200: {"description": "This client_upload_id already has an upload"},
                        409: {"description": "client_upload_id was used for a different upload"},
                        429: {"description": "Too many uploads in progress"},
                        503: {"description": "Upload storage is not configured"}})
def start_upload(payload: schemas.UploadCreate, response: Response, db: Session = Depends(get_db),
                 current_user: models.User = Depends(get_current_user)):
    row, created = media_jobs.create_upload(
        db, current_user, payload.client_upload_id, payload.content_type, payload.metadata,
        [f.model_dump() for f in payload.files])
    if not created:
        response.status_code = 200
    return media_jobs.upload_payload(db, row)


@router.get("", summary="My background uploads, newest first")
def list_uploads(
    status: str | None = Query(None, description="`active` or one status, e.g. READY"),
    limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.UploadSession).filter(models.UploadSession.user_id == current_user.id)
    if status is not None:
        if status.lower() == "active":
            query = query.filter(models.UploadSession.status.in_(media_jobs.ACTIVE_UPLOADS))
        elif status.upper() in media_jobs.UPLOAD_STATUSES:
            query = query.filter(models.UploadSession.status == status.upper())
        else:
            raise HTTPException(400, f"status must be active or one of: {', '.join(media_jobs.UPLOAD_STATUSES)}")
    rows = query.order_by(models.UploadSession.id.desc()).offset(offset).limit(limit).all()
    return {"total": query.count(), "limit": limit, "offset": offset,
            "items": [media_jobs.upload_payload(db, row) for row in rows]}


@router.get("/{upload_id}", summary="Upload status with uploaded and missing parts")
def get_upload(upload_id: str, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    row = media_jobs.owned_upload(db, upload_id, current_user)
    parts = media_jobs.refresh_progress(db, row) if row.status in ("CREATED", "UPLOADING") else None
    return media_jobs.upload_payload(db, row, parts)


@router.post("/{upload_id}/parts", summary="Signed upload URLs (also refreshes expired ones)")
def get_part_urls(upload_id: str, payload: schemas.UploadPartsIn | None = None, db: Session = Depends(get_db),
                  current_user: models.User = Depends(get_current_user)):
    row = media_jobs.owned_upload(db, upload_id, current_user)
    payload = payload or schemas.UploadPartsIn()
    return media_jobs.sign_parts(db, row, payload.file_id, payload.part_numbers)


@router.post("/{upload_id}/complete", status_code=202, summary="All parts are uploaded: process and publish",
             responses={409: {"description": "Parts are missing, or the upload can't be completed"}})
def complete_upload(upload_id: str, db: Session = Depends(get_db),
                    current_user: models.User = Depends(get_current_user)):
    row = media_jobs.owned_upload(db, upload_id, current_user)
    missing = media_jobs.complete_upload(db, row)
    if missing:
        return JSONResponse(status_code=409, content={"message": "Some parts are not uploaded yet", "missing": missing})
    return media_jobs.upload_payload(db, row)


@router.post("/{upload_id}/retry", status_code=202, summary="Re-run a failed upload",
             responses={409: {"description": "Not failed, or the files are gone"}})
def retry_upload(upload_id: str, db: Session = Depends(get_db),
                 current_user: models.User = Depends(get_current_user)):
    row = media_jobs.owned_upload(db, upload_id, current_user)
    media_jobs.retry_upload(db, row)
    return media_jobs.upload_payload(db, row)


@router.delete("/{upload_id}", summary="Cancel an upload and free its storage",
               responses={409: {"description": "Already published or being published"}})
def cancel_upload(upload_id: str, db: Session = Depends(get_db),
                  current_user: models.User = Depends(get_current_user)):
    row = media_jobs.owned_upload(db, upload_id, current_user)
    media_jobs.cancel_upload(db, current_user, row)
    return media_jobs.upload_payload(db, row)

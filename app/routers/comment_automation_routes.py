"""Comment-to-DM automation APIs (Reply -> Keyword -> Hook -> Preview).

All endpoints require a logged-in user and only ever expose / change the
caller's own automations (someone else's id answers 404). Execution is in
app/services/comment_automation_service.py.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.services import comment_automation_service as svc

router = APIRouter(prefix="/api/comment-dm-automations", tags=["Comment-to-DM Automation"])

_NOT_FOUND = {404: {"description": "Automation not found (or not yours)"}}


def _owned(db: Session, automation_id: int, user: models.User) -> models.CommentDMAutomation:
    a = db.query(models.CommentDMAutomation).filter(
        models.CommentDMAutomation.id == automation_id,
        models.CommentDMAutomation.user_id == user.id,
    ).first()
    if a is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Automation not found")
    return a


def _apply(db: Session, a: models.CommentDMAutomation, payload: schemas._CommentDMFlowFields, user: models.User):
    data = payload.model_dump(exclude_unset=True, exclude={"activate"})
    if "content_type" in data:
        svc.require_owned_content(db, user, data["content_type"], data["content_id"])
        a.content_type, a.content_id = data.pop("content_type"), data.pop("content_id")
    if "keywords" in data:
        keywords = data.pop("keywords") or []
        a.keywords = [models.CommentDMAutomationKeyword(keyword=k) for k in keywords]
    if "buttons" in data:
        buttons = data.pop("buttons") or []
        a.buttons = [
            models.CommentDMAutomationButton(label=b["label"], url=b["url"], position=i)
            for i, b in enumerate(buttons)
        ]
    for field in ("reply_enabled", "once_per_user"):
        if field in data and data[field] is None:
            data.pop(field)  # booleans: null means "leave as is"
    for field, value in data.items():
        setattr(a, field, value)


@router.get("/suggestions", summary="Quick suggestions for the reply and reaction-button fields")
def get_suggestions(current_user: models.User = Depends(get_current_user)):
    return {
        "reply_messages": svc.REPLY_SUGGESTIONS,
        "reaction_labels": svc.REACTION_SUGGESTIONS,
        "limits": {
            "reply_message": 140, "reaction_label": 24, "button_label": 24,
            "keywords": schemas.CDM_MAX_KEYWORDS, "buttons": schemas.CDM_MAX_BUTTONS,
            "dm_message": 1000, "hook_message": 1000,
        },
    }


@router.post("", response_model=schemas.CommentDMFlowAutomationOut, status_code=status.HTTP_201_CREATED,
             summary="Create an automation (draft, or live with activate=true)",
             responses={400: {"description": "Invalid fields, or incomplete when activate=true"},
                        403: {"description": "Content isn't yours"}, 404: {"description": "Content not found"},
                        409: {"description": "Keyword already used by another live automation on that content"}})
def create_automation(
    payload: schemas.CommentDMFlowAutomationCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = models.CommentDMAutomation(user_id=current_user.id, status="draft",
                                   reply_enabled=True, once_per_user=True)
    a.user = current_user
    _apply(db, a, payload, current_user)
    db.add(a)
    db.flush()
    if payload.activate:
        svc.activate(db, a)
    db.commit()
    db.refresh(a)
    return svc.to_out(db, a)


@router.get("", response_model=schemas.CommentDMFlowAutomationList, summary="List your automations")
def list_automations(
    status_filter: str | None = Query(None, alias="status", pattern="^(draft|active|paused)$"),
    content_type: str | None = Query(None, pattern="^(post|reel|video)$"),
    content_id: int | None = Query(None, gt=0),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    q = db.query(models.CommentDMAutomation).filter(models.CommentDMAutomation.user_id == current_user.id)
    if status_filter:
        q = q.filter(models.CommentDMAutomation.status == status_filter)
    if content_type:
        q = q.filter(models.CommentDMAutomation.content_type == content_type)
    if content_id:
        q = q.filter(models.CommentDMAutomation.content_id == content_id)
    total = q.count()
    rows = q.order_by(models.CommentDMAutomation.id.desc()).offset(offset).limit(limit).all()
    return schemas.CommentDMFlowAutomationList(
        total=total, limit=limit, offset=offset, items=[svc.to_out(db, a) for a in rows]
    )


@router.get("/{automation_id}", response_model=schemas.CommentDMFlowAutomationOut, responses=_NOT_FOUND)
def get_automation(automation_id: int, db: Session = Depends(get_db),
                   current_user: models.User = Depends(get_current_user)):
    return svc.to_out(db, _owned(db, automation_id, current_user))


def _update(automation_id, payload, db, current_user):
    a = _owned(db, automation_id, current_user)
    _apply(db, a, payload, current_user)
    db.flush()
    if a.status == "active":
        # A live automation must stay complete and conflict-free.
        missing = svc.missing_fields(a)
        if missing:
            db.rollback()
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"A live automation needs: {', '.join(missing)} (pause it first to clear them)")
        svc.require_no_keyword_conflict(db, a)
    db.commit()
    db.refresh(a)
    return svc.to_out(db, a)


@router.patch("/{automation_id}", response_model=schemas.CommentDMFlowAutomationOut,
              summary="Update an automation (only the fields you send)",
              responses={**_NOT_FOUND, 409: {"description": "Keyword conflict"}})
def patch_automation(automation_id: int, payload: schemas.CommentDMFlowAutomationUpdate,
                     db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return _update(automation_id, payload, db, current_user)


@router.put("/{automation_id}", response_model=schemas.CommentDMFlowAutomationOut,
            summary="Update an automation (same partial semantics as PATCH)",
            responses={**_NOT_FOUND, 409: {"description": "Keyword conflict"}})
def put_automation(automation_id: int, payload: schemas.CommentDMFlowAutomationUpdate,
                   db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return _update(automation_id, payload, db, current_user)


@router.delete("/{automation_id}", response_model=schemas.MessageResponse, responses=_NOT_FOUND)
def delete_automation(automation_id: int, db: Session = Depends(get_db),
                      current_user: models.User = Depends(get_current_user)):
    """Deletes the automation, its keywords, buttons and logs. DMs already
    sent stay in chat; their reaction button stops doing anything."""
    a = _owned(db, automation_id, current_user)
    db.query(models.CommentDMAutomationExecution).filter_by(automation_id=a.id).delete()
    db.delete(a)
    db.commit()
    return schemas.MessageResponse(message="Automation deleted")


@router.post("/{automation_id}/activate", response_model=schemas.CommentDMFlowAutomationOut,
             summary="Go live", responses={**_NOT_FOUND, 400: {"description": "Incomplete"},
                                           409: {"description": "Keyword conflict"}})
def activate_automation(automation_id: int, db: Session = Depends(get_db),
                        current_user: models.User = Depends(get_current_user)):
    a = _owned(db, automation_id, current_user)
    if a.status != "active":
        svc.activate(db, a)
        db.commit()
        db.refresh(a)
    return svc.to_out(db, a)


@router.post("/{automation_id}/pause", response_model=schemas.CommentDMFlowAutomationOut,
             summary="Pause (stop reacting to new comments)", responses=_NOT_FOUND)
def pause_automation(automation_id: int, db: Session = Depends(get_db),
                     current_user: models.User = Depends(get_current_user)):
    a = _owned(db, automation_id, current_user)
    if a.status == "active":
        a.status = "paused"
        db.commit()
        db.refresh(a)
    return svc.to_out(db, a)


@router.get("/{automation_id}/preview", summary="Preview the DM flow (Step 4)", responses=_NOT_FOUND)
def preview_automation(
    automation_id: int,
    comment_text: str | None = Query(None, max_length=2200,
                                     description="Sample comment; default uses your first keyword"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return svc.build_preview(_owned(db, automation_id, current_user), comment_text)


@router.post("/{automation_id}/test", summary="Test with a sample comment (dry run, logged)",
             responses=_NOT_FOUND)
def test_automation(automation_id: int, payload: schemas.CommentDMFlowTestRequest,
                    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    return svc.dry_run(db, _owned(db, automation_id, current_user), current_user, payload.comment_text)


@router.get("/{automation_id}/logs", response_model=schemas.CommentDMFlowExecutionList,
            summary="Execution log", responses=_NOT_FOUND)
def automation_logs(
    automation_id: int,
    status_filter: str | None = Query(None, alias="status",
                                      pattern="^(processing|completed|skipped|failed|dry_run)$"),
    include_tests: bool = Query(True),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _owned(db, automation_id, current_user)
    q = db.query(models.CommentDMAutomationExecution).filter_by(automation_id=a.id)
    if status_filter:
        q = q.filter(models.CommentDMAutomationExecution.status == status_filter)
    if not include_tests:
        q = q.filter(models.CommentDMAutomationExecution.is_test.is_(False))
    total = q.count()
    rows = q.order_by(models.CommentDMAutomationExecution.id.desc()).offset(offset).limit(limit).all()
    return schemas.CommentDMFlowExecutionList(
        total=total, limit=limit, offset=offset,
        items=[schemas.CommentDMFlowExecutionOut.model_validate(r) for r in rows],
    )

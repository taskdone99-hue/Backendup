
"""Comment-to-DM automation APIs (Reply -> Keyword -> Hook -> Preview).

All endpoints require a logged-in user and only ever expose / change the
caller's own automations (someone else's id answers 404). Execution is in
app/services/comment_automation_service.py.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import get_current_user
from app.database import get_db
from app.services import comment_automation_service as svc, engagement

router = APIRouter(
    prefix="/api/comment-dm-automations",
    tags=["Comment-to-DM Automation"],
)

_NOT_FOUND = {
    404: {"description": "Automation not found (or not yours)"}
}


def _owned(
    db: Session,
    automation_id: int,
    user: models.User,
) -> models.CommentDMAutomation:
    a = (
        db.query(models.CommentDMAutomation)
        .filter(
            models.CommentDMAutomation.id == automation_id,
            models.CommentDMAutomation.user_id == user.id,
        )
        .first()
    )

    if a is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Automation not found",
        )

    return a


def _normalize_keywords(raw_keywords):
    """Normalize keywords and remove duplicates while preserving order."""
    result = []
    seen = set()

    for keyword in raw_keywords or []:
        if not isinstance(keyword, str):
            continue

        normalized = keyword.strip().upper()

        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)

    return result


def _apply(
    db: Session,
    a: models.CommentDMAutomation,
    payload: schemas._CommentDMFlowFields,
    user: models.User,
):
    data = payload.model_dump(
        exclude_unset=True,
        exclude={"activate"},
    )

    if "content_type" in data:
        if data.get("content_id") is not None:
            # Reels / long videos are addressed by their UID.
            data["content_id"] = engagement.resolve_public_id(db, data["content_type"], data["content_id"])
        svc.require_owned_content(
            db,
            user,
            data["content_type"],
            data.get("content_id"),
        )

        a.content_type = data.pop("content_type")
        a.content_id = data.pop("content_id", None)

    if "keywords" in data:
        keywords = _normalize_keywords(data.pop("keywords"))

        # Remove existing keyword records before inserting replacements.
        # Flush ensures old unique-key values are removed first.
        a.keywords.clear()
        db.flush()

        for keyword in keywords:
            a.keywords.append(
                models.CommentDMAutomationKeyword(keyword=keyword)
            )

    if "buttons" in data:
        buttons = data.pop("buttons") or []

        a.buttons = [
            models.CommentDMAutomationButton(
                label=b["label"],
                url=b["url"],
                position=i,
            )
            for i, b in enumerate(buttons)
        ]

    # Null booleans mean leave existing values unchanged.
    for field in ("reply_enabled", "once_per_user"):
        if field in data and data[field] is None:
            data.pop(field)

    for field, value in data.items():
        setattr(a, field, value)


@router.get(
    "/suggestions",
    summary="Quick suggestions for reply and reaction-button fields",
)
def get_suggestions(
    current_user: models.User = Depends(get_current_user),
):
    return {
        "reply_messages": svc.REPLY_SUGGESTIONS,
        "reaction_labels": svc.REACTION_SUGGESTIONS,
        "limits": {
            "reply_message": 140,
            "reaction_label": 24,
            "button_label": 24,
            "keywords": schemas.CDM_MAX_KEYWORDS,
            "buttons": schemas.CDM_MAX_BUTTONS,
            "dm_message": 1000,
            "hook_message": 1000,
        },
    }


@router.post(
    "",
    response_model=schemas.CommentDMFlowAutomationOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create an automation",
    responses={
        400: {"description": "Invalid fields or incomplete automation"},
        403: {"description": "Content isn't yours"},
        404: {"description": "Content not found"},
        409: {"description": "Keyword conflict"},
    },
)
def create_automation(
    payload: schemas.CommentDMFlowAutomationCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    try:
        a = models.CommentDMAutomation(
            user_id=current_user.id,
            status="draft",
            reply_enabled=True,
            once_per_user=True,
        )

        a.user = current_user

        _apply(db, a, payload, current_user)

        db.add(a)
        db.flush()

        if payload.activate:
            svc.activate(db, a)

        db.commit()
        db.refresh(a)

        return svc.to_out(db, a)

    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate keyword or automation conflict",
        ) from exc

    except Exception:
        db.rollback()
        raise


@router.get(
    "",
    response_model=schemas.CommentDMFlowAutomationList,
    summary="List your automations",
)
def list_automations(
    status_filter: str | None = Query(
        None,
        alias="status",
        pattern="^(draft|active|paused)$",
    ),
    content_type: str | None = Query(
        None,
        pattern="^(post|reel|video)$",
    ),
    content_id: str | None = Query(
        None, description="With content_type: a reel's / video's UID, a post's numeric id"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    q = db.query(models.CommentDMAutomation).filter(
        models.CommentDMAutomation.user_id == current_user.id
    )

    if status_filter:
        q = q.filter(
            models.CommentDMAutomation.status == status_filter
        )

    if content_type:
        q = q.filter(
            models.CommentDMAutomation.content_type == content_type
        )

    if content_id is not None:
        if content_type is None:
            raise HTTPException(status_code=422, detail="content_type is required with content_id")
        q = q.filter(
            models.CommentDMAutomation.content_id
            == engagement.resolve_public_id(db, content_type, content_id)
        )

    total = q.count()

    rows = (
        q.order_by(models.CommentDMAutomation.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    return schemas.CommentDMFlowAutomationList(
        total=total,
        limit=limit,
        offset=offset,
        items=svc.outs(db, rows),
    )


@router.get(
    "/{automation_id}",
    response_model=schemas.CommentDMFlowAutomationOut,
    responses=_NOT_FOUND,
)
def get_automation(
    automation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return svc.to_out(
        db,
        _owned(db, automation_id, current_user),
    )


def _update(
    automation_id: int,
    payload: schemas.CommentDMFlowAutomationUpdate,
    db: Session,
    current_user: models.User,
):
    try:
        a = _owned(db, automation_id, current_user)

        _apply(db, a, payload, current_user)

        db.flush()

        if a.status == "active":
            missing = svc.missing_fields(a)

            if missing:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"A live automation needs: {', '.join(missing)} "
                        "(pause it first to clear them)"
                    ),
                )

            svc.require_no_keyword_conflict(db, a)

        db.commit()
        db.refresh(a)

        return svc.to_out(db, a)

    except IntegrityError as exc:
        # Same contract as create: a unique-key clash is a client conflict,
        # not a server error. On MySQL this happens when two keywords differ
        # only in ways the column collation ignores (e.g. CAFÉ / CAFE under
        # utf8mb4_0900_ai_ci) or when a concurrent edit wins the race.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate keyword or automation conflict",
        ) from exc

    except Exception:
        db.rollback()
        raise


@router.patch(
    "/{automation_id}",
    response_model=schemas.CommentDMFlowAutomationOut,
    summary="Update an automation (only fields sent)",
    responses={
        **_NOT_FOUND,
        409: {"description": "Keyword conflict"},
    },
)
def patch_automation(
    automation_id: int,
    payload: schemas.CommentDMFlowAutomationUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _update(
        automation_id,
        payload,
        db,
        current_user,
    )


@router.put(
    "/{automation_id}",
    response_model=schemas.CommentDMFlowAutomationOut,
    summary="Update an automation",
    responses={
        **_NOT_FOUND,
        409: {"description": "Keyword conflict"},
    },
)
def put_automation(
    automation_id: int,
    payload: schemas.CommentDMFlowAutomationUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return _update(
        automation_id,
        payload,
        db,
        current_user,
    )


@router.delete(
    "/{automation_id}",
    response_model=schemas.MessageResponse,
    responses=_NOT_FOUND,
)
def delete_automation(
    automation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Delete automation, keywords, buttons and logs."""

    a = _owned(db, automation_id, current_user)

    try:
        db.query(
            models.CommentDMAutomationExecution
        ).filter_by(
            automation_id=a.id
        ).delete()

        db.delete(a)
        db.commit()

        return schemas.MessageResponse(
            message="Automation deleted"
        )

    except Exception:
        db.rollback()
        raise


@router.post(
    "/{automation_id}/activate",
    response_model=schemas.CommentDMFlowAutomationOut,
    summary="Go live",
    responses={
        **_NOT_FOUND,
        400: {"description": "Incomplete automation"},
        409: {"description": "Keyword conflict"},
    },
)
def activate_automation(
    automation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    try:
        a = _owned(db, automation_id, current_user)

        if a.status != "active":
            svc.activate(db, a)
            db.commit()
            db.refresh(a)

        return svc.to_out(db, a)

    except Exception:
        db.rollback()
        raise


@router.post(
    "/{automation_id}/pause",
    response_model=schemas.CommentDMFlowAutomationOut,
    summary="Pause automation",
    responses=_NOT_FOUND,
)
def pause_automation(
    automation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _owned(db, automation_id, current_user)

    if a.status == "active":
        a.status = "paused"
        db.commit()
        db.refresh(a)

    return svc.to_out(db, a)


@router.get(
    "/{automation_id}/preview",
    summary="Preview the DM flow",
    responses=_NOT_FOUND,
)
def preview_automation(
    automation_id: int,
    comment_text: str | None = Query(
        None,
        max_length=2200,
        description="Sample comment; default uses first keyword",
    ),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return svc.build_preview(
        _owned(db, automation_id, current_user),
        comment_text,
    )


@router.post(
    "/{automation_id}/test",
    summary="Test with sample comment (dry run)",
    responses=_NOT_FOUND,
)
def test_automation(
    automation_id: int,
    payload: schemas.CommentDMFlowTestRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return svc.dry_run(
        db,
        _owned(db, automation_id, current_user),
        current_user,
        payload.comment_text,
    )


@router.get(
    "/{automation_id}/logs",
    response_model=schemas.CommentDMFlowExecutionList,
    summary="Execution log",
    responses=_NOT_FOUND,
)
def automation_logs(
    automation_id: int,
    status_filter: str | None = Query(
        None,
        alias="status",
        pattern="^(processing|completed|skipped|failed|dry_run)$",
    ),
    include_tests: bool = Query(True),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _owned(db, automation_id, current_user)

    q = db.query(
        models.CommentDMAutomationExecution
    ).filter_by(
        automation_id=a.id
    )

    if status_filter:
        q = q.filter(
            models.CommentDMAutomationExecution.status == status_filter
        )

    if not include_tests:
        q = q.filter(
            models.CommentDMAutomationExecution.is_test.is_(False)
        )

    total = q.count()

    rows = (
        q.order_by(
            models.CommentDMAutomationExecution.id.desc()
        )
        .offset(offset)
        .limit(limit)
        .all()
    )

    return schemas.CommentDMFlowExecutionList(
        total=total,
        limit=limit,
        offset=offset,
        items=svc.execution_outs(db, rows),
    )

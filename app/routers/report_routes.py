"""
Reporting + moderation. Two routers in one file since they're one
feature split by audience:
  - `router`       (/api/reports)       — submit a report, see your own.
  - `admin_router`  (/api/admin/reports) — review queue, gated by
    get_current_admin_user (models.User.is_admin — see auth.py). A normal
    user hitting anything under /api/admin gets a 403, never a peek at the
    data (FastAPI evaluates the dependency before the route body runs).
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.auth import get_current_user, get_current_admin_user
from app.services import engagement, moderation_service

router = APIRouter(prefix="/api/reports", tags=["reports"])
admin_router = APIRouter(prefix="/api/admin/reports", tags=["admin"])


def _get_own_report_or_404(db: Session, report_id: int, current_user: models.User) -> models.Report:
    report = (
        db.query(models.Report)
        .filter(models.Report.id == report_id, models.Report.reporter_id == current_user.id)
        .first()
    )
    if report is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    return report


# ==========================================================================
# User-facing
# ==========================================================================

# Report screen for an account ("Why are you reporting this account?"), in
# the order and wording the app shows. Submit with POST /api/reports
# {"target_type": "user", "target_id": <user id>, "reason": <id>}.
ACCOUNT_REPORT_REASONS = [
    {"id": "spam", "label": "Spam or scam"},
    {"id": "harassment_or_bullying", "label": "Harassment or bullying"},
    {"id": "hate_speech_or_symbols", "label": "Hate speech"},
    {"id": "nudity_or_sexual_content", "label": "Nudity or sexual content"},
    {"id": "impersonation", "label": "Pretending to be someone else"},
    {"id": "other", "label": "Something else"},
]
ACCOUNT_REPORT_NOTE = "Your report is anonymous. {username} won't know who reported them."


@router.get("/reasons")
def get_report_reasons(
    target_type: models.ReportTargetType | None = Query(
        None, description="user = the account Report screen's reasons (labels as shown in the app)"),
):
    """Return supported report reasons and their subcategories."""
    if target_type == models.ReportTargetType.user:
        return {"target_type": "user", "title": "Why are you reporting this account?",
                "note": ACCOUNT_REPORT_NOTE, "reasons": ACCOUNT_REPORT_REASONS}
    reason_details = {
        models.ReportReason.spam: {
            "label": "Spam",
            "subcategories": [
                {"id": "repetitive_content", "label": "Repetitive content"},
                {"id": "scam_or_fraud", "label": "Scam or fraud"},
                {"id": "fake_engagement", "label": "Fake engagement"},
            ],
        },
        models.ReportReason.nudity_or_sexual_content: {
            "label": "Nudity or sexual content",
            "subcategories": [
                {"id": "nudity", "label": "Nudity"},
                {"id": "sexual_activity", "label": "Sexual activity"},
                {"id": "sexual_exploitation", "label": "Sexual exploitation"},
            ],
        },
        models.ReportReason.hate_speech_or_symbols: {
            "label": "Hate speech or symbols",
            "subcategories": [
                {"id": "hateful_language", "label": "Hateful language"},
                {"id": "hateful_symbols", "label": "Hateful symbols"},
            ],
        },
        models.ReportReason.harassment_or_bullying: {
            "label": "Harassment or bullying",
            "subcategories": [
                {"id": "bullying", "label": "Bullying"},
                {"id": "threats", "label": "Threats"},
                {"id": "unwanted_contact", "label": "Unwanted contact"},
            ],
        },
        models.ReportReason.violence_or_dangerous_content: {
            "label": "Violence or dangerous content",
            "subcategories": [
                {"id": "violent_content", "label": "Violent content"},
                {"id": "threats_of_violence", "label": "Threats of violence"},
            ],
        },
        models.ReportReason.false_information: {
            "label": "False information",
            "subcategories": [
                {"id": "misinformation", "label": "Misinformation"},
                {"id": "misleading_content", "label": "Misleading content"},
            ],
        },
        models.ReportReason.intellectual_property: {
            "label": "Intellectual property",
            "subcategories": [
                {"id": "copyright", "label": "Copyright infringement"},
                {"id": "trademark", "label": "Trademark infringement"},
            ],
        },
        models.ReportReason.self_injury: {
            "label": "Self-injury",
            "subcategories": [
                {"id": "self_harm", "label": "Self-harm content"},
                {"id": "suicide_content", "label": "Suicide-related content"},
            ],
        },
        models.ReportReason.impersonation: {
            "label": "Pretending to be someone else",
            "subcategories": [
                {"id": "impersonating_me", "label": "Pretending to be me"},
                {"id": "impersonating_someone_i_know", "label": "Pretending to be someone I know"},
                {"id": "impersonating_public_figure", "label": "Pretending to be a public figure or business"},
            ],
        },
        models.ReportReason.other: {
            "label": "Other",
            "subcategories": [
                {"id": "other", "label": "Other reason"},
            ],
        },
    }

    return {
        "reasons": [
            {
                "id": reason.value,
                **details,
            }
            for reason, details in reason_details.items()
        ]
    }


def _report_outs(db: Session, rows, schema=schemas.ReportOut) -> list:
    """Reports with a reel named by its UID (one query for the page)."""
    refs = engagement.public_ids(db, [(r.target_type, r.target_id) for r in rows])
    outs = []
    for row in rows:
        out = schema.model_validate(row)
        out.target_id = refs[(row.target_type.value, row.target_id)]
        outs.append(out)
    return outs


@router.post("", response_model=schemas.ReportOut, status_code=status.HTTP_201_CREATED)
def create_report(
    payload: schemas.ReportCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    target_id = engagement.resolve_public_id(db, payload.target_type, payload.target_id)
    moderation_service.validate_report_target(db, payload.target_type, target_id)

    if payload.target_type == models.ReportTargetType.user and target_id == current_user.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can't report yourself")

    # Not unique-constrained: the same person reporting the same target
    # twice for two different reasons is legitimate (e.g. spam, then later
    # harassment) — but an exact duplicate (same reason too) while the
    # first is still open is almost always a double-tap, so just hand back
    # the existing one instead of creating a near-identical row.
    existing = (
        db.query(models.Report)
        .filter(
            models.Report.reporter_id == current_user.id,
            models.Report.target_type == payload.target_type,
            models.Report.target_id == target_id,
            models.Report.reason == payload.reason,
            models.Report.status.in_([models.ReportStatus.pending, models.ReportStatus.reviewing]),
        )
        .first()
    )
    if existing is not None:
        return _report_outs(db, [existing], schemas.ReportOut)[0]

    report = models.Report(
        reporter_id=current_user.id,
        target_type=payload.target_type,
        target_id=target_id,
        reason=payload.reason,
        description=payload.description,
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return _report_outs(db, [report], schemas.ReportOut)[0]


@router.get("/mine", response_model=schemas.PaginatedReportsResponse)
def get_my_reports(
    status_filter: models.ReportStatus | None = Query(default=None, alias="status"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.Report).filter(models.Report.reporter_id == current_user.id)
    if status_filter is not None:
        query = query.filter(models.Report.status == status_filter)

    total = query.count()
    reports = query.order_by(models.Report.created_at.desc()).offset(offset).limit(limit).all()
    items = _report_outs(db, reports, schemas.ReportOut)
    return schemas.PaginatedReportsResponse(total=total, limit=limit, offset=offset, items=items)


@router.get("/{report_id}", response_model=schemas.ReportOut)
def get_my_report(
    report_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    report = _get_own_report_or_404(db, report_id, current_user)
    return _report_outs(db, [report], schemas.ReportOut)[0]


# ==========================================================================
# Admin
# ==========================================================================

@admin_router.get("", response_model=schemas.PaginatedAdminReportsResponse)
def admin_list_reports(
    status_filter: models.ReportStatus | None = Query(default=None, alias="status"),
    target_type: models.ReportTargetType | None = Query(default=None),
    reason: models.ReportReason | None = Query(default=None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    _admin: models.User = Depends(get_current_admin_user),
):
    query = db.query(models.Report)
    if status_filter is not None:
        query = query.filter(models.Report.status == status_filter)
    if target_type is not None:
        query = query.filter(models.Report.target_type == target_type)
    if reason is not None:
        query = query.filter(models.Report.reason == reason)

    total = query.count()
    reports = query.order_by(models.Report.created_at.desc()).offset(offset).limit(limit).all()
    items = _report_outs(db, reports, schemas.AdminReportOut)
    return schemas.PaginatedAdminReportsResponse(total=total, limit=limit, offset=offset, items=items)


@admin_router.get("/{report_id}", response_model=schemas.AdminReportOut)
def admin_get_report(
    report_id: int,
    db: Session = Depends(get_db),
    _admin: models.User = Depends(get_current_admin_user),
):
    report = db.query(models.Report).filter(models.Report.id == report_id).first()
    if report is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")
    return _report_outs(db, [report], schemas.AdminReportOut)[0]


@admin_router.put("/{report_id}", response_model=schemas.AdminReportOut)
async def admin_update_report(
    report_id: int,
    payload: schemas.ReportStatusUpdate,
    db: Session = Depends(get_db),
    admin: models.User = Depends(get_current_admin_user),
):
    report = db.query(models.Report).filter(models.Report.id == report_id).first()
    if report is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Report not found")

    report.status = payload.status
    if payload.action is not None:
        await moderation_service.apply_action(db, report, payload.action, admin)
    report.reviewed_by_id = admin.id
    report.reviewed_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(report)
    return _report_outs(db, [report], schemas.AdminReportOut)[0]

"""Steps of the signup after the phone number / email is verified.

Registering, resending and verifying the code are /api/auth/register,
/request-otp and /verify-otp. These routes take the signup token from there as
`Authorization: Bearer <signup_token>`. See app/services/signup_service.py.
"""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models, schemas
from app.auth import hash_password
from app.database import get_db
from app.models import OTPChannel
from app.routers.auth_routes import _get_user_by_identifier, _issue_token_pair, _username_taken
from app.routers.user_routes import _profile_out
from app.services import signup_service
from app.services.media_service import delete_media_file, save_upload_file

router = APIRouter(prefix="/api/auth/signup", tags=["signup"])

USERNAME_TAKEN = "Username is already taken"


def _saved(db: Session, pending: models.PendingSignup, message: str) -> dict:
    result = signup_service.status_of(pending, message)  # before the commit gives up the lock
    db.commit()
    return result


@router.get("", response_model=schemas.SignupStatusResponse)
def get_signup(pending: models.PendingSignup = Depends(signup_service.current_signup)):
    """What is entered so far and which step is next (to resume a signup)."""
    return signup_service.status_of(pending, "Signup in progress")


@router.put("/personal-details", response_model=schemas.SignupStatusResponse)
def set_personal_details(
    payload: schemas.SignupPersonalDetails,
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    pending.full_name = payload.full_name
    pending.date_of_birth = payload.date_of_birth
    pending.gender = payload.gender
    return _saved(db, pending, "Personal details saved")


@router.put("/password", response_model=schemas.SignupStatusResponse)
def set_password(
    payload: schemas.SignupPassword,
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    signup_service.require_before(pending, "password")
    pending.hashed_password = hash_password(payload.password)
    return _saved(db, pending, "Password saved")


@router.put("/username", response_model=schemas.SignupStatusResponse)
def set_username(
    payload: schemas.CheckUsernameRequest,
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    """Not reserved until the signup is completed, which checks it again."""
    signup_service.require_before(pending, "username")
    if _username_taken(db, payload.username):
        raise HTTPException(status.HTTP_409_CONFLICT, USERNAME_TAKEN)
    pending.username = payload.username
    return _saved(db, pending, "Username saved")


@router.post("/avatar", response_model=schemas.SignupStatusResponse)
def upload_signup_avatar(
    file: UploadFile,
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    signup_service.require_before(pending, "profile")
    old_url = pending.avatar_url
    pending.avatar_url, _ = save_upload_file(file, "avatars", allow_video=False, verify_image_content=True)
    result = _saved(db, pending, "Profile picture saved")
    if old_url:
        delete_media_file(old_url)
    return result


@router.put("/bio", response_model=schemas.SignupStatusResponse)
def set_bio(
    payload: schemas.SignupBio,
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    signup_service.require_before(pending, "profile")
    pending.bio = payload.bio or None
    return _saved(db, pending, "Bio saved")


@router.post("/complete", response_model=schemas.SignupCompleteResponse, status_code=status.HTTP_201_CREATED)
def complete_signup(
    db: Session = Depends(get_db),
    pending: models.PendingSignup = Depends(signup_service.current_signup),
):
    """Creates the account and logs it in."""
    signup_service.require_before(pending, "complete")
    identifier, channel, username = pending.identifier, pending.channel, pending.username
    is_email = channel == OTPChannel.email
    user = models.User(
        username=username,
        email=identifier if is_email else None,
        phone_number=None if is_email else identifier,
        is_email_verified=is_email,
        is_phone_verified=not is_email,
        hashed_password=pending.hashed_password,
        full_name=pending.full_name,
        date_of_birth=pending.date_of_birth,
        gender=pending.gender,
        avatar_url=pending.avatar_url,
        bio=pending.bio,
    )
    db.add(user)
    db.delete(pending)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # the signup stays open
        if _get_user_by_identifier(db, identifier, channel) is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "An account with this email/phone number already exists")
        if _username_taken(db, username):
            raise HTTPException(status.HTTP_409_CONFLICT, USERNAME_TAKEN)
        raise
    db.refresh(user)
    tokens = _issue_token_pair(db, user)
    return schemas.SignupCompleteResponse(
        **dict(tokens), message="Signup completed", signup_completed=True, next_screen="home",
        profile=_profile_out(db, user, user.id),
    )

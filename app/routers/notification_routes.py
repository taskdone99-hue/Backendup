from fastapi import (
    APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect, status,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import SessionLocal, get_db, retry_on_conflict
from app import models, schemas
from app.services import notification_service, push_service
from app.auth import get_current_user, get_user_from_raw_token
from app.ws_manager import notification_manager, receive_object

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("", response_model=schemas.PaginatedNotificationsResponse)
def get_notifications(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    query = db.query(models.Notification).filter(models.Notification.user_id == current_user.id)
    total = query.count()
    unread_count = query.filter(models.Notification.is_read.is_(False)).count()
    items = (
        query.order_by(models.Notification.created_at.desc(), models.Notification.id.desc()).offset(offset).limit(limit).all()
    )
    return schemas.PaginatedNotificationsResponse(
        total=total, unread_count=unread_count, limit=limit, offset=offset,
        items=notification_service.notification_outs(db, items)
    )


@router.get("/unread-count", response_model=schemas.UnreadCountResponse)
def get_unread_count(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """For the badge: the same number as `unread_count` in the list."""
    return schemas.UnreadCountResponse(unread_count=db.query(models.Notification).filter(
        models.Notification.user_id == current_user.id, models.Notification.is_read.is_(False)).count())


@router.put("/{notification_id}/read", response_model=schemas.NotificationReadResponse)
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    notification = (
        db.query(models.Notification)
        .filter(
            models.Notification.id == notification_id,
            models.Notification.user_id == current_user.id,
        )
        .first()
    )
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")

    if not notification.is_read:
        notification.is_read = True
        db.commit()
        db.refresh(notification)

    return schemas.NotificationReadResponse(message="Notification marked as read",
                                            notification=notification_service.notification_out(db, notification))


# Before DELETE /{notification_id}, which would read "device-token" as an id.
@router.delete("/device-token", response_model=schemas.MessageResponse,
               summary="Stop push on this device (call it before logging out)")
def remove_device_token(
    payload: schemas.DeviceTokenRemove,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Only removes your own token. An unknown one gives the same answer, so
    logging out never fails because of it."""
    db.query(models.DeviceToken).filter(
        models.DeviceToken.token == payload.token, models.DeviceToken.user_id == current_user.id
    ).delete(synchronize_session=False)
    db.commit()
    return schemas.MessageResponse(message="Device token removed")


@router.get("/{notification_id}/push-status", response_model=schemas.PushStatusOut,
            summary="What happened to the push of one of your notifications")
def get_push_status(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """`status`: `sent` (Firebase accepted it for at least one device),
    `pending`, `failed`, `skipped` or `no_device`. Firebase doesn't report
    whether the phone showed it."""
    found = db.query(models.Notification.id).filter(
        models.Notification.id == notification_id, models.Notification.user_id == current_user.id).first()
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    rows = db.query(models.PushDelivery).filter(
        models.PushDelivery.notification_id == notification_id).order_by(models.PushDelivery.id).all()
    return schemas.PushStatusOut(notification_id=notification_id, status=push_service.summary(rows), deliveries=rows)


@router.delete("/{notification_id}", response_model=schemas.MessageResponse)
def delete_notification(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # Someone else's notification looks like it doesn't exist (same as
    # PUT /{id}/read) instead of revealing it with a 403.
    notification = (
        db.query(models.Notification)
        .filter(models.Notification.id == notification_id, models.Notification.user_id == current_user.id)
        .first()
    )
    if notification is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found"
        )

    db.delete(notification)
    db.commit()
    return schemas.MessageResponse(message="Notification deleted successfully")


@router.post("/device-token", response_model=schemas.DeviceTokenResponse, status_code=status.HTTP_201_CREATED)
def register_device_token(
    payload: schemas.DeviceTokenRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """
    Registers an FCM device token for push notifications. Tokens are unique
    per device, not per user — if the same token was previously registered
    to a different account (e.g. a shared/reset device), it's reassigned to
    the current user rather than rejected.
    """
    user_id = current_user.id
    for attempt in (1, 2):
        existing = (
            db.query(models.DeviceToken)
            .filter(models.DeviceToken.token == payload.token)
            .first()
        )
        if existing is not None:
            existing.user_id = user_id
            existing.platform = payload.platform
        else:
            db.add(models.DeviceToken(user_id=user_id, token=payload.token, platform=payload.platform))
        try:
            db.commit()
            break
        except IntegrityError:      # the app sent the same token twice at once
            db.rollback()
            if attempt == 2:
                raise

    return schemas.DeviceTokenResponse(
        message="Device token registered", token=payload.token, platform=payload.platform
    )


# ==========================================================================
# WebSocket — real-time notification delivery
# ==========================================================================
#
# Connect with:  ws(s)://<host>/api/notifications/ws?token=<access_token>
#
# Same access token you already use for REST calls — it travels as a query
# parameter because the browser/mobile WebSocket APIs can't set a custom
# Authorization header (same reason the chat socket at /api/chat/ws does
# this). The connection is closed with code 4401 if the token is missing,
# expired, or invalid.
#
# This socket is separate from the chat socket (/api/chat/ws) — connecting
# to one doesn't register you on the other, and you can hold either or both
# open at once.
#
# Client -> server messages (JSON):
#   {"type": "ping"}
#
# Server -> client messages (JSON):
#   {"type": "connected", "unread_count": 3}                     -- sent once, right after connecting
#   {"type": "notification", "notification": {...NotificationOut}}   -- pushed the instant a new notification is created
#   {"type": "pong"}
#   {"type": "error", "detail": "..."}
#
# The `notification` object is exactly the same shape as an item in
# GET /api/notifications' `items` list:
#   {
#     "id": 42,
#     "type": "follow" | "follow_request" | "like" | "comment" | "mention" | "share" | "message" | "other",
#     "actor_id": 7,
#     "message": "prasanna started following you",
#     "target_type": "user" | "story" | "follow_request" | ...,
#     "target_id": 7,
#     "is_read": false,
#     "created_at": "2026-09-02T10:15:00",
#     "event": "new_follower", "screen": "profile", "actor_username": "prasanna", ...
#   }
# A grouped one ("asha and 2 others liked your post") is sent again with the
# same id when someone joins it: replace the item instead of adding one.
#
# This is purely additive delivery — the notification is always written to
# the DB first (unchanged GET /api/notifications behavior), and an FCM push
# is also sent to every registered device (see POST /device-token above and
# app/services/push_service.py) so notifications still arrive when the app
# is backgrounded or fully closed, i.e. not connected to this socket at all.

@router.websocket("/ws")
async def notifications_websocket(websocket: WebSocket, token: str = Query(...)):
    # Accept the handshake *before* authenticating. Per the ASGI spec, if an
    # app's first response is `websocket.close` (i.e. we reject before ever
    # accepting), a real ASGI server is required to answer with a generic
    # HTTP rejection — uvicorn sends a plain 403 and discards whatever close
    # code we passed. That's what was producing a 403 at the handshake here:
    # any early rejection (bad/expired token, or even a transient error
    # while looking the token up) surfaced as 403 instead of a proper
    # WebSocket close(4401) — and it also meant a valid connection was never
    # guaranteed to make it past that same pre-accept window cleanly.
    # Accepting unconditionally first, then closing with 4401 *after* the
    # handshake if auth fails, makes both paths deterministic: valid tokens
    # always connect and get "connected", invalid ones always get a real
    # WebSocket close(4401) that every WS client can observe (never a 403).
    await websocket.accept()
    db = SessionLocal()
    try:
        user = get_user_from_raw_token(token, db)
        if user is None:
            await websocket.close(code=4401)
            return

        user_id = user.id
        await notification_manager.register(user_id, websocket)

        unread_count = (
            db.query(models.Notification)
            .filter(models.Notification.user_id == user_id, models.Notification.is_read.is_(False))
            .count()
        )
        db.close()  # give the connection back: a socket can stay open for hours
        await websocket.send_json({"type": "connected", "unread_count": unread_count})

        try:
            while True:
                data = await receive_object(websocket)
                if data is None:
                    await websocket.send_json({"type": "error", "detail": "Messages must be JSON objects"})
                    continue
                if data.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                else:
                    await websocket.send_json(
                        {"type": "error", "detail": f"Unknown event type '{data.get('type')}'"}
                    )
        except WebSocketDisconnect:
            pass
        finally:
            await notification_manager.disconnect(user_id, websocket)
    finally:
        db.close()


# ==========================================================================
# Preferences — one row per user, created lazily on first touch (see
# models.NotificationPreference).
# ==========================================================================

def _get_or_create_preferences(db: Session, user_id: int) -> models.NotificationPreference:
    prefs = (
        db.query(models.NotificationPreference)
        .filter(models.NotificationPreference.user_id == user_id)
        .first()
    )
    if prefs is None:
        prefs = models.NotificationPreference(user_id=user_id)
        db.add(prefs)
        db.commit()
        db.refresh(prefs)
    return prefs


@router.get("/preferences", response_model=schemas.NotificationPreferencesOut)
@retry_on_conflict
def get_notification_preferences(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    return schemas.NotificationPreferencesOut.model_validate(
        _get_or_create_preferences(db, current_user.id)
    )


@router.put("/preferences", response_model=schemas.NotificationPreferencesOut)
@retry_on_conflict
def update_notification_preferences(
    payload: schemas.NotificationPreferencesUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    prefs = _get_or_create_preferences(db, current_user.id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(prefs, field, value)
    db.commit()
    db.refresh(prefs)
    return schemas.NotificationPreferencesOut.model_validate(prefs)


@router.put("/read-all", response_model=schemas.MessageResponse)
def mark_all_notifications_read(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    updated = (
        db.query(models.Notification)
        .filter(models.Notification.user_id == current_user.id, models.Notification.is_read.is_(False))
        .update({"is_read": True}, synchronize_session=False)
    )
    db.commit()
    return schemas.MessageResponse(message=f"Marked {updated} notification(s) as read")


# Last: "/unread-count" and "/preferences" would be read as an id here.
@router.get("/{notification_id}", response_model=schemas.NotificationOut)
def get_notification(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """One of your notifications (404 for someone else's). Doesn't mark it read."""
    notification = db.query(models.Notification).filter(
        models.Notification.id == notification_id, models.Notification.user_id == current_user.id).first()
    if notification is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return notification_service.notification_out(db, notification)

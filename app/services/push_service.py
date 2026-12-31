"""
Push notification service — Firebase Cloud Messaging (FCM).

FCM reaches Android directly and iOS through APNs (upload the APNs key in the
Firebase console; the iOS app must register its *FCM* token). Every push of a
notification to a device is a models.PushDelivery row: deliver() sends it and
stores the result, run_due() repeats temporary failures (background worker).

The Firebase Admin SDK is initialized lazily, on first send, from
whichever of these is set (checked in this order):
  - FIREBASE_CREDENTIALS_JSON        the service-account JSON itself, as a string
  - GOOGLE_APPLICATION_CREDENTIALS   path to a service-account JSON file
  - FIREBASE_SERVICE_ACCOUNT_FILE    same as above, an explicit alternative name

If none are set (or firebase-admin isn't installed), this stays a safe
no-op — same behavior as before this was implemented — so the API still
starts and runs normally without FCM configured.
"""

import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app import models

logger = logging.getLogger(__name__)

_firebase_app = None
_init_attempted = False
_init_lock = threading.Lock()


def _get_firebase_app():
    """Returns the initialized Firebase app, or None if FCM isn't configured.
    Only ever attempts initialization once per process."""
    global _init_attempted
    with _init_lock:
        if not _init_attempted:
            _init_firebase_app()
            _init_attempted = True
        return _firebase_app


def _init_firebase_app():
    global _firebase_app
    try:
        import firebase_admin
        from firebase_admin import credentials
    except ImportError:
        logger.warning("firebase-admin not installed — push notifications disabled")
        return None

    creds_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
    creds_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or os.getenv(
        "FIREBASE_SERVICE_ACCOUNT_FILE"
    )

    cred = None
    try:
        if creds_json:
            cred = credentials.Certificate(json.loads(creds_json))
        elif creds_path and os.path.exists(creds_path):
            cred = credentials.Certificate(creds_path)
    except Exception:
        logger.exception("Failed to load Firebase credentials — push notifications disabled")
        return None

    if cred is None:
        logger.warning("No Firebase credentials configured — push notifications disabled")
        return None

    try:
        _firebase_app = firebase_admin.initialize_app(cred, {"httpTimeout": 10})
    except ValueError:
        # Already initialized in this process (e.g. re-imported under a
        # test runner) — reuse the existing app instead of erroring.
        _firebase_app = firebase_admin.get_app()

    return _firebase_app


@dataclass
class PushResult:
    """What FCM said about one device."""
    status: str                     # sent | retry | failed | skipped
    error_code: str | None = None
    error_message: str | None = None
    message_id: str | None = None
    token_is_dead: bool = False     # the app was removed / the token replaced


def configured() -> bool:
    return _get_firebase_app() is not None


def _failure(exc: Exception) -> PushResult:
    from firebase_admin import exceptions, messaging

    text = str(exc)[:300]
    if isinstance(exc, messaging.UnregisteredError):
        return PushResult("failed", "unregistered", text, token_is_dead=True)
    if isinstance(exc, exceptions.InvalidArgumentError) and "registration token" in text.lower():
        return PushResult("failed", "invalid_token", text, token_is_dead=True)
    if isinstance(exc, messaging.SenderIdMismatchError):
        return PushResult("failed", "sender_id_mismatch", text)
    if isinstance(exc, messaging.ThirdPartyAuthError):
        return PushResult("failed", "apns_auth_error", text)
    code = str(getattr(exc, "code", None) or type(exc).__name__).lower()[:60]
    if isinstance(exc, (exceptions.UnavailableError, exceptions.InternalError, exceptions.ResourceExhaustedError,
                        exceptions.DeadlineExceededError, exceptions.UnknownError)):
        return PushResult("retry", code, text)
    return PushResult("failed", code, text)


def _build_message(token: str, title: str, body: str, data: dict[str, str]):
    """One message with what each platform needs to show it while the app is in
    the background or closed: high priority, sound, and an id so that a
    repeated send replaces the first instead of showing twice."""
    from firebase_admin import messaging

    silent = data.get("sound") == "none"
    ref = f"n{data['notification_id']}" if data.get("notification_id") else None
    private = data.get("show_on_lock_screen") == "false"
    ttl = int(data["ttl_seconds"]) if data.get("ttl_seconds") else None
    headers = {"apns-priority": "10", "apns-push-type": "alert"}
    if ref:
        headers["apns-collapse-id"] = ref
    if ttl:
        headers["apns-expiration"] = str(int(datetime.now(timezone.utc).timestamp()) + ttl)
    return messaging.Message(
        token=token,
        notification=messaging.Notification(title=title, body=body),
        data=data,
        android=messaging.AndroidConfig(
            priority="high",
            ttl=timedelta(seconds=ttl) if ttl else None,
            notification=messaging.AndroidNotification(
                tag=ref, sound=None if silent else "default",
                visibility="secret" if private else None,
                default_vibrate_timings=None if data.get("vibrate") == "false" else True,
            ),
        ),
        apns=messaging.APNSConfig(
            headers=headers,
            payload=messaging.APNSPayload(aps=messaging.Aps(
                sound=None if silent else "default",
                thread_id=f"chat-{data['conversation_id']}" if data.get("conversation_id") else None,
            )),
        ),
    )


def send_push(
    device_tokens: list[str],
    title: str,
    body: str,
    data: dict | None = None,
) -> list[PushResult]:
    """
    Send one push to one or more device tokens; one result per token.

    Synchronous (call it from a thread) and never raises: a failure is
    returned as a result, since the notification itself is already stored.
    """
    if not device_tokens:
        return []

    app = _get_firebase_app()
    if app is None:
        logger.info("Push notification skipped (FCM not configured) for %d device(s)", len(device_tokens))
        return [PushResult("skipped", "fcm_not_configured", "Firebase is not set up on this server")] * len(device_tokens)

    from firebase_admin import messaging

    # FCM data payloads must be string -> string.
    string_data = {str(k): str(v) for k, v in (data or {}).items()}
    results: list[PushResult] = []
    for start in range(0, len(device_tokens), 500):  # FCM's limit per call
        tokens = device_tokens[start:start + 500]
        try:
            response = messaging.send_each([_build_message(t, title, body, string_data) for t in tokens], app=app)
            results += [PushResult("sent", message_id=r.message_id) if r.success else _failure(r.exception)
                        for r in response.responses]
        except Exception as exc:  # noqa: BLE001 - e.g. bad credentials, no network
            logger.exception("FCM send failed for %d device(s)", len(tokens))
            results += [_failure(exc)] * len(tokens)
    failures = [r.error_code for r in results if r.status != "sent"]
    if failures:
        logger.warning("FCM push failed for %d/%d device(s): %s", len(failures), len(results), sorted(set(failures)))
    return results


# ---------------------------------------------------------------------------
# Delivery rows
# ---------------------------------------------------------------------------

RETRY_SECONDS = [30, 120, 600, 1800]     # waits after the 1st, 2nd ... failed try
LEASE = timedelta(minutes=5)             # a "pending" row older than this was left by a crash
PARALLEL_SENDS = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


MAX_PAYLOAD_BYTES = 3800     # FCM refuses more than 4096 bytes in all


def _cut(text: str, max_bytes: int) -> str:
    raw = text.encode()
    return text if len(raw) <= max_bytes else raw[:max(max_bytes - 3, 0)].decode(errors="ignore") + "\u2026"


def fit_payload(title: str, body: str, data: dict) -> dict:
    """The push as stored and sent: strings only and within FCM's limit. Ids
    are never cut, only what is shown (the app can load the rest)."""
    p = {"title": _cut(title, 200), "body": body, "data": {str(k): str(v) for k, v in data.items()}}

    def size() -> int:
        return sum(len(k.encode()) + len(v.encode()) for k, v in p["data"].items()) + len((p["title"] + p["body"]).encode())

    if size() > MAX_PAYLOAD_BYTES:
        p["body"] = _cut(body, 800)
        if "message" in p["data"]:
            p["data"]["message"] = _cut(p["data"]["message"], 500)
    if size() > MAX_PAYLOAD_BYTES:
        p["data"].pop("actor_avatar", None)
    return p


def prepare(db: Session, notification: models.Notification, *, title: str, body: str, data: dict,
            push_enabled: bool = True, background: bool = False) -> list[int]:
    """Adds one row per device of the recipient (no commit). Returns the ids
    to pass to deliver(); with push switched off the rows say "skipped". With
    `background` the push worker sends them and nothing is returned."""
    return prepare_many(db, [(notification, title, body, data, push_enabled)], background=background)


def prepare_many(db: Session, items: list[tuple], *, background: bool = False) -> list[int]:
    """prepare() for many recipients with one query for their devices. Each
    item is (notification, title, body, data, push_enabled)."""
    P = models.PushDelivery
    devices: dict[int, list] = {}
    for device in db.query(models.DeviceToken).filter(
            models.DeviceToken.user_id.in_({item[0].user_id for item in items})):
        devices.setdefault(device.user_id, []).append(device)
    # A grouped notification is pushed again with its new text (same rows).
    again = [n.id for n, *_ in items if (n.actor_count or 1) > 1]
    known = {(r.notification_id, r.device_token_id): r
             for r in db.query(P).filter(P.notification_id.in_(again))} if again else {}
    now, rows = _now(), []
    for notification, title, body, data, push_enabled in items:
        for device in devices.get(notification.user_id, []):
            row = known.get((notification.id, device.id))
            if row is not None and row.status == "pending" and row.attempts:
                continue        # being sent right now
            if row is None:
                row = P(notification_id=notification.id, device_token_id=device.id, user_id=notification.user_id,
                        platform=device.platform.value if device.platform else None)
                db.add(row)
            if push_enabled:
                row.status, row.error_code, row.error_message = "pending", None, None
                row.payload = fit_payload(title, body, data)
                # background: due at once (a second back: MySQL rounds up)
                row.attempts, row.next_attempt_at = (0, now - timedelta(seconds=1)) if background else (1, now + LEASE)
            else:
                row.status, row.error_code, row.payload = "skipped", "push_disabled", None
            rows.append(row)
    db.flush()
    return [] if background else [r.id for r in rows if r.status == "pending"]


def pushed_since(db: Session, notification_id: int, since: datetime) -> bool:
    return db.query(models.PushDelivery.id).filter(
        models.PushDelivery.notification_id == notification_id, models.PushDelivery.sent_at > since).first() is not None


def deliver(db: Session, delivery_ids: list[int]) -> None:
    """Send prepared rows (one FCM call per notification, in parallel) and
    store each result. Blocking: call it from a thread. The rows must be
    committed and belong to the caller (just prepared, or claimed)."""
    groups: dict[int, list[tuple[int, str, int]]] = {}
    payloads = {}
    rows = (
        db.query(models.PushDelivery, models.DeviceToken, models.Notification)
        .outerjoin(models.DeviceToken, models.DeviceToken.id == models.PushDelivery.device_token_id)
        .outerjoin(models.Notification, models.Notification.id == models.PushDelivery.notification_id)
        .filter(models.PushDelivery.id.in_(delivery_ids), models.PushDelivery.status == "pending")
        .all()
    )
    for row, device, notification in rows:
        reason = ("device_removed" if device is None or device.user_id != row.user_id
                  else "notification_deleted" if notification is None
                  else "already_read" if notification.is_read else None)
        if reason or not row.payload:
            _finish(db, row.id, row.attempts, PushResult("skipped", reason or "no_payload"))
            continue
        groups.setdefault(row.notification_id, []).append((row.id, device.token, row.attempts))
        payloads[row.notification_id] = row.payload
    db.commit()     # nothing stays locked while FCM answers

    def send(key):
        p = payloads[key]
        try:
            return send_push_now([token for _, token, _ in groups[key]], p)
        except Exception as exc:  # noqa: BLE001
            logger.exception("push of notification %s failed", key)
            return [PushResult("failed", type(exc).__name__.lower()[:60], str(exc)[:300])] * len(groups[key])

    if len(groups) == 1:
        answers = [send(key) for key in groups]
    else:
        with ThreadPoolExecutor(max_workers=PARALLEL_SENDS) as pool:
            answers = list(pool.map(send, groups))
    for key, results in zip(groups, answers):
        for i, (row_id, token, attempts) in enumerate(groups[key]):
            result = results[i] if results and i < len(results) else PushResult("failed", "no_result")
            _finish(db, row_id, attempts, result)
            if result.token_is_dead:
                # only this exact token: the user may have registered again meanwhile
                db.query(models.DeviceToken).filter(models.DeviceToken.token == token).delete(synchronize_session=False)
    db.commit()


def send_push_now(tokens: list[str], payload: dict) -> list[PushResult]:
    from app.services import notification_service  # the one place tests replace send_push
    return notification_service.send_push(tokens, title=payload["title"], body=payload["body"], data=payload["data"])


def _finish(db: Session, row_id: int, attempts: int, result: PushResult) -> None:
    status, wait = result.status, None
    if status == "retry":
        if attempts > len(RETRY_SECONDS):
            status = "failed"
        else:
            wait = _now() + timedelta(seconds=RETRY_SECONDS[attempts - 1])
    values = {"status": status, "error_code": result.error_code, "error_message": result.error_message,
              "provider_message_id": (result.message_id or "")[:255] or None, "next_attempt_at": wait,
              "sent_at": _now() if status == "sent" else None}
    if wait is None:
        values["payload"] = None     # a message preview isn't kept longer than needed
    db.query(models.PushDelivery).filter(models.PushDelivery.id == row_id).update(values, synchronize_session=False)


def run_due(db: Session, limit: int = 200) -> int:
    """Send again what failed temporarily or was left by a crash. Safe with
    several workers: each row is claimed with one conditional UPDATE."""
    P, claimed = models.PushDelivery, []
    due = (P.status.in_(("pending", "retry")), P.next_attempt_at <= _now())
    for (row_id,) in db.query(P.id).filter(*due).order_by(P.next_attempt_at).limit(limit).all():
        if db.query(P).filter(P.id == row_id, *due).update(
            {"status": "pending", "attempts": P.attempts + 1, "next_attempt_at": _now() + LEASE},
            synchronize_session=False,
        ):
            claimed.append(row_id)
    db.commit()
    if claimed:
        deliver(db, claimed)
    return len(claimed)


def summary(rows: list[models.PushDelivery]) -> str:
    """One word for all devices of a notification."""
    found = {r.status for r in rows}
    if not found:
        return "no_device"
    for status in ("pending", "retry", "sent", "failed"):
        if status in found:
            return {"retry": "pending"}.get(status, status)
    return "skipped"

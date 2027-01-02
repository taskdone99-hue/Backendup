import logging
import os
import re

import anyio

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.requests import HTTPConnection
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DataError
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.database import Base, engine
from app.schema_sync import sync_schema
from app.services.engagement import check_public_id
from app.services.media_service import RawStorageNotConfigured
from app.routers import (
    explore_routes,
    auth_routes,
    signup_routes,
    user_routes,
    privacy_routes,
    settings_routes,
    story_routes,
    content_routes,
    content_search_routes,
    watch_routes,
    comment_routes,
    video_routes,
    reel_split_routes,
    highlight_routes,
    saved_routes,
    share_routes,
    snap_routes,
    chat_routes,
    chat_conversation_settings_routes,
    chat_option_routes,
    chat_group_routes,
    notification_routes,
    post_details_routes,
    membership_routes,
    payment_routes,
    discord_routes,
    ads_routes,
    config_routes,
    location_routes,
    monetization_routes,
    creator_collaboration_routes,
    brand_collaboration_routes,
    search_routes,
    hashtag_routes,
    account_privacy_routes,
    analytics_content_routes,
    content_category_routes,
    message_settings_routes,  # NEW
    audio_routes,
    chat_attachment_routes,
    live_routes,
    report_routes,
    tag_routes,
    public_share_routes,
    translation_routes,
    profile_actions_routes,
    call_feature_routes,
    reel_insights_routes,
    kpp_analytics_routes,
    sticker_routes,
    long_video_routes,
    video_engagement_routes,
    video_parity_routes,
    upload_lifecycle_routes,
    upload_uid_settings_routes,
    video_quality_routes,
    comment_automation_routes,
    media_job_routes,
    upload_routes,
)

# Creates tables if they don't exist yet (fine for dev; use Alembic migrations in production).
# For an existing DB that already has a `users` table, also run
# `python -m app.add_profile_columns` once to add the new profile columns.
Base.metadata.create_all(bind=engine)
# create_all() never adds columns to existing tables; apply the additive
# column/ENUM changes newer code depends on (see app/schema_sync.py).
sync_schema(engine)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)

_INSIGHTS_TAGS = [
    {
        "name": "Post Insights",
        "description": (
            "Owner-only post analytics. Every endpoint exists twice with the same response: "
            "by numeric id `/api/posts/{post_id}/...` and by UID `/api/posts/uid/{post_uid}/...`. "
            "Both bodies carry `post_id` and `post_uid`. `period`: 12h, 24h, 7d, 30d, 6m, 1y, lifetime. "
            "Viewers record views with `POST .../insights/events` (the owner's own views are refused). "
            "Errors: 401 no token, 403 not the owner, 404 unknown id/UID; validation errors are 400 "
            "on the id routes and 422 on the UID routes."
        ),
    },
    {
        "name": "Video Insights",
        "description": (
            "Owner-only long-video analytics, by UID only: `/api/videos/uid/{video_uid}/...`. "
            "Every body carries `video_uid`. `period`: 12h, 24h, 7d, 30d, 6m, 1y, lifetime. "
            "A repeated `client_event_id` is counted once. "
            "Errors: 401 no token, 403 not the owner, 404 unknown UID, 422 numeric or malformed UID, "
            "400 other validation."
        ),
    },
]


async def _require_uid_paths(connection: HTTPConnection) -> None:
    """Reels and videos are addressed by UID only: a numeric or malformed
    `reel_uid` / `video_uid` in any /api path is a 422 (an unknown but
    well-formed one is the route's own 404)."""
    if not connection.url.path.startswith("/api/"):
        return
    params = connection.path_params
    kinds = {"reel_uid": "reel", "video_uid": "video", "content_uid": params.get("content_type")}
    for name, kind in kinds.items():
        if name in params and kind in ("reel", "video"):
            try:
                check_public_id(kind, params[name])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))


_MAX_PAGING = 10**15


async def _check_paging(connection: HTTPConnection) -> None:
    """An absurd offset / page overflows MySQL's BIGINT and ended in a 500."""
    for name in ("offset", "page", "members_page"):
        value = connection.query_params.get(name, "")
        if value.isdecimal() and int(value[:40]) > _MAX_PAGING:
            raise HTTPException(status_code=400, detail=f"{name} is too large")


app = FastAPI(title="Phone OTP Auth API", openapi_tags=_INSIGHTS_TAGS,
              dependencies=[Depends(_require_uid_paths), Depends(_check_paging)])

logger = logging.getLogger(__name__)


@app.on_event("startup")
def _start_media_worker() -> None:
    # Background FFmpeg/thumbnail/quality processing (app/services/media_jobs.py).
    from app import database
    from app.services import media_jobs
    media_jobs.start_worker(database.SessionLocal)
    _log_media_config()


def _log_media_config() -> None:
    """One-time startup summary (no secret values): GIF provider and what the
    video renderer can draw — shows up in api.log / journalctl after a restart."""
    import logging

    from app.services import chat_attachment_service, email_service, push_service, sms_service, video_render_service

    log = logging.getLogger("startup")
    try:
        log.warning(chat_attachment_service.gif_config_summary())
        log.warning("Verification codes: email=%s sms=%s",
                    email_service.active_backend() or "NOT CONFIGURED, email signup answers 503",
                    "msg91" if sms_service.delivery_configured() else "not configured")
        log.warning("Push notifications (FCM): %s", "configured" if push_service.configured() else "NOT CONFIGURED, nothing is sent")
        env = video_render_service.environment_report()
        log.warning("Video renderer: ffmpeg=%s text_font=%s emoji_font=%s emoji_ok=%s",
                    env["ffmpeg"] or "MISSING", env["text_font"] or "MISSING",
                    env["emoji_font"] or "MISSING", env["emoji_font_ok"])
        for problem in env["problems"]:
            log.warning("Video renderer: %s", problem)
    except Exception as exc:  # noqa: BLE001 — diagnostics must never stop startup
        log.warning("media config check failed: %s", exc.__class__.__name__)


@app.on_event("shutdown")
def _stop_media_worker() -> None:
    from app.services import media_jobs
    media_jobs.stop_worker()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_UID_422_PATHS = (
    # Post UID APIs: detail, comments, insights, audience.
    re.compile(r"^/api/posts/uid/[^/]*(/.*)?$"),
    # Global comments: /api/comments/{content_type}/uid/{content_uid}[/...]
    re.compile(r"^/api/comments/[^/]+/uid/[^/]*(/.*)?$"),
    # Reel remix info.
    re.compile(r"^/api/reels/uid/[^/]+/remix-info$"),
)
# DELETE /api/reels/uid/{reel_uid} only: GET on the same path is an older
# route and keeps its 400 behaviour.
_UID_422_DELETE_PATH = re.compile(r"^/api/reels/uid/[^/]+$")


# Fields that say WHICH post / reel / video / collection a request is about:
# a missing, wrong-type or badly formatted one is a 422 on every route.
_ID_FIELDS = {
    "target_type", "target_id", "target_uid", "content_id", "content_uid",
    "reel_uid", "video_uid", "reel_id", "post_id", "collection_id", "shared_post_id", "shared_reel_id",
}


def _id_error(errors: list[dict]) -> dict | None:
    for err in errors:
        if err["type"] == "content_ref" or (err["loc"] and err["loc"][-1] in _ID_FIELDS):
            return err
    return None


# Signup: these say which field is wrong, and list every wrong field.
_SIGNUP_PATH = re.compile(r"^/api/auth/(register|signup/[^/]+)$")


def _signup_field_error(err: dict) -> dict:
    """{"field", "message"} of one validation error, in words a user understands."""
    # loc is ("body", field); /register has "all" or "steps" in between
    path = [p for p in err["loc"][1:] if p not in ("all", "steps")]
    field, kind, value = (path[0] if path else None), err["type"], err.get("input")
    message = err["msg"].removeprefix("Value error, ")
    if kind == "json_invalid" or (field is None and kind != "value_error"):
        return {"field": None, "message": "Send the fields as JSON (Content-Type: application/json)"}
    if field is None:  # the only check over two fields
        if not str(value["confirm_password"]).strip():
            message = "confirm_password is required"
        return {"field": "confirm_password", "message": message}
    if kind == "missing" or value is None or (isinstance(value, str) and not value.strip()):
        message = f"{field} is required"
    elif kind.startswith("date_"):
        message = f"{field} must be a valid date (YYYY-MM-DD)"
    elif kind == "string_type":
        message = f"{field} must be text"
    elif kind != "value_error":
        message = f"{field}: {message}"
    return {"field": field, "message": message}


def _uses_422_validation(method: str, path: str) -> bool:
    """New UID APIs (Reels Remix / Post analytics / Post UID / Global
    comments) report request-validation errors as HTTP 422. Every other
    existing API keeps HTTP 400, unchanged."""
    if any(p.match(path) for p in _UID_422_PATHS):
        return True
    return method == "DELETE" and bool(_UID_422_DELETE_PATH.match(path))


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """
    Keeps HTTP 400 for existing API validation errors.
    Chat mode validation and the new UID APIs (see _uses_422_validation)
    use HTTP 422.
    """
    def clean_msg(msg: str) -> str:
        prefix = "Value error, "
        return msg[len(prefix):] if msg.startswith(prefix) else msg

    if _SIGNUP_PATH.match(request.url.path):
        errors = [_signup_field_error(e) for e in exc.errors()]
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST,
                            content={"message": errors[0]["message"], "errors": errors})

    id_error = _id_error(exc.errors())
    first = id_error or exc.errors()[0]
    if id_error is not None and id_error["type"] == "missing":
        first = {**id_error, "msg": f"{id_error['loc'][-1]} is required"}

    is_chat_mode = (
        request.method == "PUT"
        and request.url.path.startswith("/api/chat/conversations/")
        and request.url.path.endswith("/mode")
    )

    validation_status = (
        status.HTTP_422_UNPROCESSABLE_ENTITY
        if is_chat_mode or id_error is not None or _uses_422_validation(request.method, request.url.path)
        else status.HTTP_400_BAD_REQUEST
    )

    return JSONResponse(
        status_code=validation_status,
        content={"message": clean_msg(first["msg"])},
    )

@app.exception_handler(RawStorageNotConfigured)
async def raw_storage_handler(request: Request, exc: RawStorageNotConfigured):
    logger.error("Background uploads: storage is not configured (%s)", exc)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"message": "Upload storage is not configured"})


@app.exception_handler(DataError)
async def data_error_handler(request: Request, exc: DataError):
    """MySQL refused a value (text longer than its column, number out of
    range). That is a wrong request, not a server error."""
    logger.warning("%s %s: %s", request.method, request.url.path, type(exc.orig).__name__)
    return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"message": "A value is too long or out of range"})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """
    Returns HTTP errors in a consistent format:
        {"message": "..."}
    """
    return JSONResponse(
        status_code=exc.status_code,
        content={"message": exc.detail},
        headers=getattr(exc, "headers", None),
    )


class MediaFiles(StaticFiles):
    """Static files that answer Range requests (206). iPhones refuse to play
    a video without them, and Android has to download it all to jump ahead.
    (Built into Starlette only from 0.39, which this FastAPI doesn't allow.)"""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["accept-ranges"] = "bytes"
        headers = Headers(scope=scope)
        wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", headers.get("range", "").replace(" ", ""))
        if response.status_code != 200 or wanted is None or wanted[1] == wanted[2] == "":
            return response
        same = headers.get("if-range")
        if same and same not in (response.headers.get("etag"), response.headers.get("last-modified")):
            return response     # the file changed since: send all of it
        size = stat_result.st_size
        if wanted[1]:
            start, end = int(wanted[1]), min(int(wanted[2] or size - 1), size - 1)
        else:                   # the last n bytes
            start, end = max(0, size - int(wanted[2])), size - 1
        if start >= size or start > end:
            return Response(status_code=416, headers={"content-range": f"bytes */{size}", "accept-ranges": "bytes"})
        kept = {k: v for k, v in response.headers.items() if k != "content-length"}

        async def part():
            async with await anyio.open_file(full_path, "rb") as fh:
                await fh.seek(start)
                left = end - start + 1
                while left > 0 and (chunk := await fh.read(min(left, 256 * 1024))):
                    left -= len(chunk)
                    yield chunk

        body = iter(()) if scope["method"] == "HEAD" else part()
        return StreamingResponse(body, status_code=206, headers={
            **kept, "content-range": f"bytes {start}-{end}/{size}", "content-length": str(end - start + 1)})


app.mount("/static", MediaFiles(directory=STATIC_DIR), name="static")

app.include_router(auth_routes.router)
app.include_router(signup_routes.router)
app.include_router(privacy_routes.router)  # Privacy routes, including /api/privacy/blocked
app.include_router(user_routes.router)
app.include_router(settings_routes.router)
app.include_router(translation_routes.router)
app.include_router(profile_actions_routes.router)
app.include_router(call_feature_routes.router)
app.include_router(reel_insights_routes.router)
app.include_router(story_routes.router)
app.include_router(media_job_routes.router)  # upload processing status + chunked uploads
app.include_router(upload_routes.router)  # /api/uploads: background uploads
app.include_router(video_quality_routes.router)  # /qualities before generic reel/video routes
app.include_router(audio_routes.content_audio_router)  # /api/reels|videos/uid/{uid}/audio
app.include_router(content_routes.router)
app.include_router(content_search_routes.router)
app.include_router(content_routes.reels_router)
app.include_router(content_routes.video_uid_remix_router)  # UID-based video remix APIs
app.include_router(content_routes.videos_feed_router)
app.include_router(watch_routes.router)
app.include_router(comment_routes.router)
app.include_router(video_parity_routes.router)  # Static Video routes before /{video_id}
app.include_router(video_routes.videos_router)  # Drafts, captions and video upload settings
app.include_router(long_video_routes.router)
app.include_router(upload_lifecycle_routes.router)
app.include_router(video_engagement_routes.router)
app.include_router(video_routes.router)
app.include_router(reel_split_routes.router)
app.include_router(sticker_routes.router)
app.include_router(highlight_routes.router)
app.include_router(saved_routes.router)
app.include_router(share_routes.router)
app.include_router(snap_routes.router)
app.include_router(chat_routes.router)
app.include_router(chat_attachment_routes.router)  # gallery / location / contact / document / poll / GIF
app.include_router(chat_conversation_settings_routes.router)
app.include_router(chat_conversation_settings_routes.extra_router)
app.include_router(chat_option_routes.router)
app.include_router(chat_group_routes.router)  # group/participant details, group admin, streaks
app.include_router(comment_automation_routes.router)  # Comment-to-DM automation
app.include_router(notification_routes.router)
app.include_router(post_details_routes.router)
app.include_router(membership_routes.router)
app.include_router(payment_routes.router)
app.include_router(discord_routes.router)
app.include_router(ads_routes.router)
app.include_router(config_routes.router)
app.include_router(location_routes.router)
app.include_router(monetization_routes.router)
app.include_router(creator_collaboration_routes.router)
app.include_router(brand_collaboration_routes.router)
# privacy_routes is already included above (with /api/privacy/blocked); a
# second include only duplicated every route and its Swagger operation id.
app.include_router(account_privacy_routes.router)
app.include_router(analytics_content_routes.router)
app.include_router(content_category_routes.router)
app.include_router(message_settings_routes.router)  # NEW
app.include_router(search_routes.router)
app.include_router(hashtag_routes.router)
app.include_router(audio_routes.router)
app.include_router(live_routes.router)
app.include_router(report_routes.router)
app.include_router(report_routes.admin_router)
app.include_router(tag_routes.router)
app.include_router(public_share_routes.router)


@app.get("/")
def health_check():
    return {"status": "ok"}

app.include_router(kpp_analytics_routes.router)
app.include_router(upload_uid_settings_routes.router)
app.include_router(explore_routes.router)
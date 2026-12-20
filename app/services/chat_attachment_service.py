"""Chat attachments: documents, polls and GIFs (GIPHY / Tenor).

Gallery, location and contact messages need nothing beyond validation in the
router; documents, polls and GIFs have their own helpers here so the router
stays thin and the rules live in one place.

GIF configuration (environment):
    GIF_PROVIDER        giphy | tenor   (default: whichever has a key; giphy first)
    GIPHY_API_KEY       GIPHY API key
    TENOR_API_KEY       Tenor (Google) API key
    TENOR_CLIENT_KEY    Tenor client_key (optional, default "backendup")
    GIF_CONTENT_RATING  GIPHY rating, default "pg-13"; Tenor contentfilter is
                        derived from it (g -> high, pg -> medium, pg-13 -> low, r -> off)
"""
from __future__ import annotations

import logging
import os
import re
import uuid

import requests
from fastapi import HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app import models
from app.services import media_service

logger = logging.getLogger(__name__)

# Message types whose media_url isn't gallery media (kept out of GET
# /conversations/{id}/media; listed by GET /conversations/{id}/attachments).
NON_GALLERY_MESSAGE_TYPES = ("document", "gif")
ATTACHMENT_MESSAGE_TYPES = ("location", "contact", "document", "poll", "gif")

# ---------------------------------------------------------------- documents

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024  # 50 MB
DOCUMENT_SUBFOLDER = "chat_documents"
# extension -> (canonical MIME, accepted declared MIME types, signature check)
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP = b"PK\x03\x04"
DOCUMENT_TYPES: dict[str, tuple[str, set[str], str]] = {
    ".pdf": ("application/pdf", {"application/pdf"}, "pdf"),
    ".doc": ("application/msword", {"application/msword"}, "ole"),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",
              {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}, "zip"),
    ".xls": ("application/vnd.ms-excel", {"application/vnd.ms-excel"}, "ole"),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}, "zip"),
    ".ppt": ("application/vnd.ms-powerpoint", {"application/vnd.ms-powerpoint"}, "ole"),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation",
              {"application/vnd.openxmlformats-officedocument.presentationml.presentation"}, "zip"),
    ".txt": ("text/plain", {"text/plain"}, "text"),
    ".csv": ("text/csv", {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel"}, "text"),
    ".rtf": ("application/rtf", {"application/rtf", "text/rtf"}, "rtf"),
    ".zip": ("application/zip", {"application/zip", "application/x-zip-compressed"}, "zip"),
}
_GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream"}


def _bad(detail: str, code: int = status.HTTP_400_BAD_REQUEST) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _signature_ok(kind: str, head: bytes) -> bool:
    if kind == "pdf":
        return head.startswith(b"%PDF-")
    if kind == "ole":
        return head.startswith(_OLE)
    if kind == "zip":
        return head.startswith(_ZIP)
    if kind == "rtf":
        return head.startswith(b"{\\rtf")
    if kind == "text":
        return b"\x00" not in head
    return False


def _clean_filename(name: str | None, ext: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)[:200]
    return base or f"document{ext}"


def save_document(file: UploadFile) -> dict:
    """Validate (extension, declared type, size, file signature) and store a
    document under /static/chat_documents/. Returns the attachment fields."""
    if file is None or not getattr(file, "filename", None):
        raise _bad("file is required")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in DOCUMENT_TYPES:
        raise _bad("Unsupported document type. Allowed: " + ", ".join(sorted(e.lstrip(".") for e in DOCUMENT_TYPES)))
    mime, accepted, sig = DOCUMENT_TYPES[ext]
    declared = (file.content_type or "").lower().split(";")[0].strip()
    if declared not in accepted and declared not in _GENERIC_TYPES:
        raise _bad(f"File type '{declared}' doesn't match a {ext} document")
    size_hint = getattr(file, "size", None)
    if size_hint is not None and size_hint > MAX_DOCUMENT_BYTES:
        raise _bad(f"File too large — max {MAX_DOCUMENT_BYTES // (1024 * 1024)}MB")

    target_dir = media_service.STATIC_ROOT / DOCUMENT_SUBFOLDER
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{uuid.uuid4().hex}{ext}"
    size = 0
    head = b""
    try:
        file.file.seek(0)
    except (AttributeError, OSError, ValueError):
        pass
    with open(target, "wb") as out:
        while chunk := file.file.read(media_service.COPY_CHUNK_BYTES):
            if len(head) < 8192:
                head += chunk[: 8192 - len(head)]
            size += len(chunk)
            if size > MAX_DOCUMENT_BYTES:
                out.close()
                target.unlink(missing_ok=True)
                raise _bad(f"File too large — max {MAX_DOCUMENT_BYTES // (1024 * 1024)}MB")
            out.write(chunk)
    if size == 0:
        target.unlink(missing_ok=True)
        raise _bad("Empty file")
    if not _signature_ok(sig, head):
        target.unlink(missing_ok=True)
        raise _bad(f"File content is not a valid {ext.lstrip('.')} document")
    return {
        "url": media_service._public_url(f"{DOCUMENT_SUBFOLDER}/{target.name}"),
        "file_name": _clean_filename(file.filename, ext),
        "file_size": size,
        "mime_type": mime,
        "extension": ext.lstrip("."),
    }


# ---------------------------------------------------------------- polls

MAX_POLL_OPTIONS = 12


def poll_out(db: Session, poll: models.ChatPoll, viewer_id: int | None) -> dict:
    votes = db.query(models.ChatPollVote).filter(models.ChatPollVote.poll_id == poll.id).all()
    by_option: dict[int, list[int]] = {}
    for v in votes:
        by_option.setdefault(v.option_id, []).append(v.user_id)
    voters = {v.user_id for v in votes}
    total = len(votes)
    mine = sorted(v.option_id for v in votes if viewer_id is not None and v.user_id == viewer_id)
    options = []
    for o in poll.options:
        ids = by_option.get(o.id, [])
        options.append({
            "id": o.id,
            "text": o.text,
            "votes_count": len(ids),
            "percent": round(100 * len(ids) / total, 1) if total else 0.0,
            "voted_by_me": o.id in mine,
            "voter_ids": sorted(ids),
        })
    return {
        "id": poll.id,
        "message_id": poll.message_id,
        "conversation_id": poll.conversation_id,
        "creator_id": poll.creator_id,
        "question": poll.question,
        "allow_multiple_answers": bool(poll.allow_multiple_answers),
        "is_closed": bool(poll.is_closed),
        "closed_at": poll.closed_at,
        "total_votes": total,
        "voters_count": len(voters),
        "my_option_ids": mine,
        "options": options,
        "created_at": poll.created_at,
    }


def poll_out_for_message(db: Session, message_id: int, viewer_id: int | None) -> dict | None:
    poll = db.query(models.ChatPoll).filter(models.ChatPoll.message_id == message_id).first()
    return poll_out(db, poll, viewer_id) if poll is not None else None


def replace_votes(db: Session, poll: models.ChatPoll, user_id: int, option_ids: list[int]) -> None:
    if poll.is_closed:
        raise _bad("This poll is closed", status.HTTP_409_CONFLICT)
    ids = list(dict.fromkeys(option_ids))
    if len(ids) != len(option_ids):
        raise _bad("option_ids must not repeat")
    if not ids:
        raise _bad("Pick at least one option")
    if len(ids) > 1 and not poll.allow_multiple_answers:
        raise _bad("This poll allows only one answer")
    valid = {o.id for o in poll.options}
    if any(i not in valid for i in ids):
        raise _bad("option_ids must be options of this poll")
    db.query(models.ChatPollVote).filter(
        models.ChatPollVote.poll_id == poll.id, models.ChatPollVote.user_id == user_id
    ).delete(synchronize_session=False)
    for option_id in ids:
        db.add(models.ChatPollVote(poll_id=poll.id, option_id=option_id, user_id=user_id))
    db.commit()


# ---------------------------------------------------------------- GIFs

GIF_PROVIDERS = ("giphy", "tenor")
GIF_TIMEOUT_SECONDS = 8
_GIF_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_TENOR_FILTER = {"g": "high", "pg": "medium", "pg-13": "low", "r": "off"}


def _keys() -> dict[str, str | None]:
    return {"giphy": os.getenv("GIPHY_API_KEY") or None, "tenor": os.getenv("TENOR_API_KEY") or None}


def gif_config_summary() -> str:
    """One line for the startup log — names and presence only, never key values."""
    keys = _keys()
    configured = [p for p in GIF_PROVIDERS if keys[p]]
    if not configured:
        return ("GIF search disabled: set GIPHY_API_KEY (or TENOR_API_KEY) in the server environment / .env "
                "and restart; /api/chat/gifs/* answer 503 until then")
    preferred = (os.getenv("GIF_PROVIDER") or "").strip().lower() or configured[0]
    return f"GIF search enabled: providers with a key = {', '.join(configured)}; default = {preferred}"


def resolve_provider(requested: str | None) -> str:
    keys = _keys()
    if requested:
        provider = requested.strip().lower()
        if provider not in GIF_PROVIDERS:
            raise _bad("provider must be giphy or tenor")
    else:
        preferred = (os.getenv("GIF_PROVIDER") or "").strip().lower()
        provider = preferred if preferred in GIF_PROVIDERS and keys.get(preferred) else next(
            (p for p in GIF_PROVIDERS if keys[p]), preferred or "giphy")
    if not keys.get(provider):
        raise _bad(f"GIF provider '{provider}' is not configured", status.HTTP_503_SERVICE_UNAVAILABLE)
    return provider


def validate_gif_id(gif_id: str) -> str:
    gif_id = (gif_id or "").strip()
    if not _GIF_ID.match(gif_id):
        raise _bad("gif_id is invalid")
    return gif_id


def _rating() -> str:
    value = (os.getenv("GIF_CONTENT_RATING") or "pg-13").strip().lower()
    return value if value in _TENOR_FILTER else "pg-13"


def _http_get(url: str, params: dict) -> dict:
    """Single place that talks to the providers (tests patch this)."""
    host = url.split("/")[2] if "//" in url else url
    try:
        response = requests.get(url, params=params, timeout=GIF_TIMEOUT_SECONDS)
    except requests.RequestException as exc:
        # Never log the exception text: it contains the request URL, and the
        # API key travels as a query parameter (api_key= / key=).
        logger.warning("GIF provider request to %s failed: %s", host, exc.__class__.__name__)
        raise _bad("GIF provider is unavailable, try again", status.HTTP_502_BAD_GATEWAY)
    if response.status_code >= 400:
        logger.warning("GIF provider %s returned HTTP %s%s", host, response.status_code,
                       " (check the API key)" if response.status_code in (401, 403) else "")
        raise _bad("GIF provider is unavailable, try again", status.HTTP_502_BAD_GATEWAY)
    try:
        return response.json()
    except ValueError:
        raise _bad("GIF provider is unavailable, try again", status.HTTP_502_BAD_GATEWAY)


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _giphy_item(raw: dict) -> dict | None:
    images = raw.get("images") or {}
    original = images.get("original") or {}
    url = original.get("url")
    if not raw.get("id") or not url:
        return None
    preview = (images.get("fixed_width") or {}).get("url") or (images.get("preview_gif") or {}).get("url") or url
    return {"provider": "giphy", "gif_id": str(raw["id"]), "title": (raw.get("title") or "")[:200],
            "url": url, "preview_url": preview, "mp4_url": original.get("mp4"),
            "width": _int_or_none(original.get("width")), "height": _int_or_none(original.get("height"))}


def _tenor_item(raw: dict) -> dict | None:
    formats = raw.get("media_formats") or {}
    gif = formats.get("gif") or {}
    url = gif.get("url")
    if not raw.get("id") or not url:
        return None
    dims = gif.get("dims") or [None, None]
    return {"provider": "tenor", "gif_id": str(raw["id"]),
            "title": (raw.get("content_description") or raw.get("title") or "")[:200],
            "url": url, "preview_url": (formats.get("tinygif") or {}).get("url") or url,
            "mp4_url": (formats.get("mp4") or {}).get("url"),
            "width": _int_or_none(dims[0] if len(dims) > 0 else None),
            "height": _int_or_none(dims[1] if len(dims) > 1 else None)}


def _tenor_params(extra: dict) -> dict:
    return {"key": _keys()["tenor"], "client_key": os.getenv("TENOR_CLIENT_KEY") or "backendup",
            "media_filter": "gif,tinygif,mp4", "contentfilter": _TENOR_FILTER[_rating()], **extra}


def list_gifs(provider: str, *, query: str | None, limit: int, pos: str | None) -> dict:
    """Search (query set) or trending. `pos` is the opaque page cursor from
    the previous response's `next`."""
    if provider == "giphy":
        offset = _int_or_none(pos) or 0
        params = {"api_key": _keys()["giphy"], "limit": limit, "offset": offset, "rating": _rating()}
        if query:
            params["q"] = query
        data = _http_get(f"https://api.giphy.com/v1/gifs/{'search' if query else 'trending'}", params)
        items = [i for i in (_giphy_item(r) for r in data.get("data") or []) if i]
        page = data.get("pagination") or {}
        consumed = offset + (_int_or_none(page.get("count")) or len(items))
        total = _int_or_none(page.get("total_count"))
        nxt = str(consumed) if items and (total is None or consumed < total) else None
        return {"provider": provider, "items": items, "next": nxt}
    params = _tenor_params({"limit": limit})
    if pos:
        params["pos"] = pos
    if query:
        params["q"] = query
    data = _http_get(f"https://tenor.googleapis.com/v2/{'search' if query else 'featured'}", params)
    items = [i for i in (_tenor_item(r) for r in data.get("results") or []) if i]
    return {"provider": provider, "items": items, "next": data.get("next") or None}


def fetch_gif(provider: str, gif_id: str) -> dict | None:
    """One GIF by id, straight from the provider, so the URLs we store / send
    are the provider's own (never client-supplied)."""
    if provider == "giphy":
        data = _http_get(f"https://api.giphy.com/v1/gifs/{gif_id}", {"api_key": _keys()["giphy"]})
        raw = data.get("data")
        return _giphy_item(raw) if isinstance(raw, dict) else None
    data = _http_get("https://tenor.googleapis.com/v2/posts", _tenor_params({"ids": gif_id}))
    results = data.get("results") or []
    return _tenor_item(results[0]) if results else None


def favorite_out(row: models.GifFavorite) -> dict:
    return {"id": row.id, "provider": row.provider, "gif_id": row.gif_id, "title": row.title,
            "url": row.url, "preview_url": row.preview_url, "width": row.width, "height": row.height,
            "is_favorite": True, "created_at": row.created_at}


def mark_favorites(db: Session, user_id: int, items: list[dict]) -> list[dict]:
    if not items:
        return items
    rows = db.query(models.GifFavorite.provider, models.GifFavorite.gif_id).filter(
        models.GifFavorite.user_id == user_id).all()
    fav = {(p, g) for p, g in rows}
    return [{**i, "is_favorite": (i["provider"], i["gif_id"]) in fav} for i in items]


def resolve_gif(db: Session, user_id: int, provider: str | None, gif_id: str) -> dict:
    """GIF data for sending: the provider's record; if the provider is down
    or not configured, the sender's own saved favourite of that GIF."""
    gif_id = validate_gif_id(gif_id)
    name = (provider or "").strip().lower() or None
    if name is not None and name not in GIF_PROVIDERS:
        raise _bad("provider must be giphy or tenor")
    try:
        name = resolve_provider(name)
        gif = fetch_gif(name, gif_id)
    except HTTPException as exc:
        if exc.status_code not in (status.HTTP_502_BAD_GATEWAY, status.HTTP_503_SERVICE_UNAVAILABLE):
            raise
        fav = db.query(models.GifFavorite).filter_by(user_id=user_id, gif_id=gif_id, **(
            {"provider": name} if name else {})).first()
        if fav is None:
            raise
        return {k: v for k, v in favorite_out(fav).items() if k not in ("id", "created_at", "is_favorite")} | {
            "mp4_url": None}
    if gif is None:
        raise _bad("GIF not found", status.HTTP_404_NOT_FOUND)
    return gif

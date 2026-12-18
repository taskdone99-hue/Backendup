"""Endpoint sweep: every HTTP route in app.main:app, called several ways.

Cases per operation (METHOD path):
  no_token       no Authorization header -> 401 when login is required,
                 otherwise any handled response (< 500)
  bad_token      garbage bearer token -> 401 when login is required,
                 treated as anonymous (< 500) when login is optional
  valid          seeded ids + a request built from the OpenAPI schema, as
                 the resource owner (admin for /api/admin) -> < 500
  missing_ids    ids / UIDs that don't exist -> < 500, and a write
                 (PUT/PATCH/DELETE) must not report success
  invalid_input  wrong-typed body / query / path values -> 4xx, never 500
  other_user     a stranger (or a non-admin for admin routes) on the
                 owner's resources -> < 500; writes to someone else's
                 resource must not succeed unless that is the feature
                 (see OTHER_USER_ALLOWED)

Unhandled exceptions (SQLAlchemy errors, missing columns, None access,
response-model validation of null fields) fail the case with the error.
Each case runs on a fresh, freshly seeded SQLite database.
"""
import traceback

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import database
from app.auth import get_current_admin_user, get_current_user, get_current_user_optional
from app.database import get_db
from app.main import app

import api_sweep_support as S


def _deps(dependant, acc):
    for sub in dependant.dependencies:
        acc.add(sub.call)
        _deps(sub, acc)
    return acc


def _operations():
    ops = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        calls = _deps(route.dependant, set())
        if get_current_admin_user in calls:
            auth = "admin"
        elif get_current_user in calls:
            auth = "required"
        elif get_current_user_optional in calls:
            auth = "optional"
        else:
            auth = "none"
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            ops.append((method, route.path, auth))
    return sorted(ops, key=lambda o: (o[1], o[0]))


OPERATIONS = _operations()
SPEC = S.Spec(app.openapi())

# DELETEs that remove the CALLER'S OWN relationship to someone else's
# content or account (unlike, unsave, unfollow, unblock, ...). For these a
# different user getting 2xx is the feature, and repeating it is idempotent
# (2xx even when nothing is left to remove). Each was checked in the code:
# the query is always filtered by current_user.id, so nobody else's row can
# be touched.
OWN_RELATION_DELETES = {
    ("DELETE", "/api/audio/{audio_id}/save"),
    ("DELETE", "/api/chat/conversations/{conversation_id}/mute"),  # caller's mute; participant check added
    ("DELETE", "/api/follow/{user_id}"),
    ("DELETE", "/api/hashtags/{name}/follow"),
    ("DELETE", "/api/likes/{like_id}"),
    ("DELETE", "/api/live/{live_id}/like"),
    ("DELETE", "/api/posts/{post_id}/save"),
    ("DELETE", "/api/privacy/block/{user_id}"),
    ("DELETE", "/api/privacy/close-friends/{user_id}"),
    ("DELETE", "/api/privacy/mute/{user_id}"),
    ("DELETE", "/api/privacy/restrict/{user_id}"),
    ("DELETE", "/api/reels/uid/{reel_uid}/like"),
    ("DELETE", "/api/reels/uid/{reel_uid}/save"),
    ("DELETE", "/api/reels/{reel_id}/save"),
    ("DELETE", "/api/stories/{story_id}/react"),
    ("DELETE", "/api/videos/uid/{video_uid}/like"),
    ("DELETE", "/api/videos/uid/{video_uid}/save"),
    ("DELETE", "/api/videos/{video_id}/like"),
    ("DELETE", "/api/videos/{video_id}/save"),
}
# In the seed data the stranger SENT follow request 1, so cancelling it is
# their own action (the route returns 403 for anyone but the requester).
OTHER_USER_ALLOWED = OWN_RELATION_DELETES | {("DELETE", "/api/follow-requests/{request_id}")}

# Routes that call an outside service. With the network blocked in tests a
# handled 502/503 is the correct answer ("provider unavailable"); a 500 is not.
EXTERNAL_SERVICE = {
    ("POST", "/api/auth/verify-msg91-token"),   # MSG91
    ("GET", "/api/locations/places/search"),    # geocoding provider
    ("GET", "/api/locations/reverse-geocode"),  # geocoding provider
    ("POST", "/api/translate"),                 # LibreTranslate
    ("POST", "/api/stickers/remove-bg"),        # optional rembg engine not installed
    ("GET", "/api/chat/gifs/search"),           # GIPHY / Tenor (no API key in tests)
    ("GET", "/api/chat/gifs/trending"),         # GIPHY / Tenor
    ("POST", "/api/chat/gifs/favorites"),       # GIPHY / Tenor (resolves the GIF by id)
    ("POST", "/api/chat/conversations/{conversation_id}/attachments/gif"),  # GIPHY / Tenor
}


_SPLITS = {"splits": [{"user_id": 1, "percentage": 60}, {"user_id": 2, "percentage": 40}]}
# Request fields the schema alone can't supply (values listed only in prose,
# cross-field rules). Merged into the generated request for the valid and
# other_user cases.
OVERRIDES = {
    ("POST", "/api/ads/click"): {"json": {"placement": "feed", "platform": "android"}},
    ("POST", "/api/ads/impression"): {"json": {"placement": "feed", "platform": "android"}},
    ("PUT", "/api/chat/conversations/{conversation_id}/theme"): {"json": {"theme": "ocean"}},
    ("POST", "/api/reports"): {"json": {"target_type": "post", "target_id": 1, "reason": "spam"}},
    ("POST", "/api/search/recent"): {"json": {"query_text": "sweep"}},
    ("POST", "/api/locations"): {"json": {"name": "New Place", "latitude": 12.9, "longitude": 77.5}},
    ("PUT", "/v1/me/content-category"): {"json": {"category": "artist", "customCategory": None}},
    ("PUT", "/api/chat/options/{option_id}"): {"json": {"title": "Prices", "action": "prices"}},
    ("POST", "/api/share/internal"): {"json": {"content_type": "post", "content_id": 1, "recipient_ids": [2]}},
    ("POST", "/api/chat/conversations/{conversation_id}/messages"): {"json": {"content": "hello", "message_type": "text"}},
    ("PUT", "/api/chat/conversations/{conversation_id}/members/{user_id}/role"): {"json": {"role": "admin"}},
}
for _p in ("/api/videos/{video_id}", "/api/videos/uid/{video_uid}", "/api/reels/{reel_uid}"):
    OVERRIDES[("PUT", _p + "/revenue-split")] = {"json": _SPLITS}
    OVERRIDES[("PUT", _p + "/watch-time-split")] = {"json": _SPLITS}

# Viewer-side actions: the owner can't do them on their own content (reply to
# own story, count own playback, act on a call they placed, ...), so the
# valid case runs as the user the seed data makes the right actor.
VALID_AS = {
    ("POST", "/api/reels/{reel_id}/insights/events"): S.FRIEND,
    ("POST", "/api/videos/{video_id}/insights/events"): S.FRIEND,
    ("POST", "/api/stories/{story_id}/reply"): S.FRIEND,
    ("POST", "/api/stories/{story_id}/reshare"): S.FRIEND,
    ("POST", "/api/live/{live_id}/join"): S.FRIEND,
    ("POST", "/api/calls/{call_id}/action"): S.FRIEND,
    ("DELETE", "/api/comments/{comment_id}"): S.FRIEND,
    ("PUT", "/api/chat/messages/{message_id}"): S.FRIEND,
    ("DELETE", "/api/chat/messages/{message_id}"): S.FRIEND,
    ("POST", "/api/reports"): S.FRIEND,
    ("POST", "/api/brand-collaborations/{offer_id}/cancel"): S.FRIEND,
    ("POST", "/api/creator-collaborations/{request_id}/cancel"): S.FRIEND,
    ("DELETE", "/api/follow-requests/{request_id}"): S.STRANGER,
}


def _ok_status(method, path, status):
    if (method, path) in EXTERNAL_SERVICE and status in (502, 503):
        return True
    return status < 500


def _cases_for(method, path, auth):
    cases = ["no_token"]
    if auth != "none":
        cases.append("bad_token")
    cases.append("valid")
    if S.path_params(path):
        cases.append("missing_ids")
    cases.append("invalid_input")
    if auth in ("required", "admin") and (S.path_params(path) or auth == "admin"):
        cases.append("other_user")
    return cases


PARAMS = [
    pytest.param(m, p, a, c, id=f"{m} {p} [{c}]")
    for m, p, a in OPERATIONS for c in _cases_for(m, p, a)
]


@pytest.fixture()
def sweep_client(db, monkeypatch, tmp_path):
    import sys

    S.block_network(monkeypatch)
    for name, module in list(sys.modules.items()):
        if name.startswith("app") and hasattr(module, "STATIC_ROOT"):
            monkeypatch.setattr(module, "STATIC_ROOT", tmp_path / "static")
    (tmp_path / "static").mkdir()
    S.seed(db)

    def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    client = TestClient(app, raise_server_exceptions=True)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()


def _send(client, method, path, headers, *, path_mode="valid", query_mode="valid", body_mode="valid"):
    url = S.fill_path(path, path_mode)
    params = SPEC.query(method, path, "invalid" if query_mode == "invalid" else "valid")
    kind, payload = SPEC.body(method, path)
    extra = OVERRIDES.get((method, path), {}) if body_mode == "valid" else {}
    if "json" in extra:
        kind = "json"
        payload = {**(payload if isinstance(payload, dict) else {}), **extra["json"]}
        payload = {k: v for k, v in payload.items() if v is not None or k in extra["json"]}
    if "query" in extra:
        params = {**params, **extra["query"]}
    kw = {"headers": dict(headers), "params": params}
    if kind == "json":
        if body_mode == "invalid":
            kw["content"] = b'["not", "the", "expected", "object"]' if isinstance(payload, dict) else b'{"bad": '
            kw["headers"]["Content-Type"] = "application/json"
        else:
            kw["json"] = payload
    elif kind == "form":
        data, files = payload
        if body_mode == "invalid":
            kw["data"] = {k: "\x00not-valid" if k else v for k, v in data.items()} if not files else {}
            if not files:
                kw["data"] = {}
        else:
            kw["data"] = data
            if files:
                kw["files"] = [(k, f) for k, v in files.items() for f in (v if isinstance(v, list) else [v])]
    return client.request(method, url, **kw)


def _has_body_or_query(method, path):
    kind, _ = SPEC.body(method, path)
    op = SPEC.operation(method, path)
    return kind, [p for p in op.get("parameters", []) if p.get("in") == "query"]


@pytest.mark.parametrize("method,path,auth,case", PARAMS)
def test_endpoint(sweep_client, method, path, auth, case):
    client = sweep_client
    case_id = f"{method} {path} [{case}]"
    owner = S.ADMIN if auth == "admin" else S.OWNER
    status = None
    try:
        if case == "no_token":
            r = _send(client, method, path, {})
            status = r.status_code
            if auth in ("required", "admin"):
                assert status in (401, 403), f"expected 401/403 without a token, got {status}: {r.text[:200]}"
            else:
                assert _ok_status(method, path, status), r.text[:300]

        elif case == "bad_token":
            r = _send(client, method, path, S.BAD_TOKEN)
            status = r.status_code
            if auth in ("required", "admin"):
                assert status == 401, f"expected 401 for an invalid token, got {status}: {r.text[:200]}"
            else:
                assert _ok_status(method, path, status), r.text[:300]

        elif case == "valid":
            r = _send(client, method, path, S.token(VALID_AS.get((method, path), owner)))
            status = r.status_code
            assert _ok_status(method, path, status), r.text[:300]
            if 200 <= status < 300 and status != 204 and r.content and "json" in r.headers.get("content-type", ""):
                r.json()

        elif case == "missing_ids":
            r = _send(client, method, path, S.token(owner), path_mode="missing")
            status = r.status_code
            assert _ok_status(method, path, status), r.text[:300]
            if method in ("PUT", "PATCH", "DELETE") and (method, path) not in OWN_RELATION_DELETES:
                assert not (200 <= status < 300), f"write on a missing resource reported success ({status}): {r.text[:200]}"

        elif case == "invalid_input":
            kind, query = _has_body_or_query(method, path)
            int_path = any(p not in S.STRING_PARAMS for p in S.path_params(path))
            typed_query = any((SPEC.resolve(q.get("schema", {})).get("type") in ("integer", "number", "boolean")
                               or "enum" in SPEC.resolve(q.get("schema", {}))
                               or any(SPEC.resolve(s).get("type") in ("integer", "number", "boolean")
                                      for s in SPEC.resolve(q.get("schema", {})).get("anyOf", [])))
                              for q in query)
            if kind == "json":
                r = _send(client, method, path, S.token(owner), body_mode="invalid")
                status = r.status_code
                assert 400 <= status < 500, f"malformed JSON body should be 4xx, got {status}: {r.text[:200]}"
            elif int_path:
                r = _send(client, method, path, S.token(owner), path_mode="badtype")
                status = r.status_code
                assert 400 <= status < 500, f"non-numeric id should be 4xx, got {status}: {r.text[:200]}"
            elif typed_query:
                r = _send(client, method, path, S.token(owner), query_mode="invalid")
                status = r.status_code
                assert 400 <= status < 500, f"wrong-typed query should be 4xx, got {status}: {r.text[:200]}"
            elif kind == "form":
                r = _send(client, method, path, S.token(owner), body_mode="invalid")
                status = r.status_code
                assert status < 500, r.text[:300]
            else:
                r = client.request(method, S.fill_path(path), headers=S.token(owner),
                                   params={"limit": "-5", "offset": "abc", "page": "0", "unexpected": "x"})
                status = r.status_code
                assert status < 500, r.text[:300]

        elif case == "other_user":
            caller = S.OWNER if auth == "admin" else S.STRANGER
            r = _send(client, method, path, S.token(caller))
            status = r.status_code
            assert _ok_status(method, path, status), r.text[:300]
            if auth == "admin":
                assert status == 403, f"non-admin should get 403, got {status}"
            elif method in ("PUT", "PATCH", "DELETE") and (method, path) not in OTHER_USER_ALLOWED:
                assert not (200 <= status < 300), f"another user changed the owner's resource ({status}): {r.text[:200]}"
    except AssertionError as exc:
        S.record(case_id, method, path, case, status, False, str(exc).splitlines()[0][:300])
        raise
    except Exception as exc:  # unhandled server error -> would be a 500
        tb = traceback.format_exception(type(exc), exc, exc.__traceback__)
        where = next((line.strip() for line in reversed(tb) if "/app/" in line), "")
        S.record(case_id, method, path, case, 500, False, f"{type(exc).__name__}: {str(exc)[:200]} @ {where[:200]}")
        pytest.fail(f"unhandled {type(exc).__name__}: {exc} @ {where}", pytrace=False)
    S.record(case_id, method, path, case, status, True,
             "" if status is None or status < 400 else (r.text[:160] if "r" in locals() else ""))

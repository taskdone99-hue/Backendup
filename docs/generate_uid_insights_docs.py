"""Generate UID Insights/Audience response sheets + Postman collection.

Runs the real FastAPI app against an in-memory SQLite DB (never staging or
production) and records the actual responses, so the sheets cannot drift from
the code. Usage:  python docs/uid_insights/generate_uid_insights_docs.py
"""
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("MSG91_AUTHKEY", "docs-generator")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import database  # noqa: E402

_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
_Session = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
database.engine, database.SessionLocal = _engine, _Session

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import Workbook  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

from app import models  # noqa: E402
from app.auth import get_current_user  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402

OUT = os.path.dirname(os.path.abspath(__file__))
SUFFIXES = [
    "insights", "insights/engagement", "insights/reach", "insights/views",
    "insights/interactions", "insights/timeline", "insights/impact-rates",
    "insights/retention", "insights/sources", "audience", "audience/viewers",
    "audience/age", "audience/countries", "audience/gender",
]
Base.metadata.create_all(bind=_engine)
db = _Session()
state = {"user": None}
app.dependency_overrides[get_db] = lambda: (yield db)


def _auth():
    if state["user"] is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return state["user"]


app.dependency_overrides[get_current_user] = _auth
client = TestClient(app)


def mk_user(name):
    u = models.User(username=name, email=f"{name}@example.test", hashed_password="x", is_active=True)
    db.add(u); db.commit(); db.refresh(u)
    return u


owner, v1, v2, stranger = (mk_user(n) for n in ("owner", "viewer_follower", "viewer_other", "stranger"))
db.add(models.Follow(follower_id=v1.id, following_id=owner.id)); db.commit()
reel = models.Reel(user_id=owner.id, video_url="/static/reels/demo.mp4", video_uid=str(uuid.uuid4()), title="Demo reel")
video = models.Video(user_id=owner.id, video_uid=str(uuid.uuid4()), title="Demo video", video_url="/static/videos/demo.mp4")
db.add_all([reel, video]); db.commit(); db.refresh(reel); db.refresh(video)

MODULES = {
    "reels": {"label": "Reels", "uid": reel.video_uid, "numeric": reel.id},
    "videos": {"label": "Videos", "uid": video.video_uid, "numeric": video.id},
}


def call(user, method, path, body=None):
    state["user"] = user
    r = client.get(path) if method == "GET" else client.post(path, json=body)
    try:
        payload = r.json()
    except Exception:
        payload = r.text
    return r.status_code, payload


rows = {k: [] for k in MODULES}
postman_items = {k: [] for k in MODULES}


def record(mod, name, user, method, suffix, body=None, uid=None, note=""):
    cfg = MODULES[mod]
    uid = uid if uid is not None else cfg["uid"]
    path = f"/api/{mod}/uid/{uid}/{suffix}"
    status, payload = call(user, method, path, body)
    rows[mod].append({"name": name, "method": method, "path": f"/api/{mod}/uid/{{{mod[:-1]}_uid}}/{suffix}",
                      "status": status, "body": body, "response": payload, "note": note})
    return status, payload


for mod, cfg in MODULES.items():
    ev = f"events"
    # seed realistic events through the real UID endpoint
    record(mod, "Record view (feed, follower)", v1, "POST", "insights/events",
           {"event_type": "view", "source": "feed", "watched_seconds": 12, "progress_percent": 80, "client_event_id": "demo-evt-1"})
    record(mod, "Record view (duplicate client_event_id -> idempotent)", v1, "POST", "insights/events",
           {"event_type": "view", "source": "feed", "watched_seconds": 12, "progress_percent": 80, "client_event_id": "demo-evt-1"},
           note="Same client_event_id is a retry; not counted twice.")
    record(mod, "Record view (explore, non-follower)", v2, "POST", "insights/events",
           {"event_type": "view", "source": "explore", "watched_seconds": 7, "progress_percent": 40, "client_event_id": "demo-evt-2"})
    record(mod, "Record skip", v2, "POST", "insights/events", {"event_type": "skip", "source": "explore"})
    record(mod, "Owner cannot record own view (400)", owner, "POST", "insights/events", {"event_type": "view"})
    record(mod, "Invalid payload (400)", v1, "POST", "insights/events", {"event_type": "bogus"})
    for s in SUFFIXES:
        record(mod, f"Owner GET {s}", owner, "GET", s)
    record(mod, "Non-owner GET insights (403)", stranger, "GET", "insights")
    record(mod, "Unauthenticated GET insights (401)", None, "GET", "insights")
    record(mod, "Invalid UID GET insights (404)", owner, "GET", "insights", uid="not-a-real-uid")
    record(mod, "Invalid UID POST event (404)", v1, "POST", "insights/events", {"event_type": "view"}, uid="not-a-real-uid")
    # legacy numeric parity check, recorded for the sheet
    st_n, body_n = call(owner, "GET", f"/api/{mod}/{cfg['numeric']}/insights")
    st_u, body_u = call(owner, "GET", f"/api/{mod}/uid/{cfg['uid']}/insights")
    rows[mod].append({"name": "Parity: numeric route == UID route (insights)", "method": "GET",
                      "path": f"/api/{mod}/{{{mod[:-1]}_id}} vs /api/{mod}/uid/{{{mod[:-1]}_uid}}",
                      "status": st_n, "body": None, "response": {"numeric_status": st_n, "uid_status": st_u, "identical": body_n == body_u},
                      "note": "Legacy numeric routes remain available."})


def postman_request(mod, r):
    uidvar = f"{{{{{mod[:-1]}_uid}}}}"
    path = r["path"].replace(f"{{{mod[:-1]}_uid}}", uidvar)
    segs = [s for s in path.split("/") if s]
    item = {
        "name": r["name"],
        "request": {
            "method": r["method"],
            "header": [{"key": "Authorization", "value": "Bearer {{access_token}}"}, {"key": "Content-Type", "value": "application/json"}],
            "url": {"raw": "{{base_url}}" + path, "host": ["{{base_url}}"], "path": segs},
        },
        "response": [{
            "name": f"{r['status']}", "status": str(r["status"]), "code": r["status"],
            "_postman_previewlanguage": "json",
            "header": [{"key": "Content-Type", "value": "application/json"}],
            "body": json.dumps(r["response"], indent=2, default=str),
            "originalRequest": {"method": r["method"], "url": {"raw": "{{base_url}}" + path}},
        }],
    }
    if r["method"] == "POST":
        item["request"]["body"] = {"mode": "raw", "raw": json.dumps(r["body"], indent=2),
                                   "options": {"raw": {"language": "json"}}}
    if "Unauthenticated" in r["name"]:
        item["request"]["header"] = [h for h in item["request"]["header"] if h["key"] != "Authorization"]
    return item


collection = {
    "info": {"name": "Backendup - UID Insights & Audience (Reels, Videos)",
             "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
             "description": "UID-based insights/audience APIs. Staging only: set base_url to the staging host."},
    "variable": [{"key": "base_url", "value": "https://STAGING-HOST"}, {"key": "access_token", "value": ""},
                 {"key": "reel_uid", "value": ""}, {"key": "video_uid", "value": ""}],
    "item": [],
}
for mod, cfg in MODULES.items():
    collection["item"].append({"name": cfg["label"], "item": [
        postman_request(mod, r) for r in rows[mod] if not r["name"].startswith("Parity")]})
with open(os.path.join(OUT, "uid_insights_postman_collection.json"), "w") as f:
    json.dump(collection, f, indent=2, default=str)

wb = Workbook(); wb.remove(wb.active)
hdr_fill = PatternFill("solid", fgColor="1F3864")
for mod, cfg in MODULES.items():
    ws = wb.create_sheet(cfg["label"])
    heads = ["#", "Case", "Method", "Path", "Status", "Request body", "Response (actual)", "Note"]
    ws.append(heads)
    for c in ws[1]:
        c.font = Font(name="Arial", bold=True, color="FFFFFF"); c.fill = hdr_fill
    for i, r in enumerate(rows[mod], 1):
        ws.append([i, r["name"], r["method"], r["path"], r["status"],
                   json.dumps(r["body"], default=str) if r["body"] else "",
                   json.dumps(r["response"], indent=1, default=str)[:30000], r["note"]])
    for col, w in zip("ABCDEFGH", (5, 46, 8, 58, 8, 42, 90, 40)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.font = Font(name="Arial", size=10); c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
wb.save(os.path.join(OUT, "uid_insights_api_response_sheets.xlsx"))
print({m: len(v) for m, v in rows.items()})
bad = [(m, r["name"], r["status"]) for m, v in rows.items() for r in v
       if (r["name"].startswith("Owner GET") and r["status"] != 200)]
print("unexpected owner GET statuses:", bad)
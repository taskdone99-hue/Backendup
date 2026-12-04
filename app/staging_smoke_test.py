"""Live smoke test for staging: run ON the server before sharing payloads.

    cd /opt/Backendup-staging
    venv/bin/python -m app.staging_smoke_test --owner-id 2 --commenter-id 4

It calls the real API (default http://127.0.0.1:8001) as two real users
(tokens are minted locally, so no passwords are needed), covering:

  * reel + long-video upload (async processing, FFmpeg thumbnail)
  * reel comments and video comments: text, photo, list, delete (by uid)
  * Comment-to-DM: create, suggestions, preview, test, activate, a real
    comment that triggers it, DM + "Send link" tap + hook DM, logs, pause, delete
  * notifications list

Everything it creates is deleted at the end. Every request and its real
response is written to smoke_report.json — share those as the payloads.
Exit code 0 = all passed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

import requests

from app import models
from app.auth import create_access_token
from app.database import SessionLocal

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7V\xbd\xfa\x00\x00\x00\x00IEND\xaeB`\x82")


class Smoke:
    def __init__(self, base: str, owner: models.User, commenter: models.User):
        self.base = base.rstrip("/")
        self.tokens = {
            "owner": create_access_token(data={"sub": str(owner.id)}),
            "commenter": create_access_token(data={"sub": str(commenter.id)}),
        }
        self.names = {"owner": owner.username, "commenter": commenter.username}
        self.report: list[dict] = []
        self.failures = 0
        self.cleanup: list[tuple[str, str, str]] = []

    def call(self, name, who, method, path, expect, **kw):
        url = self.base + path
        headers = {"Authorization": f"Bearer {self.tokens[who]}", **kw.pop("headers", {})}
        started = time.perf_counter()
        try:
            r = requests.request(method, url, headers=headers, timeout=120, **kw)
            status, text = r.status_code, r.text
        except requests.RequestException as exc:
            status, text = 0, str(exc)
        ms = int((time.perf_counter() - started) * 1000)
        try:
            body = json.loads(text)
        except ValueError:
            body = text[:500]
        ok = status in (expect if isinstance(expect, (list, tuple)) else [expect])
        self.failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {status:>3}  {ms:>5}ms  {method:<6} {path}   [{name}]")
        if not ok:
            print(f"      expected {expect}, got: {str(body)[:300]}")
        entry = {"name": name, "as": self.names[who], "method": method, "url": url, "status": status,
                 "ok": ok, "ms": ms, "response": body}
        if "json" in kw:
            entry["request_json"] = kw["json"]
        if "data" in kw:
            entry["request_form"] = kw["data"]
        if "files" in kw:
            entry["request_files"] = {k: v[0] for k, v in kw["files"].items()}
        self.report.append(entry)
        return body if ok else None

    def wait_job(self, upload_id, who="owner", timeout=90):
        deadline = time.time() + timeout
        body = None
        while time.time() < deadline:
            body = requests.get(f"{self.base}/api/media/jobs/{upload_id}",
                                headers={"Authorization": f"Bearer {self.tokens[who]}"}, timeout=30).json()
            if body.get("status") in ("completed", "failed"):
                break
            time.sleep(2)
        ok = bool(body) and body.get("status") == "completed"
        self.failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  job {upload_id[:8]}… -> {body and body.get('status')} "
              f"(thumbnail: {bool(body and body['media'].get('thumbnail_url'))})")
        self.report.append({"name": "processing job result", "status": body and body.get("status"),
                            "ok": ok, "response": body})
        return body if ok else None


def make_clip(path, w, h):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size={w}x{h}:rate=24:duration=3", "-f", "lavfi", "-i", "sine=duration=3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path],
                   check=True)


def run(s: Smoke) -> None:
    tmp = tempfile.mkdtemp()
    reel_clip, video_clip = os.path.join(tmp, "reel.mp4"), os.path.join(tmp, "video.mp4")
    make_clip(reel_clip, 720, 1280)
    make_clip(video_clip, 1280, 720)
    ASYNC = {"Prefer": "respond-async"}

    print("\n== Uploads (background processing + FFmpeg)")
    reel = s.call("reel upload (async)", "owner", "POST", "/api/reels", 202, headers=ASYNC,
                  files={"file": ("reel.mp4", open(reel_clip, "rb"), "video/mp4")},
                  data={"caption": "smoke test reel"})
    video = s.call("long video upload (async)", "owner", "POST", "/api/videos", 202, headers=ASYNC,
                   files={"file": ("video.mp4", open(video_clip, "rb"), "video/mp4")},
                   data={"title": "smoke test video"})
    if reel:
        s.cleanup.append(("owner", "DELETE", f"/api/reels/{reel['record_id']}"))
        s.wait_job(reel["upload_id"])
    if video:
        s.cleanup.append(("owner", "DELETE", f"/api/videos/{video['record_id']}"))
        s.wait_job(video["upload_id"])
    if not reel or not video:
        return
    reel_id = reel["record_id"]
    reel_uid = (s.call("reel detail", "owner", "GET", f"/api/reels/{reel_id}", 200) or {}).get("video_uid")
    video_uid = video["video"]["video_uid"]

    print("\n== Video comments (by uid)")
    vc = s.call("video text comment", "commenter", "POST", f"/api/videos/uid/{video_uid}/comments", 201,
                json={"content": "nice video"})
    vm = s.call("video photo comment", "commenter", "POST", f"/api/videos/uid/{video_uid}/comments/media", 201,
                files={"media": ("emoji.png", PNG, "image/png")}, data={"caption": "testing image comment"})
    s.call("video comments list", "owner", "GET", f"/api/videos/uid/{video_uid}/comments", 200)
    if vc:
        s.call("delete own video comment", "commenter", "DELETE",
               f"/api/videos/uid/{video_uid}/comments/{vc['id']}", 200)
    if vm:
        s.call("owner deletes photo comment", "owner", "DELETE",
               f"/api/videos/uid/{video_uid}/comments/{vm['id']}", 200)

    print("\n== Reel comments")
    if reel_uid:
        rc = s.call("reel text comment (uid)", "commenter", "POST", f"/api/reels/uid/{reel_uid}/comments", 201,
                    json={"content": "nice reel"})
        rm = s.call("reel photo comment (uid)", "commenter", "POST", f"/api/reels/uid/{reel_uid}/comments/media",
                    201, files={"media": ("emoji.png", PNG, "image/png")}, data={"caption": "image on reel"})
        s.call("reel comments list (uid)", "owner", "GET", f"/api/reels/uid/{reel_uid}/comments", 200)
        for c in (rc, rm):
            if c:
                s.call("delete own reel comment (uid)", "commenter", "DELETE",
                       f"/api/reels/uid/{reel_uid}/comments/{c['id']}", 200)
    rc2 = s.call("reel text comment (id)", "commenter", "POST", f"/api/reels/{reel_id}/comments", 201,
                 json={"content": "by id"})
    if rc2:
        s.call("delete comment (id)", "commenter", "DELETE", f"/api/comments/{rc2['id']}", 200)

    print("\n== Comment-to-DM automation")
    B = "/api/comment-dm-automations"
    s.call("suggestions", "owner", "GET", f"{B}/suggestions", 200)
    a = s.call("create + activate", "owner", "POST", B, 201, json={
        "name": "Smoke test", "content_type": "reel", "content_id": reel_id,
        "reply_message": "Check your DMs!", "keywords": ["SMOKELINK"],
        "dm_message": "Hey! Thanks for commenting. Tap below to get the link 👇",
        "reaction_label": "Send link",
        "hook_message": "Here is your exclusive resource! Tap the button below to open it:",
        "buttons": [{"label": "Open Resource →", "url": "https://krizil.app/guide"}],
        "activate": True})
    if a:
        aid = a["id"]
        s.cleanup.insert(0, ("owner", "DELETE", f"{B}/{aid}"))
        s.call("list", "owner", "GET", f"{B}?status=active", 200)
        s.call("get", "owner", "GET", f"{B}/{aid}", 200)
        s.call("update (PATCH)", "owner", "PATCH", f"{B}/{aid}", 200, json={"name": "Smoke test (edited)"})
        s.call("preview", "owner", "GET", f"{B}/{aid}/preview", 200)
        s.call("test (dry run)", "owner", "POST", f"{B}/{aid}/test", 200,
               json={"comment_text": "send me the smokelink please"})
        trigger = s.call("commenter comments keyword (triggers DM)", "commenter", "POST",
                         f"/api/reels/{reel_id}/comments", 201, json={"content": "SMOKELINK please 🔥"})
        logs = s.call("logs", "owner", "GET", f"{B}/{aid}/logs?include_tests=false", 200)
        run_row = (logs or {}).get("items", [{}])[0] if logs and logs.get("items") else {}
        ok = run_row.get("status") == "completed"
        s.failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  automation run status: {run_row.get('status')} "
              f"{run_row.get('skip_reason') or ''} {run_row.get('error') or ''}")
        if ok:
            cid = run_row["conversation_id"]
            msgs = s.call("commenter sees DM", "commenter", "GET", f"/api/chat/conversations/{cid}/messages", 200)
            dm = next((m for m in (msgs or {}).get("items", []) if m.get("id") == run_row["dm_message_id"]), None)
            if dm and dm.get("options"):
                s.call("tap 'Send link'", "commenter", "POST", f"/api/chat/messages/{dm['id']}/option", 200,
                       json={"option_id": dm["options"][0]["id"]})
                time.sleep(1)
                logs2 = s.call("logs after tap", "owner", "GET", f"{B}/{aid}/logs?include_tests=false", 200)
                hook_ok = bool(logs2 and logs2["items"][0].get("hook_message_id"))
                s.failures += 0 if hook_ok else 1
                print(f"{'PASS' if hook_ok else 'FAIL'}  hook DM with CTA link sent")
        if trigger:
            s.cleanup.insert(0, ("commenter", "DELETE", f"/api/comments/{trigger['id']}"))
        s.call("pause", "owner", "POST", f"{B}/{aid}/pause", 200)

    print("\n== Notifications")
    s.call("notifications (owner)", "owner", "GET", "/api/notifications?limit=10&offset=0", 200)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:8001")
    p.add_argument("--owner-id", type=int, required=True, help="user who uploads + owns the automation")
    p.add_argument("--commenter-id", type=int, required=True, help="a second user who comments")
    p.add_argument("--report", default="smoke_report.json")
    args = p.parse_args()

    db = SessionLocal()
    owner = db.get(models.User, args.owner_id)
    commenter = db.get(models.User, args.commenter_id)
    if owner is None or commenter is None or owner.id == commenter.id:
        sys.exit("Need two different existing users: --owner-id and --commenter-id")
    print(f"owner: {owner.username} (id {owner.id})   commenter: {commenter.username} (id {commenter.id})")
    s = Smoke(args.base, owner, commenter)
    try:
        run(s)
    finally:
        print("\n== Cleanup")
        for who, method, path in s.cleanup:
            s.call("cleanup", who, method, path, [200, 204, 404])
        with open(args.report, "w") as f:
            json.dump(s.report, f, indent=2, default=str, ensure_ascii=False)
        print(f"\n{'ALL PASSED' if s.failures == 0 else f'{s.failures} FAILED'}  — full requests/responses in {args.report}")
        db.close()
    sys.exit(1 if s.failures else 0)


if __name__ == "__main__":
    main()

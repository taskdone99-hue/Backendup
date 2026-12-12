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
  * Hidden Words (owner saves words -> commenter's matching comments are
    hidden on post / reel / video lists, replies and counts; case and
    phrase matching). Run just this part with --only hidden-words.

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
        auth = {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}   # who=None: logged out
        headers = {**auth, **kw.pop("headers", {})}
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
        entry = {"name": name, "as": self.names.get(who, "anonymous"), "method": method, "url": url, "status": status,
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
                  data={"title": "smoke test reel", "caption": "smoke test reel"})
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


def check(s: Smoke, label: str, ok: bool, detail="") -> None:
    s.failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}  {label}  {detail}")
    s.report.append({"name": label, "ok": ok, "detail": str(detail)})


def run_hidden_words(s: Smoke) -> None:
    """Two-account Hidden Words check against the live staging API."""
    tag = f"hw{int(time.time())}"          # unique, so real comments are never matched
    word, phrase = f"{tag}scam", f"{tag} free money"

    print("\n== Hidden Words: setup")
    before = s.call("owner comment settings (before)", "owner", "GET", "/api/users/me/comment-settings", 200) or {}
    post = s.call("owner creates post", "owner", "POST", "/api/posts", [201, 202],
                  files={"file": ("hw.png", PNG, "image/png")}, data={"caption": "hidden words smoke test"})
    reel = s.call("owner reel (async)", "owner", "POST", "/api/reels", 202, headers={"Prefer": "respond-async"},
                  files={"file": ("reel.mp4", open(_clip("reel", 720, 1280), "rb"), "video/mp4")},
                  data={"title": "hidden words smoke test", "caption": "hidden words smoke test"})
    video = s.call("owner video (async)", "owner", "POST", "/api/videos", 202, headers={"Prefer": "respond-async"},
                   files={"file": ("video.mp4", open(_clip("video", 1280, 720), "rb"), "video/mp4")},
                   data={"title": "hidden words smoke test"})
    post_id = (post or {}).get("id") or (post or {}).get("record_id")
    if post_id:
        s.cleanup.append(("owner", "DELETE", f"/api/posts/{post_id}"))
    if reel:
        s.cleanup.append(("owner", "DELETE", f"/api/reels/{reel['record_id']}"))
        s.wait_job(reel["upload_id"])
    if video:
        s.cleanup.append(("owner", "DELETE", f"/api/videos/{video['record_id']}"))
        s.wait_job(video["upload_id"])
    reel_id = reel and reel["record_id"]
    reel_uid = reel_id and (s.call("reel detail", "owner", "GET", f"/api/reels/{reel_id}", 200) or {}).get("video_uid")
    video_uid = video and video["video"]["video_uid"]

    # Owner saves the words — nothing else (no toggle call).
    ids = []
    for w in (word.upper(), phrase):
        r = s.call(f"owner saves hidden word '{w}'", "owner", "POST", "/api/users/me/hidden-words", 201, json={"word": w})
        if r:
            ids.append(r["id"])
    # Restore the owner's real settings afterwards (cleanup runs in order).
    for wid in ids:
        s.cleanup.append(("owner", "DELETE", f"/api/users/me/hidden-words/{wid}"))
    s.cleanup.append(("owner", "PUT", "/api/users/me/comment-settings",
                      {"manual_filter_enabled": bool(before.get("manual_filter_enabled"))}))

    bad = [f"total {word} here", f"{tag} FREE   Money!!"]      # mixed case + phrase with extra spaces
    good = [f"{word}mer is fine", "lovely"]                   # substring must NOT be hidden
    targets = []
    if post_id:
        targets.append(("post", f"/api/posts/{post_id}/comments", f"/api/posts/{post_id}"))
    if reel_id:
        targets.append(("reel", f"/api/reels/{reel_id}/comments", f"/api/reels/{reel_id}"))
        if reel_uid:
            targets.append(("reel uid", f"/api/reels/uid/{reel_uid}/comments", f"/api/reels/uid/{reel_uid}"))
    if video_uid:
        targets.append(("video uid", f"/api/videos/uid/{video_uid}/comments", None))
        targets.append(("video id", f"/api/videos/{video['record_id']}/comments", None))

    print("\n== Hidden Words: commenter comments")
    posted = {}
    for label, list_path, _ in targets:
        if label in ("reel uid", "video id"):
            continue                       # same rows as "reel" / "video uid" — just read back
        for text in bad + good:
            c = s.call(f"{label}: comment '{text}'", "commenter", "POST", list_path, 201, json={"content": text})
            if c:
                posted.setdefault(label, []).append(c["id"])
    first_post_comment = (posted.get("post") or [None])[-1]
    if first_post_comment:
        for text in (f"reply {word}", "reply ok"):
            s.call(f"post: reply '{text}'", "commenter", "POST", f"/api/comments/{first_post_comment}/reply",
                   201, json={"content": text})

    print("\n== Hidden Words: what each account sees")
    for label, list_path, detail_path in targets:
        viewers = [("owner", good), ("commenter", bad + good)]
        if label != "video id":                       # that route requires login
            viewers.insert(1, (None, good))
        for who, expect in viewers:
            body = s.call(f"{label}: list as {who or 'logged-out'}", who, "GET", f"{list_path}?limit=100", 200) or {}
            seen = [i["content"] for i in body.get("items", []) if i["content"] in bad + good]
            check(s, f"{label} as {who or 'logged-out'}: visible == expected",
                  sorted(seen) == sorted(expect), f"saw {seen}")
            check(s, f"{label} as {who or 'logged-out'}: total == items",
                  body.get("total") == len(body.get("items", [])), f"total={body.get('total')}")
            if detail_path and who:
                d = s.call(f"{label}: detail as {who}", who, "GET", detail_path, 200) or {}
                # comments_count includes replies; only the post test adds replies
                # (1 visible to the owner, 2 to the commenter).
                replies = (2 if who == "commenter" else 1) if label == "post" and first_post_comment else 0
                check(s, f"{label} as {who}: comments_count matches visible",
                      d.get("comments_count") == body.get("total", 0) + replies,
                      f"comments_count={d.get('comments_count')} total={body.get('total')} replies={replies}")
    if first_post_comment:
        for who, expect in (("owner", 1), ("commenter", 2)):
            r = s.call(f"replies as {who}", who, "GET", f"/api/comments/{first_post_comment}/replies", 200) or {}
            check(s, f"replies as {who}: total == {expect}", r.get("total") == expect, f"total={r.get('total')}")

    # Pagination: page through 1 at a time as the owner; no hidden rows, no dupes.
    if post_id:
        seen, offset = [], 0
        while offset < 20:
            page = s.call(f"post page offset={offset}", "owner", "GET",
                          f"/api/posts/{post_id}/comments?limit=1&offset={offset}", 200) or {}
            if not page.get("items"):
                break
            seen += [i["id"] for i in page["items"]]
            offset += 1
        check(s, "post pagination: no hidden rows, no duplicates",
              len(seen) == len(set(seen)) == len(good), f"ids={seen}")


_CLIPS: dict[str, str] = {}


def _clip(name: str, w: int, h: int) -> str:
    if name not in _CLIPS:
        path = os.path.join(tempfile.mkdtemp(), f"{name}.mp4")
        make_clip(path, w, h)
        _CLIPS[name] = path
    return _CLIPS[name]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:8001")
    p.add_argument("--owner-id", type=int, required=True, help="user who uploads + owns the automation")
    p.add_argument("--commenter-id", type=int, required=True, help="a second user who comments")
    p.add_argument("--report", default="smoke_report.json")
    p.add_argument("--only", choices=["hidden-words"], help="run just one section")
    p.add_argument("--allow-non-staging", action="store_true",
                   help="skip the guard that refuses to run unless DB_NAME contains 'staging'")
    args = p.parse_args()

    # This script writes real rows (posts, comments, hidden words). Staging only.
    if "staging" not in (os.getenv("DB_NAME") or "").lower() and not args.allow_non_staging:
        sys.exit(f"Refusing to run: DB_NAME={os.getenv('DB_NAME')!r} is not a staging database.")

    db = SessionLocal()
    owner = db.get(models.User, args.owner_id)
    commenter = db.get(models.User, args.commenter_id)
    if owner is None or commenter is None or owner.id == commenter.id:
        sys.exit("Need two different existing users: --owner-id and --commenter-id")
    print(f"owner: {owner.username} (id {owner.id})   commenter: {commenter.username} (id {commenter.id})")
    s = Smoke(args.base, owner, commenter)
    try:
        if args.only != "hidden-words":
            run(s)
        run_hidden_words(s)
    finally:
        print("\n== Cleanup")
        for who, method, path, *body in s.cleanup:
            s.call("cleanup", who, method, path, [200, 204, 404], **({"json": body[0]} if body else {}))
        with open(args.report, "w") as f:
            json.dump(s.report, f, indent=2, default=str, ensure_ascii=False)
        print(f"\n{'ALL PASSED' if s.failures == 0 else f'{s.failures} FAILED'}  — full requests/responses in {args.report}")
        db.close()
    sys.exit(1 if s.failures else 0)


if __name__ == "__main__":
    main()

"""Run media processing as its own process (optional).

By default the API process runs worker threads itself (MEDIA_WORKER_THREADS,
default 2). To keep FFmpeg off the API machines entirely, start the API with
MEDIA_WORKER_THREADS=0 and run one or more of these:

    MEDIA_WORKER_THREADS=4 python -m app.media_worker

Published videos that phones can't play (uploaded before the server converted
them) are found and repaired with:

    python -m app.media_worker --check-videos      only lists them, changes nothing
    python -m app.media_worker --fix-videos        converts them; URLs stay the same and
                                                   the originals are kept in ./media_originals

Uploads that never finished, profile pictures that don't load and the address
of the stored links are listed (changes nothing) with:

    python -m app.media_worker --check-uploads
"""
import argparse
import logging
import signal
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app import database, models
from app.services import media_jobs, media_service, video_render_service


ORIGINALS = Path(__file__).resolve().parent.parent / "media_originals"     # not public


def check_videos(db, fix: bool = False) -> dict:
    """Every published reel, long video and video in a post."""
    rows = [("reel", r.video_uid, r) for r in db.query(models.Reel).filter(
        models.Reel.upload_status == "PUBLISHED", models.Reel.video_url.isnot(None)).order_by(models.Reel.id)]
    rows += [("video", v.video_uid, v) for v in db.query(models.Video).filter(
        models.Video.upload_status == "PUBLISHED", models.Video.video_url.isnot(None)).order_by(models.Video.id)]
    rows += [("post", p.post_id, p) for p in db.query(models.PostMedia).filter(
        models.PostMedia.media_type == models.MediaType.video).order_by(models.PostMedia.id)]
    done = {"checked": len(rows), "ok": 0, "fixed": 0, "problems": []}
    for kind, public_id, row in rows:
        url = row.media_url if kind == "post" else row.video_url
        problem = media_service.playback_problem(url)
        if problem and fix and problem.startswith("needs"):
            try:
                if kind == "post":
                    media_service.ensure_playable(url, ORIGINALS)
                else:
                    video_render_service.make_playable(row, ORIGINALS)
                db.commit()
                left = media_service.playback_problem(url)
            except Exception as exc:  # noqa: BLE001 - go on with the others
                db.rollback()
                left = f"{problem}; failed: {str(exc)[:200]}"
            if left is None:
                done["fixed"] += 1
                print(f"FIXED    {kind} {public_id}: {problem}")
                continue
            problem = left
        if problem is None:
            done["ok"] += 1
        else:
            done["problems"].append((kind, public_id, problem))
            print(f"PROBLEM  {kind} {public_id}: {problem}  {url}")
    print(f"{done['checked']} checked, {done['ok']} fine, {done['fixed']} fixed, {len(done['problems'])} with a problem")
    return done


def check_uploads(db) -> dict:
    """Read only. Uploads still unfinished after an hour, broken profile
    pictures, and which address the stored links point to."""
    before = datetime.now(timezone.utc) - timedelta(hours=1)
    found = {"stuck": [], "avatars": [], "links": Counter()}
    for kind, model in (("reel", models.Reel), ("video", models.Video)):
        for row in db.query(model).filter(model.upload_status.in_(("UPLOADING", "PROCESSING")), model.created_at < before):
            job = media_jobs.latest_job_for(db, kind, row.id)
            found["stuck"].append((kind, row.video_uid, row.upload_status))
            print(f"STUCK    {kind} {row.video_uid}: {row.upload_status} since {row.created_at:%Y-%m-%d %H:%M}, "
                  f"file {'yes' if row.video_url else 'no'}, job {f'{job.status} on {job.locked_by}: {job.error}' if job else 'none'}")
    for row in db.query(models.UploadSession).filter(models.UploadSession.status.in_(("UPLOADED", "PROCESSING")),
                                                     models.UploadSession.updated_at < before):
        found["stuck"].append(("upload", row.upload_uid, row.status))
        print(f"STUCK    upload {row.upload_uid}: {row.status} {row.step or ''}")
    for user_id, url in db.query(models.User.id, models.User.avatar_url).filter(models.User.avatar_url.isnot(None)):
        path = media_service._local_path_from_url(url)
        try:
            problem = None if path is None else media_service.check_raw_image(path)
        except FileNotFoundError:
            problem = "file missing (404)"
        except (ValueError, OSError):
            problem = "not a readable image"
        if problem:
            found["avatars"].append((user_id, problem))
            print(f"PROBLEM  avatar of user {user_id}: {problem}  {url}")
    for column in (models.User.avatar_url, models.Reel.video_url, models.Video.video_url, models.PostMedia.media_url):
        for (url,) in db.query(column).filter(column.isnot(None)):
            parts = urlsplit(url)
            found["links"][f"{parts.scheme}://{parts.netloc}" if parts.netloc else "(no address)"] += 1
    print(f"{len(found['stuck'])} stuck upload(s), {len(found['avatars'])} broken profile picture(s)")
    print(f"PUBLIC_BASE_URL is {media_service.PUBLIC_BASE_URL or '(empty)'}; stored links: {dict(found['links'])}")
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="Background media worker")
    parser.add_argument("--check-videos", action="store_true", help="list published videos phones can't play")
    parser.add_argument("--fix-videos", action="store_true", help="convert them (originals are kept)")
    parser.add_argument("--check-uploads", action="store_true", help="list stuck uploads and broken profile pictures")
    args = parser.parse_args()
    if args.check_videos or args.fix_videos or args.check_uploads:
        db = database.SessionLocal()
        try:
            if args.check_uploads:
                check_uploads(db)
            if args.check_videos or args.fix_videos:
                check_videos(db, fix=args.fix_videos)
        finally:
            db.close()
        return
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    worker = media_jobs.MediaWorker(database.SessionLocal, max(1, int(__import__("os").getenv("MEDIA_WORKER_THREADS", "2"))))
    worker.start()
    stop.wait()
    worker.stop()


if __name__ == "__main__":
    main()

"""Run media processing as its own process (optional).

By default the API process runs worker threads itself (MEDIA_WORKER_THREADS,
default 2). To keep FFmpeg off the API machines entirely, start the API with
MEDIA_WORKER_THREADS=0 and run one or more of these:

    MEDIA_WORKER_THREADS=4 python -m app.media_worker
"""
import logging
import signal
import threading

from app import database
from app.services import media_jobs


def main() -> None:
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

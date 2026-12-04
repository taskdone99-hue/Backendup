"""One-time migration: create media_processing_jobs (background upload
processing queue). Safe to re-run; the app also creates it at startup.

    python -m app.add_media_processing_jobs_table
"""
from app import models
from app.database import engine


def main():
    models.Base.metadata.create_all(bind=engine, tables=[models.MediaProcessingJob.__table__])
    print("media_processing_jobs table is ready.")


if __name__ == "__main__":
    main()

"""One-time MySQL migration for photo/GIF comments on long-form videos.

Adds `media_url` and `media_type` to the existing `video_comments` table
(Base.metadata.create_all() only creates new tables, it never alters old ones).

Run from the project root:
    python -m app.add_video_comment_media_columns
"""
from sqlalchemy import text
from app.database import engine


def main():
    for ddl in (
        "ALTER TABLE video_comments ADD COLUMN media_url VARCHAR(1000) NULL",
        "ALTER TABLE video_comments ADD COLUMN media_type VARCHAR(20) NULL",
    ):
        try:
            with engine.begin() as conn:
                conn.execute(text(ddl))
        except Exception as exc:
            if "Duplicate column" not in str(exc):
                raise
    print("Video comment media columns migration completed.")


if __name__ == "__main__":
    main()

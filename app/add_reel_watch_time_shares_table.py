"""Create the reel_watch_time_shares table (additive, safe to re-run).

Run from the project root:
    python -m app.add_reel_watch_time_shares_table
"""
from app.database import engine
from app import models


def upgrade():
    models.ReelWatchTimeShare.__table__.create(bind=engine, checkfirst=True)


if __name__ == "__main__":
    upgrade()
    print("reel_watch_time_shares table is ready.")

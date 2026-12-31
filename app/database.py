import functools
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from sqlalchemy import DateTime, create_engine, event
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.orm.attributes import set_committed_value

load_dotenv()

DB_HOST = os.getenv("DB_HOST")
DB_PORT = os.getenv("DB_PORT", "25060")
DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")

DATABASE_URL = (
    f"mysql+pymysql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
)

# pool_pre_ping avoids stale connections being reused against RDS after idle timeouts
engine = create_engine(DATABASE_URL, pool_pre_ping=True)


@event.listens_for(engine, "connect")
def _use_utc_session_time_zone(dbapi_connection, _record):
    """Timestamps are stored as UTC. Python-side values already are
    (datetime.now(timezone.utc)), but columns with server_default=func.now()
    get MySQL's NOW(), which follows the *session* time zone — the server's
    zone (e.g. IST) unless set. Pin every connection to UTC so both kinds of
    value agree. This only changes new writes; existing rows are not touched."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET time_zone = '+00:00'")
    finally:
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


# ---------------------------------------------------------------------------
# Timezone-aware datetimes in API responses
# ---------------------------------------------------------------------------
# MySQL DATETIME has no time zone, so values come back naive and were sent to
# the app as e.g. "2026-12-18T07:08:31". A client reads that as *local* time
# (IST), so "just now" showed as 5h30m ago, and relative times drifted.
# Every naive value loaded from a DateTime column is UTC by convention
# (app/services/video_settings_service.py), so mark it as UTC when it is
# loaded; responses then carry "+00:00" and clients convert to IST correctly.
# Only the in-memory value changes — nothing is written back to the database.

def _datetime_attribute_names(mapper) -> tuple[str, ...]:
    names = getattr(mapper, "_utc_datetime_attrs", None)
    if names is None:
        names = tuple(
            prop.key
            for prop in mapper.column_attrs
            if len(prop.columns) == 1 and isinstance(prop.columns[0].type, DateTime)
        )
        mapper._utc_datetime_attrs = names
    return names


def _mark_loaded_datetimes_utc(target, attrs=None) -> None:
    state = target._sa_instance_state
    loaded = state.dict
    for name in _datetime_attribute_names(state.mapper):
        if attrs is not None and name not in attrs:
            continue
        value = loaded.get(name)
        if isinstance(value, datetime) and value.tzinfo is None:
            set_committed_value(target, name, value.replace(tzinfo=timezone.utc))


@event.listens_for(Base, "load", propagate=True)
def _on_load(target, _context):
    _mark_loaded_datetimes_utc(target)


@event.listens_for(Base, "refresh", propagate=True)
def _on_refresh(target, _context, attrs):
    _mark_loaded_datetimes_utc(target, attrs)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def retry_on_conflict(route):
    """For "look for the row, else insert it" routes. A double tap sends two
    requests at once: both find nothing, both insert, and the second hits the
    unique key (or a MySQL deadlock, 1213). Run that one again: it now finds
    the row (a few times, as many taps can deadlock again). Use it only on
    sync routes that do nothing else before their commit."""
    @functools.wraps(route)
    def wrapper(*args, db, **kwargs):
        for attempts_left in (3, 2, 1, 0):
            try:
                return route(*args, db=db, **kwargs)
            except (IntegrityError, OperationalError) as exc:
                deadlock = (getattr(exc.orig, "args", None) or [None])[0] == 1213
                if not attempts_left or (isinstance(exc, OperationalError) and not deadlock):
                    raise
                db.rollback()
    return wrapper

"""Rewrite stored media links after the API moves to a new address/port.

save_upload_file stores *absolute* URLs built from PUBLIC_BASE_URL
(e.g. http://32.199.119.31:8000/static/reels/abc.mp4) in many columns
(avatars, posts, reels, videos, thumbnails, comment and chat media,
quality renditions...). When the server moves, those links keep pointing at
the old port. This script finds every text column in every table that holds
the old prefix and swaps it for the new one. The files on disk don't move:
both URLs map to the same app/static/ folder.

Dry run first (counts only, changes nothing):
    python -m app.move_media_base_url --old http://32.199.119.31:8000 --new http://168.144.222.21:8001

Then apply:
    python -m app.move_media_base_url --old ... --new ... --apply

Links stored while PUBLIC_BASE_URL was empty have no address at all
("/static/avatars/a.jpg"); give them one with --old relative.

Back up the database before --apply. Safe to re-run: rows already on the
new prefix aren't matched again.

Moving to a different machine (e.g. 32.199.119.31:8000 -> 168.144.222.21:8001)?
Copy app/static/ to the new server first (see DEPLOY.md, "Move to a new
server"), then run this once the new server is serving those files.
"""
from __future__ import annotations

import argparse

from sqlalchemy import JSON, String, Text, bindparam, cast, func, inspect, select, update
from sqlalchemy import MetaData, Table
from sqlalchemy.engine import Engine


def _text_columns(engine: Engine):
    inspector = inspect(engine)
    for table_name in inspector.get_table_names():
        for col in inspector.get_columns(table_name):
            if isinstance(col["type"], (String, Text, JSON)):
                yield table_name, col["name"], isinstance(col["type"], JSON)


def rewrite_base_url(engine: Engine, old: str, new: str, apply: bool = False) -> dict[str, int]:
    relative = old == "relative"
    old, new = old.rstrip("/") + "/", new.rstrip("/") + "/"
    if old == new:
        raise ValueError("Old and new base URLs are the same")
    metadata = MetaData()
    counts: dict[str, int] = {}
    with engine.begin() as conn:
        for table_name, column, is_json in _text_columns(engine):
            table = Table(table_name, metadata, autoload_with=conn) if table_name not in metadata.tables \
                else metadata.tables[table_name]
            # JSON columns (editor state, job results...) are compared and
            # rewritten as their text; the database re-parses the result.
            col = cast(table.c[column], Text) if is_json else table.c[column]
            if relative:    # only values that *start* with /static/
                quote = '"' if is_json else ""
                old, new_value = f"{quote}/static/", f"{quote}{new}static/"
            else:
                new_value = new
            # LIKE finds rows that contain the old prefix anywhere (also
            # inside text such as markdown or JSON-ish strings).
            pattern = ("" if relative and not is_json else "%") + old.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            matches = conn.execute(
                select(func.count()).select_from(table).where(col.like(pattern, escape="\\"))
            ).scalar_one()
            if not matches:
                continue
            counts[f"{table_name}.{column}"] = matches
            if apply:
                conn.execute(
                    update(table)
                    .where(col.like(pattern, escape="\\"))
                    .values({column: func.replace(col, bindparam("old_v", old), bindparam("new_v", new))}),
                    {"old_v": old, "new_v": new_value},
                )
        if not apply:
            conn.rollback()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--old", required=True, help="e.g. http://32.199.119.31:8000, or: relative")
    parser.add_argument("--new", required=True, help="e.g. http://168.144.222.21:8001")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = parser.parse_args()

    from app.database import engine

    counts = rewrite_base_url(engine, args.old, args.new, apply=args.apply)
    total = sum(counts.values())
    for name, n in sorted(counts.items()):
        print(f"{name}: {n}")
    verb = "Updated" if args.apply else "Would update (dry run)"
    print(f"{verb} {total} value(s) in {len(counts)} column(s).")


if __name__ == "__main__":
    main()

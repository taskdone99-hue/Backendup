"""app.move_media_base_url: rewrites stored absolute media links, including
JSON columns, and leaves everything else alone."""

from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, create_engine, select

from app.move_media_base_url import rewrite_base_url

OLD, NEW = "http://32.199.119.31:8000", "http://168.144.222.21:8001"


def test_rewrites_text_and_json_columns_dry_run_first(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    md = MetaData()
    t = Table("things", md, Column("id", Integer, primary_key=True), Column("url", String(500)),
              Column("data", JSON), Column("other", String(100)))
    md.create_all(engine)
    with engine.begin() as c:
        c.execute(t.insert(), [
            {"id": 1, "url": f"{OLD}/static/reels/a.mp4", "data": {"thumb": f"{OLD}/static/t/a.jpg", "n": 1},
             "other": "untouched"},
            {"id": 2, "url": "https://cdn.example.com/x.mp4", "data": {"n": 2}, "other": f"see {OLD}/static/x"},
        ])

    dry = rewrite_base_url(engine, OLD, NEW)
    assert dry == {"things.url": 1, "things.data": 1, "things.other": 1}
    with engine.connect() as c:
        assert c.execute(select(t.c.url).where(t.c.id == 1)).scalar_one().startswith(OLD)  # unchanged

    applied = rewrite_base_url(engine, OLD, NEW, apply=True)
    assert applied == dry
    with engine.connect() as c:
        rows = {r.id: r for r in c.execute(select(t))}
    assert rows[1].url == f"{NEW}/static/reels/a.mp4"
    assert rows[1].data == {"thumb": f"{NEW}/static/t/a.jpg", "n": 1}
    assert rows[2].url == "https://cdn.example.com/x.mp4" and rows[2].data == {"n": 2}
    assert rows[2].other == f"see {NEW}/static/x"
    assert rewrite_base_url(engine, OLD, NEW) == {}  # idempotent

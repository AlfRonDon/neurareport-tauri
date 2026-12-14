import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from backend.app.repositories.dataframes import feedplant_views as fv
from backend.app.repositories.dataframes.feedplant_views import base_views

SAMPLE_DB = Path(os.environ.get("FEEDPLANT_SAMPLE_DB", "/home/alfred/feedplant-v1/work/log.orig.db"))
needs_sample = pytest.mark.skipif(not SAMPLE_DB.is_file(), reason="Feed Plant sample DB not available")


def _names(path):
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    finally:
        con.close()


def test_missing_file_is_false(tmp_path):
    assert fv.ensure_feedplant_views(tmp_path / "nope.db") is False


def test_other_plant_db_is_not_touched(tmp_path):
    db = tmp_path / "other.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE neuract__SOMETHING (timestamp_utc TEXT, v REAL)")
    con.commit()
    con.close()
    before = db.read_bytes()
    assert fv.ensure_feedplant_views(db) is False
    assert db.read_bytes() == before


def test_failure_rolls_back_and_leaves_no_views(tmp_path):
    db = tmp_path / "broken.db"
    con = sqlite3.connect(db)
    for table in fv.RAW_TABLES:
        con.execute(f"CREATE TABLE {table} (timestamp_utc TEXT)")
    con.commit()
    con.close()
    assert fv.ensure_feedplant_views(db) is False
    assert not any(n.startswith("neuract__FEED") or n == fv.MARKER_VIEW for n in _names(db))


@needs_sample
def test_creates_views_once_and_is_idempotent(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db) is True
    names = _names(db)
    assert {fv.MARKER_VIEW, *fv.REPORT_VIEWS, *fv.BASE_VIEWS} <= names
    size = db.stat().st_size
    assert fv.ensure_feedplant_views(db) is True
    assert db.stat().st_size == size


@needs_sample
def test_existing_base_views_are_reused_not_rebuilt(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    con = sqlite3.connect(db)
    base_views.create_run_hrs_all(con)
    base_views.create_batch_events(con)
    base_views.create_batch_materials(con)
    base_views.create_raw_views(con)
    con.execute("DROP VIEW neuract__BATCH_EVENTS")
    con.execute("CREATE VIEW neuract__BATCH_EVENTS AS SELECT * FROM (SELECT 1 AS batch_no) WHERE 0")
    con.commit()
    marker_sql = con.execute("SELECT sql FROM sqlite_master WHERE name='neuract__BATCH_EVENTS'").fetchone()[0]
    con.close()
    fv.ensure_feedplant_views(db)
    con = sqlite3.connect(db)
    after = con.execute("SELECT sql FROM sqlite_master WHERE name='neuract__BATCH_EVENTS'").fetchone()[0]
    con.close()
    assert after == marker_sql
    assert fv.MARKER_VIEW not in _names(db)


def _raw_db(path):
    con = sqlite3.connect(path)
    for t in fv.RAW_TABLES:
        con.execute(f'CREATE TABLE "{t}" (timestamp_utc TEXT)')
    con.commit()
    con.close()


@pytest.mark.parametrize("name", ["plant log #2.db", "what? 100%.db", "C_drive & co.db"])
def test_odd_windows_style_file_names_are_read(tmp_path, name):
    db = tmp_path / name
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE neuract__SOMETHING (v REAL)")
    con.commit()
    con.close()
    assert fv.ensure_feedplant_views(db) is False
    ok = tmp_path / ("ok " + name)
    _raw_db(ok)
    names_before = _names(ok)
    assert not any(n.startswith("neuract__FEEDPLANT") for n in names_before)
    fv.ensure_feedplant_views(ok)
    assert _names(ok) >= names_before


def test_read_only_db_is_left_alone_and_does_not_raise(tmp_path):
    db = tmp_path / "ro.db"
    _raw_db(db)
    before = db.read_bytes()
    db.chmod(0o444)
    try:
        assert fv.ensure_feedplant_views(db) is False
    finally:
        db.chmod(0o644)
    assert db.read_bytes() == before

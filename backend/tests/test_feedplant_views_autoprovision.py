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
def test_existing_run_hours_view_kept_and_batch_views_become_stored(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    con = sqlite3.connect(db)
    base_views.create_run_hrs_all(con)
    con.execute("DROP VIEW neuract__RUN_HRS_ALL")
    con.execute(
        "CREATE VIEW neuract__RUN_HRS_ALL AS SELECT timestamp_utc, 'S' AS section, 'M' AS description, "
        "0 AS total_seconds FROM neuract__INTAKE_RUN_HRS"
    )
    con.commit()
    marker_sql = con.execute("SELECT sql FROM sqlite_master WHERE name='neuract__RUN_HRS_ALL'").fetchone()[0]
    con.close()
    assert fv.ensure_feedplant_views(db) is True
    con = sqlite3.connect(db)
    after = con.execute("SELECT sql FROM sqlite_master WHERE name='neuract__RUN_HRS_ALL'").fetchone()[0]
    stored = con.execute(f"SELECT COUNT(*) FROM {base_views.EVENTS_TABLE}").fetchone()[0]
    viewed = con.execute("SELECT COUNT(*) FROM neuract__BATCH_EVENTS").fetchone()[0]
    con.close()
    assert after == marker_sql
    assert stored == viewed > 0


@needs_sample
def test_new_batches_are_added_without_changing_stored_ones(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db) is True
    con = sqlite3.connect(db)
    before = con.execute(f"SELECT * FROM {base_views.EVENTS_TABLE} ORDER BY end_ts").fetchall()
    con.execute(f"DELETE FROM {base_views.EVENTS_TABLE} WHERE end_ts = ?", (before[-1][3],))
    con.execute(f"DELETE FROM {base_views.MATERIALS_TABLE} WHERE end_ts = ?", (before[-1][3],))
    con.commit()
    con.close()
    assert base_views.refresh_batch_cache(db) >= 1
    con = sqlite3.connect(db)
    after = con.execute(f"SELECT * FROM {base_views.EVENTS_TABLE} ORDER BY end_ts").fetchall()
    con.close()
    assert after == before
    assert base_views.refresh_batch_cache(db) == 0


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


@needs_sample
def test_run_sessions_refresh_matches_a_full_rebuild(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db) is True
    con = sqlite3.connect(db)
    full = con.execute(f"SELECT {base_views.RUN_SESSION_COLUMNS}, end_ts FROM {base_views.RUN_SESSIONS_TABLE} ORDER BY 1,2,3,4").fetchall()
    assert full
    cut = full[len(full) // 2][3]
    con.execute(f"DELETE FROM {base_views.RUN_SESSIONS_TABLE} WHERE timestamp_utc >= ?", (cut,))
    con.execute(f"UPDATE {base_views.CACHE_META_TABLE} SET value = ? WHERE name = 'run_sessions_to'", (cut,))
    con.commit()
    con.close()
    assert base_views.refresh_run_sessions(db) > 0
    con = sqlite3.connect(db)
    again = con.execute(f"SELECT {base_views.RUN_SESSION_COLUMNS}, end_ts FROM {base_views.RUN_SESSIONS_TABLE} ORDER BY 1,2,3,4").fetchall()
    con.close()
    assert again == full


def test_db_with_older_report_views_gets_the_new_columns(tmp_path):
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db) is True
    con = sqlite3.connect(db)
    con.execute(f"DROP VIEW {fv.REPORTS_MARKER_VIEW}")
    con.execute("DROP VIEW neuract__FEED_BATCH_WIDE")
    con.execute("DROP VIEW neuract__FEED_BATCHES")
    con.execute("CREATE VIEW neuract__FEED_BATCHES AS SELECT 1 AS batch_no")
    con.execute("CREATE VIEW neuract__FEED_BATCH_WIDE AS SELECT 1 AS batch_no")
    con.commit()
    con.close()
    assert fv.ensure_feedplant_views(db) is True
    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(neuract__FEED_BATCH_WIDE)")}
    con.close()
    assert {"recipe_no", "main1_start", "bin1_dur", "hand4_m5_dur", "dosing_dur_total"} <= cols


def test_background_build_returns_at_once_and_reads_wait_for_it(tmp_path):
    from backend.app.repositories.dataframes.sqlite_loader import SQLiteDataFrameLoader

    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db, background=True) is True
    fv.wait_cache_ready(db, "neuract__FEED_BATCHES")
    con = sqlite3.connect(db)
    stored = con.execute(f"SELECT COUNT(*) FROM {base_views.EVENTS_TABLE}").fetchone()[0]
    con.close()
    assert stored > 0
    assert len(SQLiteDataFrameLoader(db).frame("neuract__FEED_BATCHES")) == stored


def test_batch_reads_do_not_wait_for_the_run_sessions_build(tmp_path, monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(base_views, "run_sessions_retry_due", lambda path: True)
    monkeypatch.setattr(base_views, "refresh_run_sessions", lambda path: release.wait(30))
    db = tmp_path / "log.db"
    shutil.copy(SAMPLE_DB, db)
    assert fv.ensure_feedplant_views(db, background=True) is True
    fv.wait_cache_ready(db, "neuract__FEED_BATCHES")
    worker = fv._BUILDS[str(db.resolve())]
    assert worker.is_alive()
    release.set()
    fv.wait_cache_ready(db, "neuract__RUN_SESSION_ROWS")
    assert not worker.is_alive()

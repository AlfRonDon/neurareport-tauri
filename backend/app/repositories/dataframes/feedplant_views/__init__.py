"""Create the Feed Plant report views inside a plant DB the first time the app reads it."""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path

from . import base_views, report_views

logger = logging.getLogger("neura.dataframes.feedplant_views")

MARKER_VIEW = "neuract__FEEDPLANT_VIEWS_V2"
OLD_MARKER_VIEW = "neuract__FEEDPLANT_VIEWS_V1"
REPORTS_MARKER_VIEW = "neuract__FEEDPLANT_REPORTS_V3"
RAW_TABLES = (
    "neuract__BATCH_START_STOP",
    "neuract__NAMES",
    "neuract__RECIPE_SETPOINTS",
    "neuract__RECIPE_PROCESS_VARIABLES",
    "neuract__ANALOG_2",
)
BASE_VIEWS = ("neuract__RUN_HRS_ALL", "neuract__BATCH_EVENTS", "neuract__BATCH_MATERIALS", "neuract__RUN_SESSIONS")
REPORT_VIEWS = (
    "neuract__FEED_BATCHES",
    "neuract__FEED_BATCH_MATERIALS",
    "neuract__FEED_BATCH_WIDE",
    "neuract__AMPS_1MIN",
    "neuract__RUN_SECTIONS",
    "neuract__RUN_SESSION_ROWS",
)
HELPER_VIEWS = frozenset(
    BASE_VIEWS
    + REPORT_VIEWS
    + ("neuract__BATCH_REPORT_WIDE", MARKER_VIEW, OLD_MARKER_VIEW, REPORTS_MARKER_VIEW,
      base_views.EVENTS_TABLE, base_views.MATERIALS_TABLE,
      base_views.RUN_SESSIONS_TABLE, base_views.CACHE_META_TABLE)
)


def _object_names(con: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}


def _refresh(path: Path, batch_done: threading.Event | None = None) -> None:
    try:
        added = base_views.refresh_batch_cache(path)
        if added:
            logger.info("feedplant_batches_stored db=%s new=%d", path.name, added)
    except Exception as exc:
        logger.warning("feedplant_batch_refresh_failed db=%s reason=%s", path.name, exc)
    finally:
        if batch_done is not None:
            batch_done.set()
    try:
        if base_views.run_sessions_retry_due(path):
            base_views.refresh_run_sessions(path)
    except Exception as exc:
        logger.warning("feedplant_run_sessions_refresh_failed db=%s reason=%s", path.name, exc)
        base_views.note_run_sessions_failure(path)


_BUILDS: dict[str, threading.Thread] = {}
_BATCH_DONE: dict[str, threading.Event] = {}
_BUILDS_LOCK = threading.Lock()


def _start_background_refresh(path: Path) -> None:
    key = str(path.resolve())
    with _BUILDS_LOCK:
        running = _BUILDS.get(key)
        if running is not None and running.is_alive():
            return
        batch_done = threading.Event()
        worker = threading.Thread(target=_refresh, args=(path, batch_done), name="feedplant-cache", daemon=True)
        _BUILDS[key] = worker
        _BATCH_DONE[key] = batch_done
        worker.start()


CACHE_DEPENDENT = ("BATCH_EVENTS", "BATCH_MATERIALS", "BATCH_REPORT_WIDE", "FEED_BATCH", "RUN_SESSION", "RUN_SECTIONS", "FP_")
SESSION_DEPENDENT = ("RUN_SESSION", "RUN_SECTIONS", "FP_RUN")


def wait_cache_ready(db_path: str | Path, table: str | None = None) -> None:
    """Block until the background cache build this table reads from has finished.

    Batch tables only wait for the batch cache; run-session tables wait for the whole build.
    """
    if table is not None and not any(name in table for name in CACHE_DEPENDENT):
        return
    key = str(Path(db_path).resolve())
    with _BUILDS_LOCK:
        worker = _BUILDS.get(key)
        batch_done = _BATCH_DONE.get(key)
    if worker is None or not worker.is_alive():
        return
    if table is not None and batch_done is not None and not any(name in table for name in SESSION_DEPENDENT):
        batch_done.wait()
        return
    worker.join()


def _upgrade_report_views(path: Path) -> None:
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        report_views.create_report_views(con)
        for view in REPORT_VIEWS:
            con.execute(f'SELECT * FROM "{view}" LIMIT 0').fetchall()
        con.execute(f"DROP VIEW IF EXISTS {REPORTS_MARKER_VIEW}")
        con.execute(f"CREATE VIEW {REPORTS_MARKER_VIEW} AS SELECT 3 AS version")
        con.execute("COMMIT")
    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        logger.warning("feedplant_report_views_upgrade_skipped db=%s reason=%s", path.name, exc)
    finally:
        con.close()


def ensure_feedplant_views(db_path: str | Path, background: bool = False) -> bool:
    """Add the report views to a Feed Plant style DB once; True when they are present afterwards.

    Only views are created and only when the raw Feed Plant tables exist. Base views already in the
    DB (for example from the Lakshmi setup) are reused, never rebuilt. Any failure leaves the DB untouched.
    """
    path = Path(db_path)
    if not path.is_file():
        return False
    try:
        probe = sqlite3.connect(str(path), timeout=30)
        try:
            probe.execute("PRAGMA query_only = ON")
            names = _object_names(probe)
        finally:
            probe.close()
    except sqlite3.Error:
        return False
    if not all(t in names for t in RAW_TABLES):
        return False
    if MARKER_VIEW in names:
        if REPORTS_MARKER_VIEW not in names:
            _upgrade_report_views(path)
        _start_background_refresh(path) if background else _refresh(path)
        return True

    con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        if "neuract__RUN_HRS_ALL" not in names:
            base_views.create_run_hrs_all(con)
        base_views.create_batch_events(con)
        base_views.create_batch_materials(con)
        base_views.create_run_sessions(con)
        base_views.create_raw_views(con)
        report_views.create_report_views(con)
        for view in BASE_VIEWS + REPORT_VIEWS:
            con.execute(f'SELECT * FROM "{view}" LIMIT 0').fetchall()
        con.execute(f"DROP VIEW IF EXISTS {OLD_MARKER_VIEW}")
        con.execute(f"CREATE VIEW {MARKER_VIEW} AS SELECT 2 AS version")
        con.execute(f"DROP VIEW IF EXISTS {REPORTS_MARKER_VIEW}")
        con.execute(f"CREATE VIEW {REPORTS_MARKER_VIEW} AS SELECT 3 AS version")
        con.execute("COMMIT")
        logger.info("feedplant_views_created db=%s", path.name)
        _start_background_refresh(path) if background else _refresh(path)
        return True
    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        logger.warning("feedplant_views_skipped db=%s reason=%s", path.name, exc)
        return False
    finally:
        con.close()

"""
Create reporting views in a Sri Lakshmi Narasimha aqua feed-plant log.db.

Views created:
  1. neuract__RUN_HRS_ALL   — all section machines as (timestamp_utc, section,
                              description, total_seconds); feeds the Machine
                              Runtime / Run Hours reports (WINDOW_DIFF /
                              RUN_HOURS_DIFF strategies).
  2. neuract__BATCH_EVENTS  — one row per completed batch (BATCH_COUNT_PV
                              increment), with start/end/duration and recipe
                              name; feeds Batch / Consolidated reports.
  3. neuract__BATCH_MATERIALS — one row per (batch, bin) with material name,
                              set wt (SP), achieved wt (PV), error, error %;
                              feeds Batch detail / Consumption reports.

Same pattern as create_runhrs_view.py (views are created idempotently).

Usage:
    python create_feedplant_views.py /path/to/log.db
"""

import logging
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("neura.feedplant.views")

SECTIONS = {
    # section label -> (table, [machine codes])  (code X_YY -> cols MC_X_YY_HRS/MIN/SEC)
    "INTAKE SECTION": ("neuract__INTAKE_RUN_HRS",
                       ["1_04", "1_05", "1_07_1", "1_08", "1_10", "1_11", "1_24", "1_25", "1_26"]),
    "GRINDING AND MIXING SECTION": ("neuract__GRINDING_AND_MIXING_RUN_HRS",
                       ["2_08", "2_09", "2_19", "2_24", "2_26", "3_1", "3_11_1", "3_12", "3_13"]),
    "EXTRUDER SECTION": ("neuract__EXTUDER_RUN_HRS", None),   # discover MC_* dynamically
    "COOLING SECTION": ("neuract__COOLING_RUN_HRS",
                       ["6_06", "6_10", "6_11", "6_12"]),
}

BINS = list(range(1, 13))  # BIN1..BIN12
HANDS = [(3, i) for i in range(1, 6)] + [(4, i) for i in range(1, 6)]  # HAND3/4 M1..M5


def _machine_label(code: str) -> str:
    # 1_07_1 -> "1-07.1 MC", 3_11_1 -> "3-11.1 MC", 2_08 -> "2-08 MC"
    parts = code.split("_")
    if len(parts) == 3:
        return f"{parts[0]}-{parts[1]}.{parts[2]} MC"
    return f"{parts[0]}-{parts[1]} MC"


def _discover_codes(con, table):
    cols = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    codes = sorted({c[3:-4] for c in cols if c.startswith("MC_") and c.endswith("_HRS")})
    return codes


def create_run_hrs_all(con):
    selects = []
    for section, (table, codes) in SECTIONS.items():
        # confirm table exists
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            print(f"  !! table missing, skipped: {table}")
            continue
        if codes is None:
            codes = _discover_codes(con, table)
        have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
        for code in codes:
            h, m, s = f"MC_{code}_HRS", f"MC_{code}_MIN", f"MC_{code}_SEC"
            if h not in have:
                print(f"  !! column missing, skipped: {table}.{h}")
                continue
            selects.append(
                f"SELECT timestamp_utc, '{section}' AS section, "
                f"'{_machine_label(code)}' AS description, "
                f"CAST({h} AS INTEGER)*3600 + CAST({m} AS INTEGER)*60 + CAST({s} AS INTEGER) AS total_seconds "
                f'FROM "{table}"'
            )
    sql = "CREATE VIEW IF NOT EXISTS neuract__RUN_HRS_ALL AS\n" + "\nUNION ALL\n".join(selects)
    con.execute("DROP VIEW IF EXISTS neuract__RUN_HRS_ALL")
    con.execute(sql)


EVENTS_TABLE = "neuract__FP_BATCH_EVENTS"
MATERIALS_TABLE = "neuract__FP_BATCH_MATERIALS"

EVENTS_COLUMNS = "batch_no, total_count, start_ts, end_ts, duration_sec, recipe_name, timestamp_utc"
MATERIALS_COLUMNS = (
    "batch_no, start_ts, end_ts, duration_sec, timestamp_utc, slot, material_name, set_wt, ach_wt, error_kg, error_pct"
)


def events_select(since):
    # A batch completes when BATCH_COUNT_PV increments. Window = previous
    # completion (or first record) -> completion timestamp. A BATCH_START=999 (or 9999)
    # rising edge inside the window refines the start. With `since` (the last stored
    # completion time) only the newer records are scanned.
    if since is None:
        src = "neuract__BATCH_START_STOP"
        first = "(SELECT MIN(timestamp_utc) FROM neuract__BATCH_START_STOP)"
        prev = "c.prev_end_ts"
        params = {}
    else:
        src = "(SELECT * FROM neuract__BATCH_START_STOP WHERE timestamp_utc >= :since)"
        first = ":since"
        prev = "COALESCE(c.prev_end_ts, :since)"
        params = {"since": since}
    start = f"""COALESCE(
    (SELECT MAX(start_edge) FROM starts st
      WHERE st.start_edge <= c.end_ts
        AND ({prev} IS NULL OR st.start_edge > {prev})),
    {prev},
    {first})"""
    sql = f"""
WITH seq AS (
  SELECT timestamp_utc, BATCH_COUNT_PV, BATCH_COUNT_TOTAL, BATCH_START, BATCH_END,
         LAG(BATCH_COUNT_PV) OVER (ORDER BY timestamp_utc) AS prev_pv,
         LAG(BATCH_START) OVER (ORDER BY timestamp_utc) AS prev_start
  FROM {src}
),
completions AS (
  SELECT timestamp_utc AS end_ts, BATCH_COUNT_PV AS batch_no, BATCH_COUNT_TOTAL AS total_count,
         LAG(timestamp_utc) OVER (ORDER BY timestamp_utc) AS prev_end_ts
  FROM seq
  WHERE prev_pv IS NOT NULL AND BATCH_COUNT_PV <> prev_pv AND BATCH_COUNT_PV > 0
),
starts AS MATERIALIZED (
  SELECT timestamp_utc AS start_edge
  FROM seq
  WHERE BATCH_START IN (999, 9999) AND prev_start NOT IN (999, 9999)
)
SELECT
  c.batch_no,
  c.total_count,
  {start} AS start_ts,
  c.end_ts,
  CAST(ROUND((julianday(c.end_ts) - julianday({start})) * 86400) AS INTEGER) AS duration_sec,
  (SELECT n.RECIPE_NAME FROM neuract__NAMES n
     WHERE n.timestamp_utc <= c.end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS recipe_name,
  c.end_ts AS timestamp_utc
FROM completions c
"""
    return sql, params


def _slot_selects():
    # One row per (completed batch, bin/hand slot) with the material name and
    # SP/PV captured at (<=) the batch end. Achieved weights are published AT
    # completion and ramp to a stable plateau over a few seconds, so take the max
    # in the minute after completion. The window is compared as text so the
    # timestamp index is used (all values share one UTC offset).
    window = (
        "p.timestamp_utc >= :end_ts AND p.timestamp_utc <= "
        "replace(datetime(substr(:end_ts, 1, 19), '+60 seconds'), ' ', 'T') || '~'"
    )
    parts = []
    for b in BINS:
        parts.append(f"""
SELECT 'BIN{b}' AS slot,
  (SELECT n.BIN{b}_NAME FROM neuract__NAMES n WHERE n.timestamp_utc <= :end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS material_name,
  (SELECT s.BIN{b}_SP FROM neuract__RECIPE_SETPOINTS s WHERE s.timestamp_utc <= :end_ts ORDER BY s.timestamp_utc DESC LIMIT 1) AS set_wt,
  (SELECT MAX(p.BIN{b}_PV) FROM neuract__RECIPE_PROCESS_VARIABLES p WHERE {window}) AS ach_wt""")
    for h, m in HANDS:
        parts.append(f"""
SELECT 'HAND{h}_M{m}' AS slot,
  (SELECT n.HAND{h}_NAME{m} FROM neuract__NAMES n WHERE n.timestamp_utc <= :end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS material_name,
  (SELECT s.HAND{h}_M{m}_SP FROM neuract__RECIPE_SETPOINTS s WHERE s.timestamp_utc <= :end_ts ORDER BY s.timestamp_utc DESC LIMIT 1) AS set_wt,
  (SELECT MAX(p.HAND{h}_M{m}_PV) FROM neuract__RECIPE_PROCESS_VARIABLES p WHERE {window}) AS ach_wt""")
    return "\nUNION ALL\n".join(parts)


def materials_select():
    # Zero-SP zero-PV slots are dropped. Named parameters: batch_no, start_ts, end_ts, duration_sec, timestamp_utc.
    return f"""
SELECT :batch_no AS batch_no, :start_ts AS start_ts, :end_ts AS end_ts,
  :duration_sec AS duration_sec, :timestamp_utc AS timestamp_utc,
  slot, material_name, set_wt, ach_wt,
  ROUND(COALESCE(ach_wt,0) - COALESCE(set_wt,0), 2) AS error_kg,
  CASE WHEN COALESCE(set_wt,0) <> 0
       THEN ROUND((COALESCE(ach_wt,0) - set_wt) * 100.0 / set_wt, 4) ELSE 0 END AS error_pct
FROM ({_slot_selects()})
WHERE COALESCE(set_wt,0) <> 0 OR COALESCE(ach_wt,0) <> 0
"""


def create_batch_events(con):
    # Batch events are stored (see refresh_batch_cache): computing them from the raw
    # log scans every record, which takes about 30 s on a 9 million row log.
    con.execute("DROP VIEW IF EXISTS neuract__BATCH_EVENTS")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {EVENTS_TABLE} (batch_no, total_count, start_ts, end_ts TEXT, "
        "duration_sec, recipe_name, timestamp_utc TEXT)"
    )
    con.execute(f"CREATE INDEX IF NOT EXISTS idx_{EVENTS_TABLE}_end ON {EVENTS_TABLE}(end_ts)")
    con.execute(f"CREATE VIEW neuract__BATCH_EVENTS AS SELECT {EVENTS_COLUMNS} FROM {EVENTS_TABLE}")


def create_batch_materials(con):
    con.execute("DROP VIEW IF EXISTS neuract__BATCH_MATERIALS")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {MATERIALS_TABLE} (batch_no, start_ts, end_ts TEXT, duration_sec, "
        "timestamp_utc TEXT, slot TEXT, material_name, set_wt, ach_wt, error_kg, error_pct)"
    )
    con.execute(f"CREATE INDEX IF NOT EXISTS idx_{MATERIALS_TABLE}_end ON {MATERIALS_TABLE}(end_ts)")
    con.execute(f"CREATE INDEX IF NOT EXISTS idx_{MATERIALS_TABLE}_batch ON {MATERIALS_TABLE}(batch_no)")
    con.execute(f"CREATE VIEW neuract__BATCH_MATERIALS AS SELECT {MATERIALS_COLUMNS} FROM {MATERIALS_TABLE}")


def refresh_batch_cache(db_path, timeout=30):
    """Store batches completed since the last refresh; returns the number of new batches.

    The scan runs on a read connection and only the finished rows are written, in one
    short transaction, so the plant logger is not blocked while this works.
    """
    con = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        con.execute("PRAGMA query_only = ON")
        last = con.execute(f"SELECT MAX(end_ts) FROM {EVENTS_TABLE}").fetchone()[0]
        newest = con.execute("SELECT MAX(timestamp_utc) FROM neuract__BATCH_START_STOP").fetchone()[0]
        if newest is None or (last is not None and newest <= last):
            return 0
        sql, params = events_select(last)
        events = [e for e in con.execute(sql, params).fetchall() if last is None or e[3] > last]
        mat_sql = materials_select()
        materials = []
        for batch_no, _total, start_ts, end_ts, duration_sec, _recipe, ts in events:
            materials.extend(
                con.execute(
                    mat_sql,
                    {"batch_no": batch_no, "start_ts": start_ts, "end_ts": end_ts,
                     "duration_sec": duration_sec, "timestamp_utc": ts},
                ).fetchall()
            )
    finally:
        con.close()
    if not events:
        return 0
    out = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
    try:
        out.execute("BEGIN IMMEDIATE")
        if out.execute(f"SELECT MAX(end_ts) FROM {EVENTS_TABLE}").fetchone()[0] != last:
            out.execute("ROLLBACK")
            return 0
        out.executemany(f"INSERT INTO {EVENTS_TABLE} ({EVENTS_COLUMNS}) VALUES (?,?,?,?,?,?,?)", events)
        out.executemany(
            f"INSERT INTO {MATERIALS_TABLE} ({MATERIALS_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)", materials
        )
        out.execute("COMMIT")
    except Exception:
        try:
            out.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        out.close()
    return len(events)


RUN_SESSIONS_TABLE = "neuract__FP_RUN_SESSIONS"
CACHE_META_TABLE = "neuract__FP_CACHE_META"
RUN_SESSION_COLUMNS = (
    "section_order, section, machine, timestamp_utc, run_date, start_time, end_time, "
    "duration_sec, shift_no, total_time"
)
RUN_SESSIONS_SQL = r"""WITH src AS (
  SELECT section, description, timestamp_utc, total_seconds
  FROM neuract__RUN_HRS_ALL
  WHERE total_seconds IS NOT NULL{since_filter}
),
d AS (
  SELECT section, description, timestamp_utc, total_seconds,
         LAG(timestamp_utc)  OVER w AS prev_ts,
         LAG(total_seconds)  OVER w AS prev_val
  FROM src
  WINDOW w AS (PARTITION BY section, description ORDER BY timestamp_utc)
),
flag AS (
  SELECT *,
         CASE WHEN prev_val IS NOT NULL AND total_seconds != prev_val THEN 1 ELSE 0 END AS chg
  FROM d
),
isl AS (
  SELECT *,
         ROW_NUMBER() OVER (PARTITION BY section, description ORDER BY timestamp_utc)
       - ROW_NUMBER() OVER (PARTITION BY section, description, chg ORDER BY timestamp_utc) AS grp
  FROM flag
),
sess AS (
  SELECT section, description,
         MIN(prev_ts)       AS start_ts,
         MAX(timestamp_utc) AS end_ts,
         CAST(strftime('%s', MIN(prev_ts)) AS INTEGER)       AS start_ep,
         CAST(strftime('%s', MAX(timestamp_utc)) AS INTEGER) AS end_ep
  FROM isl
  WHERE chg = 1
  GROUP BY section, description, grp
  HAVING CAST(strftime('%s', MAX(timestamp_utc)) AS INTEGER)
       - CAST(strftime('%s', MIN(prev_ts)) AS INTEGER) > 0
),
-- merge pass: sessions of the same machine separated by <= 15 s are one run
mflag AS (
  SELECT *,
         CASE WHEN start_ep - LAG(end_ep) OVER m <= 15 THEN 0 ELSE 1 END AS new_run
  FROM sess
  WINDOW m AS (PARTITION BY section, description ORDER BY start_ep)
),
mgrp AS (
  SELECT *,
         SUM(new_run) OVER (PARTITION BY section, description ORDER BY start_ep
                            ROWS UNBOUNDED PRECEDING) AS run_id
  FROM mflag
),
merged AS (
  SELECT section, description,
         MIN(start_ts) AS start_ts,
         MAX(end_ts)   AS end_ts,
         MAX(end_ep) - MIN(start_ep) AS dur
  FROM mgrp
  GROUP BY section, description, run_id
)
SELECT
  CASE section
    WHEN 'INTAKE SECTION'              THEN '1'
    WHEN 'GRINDING AND MIXING SECTION' THEN '2'
    WHEN 'EXTRUDER SECTION'            THEN '3'
    ELSE '4'
  END AS section_order,
  section,
  description AS machine,
  start_ts AS timestamp_utc,
  substr(start_ts, 9, 2) || '/' || substr(start_ts, 6, 2) || '/' || substr(start_ts, 1, 4) AS run_date,
  substr(start_ts, 12, 8) AS start_time,
  substr(end_ts, 12, 8)   AS end_time,
  dur AS duration_sec,
  CASE
    WHEN CAST(substr(start_ts, 12, 2) AS INTEGER) BETWEEN 6 AND 13  THEN '1'
    WHEN CAST(substr(start_ts, 12, 2) AS INTEGER) BETWEEN 14 AND 21 THEN '2'
    ELSE '3'
  END AS shift_no,
  (dur / 3600) || ':' || printf('%02d', (dur % 3600) / 60) || ':' || printf('%02d', dur % 60) AS total_time,
  end_ts AS end_ts
FROM merged
WHERE dur > 0"""


def create_run_sessions(con):
    # Per-run sessions are stored (see refresh_run_sessions): computing them from the
    # raw run-hour logs reads every record of four large tables on each query.
    con.execute("DROP VIEW IF EXISTS neuract__RUN_SESSIONS")
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {RUN_SESSIONS_TABLE} (section_order, section, machine, timestamp_utc TEXT, "
        "run_date, start_time, end_time, duration_sec, shift_no, total_time, end_ts TEXT)"
    )
    con.execute(f"CREATE INDEX IF NOT EXISTS idx_{RUN_SESSIONS_TABLE}_ts ON {RUN_SESSIONS_TABLE}(timestamp_utc)")
    con.execute(f"CREATE TABLE IF NOT EXISTS {CACHE_META_TABLE} (name TEXT PRIMARY KEY, value TEXT)")
    con.execute(f"CREATE VIEW neuract__RUN_SESSIONS AS SELECT {RUN_SESSION_COLUMNS} FROM {RUN_SESSIONS_TABLE}")


def _run_hours_newest(con):
    newest = None
    for table, _codes in SECTIONS.values():
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        try:
            value = con.execute(f'SELECT MAX(timestamp_utc) FROM "{table}"').fetchone()[0]
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as exc:
            logger.warning("feedplant_run_hours_table_unreadable table=%s reason=%s", table, exc)
            continue
        if value is not None and (newest is None or value > newest):
            newest = value
    return newest


def _recompute_from(con, processed_to):
    # Sessions still running (or ended within 5 minutes) when the cache was last
    # filled can change; so can any session within 30 s of them (15 s merge rule).
    # Start from the earliest of those, widening until no stored session straddles it.
    start = con.execute(
        f"SELECT MIN(timestamp_utc) FROM {RUN_SESSIONS_TABLE} "
        "WHERE julianday(end_ts) >= julianday(?) - 300.0/86400.0",
        (processed_to,),
    ).fetchone()[0]
    if start is None:
        return processed_to
    while True:
        earlier = con.execute(
            f"SELECT MIN(timestamp_utc) FROM {RUN_SESSIONS_TABLE} "
            "WHERE julianday(end_ts) >= julianday(?) - 30.0/86400.0 AND timestamp_utc < ?",
            (start, start),
        ).fetchone()[0]
        if earlier is None:
            return start
        start = earlier


RETRY_AFTER_SECONDS = 3600


def run_sessions_retry_due(db_path):
    """False for an hour after a failed refresh, so an unreadable log is not re-scanned on every open."""
    con = sqlite3.connect(str(db_path), timeout=30)
    try:
        row = con.execute(f"SELECT value FROM {CACHE_META_TABLE} WHERE name = 'run_sessions_failed_at'").fetchone()
    finally:
        con.close()
    return row is None or time.time() - float(row[0]) > RETRY_AFTER_SECONDS


def note_run_sessions_failure(db_path):
    try:
        con = sqlite3.connect(str(db_path), timeout=30)
        try:
            con.execute(
                f"INSERT OR REPLACE INTO {CACHE_META_TABLE} (name, value) VALUES ('run_sessions_failed_at', ?)",
                (str(time.time()),),
            )
            con.commit()
        finally:
            con.close()
    except sqlite3.Error:
        pass


def _section_rows(db_path, since, timeout):
    """Sessions per section, one thread each; a section whose table is unreadable is skipped, not fatal."""
    suffix = "" if since is None else " AND timestamp_utc >= :since"

    def one(section):
        con = sqlite3.connect(str(db_path), timeout=timeout)
        try:
            con.execute("PRAGMA query_only = ON")
            params = {"section": section}
            if since is not None:
                params["since"] = since
            return con.execute(RUN_SESSIONS_SQL.format(since_filter=" AND section = :section" + suffix), params).fetchall()
        finally:
            con.close()

    with ThreadPoolExecutor(max_workers=len(SECTIONS)) as pool:
        futures = {name: pool.submit(one, name) for name in SECTIONS}
    rows, failed = [], {}
    for name, future in futures.items():
        try:
            rows.extend(future.result())
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError as exc:
            logger.warning("feedplant_run_sessions_section_skipped section=%s reason=%s", name, exc)
            failed[name] = exc
    if failed and len(failed) == len(SECTIONS):
        raise next(iter(failed.values()))
    return rows


def refresh_run_sessions(db_path, timeout=30):
    """Store run sessions from records newer than the last refresh; returns the rows written."""
    con = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        con.execute("PRAGMA query_only = ON")
        row = con.execute(f"SELECT value FROM {CACHE_META_TABLE} WHERE name = 'run_sessions_to'").fetchone()
        processed_to = row[0] if row else None
        newest = _run_hours_newest(con)
        if newest is None or (processed_to is not None and newest <= processed_to):
            return 0
        since = _recompute_from(con, processed_to) if processed_to is not None else None
    finally:
        con.close()
    rows = _section_rows(db_path, since, timeout)
    out = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
    try:
        out.execute("BEGIN IMMEDIATE")
        now = out.execute(f"SELECT value FROM {CACHE_META_TABLE} WHERE name = 'run_sessions_to'").fetchone()
        if (now[0] if now else None) != processed_to:
            out.execute("ROLLBACK")
            return 0
        if since is None:
            out.execute(f"DELETE FROM {RUN_SESSIONS_TABLE}")
        else:
            out.execute(f"DELETE FROM {RUN_SESSIONS_TABLE} WHERE timestamp_utc >= ?", (since,))
        out.executemany(
            f"INSERT INTO {RUN_SESSIONS_TABLE} ({RUN_SESSION_COLUMNS}, end_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows
        )
        out.execute(
            f"INSERT OR REPLACE INTO {CACHE_META_TABLE} (name, value) VALUES ('run_sessions_to', ?)", (newest,)
        )
        out.execute("COMMIT")
    except Exception:
        try:
            out.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        out.close()
    return len(rows)


# ---------------------------------------------------------------------------
# Report-specific views (created by the template build; definitions captured
# verbatim so ONE script provisions a fresh customer DB):
#   neuract__RUN_SESSIONS      — per-run sessions (gaps-and-islands over
#                                RUN_HRS_ALL, WINDOW_DIFF semantics, 15s merge)
#   neuract__BATCH_REPORT_WIDE — one row per batch, 22 slot triplets pivoted
#                                from BATCH_MATERIALS (drives per-batch blocks)
# ---------------------------------------------------------------------------
RAW_VIEWS = {
    "neuract__BATCH_REPORT_WIDE": r"""CREATE VIEW neuract__BATCH_REPORT_WIDE AS
SELECT
  CAST(e.batch_no AS INTEGER) AS batch_no,
  substr(e.start_ts,9,2)||'/'||substr(e.start_ts,6,2)||'/'||substr(e.start_ts,1,4) AS batch_date,
  substr(e.start_ts,12,8) AS start_time,
  e.duration_sec AS duration_sec,
  COALESCE(e.recipe_name,'') AS recipe_name,
  e.start_ts AS start_ts,
  e.end_ts AS end_ts,
  e.timestamp_utc AS timestamp_utc,
  MAX(CASE WHEN m.slot='BIN1' THEN m.material_name END) AS bin1_name,
  MAX(CASE WHEN m.slot='BIN1' THEN m.set_wt END) AS bin1_set,
  MAX(CASE WHEN m.slot='BIN1' THEN m.ach_wt END) AS bin1_ach,
  MAX(CASE WHEN m.slot='BIN2' THEN m.material_name END) AS bin2_name,
  MAX(CASE WHEN m.slot='BIN2' THEN m.set_wt END) AS bin2_set,
  MAX(CASE WHEN m.slot='BIN2' THEN m.ach_wt END) AS bin2_ach,
  MAX(CASE WHEN m.slot='BIN3' THEN m.material_name END) AS bin3_name,
  MAX(CASE WHEN m.slot='BIN3' THEN m.set_wt END) AS bin3_set,
  MAX(CASE WHEN m.slot='BIN3' THEN m.ach_wt END) AS bin3_ach,
  MAX(CASE WHEN m.slot='BIN4' THEN m.material_name END) AS bin4_name,
  MAX(CASE WHEN m.slot='BIN4' THEN m.set_wt END) AS bin4_set,
  MAX(CASE WHEN m.slot='BIN4' THEN m.ach_wt END) AS bin4_ach,
  MAX(CASE WHEN m.slot='BIN5' THEN m.material_name END) AS bin5_name,
  MAX(CASE WHEN m.slot='BIN5' THEN m.set_wt END) AS bin5_set,
  MAX(CASE WHEN m.slot='BIN5' THEN m.ach_wt END) AS bin5_ach,
  MAX(CASE WHEN m.slot='BIN6' THEN m.material_name END) AS bin6_name,
  MAX(CASE WHEN m.slot='BIN6' THEN m.set_wt END) AS bin6_set,
  MAX(CASE WHEN m.slot='BIN6' THEN m.ach_wt END) AS bin6_ach,
  MAX(CASE WHEN m.slot='BIN7' THEN m.material_name END) AS bin7_name,
  MAX(CASE WHEN m.slot='BIN7' THEN m.set_wt END) AS bin7_set,
  MAX(CASE WHEN m.slot='BIN7' THEN m.ach_wt END) AS bin7_ach,
  MAX(CASE WHEN m.slot='BIN8' THEN m.material_name END) AS bin8_name,
  MAX(CASE WHEN m.slot='BIN8' THEN m.set_wt END) AS bin8_set,
  MAX(CASE WHEN m.slot='BIN8' THEN m.ach_wt END) AS bin8_ach,
  MAX(CASE WHEN m.slot='BIN9' THEN m.material_name END) AS bin9_name,
  MAX(CASE WHEN m.slot='BIN9' THEN m.set_wt END) AS bin9_set,
  MAX(CASE WHEN m.slot='BIN9' THEN m.ach_wt END) AS bin9_ach,
  MAX(CASE WHEN m.slot='BIN10' THEN m.material_name END) AS bin10_name,
  MAX(CASE WHEN m.slot='BIN10' THEN m.set_wt END) AS bin10_set,
  MAX(CASE WHEN m.slot='BIN10' THEN m.ach_wt END) AS bin10_ach,
  MAX(CASE WHEN m.slot='BIN11' THEN m.material_name END) AS bin11_name,
  MAX(CASE WHEN m.slot='BIN11' THEN m.set_wt END) AS bin11_set,
  MAX(CASE WHEN m.slot='BIN11' THEN m.ach_wt END) AS bin11_ach,
  MAX(CASE WHEN m.slot='BIN12' THEN m.material_name END) AS bin12_name,
  MAX(CASE WHEN m.slot='BIN12' THEN m.set_wt END) AS bin12_set,
  MAX(CASE WHEN m.slot='BIN12' THEN m.ach_wt END) AS bin12_ach,
  MAX(CASE WHEN m.slot='HAND3_M1' THEN m.material_name END) AS hand3_m1_name,
  MAX(CASE WHEN m.slot='HAND3_M1' THEN m.set_wt END) AS hand3_m1_set,
  MAX(CASE WHEN m.slot='HAND3_M1' THEN m.ach_wt END) AS hand3_m1_ach,
  MAX(CASE WHEN m.slot='HAND3_M2' THEN m.material_name END) AS hand3_m2_name,
  MAX(CASE WHEN m.slot='HAND3_M2' THEN m.set_wt END) AS hand3_m2_set,
  MAX(CASE WHEN m.slot='HAND3_M2' THEN m.ach_wt END) AS hand3_m2_ach,
  MAX(CASE WHEN m.slot='HAND3_M3' THEN m.material_name END) AS hand3_m3_name,
  MAX(CASE WHEN m.slot='HAND3_M3' THEN m.set_wt END) AS hand3_m3_set,
  MAX(CASE WHEN m.slot='HAND3_M3' THEN m.ach_wt END) AS hand3_m3_ach,
  MAX(CASE WHEN m.slot='HAND3_M4' THEN m.material_name END) AS hand3_m4_name,
  MAX(CASE WHEN m.slot='HAND3_M4' THEN m.set_wt END) AS hand3_m4_set,
  MAX(CASE WHEN m.slot='HAND3_M4' THEN m.ach_wt END) AS hand3_m4_ach,
  MAX(CASE WHEN m.slot='HAND3_M5' THEN m.material_name END) AS hand3_m5_name,
  MAX(CASE WHEN m.slot='HAND3_M5' THEN m.set_wt END) AS hand3_m5_set,
  MAX(CASE WHEN m.slot='HAND3_M5' THEN m.ach_wt END) AS hand3_m5_ach,
  MAX(CASE WHEN m.slot='HAND4_M1' THEN m.material_name END) AS hand4_m1_name,
  MAX(CASE WHEN m.slot='HAND4_M1' THEN m.set_wt END) AS hand4_m1_set,
  MAX(CASE WHEN m.slot='HAND4_M1' THEN m.ach_wt END) AS hand4_m1_ach,
  MAX(CASE WHEN m.slot='HAND4_M2' THEN m.material_name END) AS hand4_m2_name,
  MAX(CASE WHEN m.slot='HAND4_M2' THEN m.set_wt END) AS hand4_m2_set,
  MAX(CASE WHEN m.slot='HAND4_M2' THEN m.ach_wt END) AS hand4_m2_ach,
  MAX(CASE WHEN m.slot='HAND4_M3' THEN m.material_name END) AS hand4_m3_name,
  MAX(CASE WHEN m.slot='HAND4_M3' THEN m.set_wt END) AS hand4_m3_set,
  MAX(CASE WHEN m.slot='HAND4_M3' THEN m.ach_wt END) AS hand4_m3_ach,
  MAX(CASE WHEN m.slot='HAND4_M4' THEN m.material_name END) AS hand4_m4_name,
  MAX(CASE WHEN m.slot='HAND4_M4' THEN m.set_wt END) AS hand4_m4_set,
  MAX(CASE WHEN m.slot='HAND4_M4' THEN m.ach_wt END) AS hand4_m4_ach,
  MAX(CASE WHEN m.slot='HAND4_M5' THEN m.material_name END) AS hand4_m5_name,
  MAX(CASE WHEN m.slot='HAND4_M5' THEN m.set_wt END) AS hand4_m5_set,
  MAX(CASE WHEN m.slot='HAND4_M5' THEN m.ach_wt END) AS hand4_m5_ach
FROM neuract__BATCH_EVENTS e
LEFT JOIN neuract__BATCH_MATERIALS m ON m.batch_no = e.batch_no
GROUP BY e.batch_no, e.start_ts, e.end_ts, e.duration_sec, e.recipe_name, e.timestamp_utc""",
}


def create_raw_views(con):
    for name, sql in RAW_VIEWS.items():
        con.execute(f"DROP VIEW IF EXISTS {name}")
        con.execute(sql)


def main(paths):
    for p in paths:
        print(f"== {p}")
        con = sqlite3.connect(p)
        create_run_hrs_all(con)
        create_batch_events(con)
        create_batch_materials(con)
        create_run_sessions(con)
        create_raw_views(con)
        con.commit()
        con.close()
        refresh_batch_cache(p)
        refresh_run_sessions(p)


if __name__ == "__main__":
    main(sys.argv[1:] or ["log (2).db"])

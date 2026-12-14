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

import sqlite3
import sys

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
    n = con.execute("SELECT COUNT(*) FROM neuract__RUN_HRS_ALL").fetchone()[0]
    print(f"  neuract__RUN_HRS_ALL: {len(selects)} machines, {n} rows")


def create_batch_events(con):
    # A batch completes when BATCH_COUNT_PV increments. Window = previous
    # completion (or first record) -> completion timestamp. A BATCH_START=999 (or 9999)
    # rising edge inside the window refines the start.
    con.execute("DROP VIEW IF EXISTS neuract__BATCH_EVENTS")
    con.execute("""
CREATE VIEW neuract__BATCH_EVENTS AS
WITH seq AS (
  SELECT timestamp_utc, BATCH_COUNT_PV, BATCH_COUNT_TOTAL, BATCH_START, BATCH_END,
         LAG(BATCH_COUNT_PV) OVER (ORDER BY timestamp_utc) AS prev_pv
  FROM neuract__BATCH_START_STOP
),
completions AS (
  SELECT timestamp_utc AS end_ts, BATCH_COUNT_PV AS batch_no, BATCH_COUNT_TOTAL AS total_count,
         LAG(timestamp_utc) OVER (ORDER BY timestamp_utc) AS prev_end_ts
  FROM seq
  WHERE prev_pv IS NOT NULL AND BATCH_COUNT_PV <> prev_pv AND BATCH_COUNT_PV > 0
),
starts AS (
  SELECT s.timestamp_utc AS start_edge
  FROM seq s
  WHERE s.BATCH_START IN (999, 9999) AND EXISTS (
    SELECT 1 FROM seq p WHERE p.timestamp_utc < s.timestamp_utc AND p.BATCH_START NOT IN (999, 9999)
      AND p.timestamp_utc = (SELECT MAX(timestamp_utc) FROM seq q WHERE q.timestamp_utc < s.timestamp_utc)
  )
)
SELECT
  c.batch_no,
  c.total_count,
  COALESCE(
    (SELECT MAX(start_edge) FROM starts st
      WHERE st.start_edge <= c.end_ts
        AND (c.prev_end_ts IS NULL OR st.start_edge > c.prev_end_ts)),
    c.prev_end_ts,
    (SELECT MIN(timestamp_utc) FROM neuract__BATCH_START_STOP)
  ) AS start_ts,
  c.end_ts,
  CAST(ROUND((julianday(c.end_ts) - julianday(
    COALESCE(
      (SELECT MAX(start_edge) FROM starts st
        WHERE st.start_edge <= c.end_ts
          AND (c.prev_end_ts IS NULL OR st.start_edge > c.prev_end_ts)),
      c.prev_end_ts,
      (SELECT MIN(timestamp_utc) FROM neuract__BATCH_START_STOP)
    )
  )) * 86400) AS INTEGER) AS duration_sec,
  (SELECT n.RECIPE_NAME FROM neuract__NAMES n
     WHERE n.timestamp_utc <= c.end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS recipe_name,
  c.end_ts AS timestamp_utc
FROM completions c
""")
    n = con.execute("SELECT COUNT(*) FROM neuract__BATCH_EVENTS").fetchone()[0]
    print(f"  neuract__BATCH_EVENTS: {n} batches")


def create_batch_materials(con):
    # One row per (completed batch, bin/hand slot) with the material name and
    # SP/PV captured at (<=) the batch end. Zero-SP zero-PV slots are dropped.
    parts = []
    for b in BINS:
        parts.append(f"""
SELECT e.batch_no, e.start_ts, e.end_ts, e.duration_sec, e.timestamp_utc,
  'BIN{b}' AS slot,
  (SELECT n.BIN{b}_NAME FROM neuract__NAMES n WHERE n.timestamp_utc <= e.end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS material_name,
  (SELECT s.BIN{b}_SP  FROM neuract__RECIPE_SETPOINTS s WHERE s.timestamp_utc <= e.end_ts ORDER BY s.timestamp_utc DESC LIMIT 1) AS set_wt,
  -- Achieved weights are published AT completion and ramp to a stable plateau
  -- over a few seconds, holding until the next batch: take the max in the
  -- minute after completion (a "last <= end" read catches 0 or the ramp).
  (SELECT MAX(p.BIN{b}_PV) FROM neuract__RECIPE_PROCESS_VARIABLES p
     WHERE julianday(p.timestamp_utc) >= julianday(e.end_ts) AND julianday(p.timestamp_utc) <= julianday(e.end_ts) + 60.0/86400.0) AS ach_wt
FROM neuract__BATCH_EVENTS e""")
    for h, m in HANDS:
        parts.append(f"""
SELECT e.batch_no, e.start_ts, e.end_ts, e.duration_sec, e.timestamp_utc,
  'HAND{h}_M{m}' AS slot,
  (SELECT n.HAND{h}_NAME{m} FROM neuract__NAMES n WHERE n.timestamp_utc <= e.end_ts ORDER BY n.timestamp_utc DESC LIMIT 1) AS material_name,
  (SELECT s.HAND{h}_M{m}_SP FROM neuract__RECIPE_SETPOINTS s WHERE s.timestamp_utc <= e.end_ts ORDER BY s.timestamp_utc DESC LIMIT 1) AS set_wt,
  (SELECT MAX(p.HAND{h}_M{m}_PV) FROM neuract__RECIPE_PROCESS_VARIABLES p
     WHERE julianday(p.timestamp_utc) >= julianday(e.end_ts) AND julianday(p.timestamp_utc) <= julianday(e.end_ts) + 60.0/86400.0) AS ach_wt
FROM neuract__BATCH_EVENTS e""")
    union = "\nUNION ALL\n".join(parts)
    con.execute("DROP VIEW IF EXISTS neuract__BATCH_MATERIALS")
    con.execute(f"""
CREATE VIEW neuract__BATCH_MATERIALS AS
SELECT *,
  ROUND(COALESCE(ach_wt,0) - COALESCE(set_wt,0), 2) AS error_kg,
  CASE WHEN COALESCE(set_wt,0) <> 0
       THEN ROUND((COALESCE(ach_wt,0) - set_wt) * 100.0 / set_wt, 4) ELSE 0 END AS error_pct
FROM ({union})
WHERE COALESCE(set_wt,0) <> 0 OR COALESCE(ach_wt,0) <> 0
""")
    n = con.execute("SELECT COUNT(*) FROM neuract__BATCH_MATERIALS").fetchone()[0]
    print(f"  neuract__BATCH_MATERIALS: {n} rows")




# ---------------------------------------------------------------------------
# Report-specific views (created by the template build; definitions captured
# verbatim so ONE script provisions a fresh customer DB):
#   neuract__RUN_SESSIONS      — per-run sessions (gaps-and-islands over
#                                RUN_HRS_ALL, WINDOW_DIFF semantics, 15s merge)
#   neuract__BATCH_REPORT_WIDE — one row per batch, 22 slot triplets pivoted
#                                from BATCH_MATERIALS (drives per-batch blocks)
# ---------------------------------------------------------------------------
RAW_VIEWS = {
    "neuract__RUN_SESSIONS": r"""CREATE VIEW neuract__RUN_SESSIONS AS
WITH src AS (
  SELECT section, description, timestamp_utc, total_seconds
  FROM neuract__RUN_HRS_ALL
  WHERE total_seconds IS NOT NULL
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
  (dur / 3600) || ':' || printf('%02d', (dur % 3600) / 60) || ':' || printf('%02d', dur % 60) AS total_time
FROM merged
WHERE dur > 0""",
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
        n = con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        print(f"  {name}: {n} rows")
def main(paths):
    for p in paths:
        print(f"== {p}")
        con = sqlite3.connect(p)
        create_run_hrs_all(con)
        create_batch_events(con)
        create_batch_materials(con)
        create_raw_views(con)
        con.commit()
        con.close()


if __name__ == "__main__":
    main(sys.argv[1:] or ["log (2).db"])

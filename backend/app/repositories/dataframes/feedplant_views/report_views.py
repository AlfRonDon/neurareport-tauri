"""Report views read by the Feed Plant templates (batches, materials, amps, run sections)."""

from __future__ import annotations

from . import base_views as base

# CARD_x_CHy -> motor label, from the "Report 1: Amps Report" slide, in the order of the Amps Excel format
AMPS_COLUMNS = [
    ("CARD_2_CH4", "1-16"), ("CARD_1_CH2", "1-08"), ("CARD_1_CH3", "1-10"), ("CARD_1_CH4", "1-24"),
    ("CARD_1_CH5", "1-26"), ("CARD_1_CH6", "2-08"), ("CARD_1_CH7", "2-19"), ("CARD_1_CH8", "2-21"),
    ("CARD_2_CH1", "3-11.1"), ("CARD_2_CH2", "6-10"), ("CARD_2_CH3", "6-11"),
]

# Motor order inside each section, from the "RUN HRS REPORT FORMAT" slide (COOLING is not ascending).
DOC_MOTORS = {
    "INTAKE SECTION": ["1-04", "1-05", "1-07.1", "1-08", "1-10", "1-11", "1-24", "1-25", "1-26"],
    "GRINDING AND MIXING SECTION": ["2-08", "2-09", "2-19", "2-24", "2-26", "3-1", "3-11-1", "3-12", "3-13"],
    "EXTRUDER SECTION": ["4-10"],
    "COOLING SECTION": ["6-10", "6-06", "6-11", "6-12"],
}

SHIFT_SQL = (
    "CASE WHEN CAST(substr({ts}, 12, 2) AS INTEGER) BETWEEN 6 AND 13 THEN '1' "
    "WHEN CAST(substr({ts}, 12, 2) AS INTEGER) BETWEEN 14 AND 21 THEN '2' ELSE '3' END"
)
DATE_SQL = "substr({ts},9,2)||'/'||substr({ts},6,2)||'/'||substr({ts},1,4)"


# Customer-format fields the plant DB has no source for. Replace a NULL here with a real column when the logger starts recording it.
UNLOGGED_BATCH_COLUMNS = ("recipe_no", "main1_start", "main1_dur", "main2_start", "main2_dur", "dosing_dur_total")


def create_feed_batches(con):
    # One row per completed batch with report-ready date/time/shift text; keyed and filtered by batch start.
    con.execute("DROP VIEW IF EXISTS neuract__FEED_BATCHES")
    unlogged = ",\n  ".join(f"NULL AS {c}" for c in UNLOGGED_BATCH_COLUMNS)
    con.execute(f"""
CREATE VIEW neuract__FEED_BATCHES AS
SELECT
  CAST(batch_no AS INTEGER) AS batch_no,
  CAST(total_count AS INTEGER) AS total_count,
  COALESCE(NULLIF(recipe_name, ''), '-') AS recipe_name,
  {DATE_SQL.format(ts='start_ts')} AS batch_date,
  substr(start_ts, 12, 8) AS start_time,
  substr(end_ts, 12, 8) AS stop_time,
  duration_sec,
  {SHIFT_SQL.format(ts='start_ts')} AS shift_no,
  end_ts,
  start_ts AS timestamp_utc,
  {unlogged}
FROM neuract__BATCH_EVENTS""")


def create_feed_batch_materials(con):
    # Material rows keyed by batch end time (batch_no resets, end_ts is unique) and filtered by batch start.
    con.execute("DROP VIEW IF EXISTS neuract__FEED_BATCH_MATERIALS")
    con.execute("""
CREATE VIEW neuract__FEED_BATCH_MATERIALS AS
SELECT
  m.end_ts,
  m.start_ts AS timestamp_utc,
  COALESCE(NULLIF(e.recipe_name, ''), '-') AS recipe_name,
  CASE WHEN slot LIKE 'BIN%' THEN CAST(substr(slot, 4) AS INTEGER) ELSE 100 + CAST(substr(slot, 5, 1) AS INTEGER) * 10 + CAST(substr(slot, 8, 1) AS INTEGER) END AS slot_order,
  CASE WHEN slot LIKE 'BIN%' THEN substr(slot, 4) ELSE replace(replace(slot, 'HAND', 'H'), '_M', '.') END AS bin_no,
  m.material_name,
  m.set_wt,
  m.ach_wt,
  m.error_kg,
  m.error_pct
FROM neuract__BATCH_MATERIALS m
JOIN neuract__BATCH_EVENTS e ON e.end_ts = m.end_ts
WHERE COALESCE(m.material_name, '') <> ''""")


def slot_keys():
    # (slot code in BATCH_MATERIALS, column prefix in the wide view, label shown as Bin No)
    bins = [(f"BIN{b}", f"bin{b}", str(b)) for b in base.BINS]
    hands = [(f"HAND{h}_M{m}", f"hand{h}_m{m}", f"H{h}-{m}") for h, m in base.HANDS]
    return bins + hands


def create_feed_batch_wide(con):
    # One row per batch with a name/set/ach triplet per slot; the engine's MELT turns it back into one block per batch.
    triplets = ",\n  ".join(
        f"MAX(CASE WHEN m.slot='{slot}' THEN m.{src} END) AS {prefix}_{alias}"
        for slot, prefix, _ in slot_keys()
        for src, alias in (("material_name", "name"), ("set_wt", "set"), ("ach_wt", "ach"))
    )
    durations = ",\n  ".join(f"NULL AS {prefix}_dur" for _, prefix, _ in slot_keys())
    unlogged = ", ".join(f"b.{c}" for c in UNLOGGED_BATCH_COLUMNS)
    con.execute("DROP VIEW IF EXISTS neuract__FEED_BATCH_WIDE")
    con.execute(f"""
CREATE VIEW neuract__FEED_BATCH_WIDE AS
SELECT
  b.batch_no, b.total_count, b.recipe_name, b.batch_date, b.start_time, b.stop_time,
  b.duration_sec, b.shift_no, b.end_ts, b.timestamp_utc,
  {unlogged},
  {triplets},
  {durations}
FROM neuract__FEED_BATCHES b
LEFT JOIN neuract__BATCH_MATERIALS m ON m.end_ts = b.end_ts
GROUP BY b.end_ts""")


def create_amps_1min(con):
    cols = ",\n  ".join(f'ROUND(AVG("{c}"), 1) AS amps_{m.replace("-", "_").replace(".", "_")}' for c, m in AMPS_COLUMNS)
    con.execute("DROP VIEW IF EXISTS neuract__AMPS_1MIN")
    con.execute(f"""
CREATE VIEW neuract__AMPS_1MIN AS
SELECT
  substr(timestamp_utc, 1, 16) || ':00' || substr(timestamp_utc, 20) AS timestamp_utc,
  substr(timestamp_utc, 9, 2) || '-' || substr(timestamp_utc, 6, 2) || '-' || substr(timestamp_utc, 1, 4)
    || ' ' || substr(timestamp_utc, 12, 5) AS reading_time,
  {cols}
FROM neuract__ANALOG_2
GROUP BY substr(timestamp_utc, 1, 16)""")


def create_run_sections(con):
    con.execute("DROP VIEW IF EXISTS neuract__RUN_SECTIONS")
    con.execute("""
CREATE VIEW neuract__RUN_SECTIONS AS
SELECT section_order, section, MIN(timestamp_utc) AS timestamp_utc
FROM neuract__RUN_SESSIONS
GROUP BY section_order, section""")


def create_run_session_rows(con):
    # RUN_SESSIONS plus the motor's position in its section as listed in the docs (unknown motors sort last).
    order = " ".join(
        f"WHEN section = '{sec}' AND machine = '{m} MC' THEN {i}"
        for sec, motors in DOC_MOTORS.items()
        for i, m in enumerate(motors, 1)
    )
    con.execute("DROP VIEW IF EXISTS neuract__RUN_SESSION_ROWS")
    con.execute(f"""
CREATE VIEW neuract__RUN_SESSION_ROWS AS
SELECT *, CASE {order} ELSE 999 END AS machine_order
FROM neuract__RUN_SESSIONS""")


def create_report_views(con):
    create_feed_batches(con)
    create_feed_batch_materials(con)
    create_feed_batch_wide(con)
    create_amps_1min(con)
    create_run_sections(con)
    create_run_session_rows(con)

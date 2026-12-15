from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb
import pandas as pd

from .feedplant_views import ensure_feedplant_views, wait_cache_ready

logger = logging.getLogger("neura.dataframes.sqlite")

# Row limit per table.  0 = unlimited (default).
# The date-filtered path (frame_date_filtered) already limits data to the
# requested range, so a global cap is no longer needed.
DEFAULT_ROW_LIMIT = int(os.getenv("NEURA_DF_ROW_LIMIT", "0"))


class SQLiteDataFrameLoader:
    """Load SQLite tables into cached pandas DataFrames."""

    def __init__(self, db_path: Path, row_limit: int = DEFAULT_ROW_LIMIT):
        self.db_path = Path(db_path)
        ensure_feedplant_views(self.db_path, background=True)
        self.row_limit = row_limit
        self._table_names: list[str] | None = None
        self._frames: dict[str, pd.DataFrame] = {}
        self._lock = threading.Lock()
        self._mtime = os.path.getmtime(self.db_path) if self.db_path.exists() else 0.0
        self._table_info_cache: dict[str, list[dict[str, Any]]] = {}
        self._foreign_keys_cache: dict[str, list[dict[str, Any]]] = {}

    def table_names(self) -> list[str]:
        """Return a cached list of user tables in the database."""
        with self._lock:
            if self._table_names is not None:
                return list(self._table_names)

            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                cur = con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name;"
                )
                tables = [str(row[0]) for row in cur.fetchall() if row and row[0]]
            self._table_names = tables
            return list(self._table_names)

    def _assert_table(self, table_name: str) -> str:
        clean = str(table_name or "").strip()
        if not clean:
            raise ValueError("table_name must be a non-empty string")
        if clean not in self.table_names():
            raise RuntimeError(f"Table {clean!r} not found in {self.db_path}")
        return clean

    def frame(self, table_name: str) -> pd.DataFrame:
        """
        Return the cached DataFrame for `table_name`, loading it from disk
        on first access. Callers should treat the returned DataFrame as
        read-only because it is shared across consumers.
        """
        clean = self._assert_table(table_name)
        with self._lock:
            cached = self._frames.get(clean)
            if cached is not None:
                return cached
        df = self._read_table(clean)
        with self._lock:
            self._frames[clean] = df
        return df

    def frames(self) -> dict[str, pd.DataFrame]:
        """Eagerly load and return all user tables as DataFrames."""
        for name in self.table_names():
            self.frame(name)
        with self._lock:
            return dict(self._frames)

    def _read_table(self, table_name: str) -> pd.DataFrame:
        wait_cache_ready(self.db_path, table_name)
        quoted = table_name.replace('"', '""')
        limit_clause = f" LIMIT {int(self.row_limit)}" if self.row_limit else ""
        try:
            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                # Try with rowid first (tables), fall back to without (views)
                try:
                    df = pd.read_sql_query(
                        f'SELECT rowid AS "__rowid__", * FROM "{quoted}"{limit_clause}', con
                    )
                except Exception:
                    df = pd.read_sql_query(
                        f'SELECT * FROM "{quoted}"{limit_clause}', con
                    )
        except Exception as exc:  # pragma: no cover - surfaced to caller
            raise RuntimeError(f"Failed loading table {table_name!r} into DataFrame: {exc}") from exc
        if self.row_limit and len(df) >= self.row_limit:
            logger.warning(
                "sqlite_table_row_limit_hit table=%s rows=%d limit=%d — "
                "data may be truncated. Increase NEURA_DF_ROW_LIMIT to load more rows.",
                table_name, len(df), self.row_limit,
            )
        # DuckDB fails to register DataFrames with string dtypes; coerce to object.
        for col in df.columns:
            if pd.api.types.is_string_dtype(df[col].dtype):
                df[col] = df[col].astype("object")
        if "__rowid__" in df.columns:
            rowid_series = df["__rowid__"].copy()
            if "rowid" not in df.columns:
                df.insert(0, "rowid", rowid_series)
        return df

    def _date_separator(self, quoted_table: str, quoted_col: str) -> str:
        """Return " " or "T": the date/time separator the column's values use.

        Looks at one stored value; defaults to "T" when the column is empty,
        not text, or cannot be read.
        """
        try:
            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                row = con.execute(
                    f'SELECT "{quoted_col}" FROM "{quoted_table}" '
                    f'WHERE "{quoted_col}" IS NOT NULL LIMIT 1'
                ).fetchone()
        except Exception:
            return "T"
        value = row[0] if row else None
        if isinstance(value, str) and len(value) > 10 and value[10] == " ":
            return " "
        return "T"

    def row_before(self, table_name: str, date_column: str, start_date: str) -> pd.DataFrame:
        wait_cache_ready(self.db_path, table_name)
        """Return the last row logged before ``start_date`` (empty if none).

        Counter-based batches need it: without the reading just before the
        window, a batch already running at the start looks like a new one.
        """
        clean = self._assert_table(table_name)
        quoted_table = clean.replace('"', '""')
        quoted_col = date_column.replace('"', '""')
        sep = self._date_separator(quoted_table, quoted_col)
        text = str(start_date).strip()
        if len(text) > 10 and text[10] in (" ", "T"):
            text = text[:10] + sep + text[11:]
        try:
            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                df = pd.read_sql_query(
                    f'SELECT rowid AS "__rowid__", * FROM "{quoted_table}" '
                    f'WHERE "{quoted_col}" < ? ORDER BY "{quoted_col}" DESC LIMIT 1',
                    con, params=[text],
                )
        except Exception:
            return pd.DataFrame()
        if "__rowid__" in df.columns and "rowid" not in df.columns:
            df.insert(0, "rowid", df["__rowid__"].copy())
        return df

    def frame_date_filtered(
        self,
        table_name: str,
        date_column: str,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> pd.DataFrame:
        """Load a table with a date range WHERE clause applied at the SQLite level.

        This bypasses the row_limit truncation by filtering in SQL before loading.
        Returns a fresh (uncached) DataFrame.
        """
        wait_cache_ready(self.db_path, table_name)
        clean = self._assert_table(table_name)
        quoted_table = clean.replace('"', '""')
        quoted_col = date_column.replace('"', '""')

        # The comparison is on text, so the bounds must use the same
        # date/time separator as the stored values: "2025-10-07T19:38:18+05:30"
        # (logger tables) or "2026-11-25 06:10:00" (e.g. Coastal recipes).
        # A "T" bound against space-separated values drops every row of the
        # start day, because " " sorts before "T".
        sep = self._date_separator(quoted_table, quoted_col)

        def _with_sep(value: str) -> str:
            text = str(value).strip()
            if len(text) > 10 and text[10] in (" ", "T"):
                text = text[:10] + sep + text[11:]
            return text

        conditions = []
        params: list[str] = []
        if start_date:
            conditions.append(f'"{quoted_col}" >= ?')
            params.append(_with_sep(start_date))
        if end_date:
            ed = _with_sep(end_date)
            op = "<="
            # Same rule as discovery_excel._snap_end_of_day:
            #  - a date-only end, or 23:59, includes the rest of that day;
            #  - any other whole minute ("06:00" / "06:00:00") stops just before
            #    it, so a report ending at 06:00 and the next one starting at
            #    06:00 do not both count a batch logged at 06:00:15;
            #  - HH:MM:SS with seconds includes that whole second.
            if len(ed) == 10:       # YYYY-MM-DD
                ed = ed + sep + "23:59:59.999999"
            elif len(ed) in (16, 19) and ed[11:16] == "23:59" and ed[16:19] in ("", ":00"):
                ed = ed[:16] + ":59.999999"
            elif len(ed) == 16 or (len(ed) == 19 and ed.endswith(":00")):
                ed, op = ed[:16] + ":00", "<"
            elif len(ed) == 19:     # YYYY-MM-DD HH:MM:SS
                ed = ed + ".999999"
            conditions.append(f'"{quoted_col}" {op} ?')
            params.append(ed)

        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""

        try:
            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                try:
                    sql = f'SELECT rowid AS "__rowid__", * FROM "{quoted_table}"{where}'
                    df = pd.read_sql_query(sql, con, params=params)
                except Exception:
                    sql = f'SELECT * FROM "{quoted_table}"{where}'
                    df = pd.read_sql_query(sql, con, params=params)
        except Exception as exc:
            raise RuntimeError(
                f"Failed loading table {table_name!r} with date filter: {exc}"
            ) from exc

        logger.info(
            "frame_date_filtered table=%s col=%s start=%s end=%s rows=%d",
            table_name, date_column, start_date, end_date, len(df),
        )

        # Same post-processing as _read_table
        for col in df.columns:
            if pd.api.types.is_string_dtype(df[col].dtype):
                df[col] = df[col].astype("object")
        if "__rowid__" in df.columns:
            rowid_series = df["__rowid__"].copy()
            if "rowid" not in df.columns:
                df.insert(0, "rowid", rowid_series)
        return df

    def column_names(self, table_name: str) -> list[str]:
        """Return column names using PRAGMA — no data loaded."""
        info = self.pragma_table_info(table_name)
        return [col["name"] for col in info]

    def column_type(self, table_name: str, column_name: str) -> str:
        """Return the SQLite declared type for a column (no data loaded)."""
        info = self.pragma_table_info(table_name)
        for col in info:
            if col["name"] == column_name:
                declared = (col.get("type") or "").upper()
                if "INT" in declared:
                    return "INTEGER"
                if "REAL" in declared or "FLOAT" in declared or "DOUBLE" in declared:
                    return "REAL"
                if "DATE" in declared or "TIME" in declared:
                    return "DATETIME"
                if "BOOL" in declared:
                    return "INTEGER"
                return "TEXT"
        return ""

    def table_info(self, table_name: str) -> list[tuple[str, str]]:
        """Return (name, type) pairs using PRAGMA — no data loaded."""
        info = self.pragma_table_info(table_name)
        return [(col["name"], col.get("type") or "TEXT") for col in info]

    def _load_table_metadata(
        self, table_name: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        clean = self._assert_table(table_name)
        with self._lock:
            cached_info = self._table_info_cache.get(clean)
            cached_fks = self._foreign_keys_cache.get(clean)
            if cached_info is not None and cached_fks is not None:
                return cached_info, cached_fks

        quoted = clean.replace("'", "''")
        info_rows: list[dict[str, Any]] = []
        fk_rows: list[dict[str, Any]] = []
        try:
            with sqlite3.connect(str(self.db_path), timeout=300) as con:
                cur = con.execute(f"PRAGMA table_info('{quoted}')")
                info_rows = [
                    {
                        "cid": int(row[0]),
                        "name": str(row[1]),
                        "type": str(row[2] or ""),
                        "notnull": int(row[3] or 0),
                        "dflt_value": row[4],
                        "pk": int(row[5] or 0),
                    }
                    for row in cur.fetchall()
                ]
                cur = con.execute(f"PRAGMA foreign_key_list('{quoted}')")
                fk_rows = [
                    {
                        "id": int(row[0]),
                        "seq": int(row[1]),
                        "table": str(row[2] or ""),
                        "from": str(row[3] or ""),
                        "to": str(row[4] or ""),
                        "on_update": str(row[5] or ""),
                        "on_delete": str(row[6] or ""),
                        "match": str(row[7] or ""),
                    }
                    for row in cur.fetchall()
                ]
        except Exception as exc:  # pragma: no cover - surfaced to caller
            raise RuntimeError(f"Failed loading metadata for table {clean!r}: {exc}") from exc

        with self._lock:
            self._table_info_cache[clean] = info_rows
            self._foreign_keys_cache[clean] = fk_rows
        return info_rows, fk_rows

    def pragma_table_info(self, table_name: str) -> list[dict[str, Any]]:
        info, _ = self._load_table_metadata(table_name)
        return list(info)

    def foreign_keys(self, table_name: str) -> list[dict[str, Any]]:
        _, fks = self._load_table_metadata(table_name)
        return list(fks)


_LOADER_CACHE: dict[str, SQLiteDataFrameLoader] = {}
_LOADER_CACHE_LOCK = threading.Lock()


def get_loader(db_path: Path) -> SQLiteDataFrameLoader:
    key = str(Path(db_path).resolve())
    with _LOADER_CACHE_LOCK:
        loader = _LOADER_CACHE.get(key)
        mtime = os.path.getmtime(key) if os.path.exists(key) else 0.0
        if loader is None or loader._mtime != mtime:
            loader = SQLiteDataFrameLoader(Path(key))
            loader._mtime = mtime
            _LOADER_CACHE[key] = loader
    return loader


_PARAM_PATTERN = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")
_SQLITE_DATETIME_RE = re.compile(r"(?i)(?<!sqlite_)\bdatetime\s*\(")
_SQLITE_STRFTIME_RE = re.compile(r"(?i)(?<!sqlite_)\bstrftime\s*\(")

# Match datetime('now', '<modifier>') with SQLite modifier syntax.
# Captures: sign (+/-), amount (digits), unit (seconds/minutes/hours/days/months/years).
_DATETIME_NOW_MODIFIER_RE = re.compile(
    r"""(?ix)\bdatetime\s*\(\s*'now'\s*,\s*'([+-]?\s*\d+)\s+(seconds?|minutes?|hours?|days?|months?|years?)'\s*\)"""
)
# Match datetime('now', 'start of <unit>') truncation modifiers.
_DATETIME_START_OF_RE = re.compile(
    r"""(?ix)\bdatetime\s*\(\s*'now'\s*,\s*'start\s+of\s+(month|year|day)'\s*\)"""
)
# Match DATE('now') or DATE('now', modifier) patterns.
_DATE_NOW_RE = re.compile(r"""(?ix)\bDATE\s*\(\s*'now'\s*\)""")
_DATE_NOW_MODIFIER_RE = re.compile(
    r"""(?ix)\bDATE\s*\(\s*'now'\s*,\s*'([+-]?\s*\d+)\s+(seconds?|minutes?|hours?|days?|months?|years?)'\s*\)"""
)
# Match datetime(expr, '+/-N unit') for arbitrary expressions (not just 'now').
_DATETIME_GENERAL_MODIFIER_RE = re.compile(
    r"(?i)\bdatetime\s*\(\s*((?:[^()]*|\([^()]*\))*?)\s*,\s*'([+-]?\s*\d+)\s+(seconds?|minutes?|hours?|days?|months?|years?)'\s*\)"
)
# Match date(expr) function calls (not DATE('now') which is handled above).
_SQLITE_DATE_FUNC_RE = re.compile(r"(?i)(?<!sqlite_)\bdate\s*\(")


def _normalize_params(sql: str, params: Any | None) -> tuple[str, Sequence[Any]]:
    if params is None:
        return sql, ()
    if isinstance(params, Mapping):
        ordered: list[Any] = []

        def _repl(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in params:
                raise KeyError(f"Missing SQL parameter: {name}")
            ordered.append(params[name])
            return "?"

        prepared = _PARAM_PATTERN.sub(_repl, sql)
        return prepared, tuple(ordered)
    if isinstance(params, (list, tuple)):
        return sql, tuple(params)
    return sql, (params,)


def _normalize_unit(unit: str) -> str:
    """Normalize SQLite time unit to DuckDB INTERVAL unit (singular uppercase)."""
    u = unit.strip().upper().rstrip("S")  # remove trailing 's' for plural
    mapping = {"SECOND": "SECOND", "MINUTE": "MINUTE", "HOUR": "HOUR",
               "DAY": "DAY", "MONTH": "MONTH", "YEAR": "YEAR"}
    return mapping.get(u, u)


def _rewrite_datetime_modifier(m: re.Match) -> str:
    """Convert datetime('now', '+/-N unit') to DuckDB interval arithmetic."""
    raw_amount = m.group(1).replace(" ", "")
    unit = _normalize_unit(m.group(2))
    amount = int(raw_amount)
    if amount >= 0:
        return f"(CURRENT_TIMESTAMP + INTERVAL '{amount}' {unit})"
    else:
        return f"(CURRENT_TIMESTAMP - INTERVAL '{-amount}' {unit})"


def _rewrite_start_of(m: re.Match) -> str:
    """Convert datetime('now', 'start of month') to DuckDB DATE_TRUNC."""
    unit = m.group(1).lower()
    return f"DATE_TRUNC('{unit}', CURRENT_TIMESTAMP)"


def _rewrite_date_modifier(m: re.Match) -> str:
    """Convert DATE('now', '+/-N unit') to DuckDB interval arithmetic on CURRENT_DATE."""
    raw_amount = m.group(1).replace(" ", "")
    unit = _normalize_unit(m.group(2))
    amount = int(raw_amount)
    if amount >= 0:
        return f"(CURRENT_DATE + INTERVAL '{amount}' {unit})"
    else:
        return f"(CURRENT_DATE - INTERVAL '{-amount}' {unit})"


def _rewrite_datetime_general_modifier(m: re.Match) -> str:
    """Convert datetime(expr, '+/-N unit') to DuckDB interval arithmetic."""
    expr = m.group(1).strip()
    raw_amount = m.group(2).replace(" ", "")
    unit = _normalize_unit(m.group(3))
    amount = int(raw_amount)
    if amount >= 0:
        return f"(TRY_CAST({expr} AS TIMESTAMP) + INTERVAL '{amount}' {unit})"
    else:
        return f"(TRY_CAST({expr} AS TIMESTAMP) - INTERVAL '{-amount}' {unit})"


def _rewrite_sql(sql: str) -> str:
    """Apply lightweight rewrites so legacy SQLite SQL runs in DuckDB."""
    # First, rewrite multi-arg datetime/DATE patterns to DuckDB interval syntax.
    updated = _DATETIME_NOW_MODIFIER_RE.sub(_rewrite_datetime_modifier, sql)
    updated = _DATETIME_START_OF_RE.sub(_rewrite_start_of, updated)
    updated = _DATE_NOW_MODIFIER_RE.sub(_rewrite_date_modifier, updated)
    updated = _DATE_NOW_RE.sub("CURRENT_DATE", updated)
    # Rewrite general datetime(expr, '+/-N unit') for non-'now' expressions.
    for _ in range(5):
        new = _DATETIME_GENERAL_MODIFIER_RE.sub(_rewrite_datetime_general_modifier, updated)
        if new == updated:
            break
        updated = new
    # Rewrite date(expr) → sqlite_date(expr) for non-'now' date function calls.
    updated = _SQLITE_DATE_FUNC_RE.sub("sqlite_date(", updated)
    # Then rewrite any remaining single-arg datetime/strftime to shim macros.
    updated = _SQLITE_DATETIME_RE.sub("sqlite_datetime(", updated)
    updated = _SQLITE_STRFTIME_RE.sub("sqlite_strftime(", updated)
    return updated


_MISSING_TABLE_RE = re.compile(r'(?:Table|Relation) with name "?(?P<table>[^"\s]+)"? does not exist', re.I)


class DuckDBDataFrameQuery:
    """
    Execute SQL statements against in-memory pandas DataFrames by delegating
    evaluation to DuckDB. This keeps the contract SQL assets unchanged while
    avoiding a live SQLite database dependency.
    """

    def __init__(self, frames: Mapping[str, pd.DataFrame], loader: SQLiteDataFrameLoader | None = None):
        self._conn = duckdb.connect(database=":memory:")
        self._loader = loader
        self._registered: set[str] = set()
        self._register_frames(frames)
        self._register_sqlite_macros()

    def _register_frames(self, frames: Mapping[str, pd.DataFrame]) -> None:
        for name, frame in frames.items():
            if frame is None:
                continue
            self._register_frame(name, frame)

    def _register_frame(self, name: str, frame: pd.DataFrame) -> None:
        if not name or name in self._registered:
            return
        self._conn.register(name, frame)
        self._registered.add(name)

    def _try_register_missing_table(self, exc: Exception) -> bool:
        if self._loader is None:
            return False
        match = _MISSING_TABLE_RE.search(str(exc))
        if not match:
            return False
        table = match.group("table")
        if not table or table in self._registered:
            return False
        try:
            frame = self._loader.frame(table)
        except Exception:
            return False
        self._register_frame(table, frame)
        return True

    def _register_sqlite_macros(self) -> None:
        """Install lightweight SQLite compatibility macros for DuckDB execution."""
        self._conn.execute(
            """
            CREATE MACRO IF NOT EXISTS sqlite_datetime(x) AS (
                CASE
                    WHEN x IS NULL THEN NULL
                    WHEN LOWER(CAST(x AS VARCHAR)) = 'now' THEN CURRENT_TIMESTAMP
                    WHEN TRY_CAST(x AS DOUBLE) IS NOT NULL THEN TO_TIMESTAMP(CAST(x AS DOUBLE))
                    ELSE TRY_CAST(x AS TIMESTAMP)
                END
            )
            """
        )
        self._conn.execute(
            """
            CREATE MACRO IF NOT EXISTS sqlite_strftime(fmt, value, modifier := NULL) AS (
                CASE
                    WHEN value IS NULL THEN NULL
                    ELSE STRFTIME(sqlite_datetime(value), fmt)
                END
            )
            """
        )
        # Alias datetime to the shim so legacy SQL keeps working.
        # NOTE: We do NOT alias strftime → sqlite_strftime because
        # sqlite_strftime internally calls STRFTIME(), and a macro alias
        # would shadow DuckDB's built-in, causing infinite recursion.
        # The _rewrite_sql() regex already converts strftime( → sqlite_strftime(.
        self._conn.execute("CREATE MACRO IF NOT EXISTS datetime(x) AS sqlite_datetime(x)")
        self._conn.execute(
            "CREATE MACRO IF NOT EXISTS sqlite_date(x) AS TRY_CAST(x AS DATE)"
        )

    def execute(self, sql: str, params: Any | None = None) -> pd.DataFrame:
        prepared_sql, ordered_params = _normalize_params(sql, params)
        rewritten_sql = _rewrite_sql(prepared_sql)
        attempts = 0
        while True:
            try:
                result = self._conn.execute(rewritten_sql, ordered_params)
                return result.fetchdf()
            except duckdb.Error as exc:  # pragma: no cover - surfaced to caller
                if attempts < 5 and self._try_register_missing_table(exc):
                    attempts += 1
                    continue
                raise RuntimeError(f"DuckDB execution failed: {exc}") from exc

    def close(self) -> None:
        self._conn.close()


def eager_load_enabled() -> bool:
    """Return True if DataFrame eager loading is enabled."""
    flag = os.getenv("NEURA_DATAFRAME_EAGER_LOAD", "false")
    return str(flag).strip().lower() in {"1", "true", "yes"}

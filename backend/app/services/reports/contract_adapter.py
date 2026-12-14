from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_PARAM_RE = re.compile(r"PARAM:([A-Za-z0-9_]+)")
_DIRECT_COLUMN_RE = re.compile(r"^\s*(?P<table>[A-Za-z_][\w]*)\s*\.\s*(?P<column>[A-Za-z_][\w]*)\s*$")


def _ensure_mapping(value: Any) -> Dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    result: Dict[str, str] = {}
    for key, expr in value.items():
        if key is None:
            continue
        key_text = str(key).strip()
        if not key_text:
            continue
        expr_text = "" if expr is None else str(expr).strip()
        if not expr_text:
            continue
        result[key_text] = expr_text
    return result


def _ensure_mapping_mixed(value: Any) -> Dict[str, Any]:
    """Like _ensure_mapping but preserves dict/object values (for declarative ops)."""
    if not isinstance(value, Mapping):
        return {}
    result: Dict[str, Any] = {}
    for key, expr in value.items():
        if key is None:
            continue
        key_text = str(key).strip()
        if not key_text:
            continue
        if expr is None:
            continue
        # Preserve dicts (declarative ops) and numeric values as-is
        if isinstance(expr, (dict, int, float)):
            result[key_text] = expr
        else:
            expr_text = str(expr).strip()
            if expr_text:
                result[key_text] = expr_text
    return result


def _ensure_sequence(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return [str(item) for item in value]
    return [str(value)]


def format_decimal_str(value: Any, max_decimals: int = 3) -> str:
    """
    Format numeric values with rounding up to max_decimals and trim trailing zeros.
    Non-numeric values are returned as-is (converted to string).
    """
    if value is None:
        return ""

    decimal_value: Optional[Decimal] = None
    if isinstance(value, Decimal):
        decimal_value = value
    else:
        text = str(value).strip()
        if not text:
            return ""
        try:
            decimal_value = Decimal(text)
        except (InvalidOperation, ValueError):
            return str(value)

    if not decimal_value.is_finite():
        logger.warning(
            "format_decimal_non_finite value=%s coerced_to=0",
            value,
            extra={"event": "format_decimal_non_finite", "original": str(value)},
        )
        return "0"

    if max_decimals <= 0:
        rounded = decimal_value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    else:
        quantizer = Decimal("1").scaleb(-max_decimals)
        rounded = decimal_value.quantize(quantizer, rounding=ROUND_HALF_UP)

    formatted = format(rounded, "f")
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    if formatted == "-0":
        formatted = "0"
    return formatted


def format_fixed_decimals(value: Any, decimals: int, max_decimals: int = 3) -> str:
    decimals = max(0, min(decimals, max_decimals))
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    if not number.is_finite():
        logger.debug(
            "format_fixed_decimals_non_finite value=%s coerced_to=0",
            value,
            extra={"event": "format_fixed_decimals_non_finite", "original": str(value)},
        )
        number = Decimal(0)
    quantizer = Decimal("1").scaleb(-decimals) if decimals else Decimal("1")
    rounded = number.quantize(quantizer, rounding=ROUND_HALF_UP)
    if rounded == 0:
        rounded = Decimal(0).quantize(quantizer, rounding=ROUND_HALF_UP) if decimals else Decimal(0)
    formatted = format(rounded, "f")
    if rounded == 0 and formatted.startswith("-"):
        formatted = formatted[1:]
    return formatted


def format_grouped_decimals(value: Any, decimals: int, max_decimals: int = 6) -> str:
    """Fixed decimals with thousands separators, e.g. 21834 -> "21,834.00"."""
    text = format_fixed_decimals(value, decimals, max_decimals=max_decimals)
    try:
        Decimal(text)
    except (InvalidOperation, ValueError):
        return text
    whole, dot, frac = text.partition(".")
    sign = "-" if whole.startswith("-") else ""
    return f"{sign}{int(whole.lstrip('-')):,}{dot}{frac}"


@dataclass(frozen=True)
class FormatterSpec:
    kind: str
    arg: Optional[str] = None

    @staticmethod
    def parse(raw: str | None) -> Optional["FormatterSpec"]:
        if not raw:
            return None
        text = raw.strip()
        if not text:
            return None
        m = re.match(r"([a-zA-Z0-9_]+)(?:\((.*)\))?$", text)
        if not m:
            return None
        kind = m.group(1).lower()
        arg = m.group(2)
        return FormatterSpec(kind=kind, arg=arg)


class ContractAdapter:
    """
    Convenience wrapper around a Step-5 contract payload.

    Exposes normalised accessors and helper methods that the discovery and
    report generation flows can rely on without duplicating parsing logic.
    """

    def __init__(self, contract: Mapping[str, Any] | None):
        self._raw = contract or {}

        tokens = self._raw.get("tokens") or {}
        self._scalar_tokens = _ensure_sequence(tokens.get("scalars"))
        self._row_tokens = _ensure_sequence(tokens.get("row_tokens"))
        self._total_tokens = _ensure_sequence(tokens.get("totals"))

        join_block = self._raw.get("join") or {}
        self._parent_table = str(join_block.get("parent_table") or "").strip()
        self._child_table = str(join_block.get("child_table") or "").strip()
        self._parent_key = join_block.get("parent_key")
        self._child_key = join_block.get("child_key")

        self._date_columns = _ensure_mapping(self._raw.get("date_columns"))

        filters = self._raw.get("filters") or {}
        self._required_filters = _ensure_mapping(filters.get("required"))
        self._optional_filters = _ensure_mapping(filters.get("optional"))

        self._pre_aggregate = self._raw.get("pre_aggregate") or {}
        self._group_aggregate = self._raw.get("group_aggregate") or {}
        self._post_aggregate = self._raw.get("post_aggregate") or {}
        self._reshape_rules = self._raw.get("reshape_rules") or []
        self._block_group_by = [str(c) for c in _ensure_sequence(self._raw.get("block_group_by")) if str(c).strip()]
        self._row_computed = _ensure_mapping_mixed(self._raw.get("row_computed"))
        self._totals_math = _ensure_mapping_mixed(self._raw.get("totals_math"))
        self._formatters_raw = _ensure_mapping(self._raw.get("formatters"))

        order_by_block = self._raw.get("order_by") or {}
        self._order_by_rows = _ensure_sequence(order_by_block.get("rows"))
        self._row_order = _ensure_sequence(self._raw.get("row_order"))

        self._totals_mapping = _ensure_mapping_mixed(self._raw.get("totals"))
        self._mapping = _ensure_mapping(self._raw.get("mapping"))
        if not self._parent_table:
            inferred_parent = self._infer_parent_table(self._mapping)
            if inferred_parent:
                self._parent_table = inferred_parent

        self._param_tokens = self._discover_param_tokens()
        self._formatter_cache: Dict[str, FormatterSpec | None] = {}

    # ------------------------------------------------------------------ #
    # Basic properties
    # ------------------------------------------------------------------ #
    @property
    def mapping(self) -> Dict[str, str]:
        return dict(self._mapping)

    @property
    def scalar_tokens(self) -> List[str]:
        return list(self._scalar_tokens)

    @property
    def row_tokens(self) -> List[str]:
        return list(self._row_tokens)

    @property
    def total_tokens(self) -> List[str]:
        return list(self._total_tokens)

    @property
    def parent_table(self) -> str:
        return self._parent_table

    @property
    def child_table(self) -> str:
        return self._child_table

    @property
    def parent_key(self) -> Any:
        return self._parent_key

    @property
    def child_key(self) -> Any:
        return self._child_key

    @property
    def date_columns(self) -> Dict[str, str]:
        return dict(self._date_columns)

    @property
    def required_filters(self) -> Dict[str, str]:
        return dict(self._required_filters)

    @property
    def optional_filters(self) -> Dict[str, str]:
        return dict(self._optional_filters)

    @property
    def reshape_rules(self) -> Sequence[Mapping[str, Any]]:
        return list(self._reshape_rules)

    @property
    def row_computed(self) -> Dict[str, str]:
        return dict(self._row_computed)

    @property
    def totals_math(self) -> Dict[str, str]:
        return dict(self._totals_math)

    @property
    def formatters(self) -> Dict[str, str]:
        return dict(self._formatters_raw)

    @property
    def order_by_rows(self) -> List[str]:
        return list(self._order_by_rows)

    @property
    def row_order(self) -> List[str]:
        return list(self._row_order)

    @property
    def totals_mapping(self) -> Dict[str, str]:
        return dict(self._totals_mapping)

    @property
    def param_tokens(self) -> List[str]:
        return sorted(self._param_tokens)

    # ------------------------------------------------------------------ #
    # Formatting helpers
    # ------------------------------------------------------------------ #
    def get_formatter_spec(self, token: str) -> Optional[FormatterSpec]:
        if token in self._formatter_cache:
            return self._formatter_cache[token]
        raw = self._formatters_raw.get(token)
        spec = FormatterSpec.parse(raw)
        self._formatter_cache[token] = spec
        return spec

    def format_value(self, token: str, value: Any) -> str:
        spec = self.get_formatter_spec(token)
        if spec is None:
            if value is None:
                return ""
            if isinstance(value, (int, float, Decimal)):
                return format_decimal_str(value)
            if isinstance(value, str):
                candidate = value.strip()
                if not candidate:
                    return ""
                lowered = candidate.lower()
                if "." in candidate or "e" in lowered:
                    return format_decimal_str(candidate)
                return value
            return str(value)
        kind = spec.kind
        if value is None:
            return ""

        if kind == "number":
            decimals = 0
            if spec.arg:
                try:
                    decimals = int(spec.arg.strip())
                except ValueError:
                    decimals = 0
            return format_fixed_decimals(value, decimals, max_decimals=3)

        if kind == "grouped":
            decimals = 0
            if spec.arg:
                try:
                    decimals = int(spec.arg.strip())
                except ValueError:
                    decimals = 0
            return format_grouped_decimals(value, decimals)

        if kind == "percent":
            decimals = 0
            if spec.arg:
                try:
                    decimals = int(spec.arg.strip())
                except ValueError:
                    decimals = 0
            try:
                text = str(value).strip()
                if text.endswith("%"):
                    text = text[:-1].strip()
                number = Decimal(text)
            except (InvalidOperation, ValueError, TypeError):
                return str(value)
            if not number.is_finite():
                number = Decimal(0)
            if abs(number) <= 1:
                number *= Decimal(100)
            formatted = format_fixed_decimals(number, decimals, max_decimals=3)
            return f"{formatted}%"

        if kind == "date":
            fmt = (spec.arg or "YYYY-MM-DD").strip()
            return self._format_date_like(value, fmt)

        return str(value)

    @staticmethod
    def _format_date_like(value: Any, fmt: str) -> str:
        from datetime import datetime

        if value is None:
            return ""
        text = str(value).strip()
        if not text:
            return ""
        dt: Optional[datetime] = None
        for pattern in (
            "%Y-%m-%d",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%d/%m/%Y",
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%dT%H:%M",
            "%m/%d/%Y",
            "%d-%m-%Y %H:%M:%S",
            "%d-%m-%Y",
        ):
            try:
                dt = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        if dt is None:
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return text

        fmt_map = {
            # Date only
            "DD/MM/YYYY": "%d/%m/%Y",
            "YYYY-MM-DD": "%Y-%m-%d",
            "DD-MM-YYYY": "%d-%m-%Y",
            "MM/DD/YYYY": "%m/%d/%Y",
            # Date + time
            "YYYY-MM-DD HH:MM:SS": "%Y-%m-%d %H:%M:%S",
            "YYYY-MM-DD HH:MM": "%Y-%m-%d %H:%M",
            "DD/MM/YYYY HH:MM:SS": "%d/%m/%Y %H:%M:%S",
            "DD/MM/YYYY HH:MM": "%d/%m/%Y %H:%M",
            "MM/DD/YYYY HH:MM:SS": "%m/%d/%Y %H:%M:%S",
            "DD-MM-YYYY HH:MM:SS": "%d-%m-%Y %H:%M:%S",
            "DD-MM-YYYY HH:MM": "%d-%m-%Y %H:%M",
            # ISO 8601
            "ISO": "%Y-%m-%dT%H:%M:%S",
            "ISO8601": "%Y-%m-%dT%H:%M:%S",
        }
        fallback = "%Y-%m-%d %H:%M:%S" if "HH" in fmt.upper() else "%Y-%m-%d"
        pattern = fmt_map.get(fmt.upper(), fallback)
        return dt.strftime(pattern)

    @staticmethod
    def _infer_parent_table(mapping: Mapping[str, str]) -> Optional[str]:
        for expr in mapping.values():
            if not isinstance(expr, str):
                continue
            match = _DIRECT_COLUMN_RE.match(expr.strip())
            if not match:
                continue
            table_name = match.group("table").strip(' "`[]')
            if table_name and not table_name.lower().startswith("params"):
                return table_name
        return None

    # ------------------------------------------------------------------ #
    # DataFrame resolve methods
    # ------------------------------------------------------------------ #

    def _resolve_mapping_column(self, token: str) -> Optional[Tuple[str, str]]:
        """Return (table, column) from a token's mapping, or None if not a direct ref.

        Mappings like ``params.report_date`` are treated as parameter
        references (not real table.column lookups) and return ``None``.
        """
        expr = self._mapping.get(token, "")
        m = _DIRECT_COLUMN_RE.match(expr)
        if m:
            table = m.group("table")
            # params.xxx is a parameter reference, not a table.column
            if table.lower() == "params":
                return None
            return table, m.group("column")
        return None

    def _apply_date_filter_df(self, df, table: str, start_date: str | None, end_date: str | None):
        """Apply date range filter to a DataFrame using contract date_columns."""
        import pandas as pd
        from .discovery_excel import _coerce_datetime_series, _parse_date_like, _snap_end_of_day

        date_col = self._date_columns.get(table.lower()) or self._date_columns.get(table)
        if not date_col or date_col not in df.columns:
            return df
        if not start_date and not end_date:
            return df
        start_dt = _parse_date_like(start_date) if start_date else None
        end_dt = _parse_date_like(end_date) if end_date else None
        if start_dt is None and end_dt is None:
            return df
        if end_dt is not None:
            end_dt = _snap_end_of_day(end_dt, end_date)

        dt_series = _coerce_datetime_series(df[date_col])
        mask = pd.Series(True, index=df.index)
        if start_dt:
            mask = mask & (dt_series >= start_dt)
        if end_dt:
            mask = mask & (dt_series <= end_dt)
        return df.loc[mask.fillna(False)]

    @staticmethod
    def _normalize_numeric_str(s: str) -> str:
        """Normalize numeric strings: '1.0' → '1', '2.00' → '2', 'abc' → 'abc'."""
        try:
            f = float(s)
            if f == int(f):
                return str(int(f))
            return str(f)
        except (ValueError, TypeError):
            return s

    def _apply_value_filters_df(self, df, value_filters: Dict[str, list], column: str | None = None):
        """Apply equality filters from contract optional_filters (or on ``column`` when given)."""
        import pandas as pd

        if not value_filters:
            return df
        mask = pd.Series(True, index=df.index)
        for filter_key, filter_values in value_filters.items():
            col_expr = self._optional_filters.get(filter_key, "")
            m = _DIRECT_COLUMN_RE.match(col_expr)
            col_name = column or (m.group("column") if m else filter_key)
            if col_name not in df.columns:
                continue
            normalized = [str(v).strip() for v in filter_values if str(v or "").strip()]
            if not normalized:
                continue
            # Normalize both sides for numeric comparison (e.g. "1" matches "1.0")
            # and ignore letter case ("fluto_28p" matches "FLUTO_28P").
            norm_set = {v.casefold() for v in normalized} | {self._normalize_numeric_str(v) for v in normalized}
            series = df[col_name].astype(str).str.strip().str.casefold()
            norm_series = series.map(self._normalize_numeric_str)
            mask = mask & (series.isin(norm_set) | norm_series.isin(norm_set))
        return df.loc[mask.fillna(False)]

    def _apply_pre_aggregate_df(self, df):
        """Collapse time-series into one row per batch (first_per_run strategy).

        Reads ``pre_aggregate`` from the contract:
          batch_column   – column that identifies the batch (e.g. OIL_BACTH_COUNT)
          timestamp_column – used for ordering within each batch
          strategy       – currently only "first_per_run"
          skip_value     – batch_column value to exclude (e.g. 0)
        """
        import pandas as pd

        pa = self._pre_aggregate
        batch_col = pa.get("batch_column", "")
        ts_col = pa.get("timestamp_column", "")
        strategy = pa.get("strategy", "")
        skip_value = pa.get("skip_value")

        if not batch_col or batch_col not in df.columns:
            return df
        if df.empty:
            return df

        if strategy == "first_per_run":
            # A "run" is a stretch of consecutive rows with the same batch
            # value. Counters such as Coastal's BATCH_COUNT reset to 0 and count
            # 1, 2, 3 ... again several times a day, so the same value can mark
            # different batches; runs must be found in time order, before the
            # skip_value rows (the resets) are removed.
            df = df.copy()
            if ts_col and ts_col in df.columns:
                df = df.sort_values(ts_col, ascending=True, kind="stable")
            # "1.0" and "1" are the same batch value (counters are often stored as REAL)
            key = df[batch_col].ffill().astype(str).str.strip().map(self._normalize_numeric_str)
            df["__run__"] = (key != key.shift()).cumsum()
            if ts_col and ts_col in df.columns:
                # The counter steps up when a batch finishes, so a run's first row
                # is that batch's finish and the previous run's first row is
                # when it started. After a reset (previous value is not one
                # less) the start is unknown and stays empty.
                runs = df.groupby("__run__", sort=True).agg(__key__=(batch_col, "first"), __first__=(ts_col, "first"))
                num = pd.to_numeric(runs["__key__"], errors="coerce")
                # a real step: previous value one less and itself a batch (not the
                # reset value 0, whose first row is the reset, not a batch finish)
                stepped = ((num - num.shift()) == 1) & (num.shift() >= 1)
                if "__lookback__" in df.columns:
                    # the run holding the reading from before the window did not
                    # finish in it, so its first row is not a finish time
                    lb = df.groupby("__run__", sort=True)["__lookback__"].any()
                    stepped = stepped & ~lb.shift(fill_value=False)
                runs["__prev__"] = runs["__first__"].shift().where(stepped)
                # "" (not NaN) when unknown, so the batch header keeps the field
                # and shows an empty start instead of falling back to old rules
                df["prev_timestamp_utc"] = df["__run__"].map(runs["__prev__"]).astype(object).where(
                    lambda s: s.notna(), "")
            if "__lookback__" in df.columns:
                # drop the batch that was already running when the window began
                early = df.loc[df["__lookback__"].astype(bool), "__run__"].unique()
                keep = ~df["__run__"].isin(early)
                df, key = df.loc[keep], key.loc[keep]
            if skip_value is not None:
                df = df.loc[key != self._normalize_numeric_str(str(skip_value).strip())]
                if df.empty:
                    return df.drop(columns="__run__")
            if ts_col and ts_col in df.columns:
                # Last timestamp of each run = batch end time
                df["end_timestamp_utc"] = df.groupby("__run__", sort=False)[ts_col].transform("last")
            df = df.drop_duplicates(subset=["__run__"], keep="first").drop(columns="__run__")
            # Running number over every batch in the chosen dates (the PLC's own
            # number restarts at each reset). Set before any batch-number filter,
            # so a filtered report still shows each batch's place in the day.
            df["batch_seq"] = range(1, len(df) + 1)
            df["batch_total"] = len(df)
        elif skip_value is not None:
            # Filter out rows matching skip_value
            mask = df[batch_col].astype(str).str.strip() != str(skip_value).strip()
            df = df.loc[mask]

        logger.info("pre_aggregate applied: %s → %d rows", strategy, len(df))
        return df

    def _apply_group_aggregate_df(self, df, override_config=None):
        """Aggregate across all batches (e.g. sum) to collapse N batch rows → 1 row.

        Reads ``group_aggregate`` from the contract (or override_config):
          strategy – "sum" (only supported strategy currently)
          columns  – list of columns to aggregate
        Non-aggregated columns keep first row values.
        """
        import pandas as pd

        ga = override_config if override_config is not None else self._group_aggregate
        strategy = ga.get("strategy", "")
        agg_columns = ga.get("columns", [])

        if not strategy or df.empty:
            return df

        if strategy != "group_by" and not agg_columns:
            return df

        if strategy == "sum":
            # Resolve actual column names in the DataFrame
            agg_map = {}
            for col in agg_columns:
                actual = self._resolve_df_col(df, col)
                if actual:
                    agg_map[actual] = "sum"

            if not agg_map:
                return df

            # Coerce aggregation columns to numeric
            for col in agg_map:
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)

            # Build aggregation dict: sum for specified cols, first for everything else
            full_agg = {}
            for col in df.columns:
                if col in agg_map:
                    full_agg[col] = "sum"
                else:
                    full_agg[col] = "first"

            result = df.groupby(lambda _: 0, sort=False).agg(full_agg)
            result = result.reset_index(drop=True)
            logger.info("group_aggregate applied: %s → %d rows (from %d)", strategy, len(result), len(df))
            return result

        if strategy == "group_by":
            # Group by specified column(s), aggregate others, add count column.
            # Contract: group_columns (list), aggregations (dict col→func), count_as (str)
            group_columns = ga.get("group_columns", [])
            aggregations = ga.get("aggregations", {})
            count_as = ga.get("count_as", "__count__")

            if not group_columns:
                logger.warning("group_by strategy missing group_columns, skipping")
                return df

            # Resolve actual column names
            resolved_groups = []
            for gc in group_columns:
                actual = self._resolve_df_col(df, gc)
                if actual:
                    resolved_groups.append(actual)
                elif gc in df.columns:
                    resolved_groups.append(gc)

            if not resolved_groups:
                logger.warning("group_by: none of %s found in DataFrame", group_columns)
                return df

            # Build aggregation map
            agg_map = {}
            for col, func in aggregations.items():
                actual = self._resolve_df_col(df, col) or col
                if actual in df.columns:
                    if func == "min":
                        df[actual] = pd.to_numeric(df[actual], errors="coerce")
                    agg_map[actual] = func

            # Default: first for all non-group columns not in aggregations
            full_agg = {}
            for col in df.columns:
                if col in resolved_groups:
                    continue
                if col in agg_map:
                    full_agg[col] = agg_map[col]
                else:
                    full_agg[col] = "first"

            result = df.groupby(resolved_groups, sort=True).agg(full_agg)

            # Add count column
            counts = df.groupby(resolved_groups, sort=True).size()
            result[count_as] = counts.values

            result = result.reset_index()
            logger.info("group_aggregate applied: %s → %d rows (from %d)", strategy, len(result), len(df))
            return result

        logger.warning("group_aggregate strategy %r not supported, skipping", strategy)
        return df

    @staticmethod
    def _resolve_df_col(df, col: str) -> str | None:
        """Resolve a column name against a DataFrame, stripping table prefix
        and falling back to case-insensitive match if needed.

        Returns the actual DataFrame column name, or None if not found.
        """
        # Exact match first
        if col in df.columns:
            return col
        # Strip table prefix (e.g. "neuract__ANALYSER_TABLE.timestamp_utc" → "timestamp_utc")
        if "." in col:
            col = col.rsplit(".", 1)[1]
            if col in df.columns:
                return col
        # Case-insensitive fallback
        col_lower = col.lower()
        for actual in df.columns:
            if isinstance(actual, str) and actual.lower() == col_lower:
                return actual
        return None

    @staticmethod
    def _coerce_numeric(val):
        """Coerce a value or Series to numeric for arithmetic ops."""
        import pandas as pd
        if isinstance(val, pd.Series):
            return pd.to_numeric(val, errors="coerce").fillna(0)
        if isinstance(val, str):
            try:
                return float(val)
            except (ValueError, TypeError):
                return 0
        return val

    def _apply_declarative_op(self, df, op_spec) -> Any:
        """Interpret a declarative operation spec and return computed result.

        Supports both new-style dict ops and legacy SQL expression strings.
        """
        import pandas as pd

        if isinstance(op_spec, str):
            return self._interpret_legacy_computed(df, op_spec)

        if not isinstance(op_spec, dict):
            return None

        op = op_spec.get("op", "").lower()
        if op == "subtract":
            left = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("left", 0)))
            right = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("right", 0)))
            if left is None or right is None:
                return None
            return left - right
        elif op == "add":
            left = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("left", 0)))
            right = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("right", 0)))
            if left is None or right is None:
                return None
            return left + right
        elif op == "multiply":
            left = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("left", 0)))
            right = self._coerce_numeric(self._resolve_agg_or_col(df, op_spec.get("right", 0)))
            if left is None or right is None:
                return None
            return left * right
        elif op == "divide":
            num_spec = op_spec.get("numerator", op_spec.get("left", ""))
            den_spec = op_spec.get("denominator", op_spec.get("right", ""))
            num = self._coerce_numeric(self._resolve_agg_or_col(df, num_spec))
            den = self._coerce_numeric(self._resolve_agg_or_col(df, den_spec))
            if isinstance(den, (int, float)) and den == 0:
                return None
            if isinstance(num, pd.Series) and isinstance(den, pd.Series):
                return num / den.replace(0, float("nan"))
            return num / den if den else None
        elif op == "sum":
            col = op_spec.get("column", "")
            resolved = self._resolve_df_col(df, col)
            if resolved:
                return df[resolved].sum()
            return 0
        elif op == "mean":
            col = op_spec.get("column", "")
            resolved = self._resolve_df_col(df, col)
            if resolved:
                return df[resolved].mean()
            return 0
        elif op == "add_many":
            # Sum multiple columns row-wise: columns: ["col1", "col2", ...]
            cols = op_spec.get("columns", [])
            total = None
            for c in cols:
                rc = self._resolve_df_col(df, c)
                if rc:
                    series = pd.to_numeric(df[rc], errors="coerce").fillna(0)
                    total = series if total is None else total + series
            return total if total is not None else 0
        elif op == "count":
            col = op_spec.get("column", "")
            resolved = self._resolve_df_col(df, col)
            if resolved:
                return df[resolved].count()
            return len(df)
        elif op == "concat":
            cols = op_spec.get("columns", [])
            sep = op_spec.get("separator", " ")
            parts = []
            for c in cols:
                rc = self._resolve_df_col(df, c)
                if rc:
                    parts.append(df[rc].astype(str))
            if parts:
                result = parts[0]
                for p in parts[1:]:
                    result = result + sep + p
                return result
            return ""
        elif op == "format_date":
            col = op_spec.get("column", "")
            fmt = op_spec.get("format", "%Y-%m-%d")
            resolved = self._resolve_df_col(df, col)
            if resolved:
                from .discovery_excel import _coerce_datetime_series
                dt_s = _coerce_datetime_series(df[resolved])
                return dt_s.dt.strftime(fmt).fillna("")
            return ""
        elif op == "format_number":
            col = op_spec.get("column", "")
            decimals = op_spec.get("decimals", 2)
            resolved = self._resolve_df_col(df, col)
            if resolved:
                return df[resolved].round(decimals)
            return 0
        elif op == "format_hms":
            col = op_spec.get("column", "")
            resolved = self._resolve_df_col(df, col)
            if resolved:
                total_sec = int(pd.to_numeric(df[resolved], errors="coerce").sum())
            else:
                total_sec = 0
            h, rem = divmod(abs(total_sec), 3600)
            m, s = divmod(rem, 60)
            sign = "-" if total_sec < 0 else ""
            return f"{sign}{h}:{m:02d}:{s:02d}"
        else:
            logger.warning("unknown_declarative_op", extra={"op": op})
            return None

    def _resolve_agg_or_col(self, df, spec) -> Any:
        """Resolve a spec that can be a column name string, nested op dict, or numeric literal."""
        if isinstance(spec, (int, float)):
            return spec
        if isinstance(spec, str):
            resolved = self._resolve_df_col(df, spec)
            if resolved:
                return df[resolved]
            return 0
        if isinstance(spec, dict):
            return self._apply_declarative_op(df, spec)
        return 0

    def _interpret_legacy_computed(self, df, expr: str) -> Any:
        """Regex-based fallback for old SQL expressions like SUM(col1) - SUM(col2)."""
        import pandas as pd

        # Try simple column reference: table.column
        m = _DIRECT_COLUMN_RE.match(expr.strip())
        if m:
            col = m.group("column")
            if col in df.columns:
                return df[col]
            return None

        # Try SUM(column)
        sum_match = re.match(r"^\s*SUM\s*\(\s*(?:\w+\.)?(\w+)\s*\)\s*$", expr, re.IGNORECASE)
        if sum_match:
            col = sum_match.group(1)
            if col in df.columns:
                return df[col].sum()
            return 0

        # Try SUM(a) - SUM(b)
        diff_match = re.match(
            r"^\s*SUM\s*\(\s*(?:\w+\.)?(\w+)\s*\)\s*-\s*SUM\s*\(\s*(?:\w+\.)?(\w+)\s*\)\s*$",
            expr, re.IGNORECASE,
        )
        if diff_match:
            col_a, col_b = diff_match.group(1), diff_match.group(2)
            a = df[col_a].sum() if col_a in df.columns else 0
            b = df[col_b].sum() if col_b in df.columns else 0
            return a - b

        # Try SUM(a) / NULLIF(SUM(b), 0) or similar ratio
        ratio_match = re.match(
            r"^\s*SUM\s*\(\s*(?:\w+\.)?(\w+)\s*\)\s*/\s*(?:NULLIF\s*\()?\s*SUM\s*\(\s*(?:\w+\.)?(\w+)\s*\)\s*(?:,\s*0\s*\))?\s*$",
            expr, re.IGNORECASE,
        )
        if ratio_match:
            col_a, col_b = ratio_match.group(1), ratio_match.group(2)
            a = df[col_a].sum() if col_a in df.columns else 0
            b = df[col_b].sum() if col_b in df.columns else 0
            return a / b if b else None

        logger.warning("uninterpretable_legacy_computed", extra={"expr": expr})
        return None

    def _auto_granularity(self, start_date, end_date):
        """Choose bucket granularity from the selected range:
          same calendar day        -> ("time",  "TIME")   hourly rows
          same month, diff days     -> ("date",  "DATE")   daily rows
          spans more than one month -> ("month", "MONTH")  monthly rows
        Falls back to date when the range can't be parsed.
        """
        from .discovery_excel import _parse_date_like
        s = _parse_date_like(start_date) if start_date else None
        e = _parse_date_like(end_date) if end_date else None
        if s is None or e is None:
            return "date", "DATE", "DATEWISE"
        if s.date() == e.date():
            return "time", "TIME", "HOURWISE"
        if (s.year, s.month) == (e.year, e.month):
            return "date", "DATE", "DATEWISE"
        return "month", "MONTH", "MONTHWISE"

    def resolve_header_data(
        self,
        loader,
        params: Dict[str, Any],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> Dict[str, Any]:
        """Fetch scalar/header values via DataFrame access. Returns {token: value}."""
        result: Dict[str, Any] = {}
        header_tokens = _ensure_sequence(self._raw.get("header_tokens")) or self._scalar_tokens

        for token in header_tokens:
            mapping_expr = self._mapping.get(token, "")
            # Dynamic labels for auto-granularity reports.
            #   PERIOD_LABEL -> column header (TIME / DATE / MONTH)
            #   PERIOD_WORD  -> subtitle word (HOURWISE / DATEWISE / MONTHWISE)
            _mx = mapping_expr.strip().upper()
            if _mx == "PERIOD_LABEL":
                result[token] = self._auto_granularity(start_date, end_date)[1]
                continue
            if _mx == "PERIOD_WORD":
                result[token] = self._auto_granularity(start_date, end_date)[2]
                continue
            # Check if it's a PARAM (PARAM:xxx format)
            pm = _PARAM_RE.match(mapping_expr)
            if pm:
                param_name = pm.group(1)
                result[token] = params.get(param_name, "")
                continue

            # Check params.xxx dot-notation format
            dot_m = _DIRECT_COLUMN_RE.match(mapping_expr)
            if dot_m and dot_m.group("table").lower() == "params":
                param_name = dot_m.group("column")
                result[token] = params.get(param_name, "")
                continue

            ref = self._resolve_mapping_column(token)
            if not ref:
                result[token] = ""
                continue

            table, column = ref
            try:
                df = loader.frame(table)
            except Exception:
                result[token] = ""
                continue

            df = self._apply_date_filter_df(df, table, start_date, end_date)
            if df.empty:
                result[token] = ""
                continue
            # Exact match first, then case-insensitive fallback
            if column not in df.columns:
                col_lower = column.lower()
                matched = next(
                    (c for c in df.columns if isinstance(c, str) and c.lower() == col_lower),
                    None,
                )
                if matched:
                    column = matched
                else:
                    result[token] = ""
                    continue

            # Take first non-null value
            non_null = df[column].dropna()
            result[token] = str(non_null.iloc[0]) if not non_null.empty else ""

        return result

    def _row_source_table(self, row_tokens=None):
        """Table the row tokens read from: the first row token's mapping, else parent_table.
        Row tokens often live in the child (detail) table, not the parent (header) table."""
        row_tokens = row_tokens or _ensure_sequence(self._raw.get("row_tokens")) or self._row_tokens
        for tok in row_tokens or []:
            ref = self._resolve_mapping_column(tok)
            if ref:
                return ref[0]
        return self._parent_table

    def _load_source_frame(self, loader, source_table, start_date, end_date):
        """Rows of ``source_table`` in the window, date-filtered and without repeated
        records. Returns (df, date_col); df is None when the table cannot be read."""
        import pandas as pd

        # Pre-filter at SQL level when date column is known to avoid loading
        # millions of rows into memory (e.g. 2.7M temperature rows).
        date_col = self._date_columns.get(source_table.lower()) or self._date_columns.get(source_table)
        try:
            if date_col and (start_date or end_date) and hasattr(loader, 'frame_date_filtered'):
                df = loader.frame_date_filtered(source_table, date_col, start_date, end_date).copy()
                logger.info("resolve_row_data: loaded %d rows from %s (SQL date-filtered)", len(df), source_table)
            else:
                df = loader.frame(source_table).copy()
                logger.info("resolve_row_data: loaded %d rows from %s (full)", len(df), source_table)
        except Exception:
            logger.exception("resolve_row_data: failed to load table %r", source_table)
            return None, date_col

        # Apply DataFrame-level date filter as safety net (handles timezone stripping, snap, etc.)
        df = self._apply_date_filter_df(df, source_table, start_date, end_date)
        logger.info("resolve_row_data: %d rows after date filter (start=%s end=%s)", len(df), start_date, end_date)

        # Time-stamped records that repeat in every column except the row id are
        # the same record logged twice (Coastal's recipe log saved some batches
        # twice under a new id); keep one so batches and weights are not doubled.
        if date_col and date_col in df.columns and not df.empty:
            _same = [c for c in df.columns if str(c).lower() not in ("__rowid__", "rowid", "id")]
            _before = len(df)
            df = df.drop_duplicates(subset=_same, keep="first")
            if len(df) != _before:
                logger.info("resolve_row_data: dropped %d repeated records from %s", _before - len(df), source_table)
        return df, date_col

    def _collapse_counter_batches(self, loader, df, source_table, date_col, start_date):
        """One row per batch (pre_aggregate), with the batch already running at the
        window start left out."""
        import pandas as pd

        # Counter batches: add the reading just before the window, so a batch
        # that was already running at the start (e.g. finished 23:47, report
        # from 00:00) is not taken for a new one. It is dropped again below.
        if (self._pre_aggregate or {}).get("strategy") == "first_per_run" and start_date and date_col \
                and hasattr(loader, "row_before") and not df.empty:
            try:
                before = loader.row_before(source_table, date_col, start_date)
            except Exception:
                before = None
            if before is not None and not before.empty:
                before = before.reindex(columns=df.columns)
                before["__lookback__"] = True
                df = pd.concat([before, df.assign(__lookback__=False)], ignore_index=True)

        # Apply pre_aggregate (collapse time-series into one row per batch)
        if self._pre_aggregate:
            df = self._apply_pre_aggregate_df(df)
        if "__lookback__" in df.columns:
            df = df.drop(columns="__lookback__")
        return df

    def _batch_filter_column(self):
        """Column a batch-number filter matches: the running number 1, 2 ... over the
        chosen dates when pre_aggregate.filter_by is "sequence", else the PLC's own number."""
        if str((self._pre_aggregate or {}).get("filter_by") or "").lower() == "sequence":
            return "batch_seq"
        return None

    def counter_batch_list(self, loader, start_date=None, end_date=None):
        """Every counter batch a report over these dates shows, in order, as
        [(running number, finish time)]; None when the contract has no counter batches."""
        pa = self._pre_aggregate or {}
        if pa.get("strategy") != "first_per_run":
            return None
        source_table = self._row_source_table()
        if not source_table:
            return []
        df, date_col = self._load_source_frame(loader, source_table, start_date, end_date)
        if df is None or df.empty:
            return []
        df = self._collapse_counter_batches(loader, df, source_table, date_col, start_date)
        if df.empty or "batch_seq" not in df.columns:
            return []
        ts = pa.get("timestamp_column") or date_col
        finished = df[ts].astype(str).tolist() if ts in df.columns else [""] * len(df)
        return [(int(n), f) for n, f in zip(df["batch_seq"], finished)]

    def resolve_row_data(
        self,
        loader,
        params: Dict[str, Any],
        start_date: str | None = None,
        end_date: str | None = None,
        value_filters: Dict[str, list] | None = None,
        scheduled: bool = False,
    ):
        """Fetch row data via DataFrame filtering and return a DataFrame."""
        import pandas as pd

        # Remember the ORIGINAL selected range so auto() buckets can pick
        # granularity (same-day/same-month/multi-month) before any shift.
        self._resolve_start_date = start_date
        self._resolve_end_date = end_date

        # day_start_hour: align a WHOLE-DATE selection to shift-day boundaries.
        # e.g. with day_start_hour=6, selecting 13→14 filters 13 06:00 → 15 06:00
        # (so rows are the shift-days 13 & 14). Times, if given, are left as-is.
        _dsh = 0
        for _r in (self._reshape_rules or []):
            _v = int(_r.get("day_start_hour", 0) or 0)
            if _v:
                _dsh = _v
                break
        if _dsh:
            import datetime as _dtmod
            from .discovery_excel import _parse_date_like

            def _has_time(s):
                return bool(re.search(r"[T ]\d{1,2}:\d{2}", str(s or "")))

            if start_date and not _has_time(start_date):
                _s = _parse_date_like(start_date)
                if _s is not None:
                    start_date = (_s + _dtmod.timedelta(hours=_dsh)).strftime("%Y-%m-%d %H:%M:%S")
            if end_date and not _has_time(end_date):
                _e = _parse_date_like(end_date)
                if _e is not None:
                    end_date = (_e + _dtmod.timedelta(days=1, hours=_dsh, seconds=-1)).strftime("%Y-%m-%d %H:%M:%S")

        row_tokens = _ensure_sequence(self._raw.get("row_tokens")) or self._row_tokens
        if not row_tokens:
            return pd.DataFrame()

        source_table = self._row_source_table(row_tokens)
        if not source_table:
            return pd.DataFrame()
        df, date_col = self._load_source_frame(loader, source_table, start_date, end_date)
        if df is None:
            return pd.DataFrame()

        # Apply value filters. A filter whose column does not exist yet (e.g.
        # machine_name, which WINDOW_DIFF creates from RUNHOURS columns) is kept
        # and applied after the reshape instead of being silently dropped.
        late_value_filters: Dict[str, list] = {}
        batch_value_filters: Dict[str, list] = {}
        _batch_col = (self._pre_aggregate or {}).get("batch_column", "")
        if value_filters:
            for _fk, _fv in value_filters.items():
                _m = _DIRECT_COLUMN_RE.match(self._optional_filters.get(_fk, "") or "")
                _col = _m.group("column") if _m else _fk
                if _col not in df.columns:
                    late_value_filters[_fk] = _fv
                elif _batch_col and _col == _batch_col:
                    # A filter on the batch counter must wait until batches are
                    # split: filtering first leaves e.g. three separate "batch 5"
                    # runs next to each other, which would merge into one.
                    batch_value_filters[_fk] = _fv
            df = self._apply_value_filters_df(
                df, {k: v for k, v in value_filters.items() if k not in batch_value_filters}
            )

        df = self._collapse_counter_batches(loader, df, source_table, date_col, start_date)
        if batch_value_filters:
            df = self._apply_value_filters_df(df, batch_value_filters, column=self._batch_filter_column())

        # Apply group_aggregate (sum across batches → single row)
        if self._group_aggregate:
            df = self._apply_group_aggregate_df(df)

        # Apply reshape rules if present
        # Store db_path for auto-discover in HOURLY_PIVOT
        self._db_path = getattr(loader, 'db_path', None)

        melt_alias_set: set[str] = set()
        if self._reshape_rules:
            self._report_window = (start_date, end_date)
            df = self._apply_reshape_df(df, loader, source_table, scheduled=scheduled)
            logger.info("resolve_row_data: %d rows after reshape", len(df))
            # Build set of reshape alias column names for fallback resolution
            for rule in self._reshape_rules:
                for col_spec in rule.get("columns", []):
                    alias = col_spec.get("as", "")
                    if alias:
                        melt_alias_set.add(alias)
                # WINDOW_DIFF produces output_columns directly
                for out_col in rule.get("output_columns", []):
                    if out_col:
                        melt_alias_set.add(out_col)

        if late_value_filters:
            df = self._apply_value_filters_df(df, late_value_filters)

        # Apply post_aggregate (runs AFTER reshape, e.g. group melted rows by material)
        if self._post_aggregate:
            df = self._apply_group_aggregate_df(df, self._post_aggregate)

        if df.empty:
            return df

        # Build result with mapped columns.
        # Add computed columns back to df so subsequent computations can reference them.
        result_cols: Dict[str, Any] = {}
        for tok in row_tokens:
            resolved = False
            short = tok.removeprefix("row_") if tok.startswith("row_") else tok

            # 1. Try row_computed first (format_date, concat, etc. take priority)
            if tok in self._row_computed:
                computed = self._apply_declarative_op(df, self._row_computed[tok])
                if computed is not None:
                    result_cols[tok] = computed
                    resolved = True
                    # Feed computed column back to df under both token name and
                    # short name so subsequent ops can reference it
                    try:
                        df[tok] = computed
                        if short != tok:
                            df[short] = computed
                    except Exception:
                        pass

            # 1b. INDEX mapping → 1-based serial number
            if not resolved and self._mapping.get(tok) == "INDEX":
                result_cols[tok] = list(range(1, len(df) + 1))
                resolved = True

            # 1c. Direct column match (MELT alias IS the token name)
            if not resolved and tok in df.columns:
                result_cols[tok] = df[tok].values
                resolved = True

            # 2. Try direct mapping resolution (table.column)
            if not resolved:
                ref = self._resolve_mapping_column(tok)
                if ref:
                    _, col = ref
                    if col in df.columns:
                        result_cols[tok] = df[col].values
                        resolved = True
                    elif melt_alias_set and (short in df.columns or tok in df.columns):
                        # After MELT, columns are named by alias (full or stripped)
                        col_to_use = short if short in df.columns else tok
                        result_cols[tok] = df[col_to_use].values
                        resolved = True
                    else:
                        # Case-insensitive column fallback
                        col_lower = col.lower()
                        for actual_col in df.columns:
                            if isinstance(actual_col, str) and actual_col.lower() == col_lower:
                                result_cols[tok] = df[actual_col].values
                                resolved = True
                                break

            # 3. Try MELT alias match by stripped name or full token name
            if not resolved and melt_alias_set and (short in df.columns or tok in df.columns):
                col_to_use = short if short in df.columns else tok
                result_cols[tok] = df[col_to_use].values
                resolved = True

            # 4. Fallback
            if not resolved:
                mapping_expr = self._mapping.get(tok, "")
                logger.warning("row_token_unresolved", extra={
                    "event": "row_token_unresolved",
                    "token": tok,
                    "mapping_expr": mapping_expr,
                    "available_columns": list(df.columns)[:20],
                })
                result_cols[tok] = ""

        try:
            result_df = pd.DataFrame(result_cols)
        except ValueError:
            # All scalar values (e.g. every token unresolved → "") — wrap in list
            result_df = pd.DataFrame({k: [v] for k, v in result_cols.items()})

        # Carry forward __batch_idx__ and metadata columns for BLOCK_REPEAT grouping
        if "__batch_idx__" in df.columns:
            result_df["__batch_idx__"] = df["__batch_idx__"].values
            # Carry forward __cf_* columns (batch-level data like date labels)
            for col in df.columns:
                if col.startswith("__cf_") and col not in result_df.columns:
                    result_df[col] = df[col].values
            if melt_alias_set:
                # Collect the set of all melted source columns
                _all_melted_src: set[str] = set()
                for rule in self._reshape_rules:
                    for cs in rule.get("columns", []):
                        for f in cs.get("from", []):
                            if f != "INDEX" and "." in f:
                                _all_melted_src.add(f.split(".", 1)[1])
                for col in df.columns:
                    if col.startswith("__") or col in _all_melted_src:
                        continue
                    if col not in result_df.columns and col not in melt_alias_set:
                        result_df[f"__cf_{col}"] = df[col].values

        # block_group_by: one repeated block per distinct value of these source
        # columns (e.g. one table per machine section). The columns travel as
        # __cf_* batch-level data; the block index is set after ordering below.
        block_cols = [c for c in self._block_group_by if c in df.columns]
        if block_cols and "__batch_idx__" not in df.columns and not df.empty:
            for col in df.columns:
                if f"__cf_{col}" not in result_df.columns and col not in result_df.columns:
                    result_df[f"__cf_{col}"] = df[col].values

        # Apply ordering
        order_cols = self._row_order or self._order_by_rows
        if order_cols:
            sort_by: list[str] = []
            ascending: list[bool] = []
            for clause in order_cols:
                parts = clause.strip().split()
                col_name = parts[0] if parts else ""
                if col_name not in result_df.columns and f"__cf_{col_name}" in result_df.columns:
                    col_name = f"__cf_{col_name}"
                if col_name in result_df.columns:
                    sort_by.append(col_name)
                    ascending.append(not (len(parts) > 1 and parts[1].upper() == "DESC"))
            if sort_by:
                result_df = result_df.sort_values(sort_by, ascending=ascending, ignore_index=True)

        if block_cols and "__batch_idx__" not in df.columns and not result_df.empty:
            key_cols = [c if c in result_df.columns else f"__cf_{c}" for c in block_cols]
            keys = list(zip(*(result_df[c].tolist() for c in key_cols)))
            result_df["__batch_idx__"] = pd.factorize(pd.Series(keys, dtype=object))[0]

        # Optional, per template: show a label instead of special readings.
        # Keys are an exact value ("6553.5") or a limit (">=1000", "<=-50");
        # e.g. Coastal's PT100 inputs read 6300-6553 when a sensor is broken:
        # "value_labels": {">=1000": "Sensor fault"}. Only row values change.
        labels = self._raw.get("value_labels") or {}
        if isinstance(labels, Mapping) and labels and not result_df.empty:
            rules = []
            for key, label in labels.items():
                text = str(key).strip()
                op = text[:2] if text[:2] in (">=", "<=") else "=="
                try:
                    rules.append((op, float(text[2:] if op != "==" else text), label))
                except (TypeError, ValueError):
                    continue
            for tok in [c for c in result_df.columns if not str(c).startswith("__cf_")]:
                nums = pd.to_numeric(result_df[tok], errors="coerce")
                if nums.isna().all():
                    continue
                for op, value, label in rules:
                    hit = nums >= value if op == ">=" else (nums <= value if op == "<=" else (nums - value).abs() < 1e-9)
                    hit = hit.fillna(False)
                    if hit.any():
                        result_df[tok] = result_df[tok].astype(object).where(~hit, label)

        return result_df

    def resolve_totals_data(self, rows_df) -> Dict[str, Any]:
        """Compute totals from the rows DataFrame using declarative specs."""
        import pandas as pd

        result: Dict[str, Any] = {}
        total_tokens = self._total_tokens
        totals_math = self._totals_math
        totals_mapping = self._totals_mapping

        # Add short aliases (strip row_ prefix) so totals_math can reference
        # "set_wt" even though column is "row_set_wt"
        if isinstance(rows_df, pd.DataFrame) and not rows_df.empty:
            for col in list(rows_df.columns):
                if col.startswith("row_"):
                    short = col.removeprefix("row_")
                    if short not in rows_df.columns:
                        rows_df = rows_df.copy()
                        rows_df[short] = rows_df[col]

        for tok in total_tokens or list(totals_math.keys()):
            if tok in totals_math:
                val = self._apply_declarative_op(rows_df, totals_math[tok])
                result[tok] = val if val is not None else ""
            elif tok in totals_mapping:
                val = self._apply_declarative_op(rows_df, totals_mapping[tok])
                result[tok] = val if val is not None else ""
            else:
                result[tok] = ""

        return result

    def _apply_reshape_df(self, df, loader, source_table: str, scheduled: bool = False):
        """Apply reshape rules (UNION_ALL / MELT) to produce long-form data."""
        import pandas as pd

        for rule in self._reshape_rules:
            strategy = str(rule.get("strategy", "")).upper()
            columns = rule.get("columns", [])

            if strategy == "UNION_ALL" and columns:
                frames: list[pd.DataFrame] = []
                # Each column spec: {"as": "alias", "from": ["col1", "col2", ...]}
                n_rows = len(columns[0].get("from", [])) if columns else 0
                for i in range(n_rows):
                    row_df = pd.DataFrame()
                    for col_spec in columns:
                        alias = col_spec.get("as", "")
                        sources = col_spec.get("from", [])
                        if i < len(sources):
                            src = sources[i]
                            # Source can be table.column or just column
                            if "." in src:
                                _, src_col = src.split(".", 1)
                            else:
                                src_col = src
                            if src_col in df.columns:
                                row_df[alias] = df[src_col].values
                            else:
                                row_df[alias] = ""
                    if not row_df.empty:
                        frames.append(row_df)

                if frames:
                    df = pd.concat(frames, ignore_index=True)
                    # Drop rows where all aliased columns are empty
                    alias_cols = [c.get("as", "") for c in columns if c.get("as")]
                    existing = [c for c in alias_cols if c in df.columns]
                    if existing:
                        df = df.dropna(subset=existing, how="all")
                        str_df = df[existing].fillna("").astype(str)
                        for c in str_df.columns:
                            str_df[c] = str_df[c].str.strip()
                        str_mask = (str_df != "").any(axis=1)
                        df = df.loc[str_mask].reset_index(drop=True)

            elif strategy == "MELT" and columns:
                # Melt: unpivot wide columns into long format.
                # Each column spec: {"as": "alias", "from": ["table.col1", "table.col2", ...]}
                # Special: {"as": "alias", "from": ["INDEX"]} → 1-based position index
                frames: list[pd.DataFrame] = []
                # Determine number of positions from the first non-INDEX column
                n_positions = 0
                for col_spec in columns:
                    froms = col_spec.get("from", [])
                    if froms and froms != ["INDEX"]:
                        n_positions = len(froms)
                        break

                # Tag each original row with a batch index for BLOCK_REPEAT grouping
                import numpy as np
                df["__batch_idx__"] = np.arange(len(df))

                for i in range(n_positions):
                    slice_df = pd.DataFrame()
                    for col_spec in columns:
                        alias = col_spec.get("as", "")
                        froms = col_spec.get("from", [])
                        if froms == ["INDEX"]:
                            # Generate 1-based index for each original row
                            slice_df[alias] = [i + 1] * len(df)
                        elif i < len(froms):
                            src = froms[i]
                            src_col = src.split(".", 1)[1] if "." in src else src
                            if src_col in df.columns:
                                slice_df[alias] = df[src_col].values
                            else:
                                # Not a column — treat as literal value (e.g. bin_number: "1", "2", ...)
                                slice_df[alias] = [src if src else ""] * len(df)
                    if not slice_df.empty:
                        # Carry forward non-melted columns (e.g. recipe_name, id, start_time)
                        melted_src_cols: set[str] = set()
                        for cs in columns:
                            for f in cs.get("from", []):
                                if f != "INDEX" and "." in f:
                                    melted_src_cols.add(f.split(".", 1)[1])
                        for orig_col in df.columns:
                            if orig_col not in melted_src_cols and orig_col not in slice_df.columns:
                                slice_df[orig_col] = df[orig_col].values
                        frames.append(slice_df)

                if frames:
                    df = pd.concat(frames, ignore_index=True)
                    # Drop rows where the primary alias (first non-INDEX) is null/empty
                    primary_alias = ""
                    for cs in columns:
                        if cs.get("from", []) != ["INDEX"]:
                            primary_alias = cs.get("as", "")
                            break
                    if primary_alias and primary_alias in df.columns:
                        mask = df[primary_alias].notna()
                        str_vals = df[primary_alias].astype(str).str.strip()
                        mask = mask & (str_vals != "") & (str_vals.str.lower() != "nan") & (str_vals.str.lower() != "none")
                        df = df.loc[mask].reset_index(drop=True)

            elif strategy == "SELECT" and columns:
                # SELECT: derive/rename columns, optionally group by + aggregate.
                # Each column spec: {"as": "alias", "from": ["table.col"]}
                # If from[0] is "date(table.col)" → extract date part.
                # If the rule has "group_by": true, group by derived columns
                # and SUM all numeric columns.
                from .discovery_excel import _coerce_datetime_series

                derived_gran: Dict[str, str] = {}
                for col_spec in columns:
                    alias = col_spec.get("as", "")
                    sources = col_spec.get("from", [])
                    if not alias or not sources:
                        continue
                    src = sources[0]
                    # Handle date()/hour()/minute() truncation wrappers.
                    #   date(col)   → per-day bucket   ("YYYY-MM-DD")
                    #   hour(col)   → per-hour bucket  ("YYYY-MM-DD HH:00")
                    #   minute(col) → per-minute bucket("YYYY-MM-DD HH:MM")
                    #   time(col)   → hour-of-day label ("HH:00"), for hourly rows
                    trunc_match = re.match(r"(date|month|hour|minute|time|auto)\((.+)\)", src, re.IGNORECASE)
                    if trunc_match:
                        gran = trunc_match.group(1).lower()
                        # auto() picks time/date/month from the selected range.
                        if gran == "auto":
                            gran = self._auto_granularity(
                                getattr(self, "_resolve_start_date", None),
                                getattr(self, "_resolve_end_date", None),
                            )[0]
                        derived_gran[alias] = gran
                        inner = trunc_match.group(2)
                        src_col = inner.split(".", 1)[1] if "." in inner else inner
                        if src_col in df.columns:
                            # Optional rule-level "tz" (e.g. "Asia/Kolkata") converts
                            # offset-aware timestamps into that timezone BEFORE
                            # bucketing, so date/hour/time reflect local wall-clock
                            # time (IST) rather than the stored offset / UTC.
                            tz = rule.get("tz")
                            if tz:
                                dt_s = pd.to_datetime(
                                    df[src_col].astype(str).str.strip(),
                                    utc=True, errors="coerce",
                                ).dt.tz_convert(tz)
                            else:
                                dt_s = _coerce_datetime_series(df[src_col])
                            # "hour_end": label an hour by its END, so "00:00" means
                            # the 23:00→00:00 hour (shift +1h before formatting).
                            if gran in ("hour", "time") and rule.get("hour_end"):
                                dt_s = dt_s + pd.Timedelta(hours=1)
                            # "day_start_hour": a day/month starts at this hour
                            # (e.g. 6 => a "day" runs 6AM→6AM). Shift back before
                            # bucketing so pre-6AM readings fall into the prior day.
                            dsh = int(rule.get("day_start_hour", 0) or 0)
                            if dsh and gran in ("date", "month"):
                                dt_s = dt_s - pd.Timedelta(hours=dsh)
                            fmt_str = {"date": "%Y-%m-%d", "month": "%Y-%m",
                                       "hour": "%Y-%m-%d %H:00", "minute": "%Y-%m-%d %H:%M",
                                       "time": "%H:00"}[gran]
                            df[alias] = dt_s.dt.strftime(fmt_str).fillna("")
                    else:
                        src_col = src.split(".", 1)[1] if "." in src else src
                        if src_col in df.columns:
                            df[alias] = df[src_col].values

                # If group_by hint is present, group by derived alias columns
                group_by_aliases = rule.get("group_by")
                if group_by_aliases:
                    if isinstance(group_by_aliases, bool):
                        # Auto-detect: group by all non-numeric derived columns
                        group_by_aliases = [
                            cs.get("as", "") for cs in columns
                            if cs.get("as", "") in df.columns
                            and not pd.api.types.is_numeric_dtype(df[cs["as"]])
                        ]
                    existing_groups = [g for g in group_by_aliases if g in df.columns]
                    if existing_groups:
                        # numeric_agg controls how value columns collapse per group.
                        #   "sum" (default) — additive measures
                        #   "delta"         — cumulative totalizers: per-group
                        #                     consumption = last - first reading
                        #                     (chronological); immune to mid-series
                        #                     glitch readings, clamped at 0.
                        #   "max_minus_min" — order-independent range (legacy)
                        numeric_agg = str(rule.get("numeric_agg", "sum")).lower()
                        _ift = numeric_agg in ("ift", "initial_final_total")
                        chrono = _ift or numeric_agg in ("delta", "last_minus_first", "consumption")

                        if chrono:
                            ts_src = None
                            for cs in columns:
                                for f in cs.get("from", []):
                                    md = re.match(r"(?:date|month|hour|minute|time)\((.+)\)", str(f), re.IGNORECASE)
                                    if md:
                                        inner = md.group(1)
                                        ts_src = inner.split(".", 1)[1] if "." in inner else inner
                            if ts_src and ts_src in df.columns:
                                try:
                                    _key = _coerce_datetime_series(df[ts_src])
                                    df = (df.assign(__ts_sort__=_key)
                                            .sort_values("__ts_sort__", kind="stable")
                                            .drop(columns="__ts_sort__"))
                                except Exception:
                                    df = df.sort_values(ts_src, kind="stable")

                        if _ift:
                            # Per group, per numeric column, emit 3 outputs:
                            #   <col>__i initial (first reading in the shift-day)
                            #   <col>__f final   (last reading)
                            #   <col>__t total   (final - initial, clamped >= 0)
                            num_cols = [c for c in df.columns
                                        if c not in existing_groups and pd.api.types.is_numeric_dtype(df[c])]
                            other_cols = [c for c in df.columns
                                          if c not in existing_groups and c not in num_cols]
                            grp = df.groupby(existing_groups, sort=True)
                            fst = grp[num_cols].first()
                            lst = grp[num_cols].last()
                            res = pd.DataFrame(index=fst.index)
                            for oc in other_cols:
                                res[oc] = grp[oc].first()
                            for c in num_cols:
                                res[c + "__i"] = fst[c]
                                res[c + "__f"] = lst[c]
                                _tot = lst[c] - fst[c]
                                res[c + "__t"] = _tot.where(_tot > 0, 0)
                            df = res.reset_index()
                            logger.info("select_group_by ift → %d rows", len(df))
                        else:
                            def _last_minus_first(series):
                                s = series.dropna()
                                if not len(s):
                                    return 0
                                v = s.iloc[-1] - s.iloc[0]
                                return v if v > 0 else 0

                            def _max_minus_min(series):
                                s = series.dropna()
                                return (s.max() - s.min()) if len(s) else 0

                            if chrono:
                                num_func = _last_minus_first
                            elif numeric_agg in ("max_minus_min", "range"):
                                num_func = _max_minus_min
                            else:
                                num_func = "sum"
                            agg_map = {}
                            for col in df.columns:
                                if col in existing_groups:
                                    continue
                                if pd.api.types.is_numeric_dtype(df[col]):
                                    agg_map[col] = num_func
                                else:
                                    agg_map[col] = "first"
                            df = df.groupby(existing_groups, sort=True).agg(agg_map).reset_index()
                            logger.info("select_group_by applied (numeric_agg=%s) → %d rows", numeric_agg, len(df))

                        # For SCHEDULED runs, show only COMPLETED shift-days: drop the
                        # still-in-progress trailing period (its window has not yet ended
                        # relative to "now"). This works at ANY run time and for any
                        # boundary — 6AM→6AM (day_start_hour=6) or midnight→midnight
                        # (day_start_hour=None) — so a scheduled report always lands on
                        # the previous completed period. Ad-hoc / interactive runs
                        # (scheduled=False) keep their partial current row untouched.
                        # Disable with NEURA_KEEP_OPEN_PERIOD=1.
                        try:
                            import os as _os
                            if scheduled and not _os.getenv("NEURA_KEEP_OPEN_PERIOD"):
                                _pcol = existing_groups[0]
                                _pgran = derived_gran.get(_pcol)
                                if _pgran in ("date", "month"):
                                    _tzn = rule.get("tz")
                                    _dshv = int(rule.get("day_start_hour", 0) or 0)
                                    _nowenv = _os.getenv("NEURA_OPEN_PERIOD_NOW")
                                    if _nowenv:
                                        _now = pd.Timestamp(_nowenv)
                                        if _tzn:
                                            _now = _now.tz_localize(_tzn) if _now.tzinfo is None else _now.tz_convert(_tzn)
                                    else:
                                        _now = pd.Timestamp.now(tz=_tzn) if _tzn else pd.Timestamp.now()

                                    def _win_end(lbl):
                                        # end of the shift-day/-month that this bucket labels
                                        if _pgran == "date":
                                            return pd.Timestamp(lbl, tz=_tzn) + pd.Timedelta(days=1, hours=_dshv)
                                        _y, _m = (int(x) for x in lbl.split("-")[:2])
                                        _ny, _nm = (_y + 1, 1) if _m == 12 else (_y, _m + 1)
                                        return pd.Timestamp(f"{_ny}-{_nm:02d}-01", tz=_tzn) + pd.Timedelta(hours=_dshv)

                                    # Only the trailing period can be in progress; loop
                                    # defensively but never empty the report.
                                    while len(df) > 1 and _win_end(str(df[_pcol].iloc[-1])) > _now:
                                        _dropped = str(df[_pcol].iloc[-1])
                                        df = df.iloc[:-1].copy()
                                        logger.info(
                                            "resolve_row_data: dropped in-progress trailing %s bucket %r (scheduled run)",
                                            _pgran, _dropped,
                                        )
                        except Exception:
                            logger.exception("resolve_row_data: open-period drop check failed (non-fatal)")

            elif strategy == "SHIFT_STOCK":
                # One row per item (bin / oil); per shift: opening, consumption,
                # closing - each read from any table at the shift's times.
                df = self._apply_shift_stock(rule, loader)

            elif strategy == "WINDOW_DIFF":
                # Detect run intervals from cumulative counter changes.
                # column_groups: [{machine_name, columns: [HRS, MIN, SEC]}]
                # Produces rows: machine_name, run_date, start_time, end_time, duration_sec, shift_no, total_time
                df = self._apply_window_diff(df, rule, loader)

            elif strategy == "HOURLY_PIVOT":
                # Transpose time-series: sensors become rows, hours become columns.
                # Config:
                #   timestamp_col: "timestamp_utc"
                #   sensors: [{col: "AI_1_PT_1", tag: "AI-1_PT-1", desc: "UF FEED", label: "FEED"}]
                #   hour_start: 6  (default 6 = 6AM)
                #   include_stats: true  (add MAX, MAX_DATETIME, MIN, MIN_DATETIME, AVG columns)
                #   divisor: 100  (divide raw values)
                df = self._apply_hourly_pivot(df, rule)

            elif strategy == "RUN_HOURS_DIFF":
                # Group by description, compute (last - first) total_seconds,
                # format as H:MM:SS. Produces one row per machine.
                # Config: group_col, seconds_col, timestamp_col
                df = self._apply_run_hours_diff(df, rule)

        return df

    def _apply_run_hours_diff(self, df: "pd.DataFrame", rule: dict) -> "pd.DataFrame":
        """Compute running hours diff (last - first) per machine group."""
        import pandas as pd
        from .discovery_excel import _coerce_datetime_series

        group_col = rule.get("group_col", "description")
        seconds_col = rule.get("seconds_col", "total_seconds")
        ts_col = rule.get("timestamp_col", "timestamp_utc")

        if group_col not in df.columns or seconds_col not in df.columns:
            logger.warning("run_hours_diff: missing columns %s/%s", group_col, seconds_col)
            return df

        # Sort by group + timestamp
        ts = _coerce_datetime_series(df[ts_col])
        df = df.copy()
        df["__ts_naive__"] = ts
        df = df.sort_values(["__ts_naive__"], ascending=True)

        # Split into logical days (6AM to 6AM)
        hour_start = int(rule.get("hour_start", 6))
        df["__day__"] = (ts - pd.Timedelta(hours=hour_start)).dt.date
        day_groups = sorted(df["__day__"].unique())
        num_days = len(day_groups)
        logger.info("run_hours_diff: %d logical day(s) in data", num_days)

        rows = []
        for day_idx, day_val in enumerate(day_groups):
            day_df = df[df["__day__"] == day_val]

            # Skip days with no meaningful data
            secs_check = pd.to_numeric(day_df[seconds_col], errors="coerce")
            if day_df.empty or secs_check.dropna().empty:
                logger.info("run_hours_diff: skipping day %s — no data", day_val)
                continue

            # Skip ghost boundary days (only boundary readings at hour_start)
            ts_day = _coerce_datetime_series(day_df[ts_col])
            distinct_hours = ts_day.dt.hour.nunique()
            if distinct_hours <= 1 and ts_day.dt.hour.iloc[0] == hour_start:
                logger.info("run_hours_diff: skipping day %s — only boundary reading", day_val)
                continue

            day_start = pd.Timestamp(day_val) + pd.Timedelta(hours=hour_start)
            day_end = day_start + pd.Timedelta(hours=24)
            day_label = day_start.strftime("%d/%m/%Y")

            sr = 0
            for desc, group in day_df.groupby(group_col, sort=True):
                sr += 1
                secs = pd.to_numeric(group[seconds_col], errors="coerce").dropna()
                first_s = secs.iloc[0] if not secs.empty else 0
                last_s = secs.iloc[-1] if not secs.empty else 0
                diff = abs(int(last_s - first_s)) if pd.notna(first_s) and pd.notna(last_s) else 0
                h, rem = divmod(diff, 3600)
                m, s = divmod(rem, 60)
                row = {
                    "row_sr_no": str(sr),
                    "row_description": str(desc),
                    "row_running_hours": f"{h}h {m}m {s}s",
                }
                if num_days > 1:
                    row["__batch_idx__"] = day_idx
                    row["__cf_batch_date"] = day_label
                    row["__cf_from_datetime"] = day_start.strftime("%d/%m/%Y %H:%M")
                    row["__cf_to_datetime"] = day_end.strftime("%d/%m/%Y %H:%M")
                rows.append(row)

        result = pd.DataFrame(rows)
        logger.info("run_hours_diff: %d groups × %d days → %d rows", sr, num_days, len(result))
        return result

    def _apply_hourly_pivot(self, df: "pd.DataFrame", rule: dict) -> "pd.DataFrame":
        """Transpose time-series: sensors → rows, hours → columns.

        Produces one row per sensor with 24 hourly columns (6AM..5AM) plus
        optional MAX/MIN/AVG stats.  This matches the Jindal daily report format.
        """
        import pandas as pd
        import numpy as np
        from .discovery_excel import _coerce_datetime_series

        ts_col = rule.get("timestamp_col", "timestamp_utc")
        sensors = rule.get("sensors", [])
        hour_start = int(rule.get("hour_start", 6))
        include_stats = rule.get("include_stats", False)
        include_totalizer = rule.get("include_totalizer", False)
        totalizer_divisor = float(rule.get("totalizer_divisor", 1))
        divisor = float(rule.get("divisor", 1))
        auto_discover = rule.get("auto_discover", False)

        # Auto-discover sensors from neuract__device_mappings table if enabled
        if (auto_discover or not sensors) and self._parent_table:
            try:
                import sqlite3 as _sq
                # Find the loader's db_path
                db_path = getattr(self, '_db_path', None)
                if db_path is None and hasattr(self, '_loader_ref') and self._loader_ref:
                    db_path = getattr(self._loader_ref, 'db_path', None)
                if db_path:
                    with _sq.connect(str(db_path), timeout=30) as _con:
                        _rows = _con.execute(
                            "SELECT field_key FROM neuract__device_mappings WHERE table_name = ? ORDER BY field_key",
                            (self._parent_table,)
                        ).fetchall()
                        if _rows:
                            # Also fetch the OPC address for description
                            _detail_rows = _con.execute(
                                "SELECT field_key, address FROM neuract__device_mappings WHERE table_name = ? ORDER BY field_key",
                                (self._parent_table,)
                            ).fetchall()
                            _addr_map = {r[0]: r[1] for r in _detail_rows}

                            discovered = []
                            for r in _rows:
                                col = r[0]
                                # Skip _TOTAL columns (totalizer/accumulator duplicates)
                                if col.endswith("_TOTAL"):
                                    continue
                                # Format tag: AI_10_RO1_ORP → AI-10_RO1 ORP
                                # Pattern: split by _, first part is prefix (AI/RO1/etc),
                                # second part is number, rest is name
                                parts = col.split("_")
                                if len(parts) >= 3 and parts[1].isdigit():
                                    tag = f"{parts[0]}-{parts[1]}_{' '.join(parts[2:])}"
                                else:
                                    tag = col.replace("_", " ")
                                # Description from OPC address path
                                addr = _addr_map.get(col, "")
                                desc = ""
                                if addr:
                                    # Extract meaningful part: ns=4;s=Address Space.Dev00.AI.AI10 → AI.AI10
                                    addr_parts = addr.split(".")
                                    if len(addr_parts) >= 2:
                                        desc = ".".join(addr_parts[-2:])
                                discovered.append({"col": col, "tag": tag, "desc": desc})

                            # Merge: keep existing sensor configs, add any missing
                            existing_cols = {s["col"] for s in sensors}
                            for d in discovered:
                                if d["col"] not in existing_cols and d["col"] != ts_col:
                                    sensors.append(d)
                            if not sensors:
                                sensors = [s for s in discovered if s["col"] != ts_col]
                            logger.info("hourly_pivot: auto-discovered %d sensors from device_mappings for %s (filtered _TOTAL)", len(discovered), self._parent_table)
            except Exception as exc:
                logger.debug("hourly_pivot: auto-discover failed: %s", exc)

        if ts_col not in df.columns or not sensors:
            logger.warning("hourly_pivot: missing timestamp_col=%s or empty sensors", ts_col)
            return df

        # Coerce timestamps to naive datetime
        ts = _coerce_datetime_series(df[ts_col])
        df = df.copy()
        df["__ts__"] = ts
        df["__hour__"] = ts.dt.hour

        # Hour labels: 6AM,7AM,...,11AM,12PM,1PM,...,5PM,6PM,...,11PM,12AM,1AM,...,5AM
        hour_labels = []
        for offset in range(24):
            h = (hour_start + offset) % 24
            if h == 0:
                hour_labels.append("12AM")
            elif h == 12:
                hour_labels.append("12PM")
            elif h < 12:
                hour_labels.append(f"{h}AM")
            else:
                hour_labels.append(f"{h - 12}PM")

        # Load separate totalizer table if configured (e.g. neuract__TOTAL)
        _totalizer_df = None
        totalizer_table = rule.get("totalizer_table", "")
        if include_totalizer and totalizer_table:
            db_path = getattr(self, '_db_path', None)
            if db_path:
                try:
                    import sqlite3 as _sq
                    with _sq.connect(str(db_path), timeout=30) as _con:
                        min_ts = df[ts_col].min()
                        max_ts = df[ts_col].max()
                        _totalizer_df = pd.read_sql_query(
                            f'SELECT * FROM "{totalizer_table}" WHERE timestamp_utc >= ? AND timestamp_utc <= ?',
                            _con, params=(str(min_ts), str(max_ts))
                        )
                    if not _totalizer_df.empty:
                        _t_ts = _coerce_datetime_series(_totalizer_df["timestamp_utc"])
                        _totalizer_df = _totalizer_df.copy()
                        _totalizer_df["__ts__"] = _t_ts
                        _totalizer_df["__hour__"] = _t_ts.dt.hour
                        _totalizer_df = _totalizer_df.sort_values("__ts__")
                        logger.info("hourly_pivot: loaded %d rows from totalizer_table %s", len(_totalizer_df), totalizer_table)
                    else:
                        _totalizer_df = None
                except Exception as exc:
                    logger.warning("hourly_pivot: failed to load totalizer_table %s: %s", totalizer_table, exc)

        # Split data into logical days (hour_start to hour_start, e.g. 6AM→6AM)
        # Shift timestamps so that hour_start becomes midnight for grouping
        df["__day__"] = (ts - pd.Timedelta(hours=hour_start)).dt.date

        day_groups = sorted(df["__day__"].unique())
        num_days = len(day_groups)
        logger.info("hourly_pivot: %d logical day(s) in data", num_days)

        # Also split totalizer df by day if present
        if _totalizer_df is not None:
            _totalizer_df["__day__"] = (_totalizer_df["__ts__"] - pd.Timedelta(hours=hour_start)).dt.date

        # Build output: for each day, produce all sensor rows
        out_rows = []
        for day_idx, day_val in enumerate(day_groups):
            day_df = df[df["__day__"] == day_val]
            day_total_df = _totalizer_df[_totalizer_df["__day__"] == day_val] if _totalizer_df is not None else None

            # Skip days with no meaningful sensor data
            day_has_data = False
            for sensor in sensors:
                scol = sensor.get("col", "")
                if scol in day_df.columns and pd.to_numeric(day_df[scol], errors="coerce").notna().any():
                    day_has_data = True
                    break
            if not day_has_data:
                logger.info("hourly_pivot: skipping day %s — no sensor data", day_val)
                continue

            # Skip ghost boundary days — days that only have data at exactly hour_start
            # (caused by end_date aligning with the day boundary, e.g. end=Apr11 06:00)
            distinct_hours = day_df["__hour__"].nunique()
            if distinct_hours <= 1 and day_df["__hour__"].iloc[0] == hour_start:
                logger.info("hourly_pivot: skipping day %s — only boundary reading at hour %d", day_val, hour_start)
                continue

            # Format the day label and boundaries
            day_start = pd.Timestamp(day_val) + pd.Timedelta(hours=hour_start)
            day_end = day_start + pd.Timedelta(hours=24)
            day_label = day_start.strftime("%d/%m/%Y")

            for idx, sensor in enumerate(sensors):
                col = sensor.get("col", "")
                tag = sensor.get("tag", col)
                desc = sensor.get("desc", "")
                label = sensor.get("label", "")

                if col not in day_df.columns:
                    logger.warning("hourly_pivot: sensor column %s not found", col)
                    continue

                raw = pd.to_numeric(day_df[col], errors="coerce")
                if divisor != 1:
                    raw = raw / divisor

                row = {
                    "row_sr_no": str(idx + 1),
                    "row_tag_name": tag,
                    "row_description": desc,
                    "row_label": label,
                }

                # Stats (if requested — for LT/PT format)
                if include_stats:
                    valid = raw.dropna()
                    if not valid.empty:
                        max_idx = valid.idxmax()
                        min_idx = valid.idxmin()
                        row["row_max"] = f"{valid.max():.2f}"
                        row["row_max_datetime"] = str(day_df.at[max_idx, ts_col])[:19] if pd.notna(max_idx) else ""
                        row["row_min"] = f"{valid.min():.2f}"
                        row["row_min_datetime"] = str(day_df.at[min_idx, ts_col])[:19] if pd.notna(min_idx) else ""
                        row["row_avg"] = f"{valid.mean():.2f}"
                    else:
                        row.update({"row_max": "", "row_max_datetime": "", "row_min": "", "row_min_datetime": "", "row_avg": ""})

                # Hourly values: single reading closest to the top of each hour
                # Only consider rows where this sensor has a non-null value
                # (important for UNION ALL views like PT_ALL where rows from different
                # tables are interleaved and each row only has data for its own sensors)
                raw_valid_mask = raw.notna()
                for offset in range(24):
                    h = (hour_start + offset) % 24
                    mask = day_df["__hour__"] == h
                    # Filter to rows that have a value for this sensor
                    sensor_mask = mask & raw_valid_mask
                    subset = day_df.loc[sensor_mask].copy()
                    col_key = f"row_h{offset}"
                    if subset.empty:
                        row[col_key] = ""
                    else:
                        target = subset["__ts__"].iloc[0].replace(minute=0, second=0, microsecond=0)
                        closest_idx = (subset["__ts__"] - target).abs().idxmin()
                        val = raw.loc[closest_idx]
                        row[col_key] = f"{val:.2f}" if pd.notna(val) else ""

                # Totalizer columns (if _TOTAL column exists in main df or separate totalizer_table)
                if include_totalizer:
                    total_col = col + "_TOTAL"
                    total_raw = None
                    sorted_df = day_df.sort_values("__ts__")

                    if total_col in day_df.columns:
                        total_raw = pd.to_numeric(day_df[total_col], errors="coerce").reindex(sorted_df.index)
                    elif day_total_df is not None and total_col in day_total_df.columns:
                        total_raw = pd.to_numeric(day_total_df[total_col], errors="coerce").reindex(day_total_df.index)
                        sorted_df = day_total_df

                    if total_raw is not None:
                        total_sorted = total_raw
                        first_total = total_sorted.dropna().iloc[0] if not total_sorted.dropna().empty else None
                        last_total = total_sorted.dropna().iloc[-1] if not total_sorted.dropna().empty else None

                        hours_sorted = sorted_df["__hour__"]

                        def _shift_diff(h_start, h_end, wrap=False):
                            if wrap:
                                mask = (hours_sorted >= h_start) | (hours_sorted < h_end)
                            else:
                                mask = (hours_sorted >= h_start) & (hours_sorted < h_end)
                            v = total_sorted[mask].dropna()
                            if len(v) >= 2:
                                return v.iloc[-1] - v.iloc[0]
                            return None

                        shift_a = _shift_diff(6, 14)
                        shift_b = _shift_diff(14, 22)
                        shift_c = _shift_diff(22, 6, wrap=True)

                        _td = float(sensor.get("totalizer_divisor", totalizer_divisor))
                        row["row_shift_a"] = f"{shift_a / _td:.2f}" if shift_a is not None else ""
                        row["row_shift_b"] = f"{shift_b / _td:.2f}" if shift_b is not None else ""
                        row["row_shift_c"] = f"{shift_c / _td:.2f}" if shift_c is not None else ""
                        row["row_today_totalizer"] = f"{(last_total - first_total) / _td:.2f}" if last_total is not None and first_total is not None else ""
                        row["row_total_totalizer"] = f"{last_total / _td:.2f}" if last_total is not None else ""
                    else:
                        row.update({"row_shift_a": "", "row_shift_b": "", "row_shift_c": "", "row_today_totalizer": "", "row_total_totalizer": ""})

                # Tag row with batch index and date for multi-day rendering
                if num_days > 1:
                    row["__batch_idx__"] = day_idx
                    row["__cf_batch_date"] = day_label
                    row["__cf_from_datetime"] = day_start.strftime("%d/%m/%Y %H:%M")
                    row["__cf_to_datetime"] = day_end.strftime("%d/%m/%Y %H:%M")

                out_rows.append(row)

        if not out_rows:
            return df

        result = pd.DataFrame(out_rows)
        logger.info("hourly_pivot: %d sensors → %d rows × %d cols (days=%d)", len(sensors), len(result), len(result.columns), num_days)
        return result

    def _apply_shift_stock(self, rule: dict, loader) -> "pd.DataFrame":
        """Stock per shift for one report day (Coastal bin / oil stock reports).

        rule = {
          "strategy": "SHIFT_STOCK",
          "shifts": [{"name": "a", "start": "06:00", "end": "14:00"}, ...],
          "items": [{"name": "BIN-1",
                     "opening":     {"kind": "reading", "table": T, "column": C, "at": "start"},
                     "consumption": {"kind": "sum", "table": "recipes", "column": "bin1_act",
                                     "time_column": "start_time"},
                     "closing":     {"kind": "reading", "table": T, "column": C, "at": "end"}}],
        }
        kinds: "reading"  - first logged value at/after the time (within 10 min);
               "sum"      - total of a column for rows inside the shift;
               "snapshot" - the value a PLC writes for a few seconds at the time
                            (first non-zero value in the minute; 0 if only zeros,
                            empty if nothing was logged). "signed16": true reads
                            65428 as -108 (16-bit PLC integer).
        The day is the date of the report's start; a shift ending earlier than it
        starts (22:00-06:00) ends the next day. Output columns: item, then
        <shift>_open, <shift>_cons, <shift>_close for each shift, plus
        <shift>_add when the item has "added": {"kind": "balance"}.
        """
        import pandas as pd
        from datetime import datetime, timedelta

        start = str((getattr(self, "_report_window", None) or (None, None))[0] or "").strip()
        try:
            day = datetime.strptime(start[:10], "%Y-%m-%d")
        except ValueError:
            return pd.DataFrame()
        tables = getattr(loader, "frame_date_filtered", None)
        if tables is None:
            return pd.DataFrame()
        fmt = "%Y-%m-%d %H:%M:%S"
        cache: dict = {}

        def _frame(table, time_col, a, b):
            key = (table, time_col, a, b)
            if key not in cache:
                try:
                    frame = loader.frame_date_filtered(table, time_col, a.strftime(fmt), b.strftime(fmt))
                    cache[key] = frame.sort_values(time_col, kind="stable") if time_col in frame.columns else frame
                except Exception:
                    logger.exception("SHIFT_STOCK: cannot read %s", table)
                    cache[key] = pd.DataFrame()
            return cache[key]

        def _num(v):
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return None if f != f else f

        def _value(spec, s_from, s_to):
            if not isinstance(spec, Mapping):
                return None
            kind = str(spec.get("kind") or "reading").lower()
            table, col = spec.get("table"), spec.get("column")
            time_col = spec.get("time_column") or "timestamp_utc"
            if not table or not col:
                return None
            when = s_from if str(spec.get("at") or "start") == "start" else s_to
            if kind == "sum":
                frame = _frame(table, time_col, s_from, s_to)
                if frame.empty or col not in frame.columns:
                    return 0.0
                return float(pd.to_numeric(frame[col], errors="coerce").fillna(0).sum())
            if kind == "snapshot":
                frame = _frame(table, time_col, when, when + timedelta(seconds=int(spec.get("window_sec") or 60)))
                if frame.empty or col not in frame.columns:
                    return None
                vals = [x for x in (_num(v) for v in frame[col]) if x is not None]
                found = next((x for x in vals if x != 0), 0.0 if vals else None)
                if found is not None and spec.get("signed16") and found > 32767:
                    found -= 65536
                return found
            if kind == "batch_sum":
                # sum `column` at the row where a batch counter steps up (one row
                # per finished batch), e.g. oil weighed by the oil scale
                frame = _frame(table, time_col, s_from, s_to)
                counter = spec.get("counter")
                if frame.empty or col not in frame.columns or counter not in frame.columns:
                    return 0.0
                cnt = pd.to_numeric(frame[counter], errors="coerce")
                step = (cnt != cnt.shift()) & (cnt.fillna(0) != 0)
                return float(pd.to_numeric(frame.loc[step, col], errors="coerce").fillna(0).sum())
            if kind == "hand_add":
                # hand additions at a mixer: the screen fills for a batch and is
                # cleared (all zero) when the next batch starts. One fill = one
                # batch; take the highest value of `column` during the fill and
                # count it in the shift where the fill ends.
                frame = _frame(table, time_col, s_from, s_to)
                watch = [c for c in (spec.get("watch") or []) if c in frame.columns]
                if frame.empty or col not in frame.columns or not watch:
                    return 0.0
                busy = frame[watch].apply(pd.to_numeric, errors="coerce").fillna(0).ne(0).any(axis=1)
                fill_id = (busy != busy.shift()).cumsum()
                vals = pd.to_numeric(frame[col], errors="coerce").fillna(0)
                return float(vals[busy].groupby(fill_id[busy]).max().sum())
            frame = _frame(table, time_col, when, when + timedelta(minutes=int(spec.get("window_min") or 10)))
            if frame.empty or col not in frame.columns:
                return None
            vals = [x for x in (_num(v) for v in frame[col]) if x is not None]
            return vals[0] if vals else None

        def _item_name(item):
            # "name_from": {"table", "column"} = the most common non-empty text in
            # that column over the report day (e.g. a mixer slot's material name)
            spec = item.get("name_from")
            label = item.get("name", "")
            if isinstance(spec, Mapping) and spec.get("table") and spec.get("column"):
                frame = _frame(spec["table"], spec.get("time_column") or "timestamp_utc", day_from, day_to)
                if not frame.empty and spec["column"] in frame.columns:
                    names = frame[spec["column"]].dropna().astype(str).str.strip()
                    names = names[names != ""]
                    if not names.empty:
                        found = names.str.upper().value_counts().index[0]
                        return str(item.get("name_format") or "{name}").format(name=found)
            return label

        shifts = []
        for sh in rule.get("shifts") or []:
            h1, m1 = (int(x) for x in str(sh.get("start", "06:00")).split(":")[:2])
            h2, m2 = (int(x) for x in str(sh.get("end", "14:00")).split(":")[:2])
            s_from = day.replace(hour=h1, minute=m1)
            s_to = day.replace(hour=h2, minute=m2)
            if s_to <= s_from:
                s_to += timedelta(days=1)
            shifts.append((str(sh.get("name") or len(shifts) + 1).lower(), s_from, s_to))

        day_from = min((s[1] for s in shifts), default=day)
        day_to = max((s[2] for s in shifts), default=day + timedelta(days=1))
        rows = []
        for item in rule.get("items") or []:
            row = {"item": _item_name(item)}
            # default parts: opening / consumption / closing; an item may list its
            # own, e.g. "parts": {"set": spec, "act": spec} -> <shift>_set, <shift>_act
            parts = item.get("parts") if isinstance(item.get("parts"), Mapping) else {
                "open": item.get("opening"), "cons": item.get("consumption"), "close": item.get("closing")}
            for name, s_from, s_to in shifts:
                for key, spec in parts.items():
                    row[f"{name}_{key}"] = _value(spec, s_from, s_to)
                # "added": {"kind": "balance"} = closing - opening + consumption,
                # i.e. what was loaded during the shift (no PLC counter needed)
                if isinstance(item.get("added"), Mapping):
                    o, c, x = row.get(f"{name}_open"), row.get(f"{name}_cons"), row.get(f"{name}_close")
                    row[f"{name}_add"] = (x - o + c) if None not in (o, c, x) else None
            if item.get("hide_empty") and not any(v for k, v in row.items() if k != "item"):
                continue   # e.g. a mixer slot nobody used that day
            rows.append(row)
        logger.info("SHIFT_STOCK applied: %d items x %d shifts for %s", len(rows), len(shifts), day.date())
        return pd.DataFrame(rows)

    def _apply_window_diff(self, df, rule: dict, loader) -> "pd.DataFrame":
        """Detect machine run intervals from RUNHOURS cumulative counters."""
        import pandas as pd
        import numpy as np
        from datetime import datetime, timedelta

        column_groups = rule.get("column_groups", [])
        ts_col = rule.get("timestamp_column", "timestamp_utc")
        shift_boundaries = rule.get("shift_boundaries", {})

        if df.empty or not column_groups:
            return pd.DataFrame()

        # Ensure sorted by timestamp
        if ts_col in df.columns:
            df = df.sort_values(ts_col).reset_index(drop=True)

        intervals = []
        for group in column_groups:
            machine_name = group.get("machine_name", "")
            cols = group.get("columns", [])
            if not cols or not all(c in df.columns for c in cols):
                continue

            # Coerce to numeric
            for c in cols:
                df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

            # Build composite value: HRS*3600 + MIN*60 + SEC
            composite = df[cols[0]] * 3600
            if len(cols) > 1:
                composite = composite + df[cols[1]] * 60
            if len(cols) > 2:
                composite = composite + df[cols[2]]

            # The meter moves in whole steps (minutes when HRS/MIN are logged,
            # seconds when SEC is too) but the logger reads it every ~30 s, so a
            # running machine shows "no change" between steps. Ending a run at
            # the first unchanged reading chopped a day-long run into ~1-minute
            # pieces and lost the gaps (Coastal C1A_MC, 28 Nov 2026: report
            # 21.06 h, meter 23.95 h).
            #
            # Turn the raw meter into "running seconds so far". A meter only
            # goes up, so only new highs count: a sub-counter that wobbles
            # (Coastal M1A_18_MC_SEC 31 -> 4 -> 31 while MIN stands still) adds
            # nothing. A drop of more than 30 minutes is a reset or a rollover
            # (G5A_2_MC's HRS never moves, so MIN wraps 59 -> 0 every hour); the
            # time across it is counted as below.
            timestamps = pd.to_datetime(df[ts_col], errors="coerce")
            raw = composite
            reset = raw.diff() < -1800
            advance = raw.groupby(reset.cumsum()).cummax().diff().clip(lower=0).fillna(0)
            elapsed = timestamps.diff().dt.total_seconds().fillna(0)
            # across a wrap the meter ran from the old value to the top and on
            # to the new one: count the time since the last reading, but no more
            # than the new value plus one step (60 s)
            advance = advance.where(~reset, np.minimum(raw.clip(lower=0) + 60.0, elapsed.clip(lower=0)))
            diffs = advance
            composite = advance.cumsum()

            slack = float(rule.get("pace_slack_sec") or 5.0)   # clock jitter between logger and meter

            def _secs(a, b) -> float:
                return (timestamps.iloc[b] - timestamps.iloc[a]).total_seconds()

            def _close(first_i: int, last_i: int) -> None:
                # The machine started after the previous reading and at most
                # one meter step (what the meter added) before this one.
                start_ts = max(timestamps.iloc[first_i - 1],
                               timestamps.iloc[first_i] - pd.Timedelta(seconds=float(diffs.iloc[first_i])))
                end_ts = timestamps.iloc[last_i]
                if pd.notna(start_ts) and pd.notna(end_ts):
                    # Duration is what the meter added, not the clock span: a
                    # machine that runs in short bursts between readings (seconds
                    # meter adds 10-30 s per 34 s reading) ran less than the span.
                    dur = int(min(float(composite.iloc[last_i] - composite.iloc[first_i - 1]),
                                  (end_ts - start_ts).total_seconds()))
                    if dur > 0:
                        intervals.append(self._make_interval_row(
                            machine_name, start_ts, end_ts, dur, shift_boundaries
                        ))

            # Keep a run going while the meter keeps pace with the clock. When
            # the machine runs non-stop, the time between two steps exceeds
            # what the meter added only by the delay until this reading saw the
            # step, i.e. at most the gap before this reading (readings arrive
            # irregularly, 30 s to 2 min apart). More than that is a stop.
            first_i = last_i = None
            for idx in range(1, len(df)):
                if not diffs.iloc[idx] > 0 or pd.isna(timestamps.iloc[idx]) or pd.isna(timestamps.iloc[idx - 1]):
                    continue   # unchanged, meter reset, or no time
                if last_i is not None and \
                        _secs(last_i, idx) - float(composite.iloc[idx] - composite.iloc[last_i]) <= _secs(idx - 1, idx) + slack:
                    last_i = idx
                    continue
                if first_i is not None:
                    _close(first_i, last_i)
                first_i = last_i = idx
            if first_i is not None:
                _close(first_i, last_i)

        if not intervals:
            return pd.DataFrame(columns=[
                "machine_name", "run_date", "start_time", "end_time",
                "duration_sec", "shift_no", "total_time"
            ])

        result = pd.DataFrame(intervals)
        logger.info("WINDOW_DIFF applied: %d intervals from %d machine groups", len(result), len(column_groups))
        return result

    @staticmethod
    def _make_interval_row(machine_name, start_ts, end_ts, duration_sec, shift_boundaries):
        """Create a single interval row dict."""
        # Format times
        run_date = start_ts.strftime("%Y-%m-%d")
        start_time = start_ts.strftime("%H:%M:%S")
        end_time = end_ts.strftime("%H:%M:%S")

        # Format total_time as HH:MM:SS
        hours = duration_sec // 3600
        minutes = (duration_sec % 3600) // 60
        seconds = duration_sec % 60
        total_time = f"{hours:02d}:{minutes:02d}:{seconds:02d}"

        # Determine shift number based on start_time hour
        shift_no = ""
        start_hour = start_ts.hour
        if shift_boundaries:
            if 6 <= start_hour < 14:
                shift_no = "1"
            elif 14 <= start_hour < 22:
                shift_no = "2"
            else:
                shift_no = "3"

        return {
            "machine_name": machine_name,
            "run_date": run_date,
            "start_time": start_time,
            "end_time": end_time,
            "duration_sec": duration_sec,
            "shift_no": shift_no,
            "total_time": total_time,
        }

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #
    def _discover_param_tokens(self) -> List[str]:
        tokens: set[str] = set()
        for expr in self._mapping.values():
            for match in _PARAM_RE.findall(expr):
                tokens.add(match)
            # Also detect params.xxx dot-notation
            m = _DIRECT_COLUMN_RE.match(str(expr).strip())
            if m and m.group("table").lower() == "params":
                tokens.add(m.group("column"))
        for expr in self._required_filters.values():
            tokens.update(_PARAM_RE.findall(expr))
        for expr in self._optional_filters.values():
            tokens.update(_PARAM_RE.findall(expr))
        return list(tokens)

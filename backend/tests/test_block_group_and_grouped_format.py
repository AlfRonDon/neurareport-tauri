"""Feed Plant report support: `grouped(N)` number format and `block_group_by`."""
from __future__ import annotations

import sqlite3

import pytest

from backend.app.repositories.dataframes.sqlite_loader import SQLiteDataFrameLoader
from backend.app.services.reports.contract_adapter import ContractAdapter, format_grouped_decimals
from backend.app.services.reports.dataframe_pipeline import DataFramePipeline


@pytest.mark.parametrize(
    "value, decimals, expected",
    [
        (21834, 2, "21,834.00"),
        (1234567.891, 1, "1,234,567.9"),
        (-1234.5, 2, "-1,234.50"),
        (0, 2, "0.00"),
        (-0.001, 2, "0.00"),
        (12.34567, 4, "12.3457"),
        ("999", 0, "999"),
        ("n/a", 2, "n/a"),
    ],
)
def test_grouped_decimals(value, decimals, expected):
    assert format_grouped_decimals(value, decimals) == expected


def test_grouped_formatter_kind_goes_beyond_three_decimals():
    adapter = ContractAdapter({"formatters": {"a": "grouped(4)", "b": "number(4)"}})
    assert adapter.format_value("a", 1234.56789) == "1,234.5679"
    assert adapter.format_value("b", 1234.56789) == "1234.568"  # number() stays capped at 3


def _sessions_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sessions (ts TEXT, section TEXT, section_order INT, machine TEXT, secs INT)")
    con.executemany(
        "INSERT INTO sessions VALUES (?,?,?,?,?)",
        [
            ("2026-08-02 07:00:00", "COOLING", 4, "6-06", 40),
            ("2026-08-02 08:00:00", "INTAKE", 1, "1-04", 10),
            ("2026-08-02 09:00:00", "INTAKE", 1, "1-04", 20),
            ("2026-08-02 10:00:00", "INTAKE", 1, "1-05", 30),
        ],
    )
    con.commit()
    con.close()


def _contract(block_group_by):
    return {
        "tokens": {"scalars": [], "row_tokens": ["secs", "section_order"], "totals": ["total_secs"]},
        "mapping": {
            "secs": "sessions.secs",
            "section_order": "sessions.section_order",
            "total_secs": "COMPUTED",
        },
        "join": {"parent_table": "sessions", "parent_key": "rowid", "child_table": "sessions", "child_key": "rowid"},
        "date_columns": {"sessions": "ts"},
        "row_tokens": ["secs", "section_order"],
        "totals_math": {"total_secs": {"op": "sum", "column": "secs"}},
        "totals": {"total_secs": "COMPUTED"},
        "order_by": {"rows": ["section_order ASC", "machine ASC", "ts ASC"]},
        "block_group_by": block_group_by,
    }


def _run(tmp_path, contract):
    db = tmp_path / "s.db"
    _sessions_db(db)
    loader = SQLiteDataFrameLoader(db)
    return DataFramePipeline(ContractAdapter(contract), loader, {}, "2026-08-02", "2026-08-02").execute()


def test_block_group_by_section_makes_one_ordered_block_per_section(tmp_path):
    result = _run(tmp_path, _contract(["section"]))
    batches = result["batches"]
    assert [b["header"]["section"] for b in batches] == ["INTAKE", "COOLING"]
    assert [[r["secs"] for r in b["rows"]] for b in batches] == [[10, 20, 30], [40]]
    assert [b["totals"]["total_secs"] for b in batches] == [60, 40]


def test_block_group_by_two_columns_splits_per_machine(tmp_path):
    result = _run(tmp_path, _contract(["section", "machine"]))
    batches = result["batches"]
    assert [(b["header"]["section"], b["header"]["machine"]) for b in batches] == [
        ("INTAKE", "1-04"),
        ("INTAKE", "1-05"),
        ("COOLING", "6-06"),
    ]
    assert [b["totals"]["total_secs"] for b in batches] == [30, 30, 40]


def test_no_block_group_by_keeps_single_block(tmp_path):
    result = _run(tmp_path, _contract([]))
    assert "batches" not in result
    assert len(result["rows"]) == 4


@pytest.mark.parametrize(
    "raw",
    ["03/08/2026 00:00", "03/08/2026 14:30:05", "2026-08-03 14:30", "2026-08-03T14:30", "03/08/2026", "2026-08-03"],
)
def test_date_only_formatter_accepts_header_date_shapes(raw):
    adapter = ContractAdapter({"formatters": {"d": "date(DD/MM/YYYY)"}})
    assert adapter.format_value("d", raw) == "03/08/2026"

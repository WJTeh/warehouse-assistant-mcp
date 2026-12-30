"""The root cause analysis tools find every planted issue, and nothing else."""

import sqlite3
from contextlib import closing

import pytest
from fastmcp.exceptions import ToolError
from helpers import row_for

from warehouse_assistant import config

ANOMALY_FOR_ISSUE = {
    "DUPLICATE_RECEIPT": "DUPLICATE_REFERENCE",
    "HALF_TRANSFER": "TRANSFER_MISMATCH",
    "RESERVATION_LEAK": "RESERVATION_MISMATCH",
    "LEDGER_MISMATCH": "LEDGER_MISMATCH",
    "UNEXPLAINED_ADJUSTMENT": "UNEXPLAINED_ADJUSTMENT",
}


def table_rows(text):
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("|")
    ][2:]


def execute(path, statement):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(statement)


# --- find_anomalies ---


def test_anomalies_are_exactly_the_planted_issues(call, dataset):
    found = {tuple(row[:3]) for row in table_rows(call("find_anomalies"))}
    planted = {(ANOMALY_FOR_ISSUE[i["type"]], i["sku"], i["warehouse"]) for i in dataset.issues}
    assert found == planted
    assert len(planted) == 5


def test_anomalies_cite_the_planted_references(call):
    text = call("find_anomalies")
    assert row_for(text, "DUPLICATE_REFERENCE")[3] == "GRN-0315"
    assert row_for(text, "TRANSFER_MISMATCH")[3] == "TR-0007"


def test_anomalies_warehouse_days_and_limit(call):
    assert {row[2] for row in table_rows(call("find_anomalies", warehouse="WH-B"))} == {"WH-B"}
    recent = call("find_anomalies", days=1)
    assert "GRN-0315" not in recent and "LEDGER_MISMATCH" in recent
    assert "Truncated: showing 2 of 5." in call("find_anomalies", limit=2)


def test_window_does_not_split_a_good_transfer(call):
    for days in range(1, 30):
        assert "TRANSFER_MISMATCH" not in call("find_anomalies", warehouse="WH-A", days=days)


def test_negative_stock_is_an_anomaly(call, database):
    execute(database, "UPDATE stock SET qty_on_hand = -3 WHERE sku = 'SKU-1003'")
    assert "NEGATIVE_STOCK" in call("find_anomalies")


def test_no_anomalies(call):
    assert call("find_anomalies", warehouse="WH-C", days=1) == "No anomalies found in WH-C."


# --- The matching tool for each issue ---


def test_cycle_count_shows_duplicate_receipt(call):
    text = call("compare_cycle_count", sku="SKU-2104", warehouse="WH-C")
    assert row_for(text, "SKU-2104")[3:6] == ["66", "96", "-30"]


def test_check_transfer_half(call):
    text = call("check_transfer", reference="tr-0007")
    assert row_for(text, "TRANSFER_OUT")[1:5] == ["found", "SKU-1877", "WH-B", "-40"]
    assert row_for(text, "TRANSFER_IN")[1] == "MISSING"
    assert "Both sides match: no" in text


def test_check_transfer_complete(call):
    text = call("check_transfer", reference="TR-0001")
    assert "Both sides match: yes" in text and "MISSING" not in text


def test_reservation_leak(call):
    text = call("check_reservations", sku="SKU-2210")
    assert row_for(text, "WH-B") == ["WH-B", "55", "30", "+25"]
    assert row_for(text, "SO-2017")[2:6] == ["CANCELLED", "25", "0", "25"]
    assert row_for(text, "SO-2040")[2] == "OPEN"


def test_closed_orders_only_listed_where_there_is_a_gap(call, dataset):
    sku = next(row[1] for row in dataset.tables["order_lines"] if row[0] == "SO-2023")
    assert "SO-2023" not in call("check_reservations", sku=sku)


def test_ledger_mismatch(call):
    text = call("reconcile_stock", sku="SKU-3305")
    assert row_for(text, "WH-B") == ["WH-B", "62", "47", "+15"]
    assert row_for(text, "WH-A")[-1] == "+0"


# --- trace_timeline ---


def test_timeline_merges_sources_in_time_order(call):
    text = call("trace_timeline", sku="SKU-1042")
    rows = table_rows(text)
    assert [row[0] for row in rows] == sorted(row[0] for row in rows)
    assert {"PICK", "RECEIPT", "ORDER_CREATED", "ORDER_SHIPPED"} <= {row[1] for row in rows}
    counts = table_rows(call("trace_timeline", sku="SKU-2104", warehouse="WH-C"))
    assert [row[1] for row in counts] == ["ADJUSTMENT", "RECEIPT", "RECEIPT", "CYCLE_COUNT"]


def test_timeline_shows_cancelled_order_before_blocked_one(call):
    text = call("trace_timeline", sku="SKU-2210", warehouse="WH-B")
    assert text.index("ORDER_CANCELLED") < text.index("SO-2040")


def test_timeline_for_one_order(call):
    rows = table_rows(call("trace_timeline", order_id="SO-2026"))
    assert {row[3] for row in rows} == {"SO-2026"}
    assert [rows[0][1], rows[-1][1]] == ["ORDER_CREATED", "ORDER_SHIPPED"]


def test_timeline_date_range_includes_whole_end_day(call, dataset):
    ts = next(row[8] for row in dataset.tables["movements"] if row[5] == "TR-0007")
    text = call("trace_timeline", sku="SKU-1877", **{"from": ts[:10], "to": ts[:10]})
    assert [row[3] for row in table_rows(text)] == ["TR-0007"]
    assert "No events" in call("trace_timeline", sku="SKU-1877", to="2000-01-01")


def test_timeline_truncation_keeps_the_latest(call, monkeypatch):
    monkeypatch.setattr(config, "MAX_ROWS", 2)
    text = call("trace_timeline", sku="SKU-1042")
    assert "showing the latest 2 of" in text
    assert "SO-2031" in text  # the newest event


# --- Bad input ---


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("reconcile_stock", {"sku": "SKU-9999"}, "Did you mean"),
        ("compare_cycle_count", {"days": 0}, "days must be between"),
        ("check_transfer", {"reference": "TR-0077"}, "TR-0077 not found. Did you mean TR-"),
        ("check_reservations", {"sku": "SKU-2210", "warehouse": "X"}, "Use one of: WH-A"),
        ("find_anomalies", {"limit": 0}, "limit must be at least 1"),
        ("trace_timeline", {}, "at least one of"),
        ("trace_timeline", {"order_id": "SO-9"}, "not found"),
        ("trace_timeline", {"sku": "SKU-1042", "from": "last week"}, "from must be YYYY-MM-DD"),
        (
            "trace_timeline",
            {"sku": "SKU-1042", "from": "2026-02-02", "to": "2026-02-01"},
            "from must not be later",
        ),
    ],
)
def test_bad_input_gives_a_helpful_message(call, tool, arguments, message):
    with pytest.raises(ToolError) as error:
        call(tool, **arguments)
    assert message in str(error.value)


def test_no_rca_tool_changes_the_database(call, database):
    before = database.read_bytes()
    call("reconcile_stock", sku="SKU-3305")
    call("compare_cycle_count")
    call("trace_timeline", warehouse="WH-A")
    call("check_transfer", reference="TR-0007")
    call("check_reservations", sku="SKU-2210")
    call("find_anomalies")
    assert database.read_bytes() == before

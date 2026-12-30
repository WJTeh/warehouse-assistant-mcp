"""The read-only inventory tools, called through an MCP client on seed 42."""

import sqlite3

import pytest
from fastmcp.exceptions import ToolError
from helpers import row_for

from warehouse_assistant import config, db

# --- check_stock ---


def test_check_stock_all_warehouses(call):
    text = call("check_stock", sku="SKU-1042")
    assert row_for(text, "WH-A") == ["WH-A", "24", "30", "-6"]
    assert row_for(text, "WH-B") == ["WH-B", "220", "0", "220"]
    assert row_for(text, "Total") == ["Total", "319", "30", "289"]


def test_check_stock_one_warehouse_ignores_case_and_spaces(call):
    text = call("check_stock", sku=" sku-1042 ", warehouse="wh-b")
    assert "WH-B" in text
    assert "WH-A" not in text and "Total" not in text


# --- find_low_stock ---


def test_low_stock_in_warehouse_a(call):
    text = call("find_low_stock", warehouse="WH-A")
    assert "Low stock in WH-A: 2" in text
    assert row_for(text, "SKU-1042")[-3:] == ["-6", "40", "46"]
    assert text.index("SKU-1042") < text.index("SKU-1015")  # worst first


def test_low_stock_says_when_truncated(call):
    assert "Truncated: showing 2 of 6." in call("find_low_stock", limit=2)
    assert "Truncated" not in call("find_low_stock")


def test_row_cap_beats_a_larger_limit(call, monkeypatch):
    monkeypatch.setattr(config, "MAX_ROWS", 3)
    assert "Truncated: showing 3 of 6." in call("find_low_stock", limit=1000)


# --- search_skus ---


def test_search_by_words_and_by_code(call):
    text = call("search_skus", query="film stretch")
    assert "SKU-1042" in text and "SKU-1049" in text and "SKU-1036" not in text
    assert "Stretch film, 500 mm" in call("search_skus", query="1042")


def test_search_category_filter(call):
    text = call("search_skus", query="box", category="packaging")
    assert "Cardboard box" in text and "Junction box" not in text


def test_search_treats_wildcards_as_text(call):
    assert "No SKUs match" in call("search_skus", query="%")


# --- stock_movement_history ---


def test_history_explains_low_sku_1042(call):
    text = call("stock_movement_history", sku="SKU-1042", warehouse="WH-A")
    assert row_for(text, "PICK") == ["PICK", "3", "-155"]
    assert text.index("SO-2028") < text.index("SO-2027") < text.index("SO-2026")


def test_history_shows_adjustment_reason(call):
    text = call("stock_movement_history", sku="SKU-1036", warehouse="WH-C")
    assert "-18" in text and "Water damage found at cycle count" in text


def test_history_with_nothing_recent_gives_latest(call):
    text = call("stock_movement_history", sku="SKU-3305", days=5)
    assert "No movements" in text and "The latest one was at" in text


def test_history_totals_cover_truncated_rows(call, monkeypatch):
    monkeypatch.setattr(config, "MAX_ROWS", 1)
    text = call("stock_movement_history", sku="SKU-1042", warehouse="WH-A")
    assert row_for(text, "PICK") == ["PICK", "3", "-155"]
    assert "Truncated: showing 1 of 3." in text


# --- get_order_status ---


def test_order_short_on_sku_1042(call):
    text = call("get_order_status", order_id="SO-2031")
    assert "Status: OPEN" in text
    assert row_for(text, "SKU-1042")[2:] == ["30", "0", "30", "24", "0", "6"]
    assert "Lines with a shortfall: 1 of" in text


def test_order_blocked_by_other_reservations(call):
    text = call("get_order_status", order_id="SO-2040")
    assert row_for(text, "SKU-2210")[2:] == ["30", "0", "30", "40", "25", "15"]


def test_finished_order_has_no_shortfall_column(call):
    text = call("get_order_status", order_id="SO-2026")
    assert "Status: SHIPPED" in text and "Shortfall" not in text


def test_only_the_planted_orders_are_short(database):
    with db.read_only() as conn:
        short = {
            order["order_id"]
            for order in db.orders(conn, None, None)
            if any(line["shortfall"] for line in db.order_lines(conn, order["order_id"]))
        }
    assert short == {"SO-2031", "SO-2040"}


# --- list_orders ---


def test_list_orders_filters(call):
    text = call("list_orders", status="open", warehouse="WH-A")
    assert "SO-2031" in text and "SO-2039" in text
    assert "SO-2040" not in text and "SHIPPED" not in text


def test_list_orders_newest_first_and_truncated(call):
    text = call("list_orders")
    assert text.index("SO-2040") < text.index("SO-2031")
    assert "Truncated: showing 20 of 25." in text


def test_list_orders_no_match(call):
    assert call("list_orders", status="READY", warehouse="WH-C") == "No orders match those filters."


# --- Bad input and safety ---


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("check_stock", {"sku": "SKU-9999"}, "SKU-9999 not found. Did you mean SKU-"),
        ("check_stock", {"sku": ""}, "SKU (empty) not found."),
        ("check_stock", {"sku": "SKU-1042", "warehouse": "WH-Z"}, "Use one of: WH-A, WH-B, WH-C"),
        ("find_low_stock", {"warehouse": "nowhere"}, "Warehouse NOWHERE not found"),
        ("find_low_stock", {"limit": 0}, "limit must be at least 1"),
        ("search_skus", {"query": "  "}, "query is empty"),
        ("search_skus", {"query": "box", "category": "Food"}, "Use one of: Electrical"),
        ("stock_movement_history", {"sku": "SKU-1"}, "not found"),
        ("stock_movement_history", {"sku": "SKU-1042", "days": 0}, "days must be between"),
        ("get_order_status", {"order_id": "SO-2099"}, "SO-2099 not found. Did you mean SO-"),
        ("list_orders", {"status": "LOST"}, "Use one of: OPEN, PICKING"),
        ("list_orders", {"warehouse": "x' OR '1'='1"}, "not found"),
    ],
)
def test_bad_input_gives_a_helpful_message(call, tool, arguments, message):
    with pytest.raises(ToolError) as error:
        call(tool, **arguments)
    assert message in str(error.value)
    assert "SKU SKU" not in str(error.value)


def test_missing_database_says_how_to_create_it(call, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "missing.db")
    with pytest.raises(ToolError, match="uv run scripts/seed.py"):
        call("find_low_stock")


def test_connection_is_read_only(database):
    with db.read_only() as conn, pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("UPDATE stock SET qty_on_hand = 0")

"""Checks on the generated demo data: consistent, except for what is planted."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date

import pytest
from seed import REORDER_LEVEL, TABLES, build_dataset, write_database

AS_OF = date(2026, 1, 31)


@pytest.fixture(scope="module", params=[42, 1, 7])
def data(request):
    return build_dataset(request.param, AS_OF)


def stock_by_location(data):
    return {(sku, wh): (on_hand, res) for sku, wh, on_hand, res in data.tables["stock"]}


def test_same_seed_gives_same_data():
    assert build_dataset(42, AS_OF) == build_dataset(42, AS_OF)
    assert build_dataset(42, AS_OF) != build_dataset(43, AS_OF)


def test_sizes(data):
    sizes = {table: len(rows) for table, rows in data.tables.items()}
    assert (sizes["warehouses"], sizes["skus"], sizes["stock"]) == (3, 40, 120)
    assert sizes["orders"] == 25


def test_only_planted_ledger_mismatch(data):
    ledger = defaultdict(int)
    for _, sku, wh, _, qty, *_ in data.tables["movements"]:
        ledger[sku, wh] += qty
        assert ledger[sku, wh] >= 0, f"{sku} in {wh} went negative"
    gaps = {
        key: on_hand - ledger[key]
        for key, (on_hand, _) in stock_by_location(data).items()
        if on_hand != ledger[key]
    }
    assert gaps == {("SKU-3305", "WH-B"): 15}


def test_only_planted_reservation_leak(data):
    orders = {row[0]: row for row in data.tables["orders"]}
    expected = defaultdict(int)
    for order_id, sku, ordered, picked in data.tables["order_lines"]:
        if orders[order_id][3] in ("OPEN", "PICKING"):
            expected[sku, orders[order_id][2]] += ordered - picked
    gaps = {
        key: reserved - expected[key]
        for key, (_, reserved) in stock_by_location(data).items()
        if reserved != expected[key]
    }
    assert gaps == {("SKU-2210", "WH-B"): 25}


def test_only_planted_movement_anomalies(data):
    movements = data.tables["movements"]
    repeats = Counter((ref, sku, wh, type_) for _, sku, wh, type_, _, ref, *_ in movements)
    assert [key for key, n in repeats.items() if n > 1] == [
        ("GRN-0315", "SKU-2104", "WH-C", "RECEIPT")
    ]

    transfers = defaultdict(list)
    for _, _, _, type_, qty, ref, *_ in movements:
        if type_.startswith("TRANSFER"):
            transfers[ref].append(qty)
    assert {ref: q for ref, q in transfers.items() if sum(q) != 0} == {"TR-0007": [-40]}

    unexplained = [
        (sku, wh, qty)
        for _, sku, wh, type_, qty, _, reason, *_ in movements
        if type_ == "ADJUSTMENT" and not reason
    ]
    assert unexplained == [("SKU-4410", "WH-A", -60)]

    out_of_hours = [row for row in movements if not 7 <= int(row[8][11:13]) < 19]
    assert [row[1] for row in out_of_hours] == ["SKU-4410"]


def test_picks_match_order_lines(data):
    picks = {(ref, sku): -qty for _, sku, _, t, qty, ref, *_ in data.tables["movements"]
             if t == "PICK"}  # fmt: skip
    lines = {(order_id, sku): picked for order_id, sku, _, picked in data.tables["order_lines"]
             if picked}  # fmt: skip
    assert picks == lines


def test_low_stock_is_only_what_the_demo_needs(data):
    low = {
        key
        for key, (on_hand, reserved) in stock_by_location(data).items()
        if on_hand - reserved <= REORDER_LEVEL[key[0]]
    }
    assert low == {
        ("SKU-1042", "WH-A"),
        ("SKU-1015", "WH-A"),
        ("SKU-1027", "WH-B"),
        ("SKU-1033", "WH-C"),
        ("SKU-1036", "WH-C"),
        ("SKU-2210", "WH-B"),  # side effect of the reservation leak
    }


def test_demo_transfer_fixes_sku_1042(data):
    on_hand, reserved = stock_by_location(data)["SKU-1042", "WH-A"]
    assert on_hand < 30  # SO-2031 needs 30
    assert on_hand - reserved + 50 > REORDER_LEVEL["SKU-1042"]


def test_cycle_count_shows_duplicate_receipt(data):
    variances = {
        (sku, wh): counted - system
        for _, sku, wh, counted, system, *_ in data.tables["cycle_counts"]
        if counted != system
    }
    assert variances == {("SKU-2104", "WH-C"): -30, ("SKU-1036", "WH-C"): -18}


def test_nothing_is_dated_on_or_after_as_of(data):
    stamps = [row[8] for row in data.tables["movements"]]
    stamps += [stamp for row in data.tables["orders"] for stamp in row[4:6]]
    stamps += [row[5] for row in data.tables["cycle_counts"]]
    assert max(stamps) < AS_OF.isoformat()
    for *_, created, updated in data.tables["orders"]:
        assert created <= updated


def test_write_database_resets_existing_data(data, tmp_path):
    path = tmp_path / "var" / "warehouse.db"
    write_database(data, path)
    write_database(data, path)
    with closing(sqlite3.connect(path)) as conn:
        for table in TABLES:
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            assert count == len(data.tables[table])

"""Create (or reset) the synthetic demo database.

    uv run scripts/seed.py [--seed 42] [--as-of YYYY-MM-DD]

build_dataset() is pure: it returns every row without touching the disk.
write_database() and write_issues() then save the result.

Data ends the day before --as-of (default: today), so "last 14 days" always has
something in it. The same --seed and --as-of always give the same data.
Timestamps are warehouse local time; working hours are 07:00-19:00.
"""

import argparse
import json
import random
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

from warehouse_assistant import config

SCHEMA = [
    """CREATE TABLE warehouses (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        city TEXT NOT NULL
    )""",
    """CREATE TABLE skus (
        sku TEXT PRIMARY KEY,
        description TEXT NOT NULL,
        category TEXT NOT NULL,
        unit TEXT NOT NULL,
        reorder_level INTEGER NOT NULL CHECK (reorder_level >= 0)
    )""",
    """CREATE TABLE stock (
        sku TEXT NOT NULL REFERENCES skus (sku),
        warehouse_code TEXT NOT NULL REFERENCES warehouses (code),
        qty_on_hand INTEGER NOT NULL CHECK (qty_on_hand >= 0),
        qty_reserved INTEGER NOT NULL CHECK (qty_reserved >= 0),
        PRIMARY KEY (sku, warehouse_code)
    )""",
    """CREATE TABLE movements (
        id INTEGER PRIMARY KEY,
        sku TEXT NOT NULL REFERENCES skus (sku),
        warehouse_code TEXT NOT NULL REFERENCES warehouses (code),
        type TEXT NOT NULL
            CHECK (type IN ('RECEIPT', 'PICK', 'TRANSFER_IN', 'TRANSFER_OUT', 'ADJUSTMENT')),
        qty INTEGER NOT NULL,
        reference TEXT NOT NULL,
        reason TEXT,
        created_by TEXT NOT NULL,
        ts TEXT NOT NULL
    )""",
    """CREATE TABLE orders (
        order_id TEXT PRIMARY KEY,
        customer TEXT NOT NULL,
        warehouse_code TEXT NOT NULL REFERENCES warehouses (code),
        status TEXT NOT NULL
            CHECK (status IN ('OPEN', 'PICKING', 'READY', 'SHIPPED', 'CANCELLED')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE order_lines (
        order_id TEXT NOT NULL REFERENCES orders (order_id),
        sku TEXT NOT NULL REFERENCES skus (sku),
        qty_ordered INTEGER NOT NULL CHECK (qty_ordered > 0),
        qty_picked INTEGER NOT NULL CHECK (qty_picked BETWEEN 0 AND qty_ordered),
        PRIMARY KEY (order_id, sku)
    )""",
    """CREATE TABLE cycle_counts (
        id INTEGER PRIMARY KEY,
        sku TEXT NOT NULL REFERENCES skus (sku),
        warehouse_code TEXT NOT NULL REFERENCES warehouses (code),
        counted_qty INTEGER NOT NULL,
        system_qty_at_count INTEGER NOT NULL,
        counted_at TEXT NOT NULL,
        counted_by TEXT NOT NULL
    )""",
    "CREATE INDEX idx_movements_sku ON movements (sku, warehouse_code, ts)",
    "CREATE INDEX idx_movements_reference ON movements (reference)",
    "CREATE INDEX idx_order_lines_sku ON order_lines (sku)",
]

# Parents before children, so inserts satisfy the foreign keys.
TABLES = ["warehouses", "skus", "stock", "movements", "orders", "order_lines", "cycle_counts"]

WAREHOUSES = [
    ("WH-A", "Alder Point", "Port Maren"),
    ("WH-B", "Birchfield", "Eastvale"),
    ("WH-C", "Cedar Yard", "Lowmere"),
]
WAREHOUSE_CODES = [w[0] for w in WAREHOUSES]

# sku, description, category, unit, reorder level
SKUS = [
    ("SKU-1003", "Cardboard box, small", "Packaging", "each", 60),
    ("SKU-1008", "Cardboard box, medium", "Packaging", "each", 50),
    ("SKU-1015", "Cardboard box, large", "Packaging", "each", 30),
    ("SKU-1021", "Bubble wrap roll, 50 m", "Packaging", "roll", 20),
    ("SKU-1027", "Packing tape, clear", "Packaging", "roll", 45),
    ("SKU-1033", "Packing tape, fragile print", "Packaging", "roll", 30),
    ("SKU-1036", "Kraft paper roll", "Packaging", "roll", 25),
    ("SKU-1042", "Stretch film, 500 mm", "Packaging", "roll", 40),
    ("SKU-1049", "Stretch film, 100 mm", "Packaging", "roll", 25),
    ("SKU-1056", "Pallet corner protector", "Packaging", "pack", 20),
    ("SKU-1804", "Hex bolt M8 x 40", "Fasteners", "box", 30),
    ("SKU-1812", "Hex bolt M10 x 60", "Fasteners", "box", 30),
    ("SKU-1825", "Hex nut M8", "Fasteners", "box", 40),
    ("SKU-1831", "Flat washer M8", "Fasteners", "box", 40),
    ("SKU-1846", "Wood screw 4 x 50", "Fasteners", "box", 35),
    ("SKU-1853", "Self-tapping screw 5 x 25", "Fasteners", "box", 25),
    ("SKU-1869", "Wall anchor, nylon", "Fasteners", "box", 20),
    ("SKU-1877", "Threaded rod M12, 1 m", "Fasteners", "each", 15),
    ("SKU-2104", "LED panel light, 40 W", "Electrical", "each", 20),
    ("SKU-2118", "LED bulb E27, 9 W", "Electrical", "each", 40),
    ("SKU-2126", "Extension lead, 5 m", "Electrical", "each", 20),
    ("SKU-2139", "Cable tie, 200 mm", "Electrical", "pack", 35),
    ("SKU-2153", "Junction box, IP65", "Electrical", "each", 15),
    ("SKU-2167", "Circuit breaker, 16 A", "Electrical", "each", 15),
    ("SKU-2210", "Emergency exit sign", "Electrical", "each", 5),
    ("SKU-2224", "Motion sensor, ceiling", "Electrical", "each", 10),
    ("SKU-3301", "Claw hammer, 450 g", "Tools", "each", 15),
    ("SKU-3305", "Cordless drill, 18 V", "Tools", "each", 10),
    ("SKU-3312", "Screwdriver set, 6 pc", "Tools", "set", 15),
    ("SKU-3320", "Adjustable wrench, 250 mm", "Tools", "each", 15),
    ("SKU-3334", "Tape measure, 8 m", "Tools", "each", 25),
    ("SKU-3341", "Utility knife", "Tools", "each", 30),
    ("SKU-3358", "Spirit level, 600 mm", "Tools", "each", 10),
    ("SKU-4402", "Safety helmet, white", "Safety", "each", 20),
    ("SKU-4410", "Work gloves, size L", "Safety", "pair", 50),
    ("SKU-4417", "Work gloves, size M", "Safety", "pair", 50),
    ("SKU-4425", "Safety glasses, clear", "Safety", "each", 30),
    ("SKU-4433", "Hi-vis vest, size L", "Safety", "each", 25),
    ("SKU-4448", "Ear defenders", "Safety", "each", 15),
    ("SKU-4456", "First aid kit, 20 person", "Safety", "each", 8),
]
REORDER_LEVEL = {row[0]: row[4] for row in SKUS}

CUSTOMERS = [
    "Fernhollow Outfitters",
    "Quillstone Hardware",
    "Marrowby Fitouts",
    "Tidewick Supplies",
    "Oskerby Builders",
    "Lanternmoor Trading",
    "Pebblewright Homes",
    "Vantry & Sorrel",
]
STAFF = ["mira.holt", "jonas.wick", "tessa.brand", "dev.arlen", "pia.southgate"]
LEGACY_USER = "legacy-sync"  # the "older integration" behind the planted issues

# SKUs whose history is fully scripted. Random activity never touches them.
SCRIPTED_SKUS = {
    "SKU-1015", "SKU-1027", "SKU-1033", "SKU-1036", "SKU-1042",
    "SKU-1877", "SKU-2104", "SKU-2210", "SKU-3305", "SKU-4410",
}  # fmt: skip

# Final on-hand quantity for the scripted SKUs in WH-A, WH-B, WH-C.
SCRIPTED_ON_HAND = {
    "SKU-1015": (18, 85, 70),  # low in WH-A
    "SKU-1027": (110, 26, 95),  # low in WH-B
    "SKU-1033": (75, 90, 12),  # low in WH-C
    "SKU-1036": (60, 65, 14),  # low in WH-C, because of a write-off
    "SKU-1042": (24, 220, 75),  # low in WH-A, plenty in WH-B
    "SKU-1877": (22, 95, 48),
    "SKU-2104": (52, 61, 96),
    "SKU-2210": (28, 40, 31),
    "SKU-3305": (33, 47, 29),  # ledger quantity; WH-B on hand is edited below
    "SKU-4410": (90, 140, 125),
}
LEDGER_MISMATCH_QTY = 15

# number, warehouse, status, created (days before as-of), scripted lines.
# Every order also gets random lines, except those in SCRIPTED_LINES_ONLY.
ORDERS = [
    (2016, "WH-B", "SHIPPED", 26, {}),
    (2017, "WH-B", "CANCELLED", 24, {"SKU-2210": 25}),  # planted: RESERVATION_LEAK
    (2018, "WH-A", "SHIPPED", 23, {}),
    (2019, "WH-C", "SHIPPED", 21, {}),
    (2020, "WH-A", "SHIPPED", 20, {}),
    (2021, "WH-B", "SHIPPED", 18, {}),
    (2022, "WH-C", "SHIPPED", 17, {}),
    (2023, "WH-C", "CANCELLED", 15, {}),  # cancelled correctly: nothing left reserved
    (2024, "WH-B", "SHIPPED", 14, {"SKU-1027": 55}),
    (2025, "WH-A", "SHIPPED", 12, {"SKU-1015": 40}),
    (2026, "WH-A", "SHIPPED", 8, {"SKU-1042": 45}),
    (2027, "WH-A", "SHIPPED", 7, {"SKU-1042": 60}),
    (2028, "WH-A", "SHIPPED", 6, {"SKU-1042": 50}),
    (2029, "WH-C", "SHIPPED", 6, {"SKU-1033": 38}),
    (2030, "WH-B", "SHIPPED", 5, {}),
    (2031, "WH-A", "OPEN", 4, {"SKU-1042": 30}),  # 24 on hand, so 6 short
    (2032, "WH-C", "SHIPPED", 4, {}),
    (2033, "WH-A", "READY", 4, {}),
    (2034, "WH-B", "READY", 3, {}),
    (2035, "WH-C", "PICKING", 3, {}),
    (2036, "WH-A", "PICKING", 3, {}),
    (2037, "WH-B", "OPEN", 2, {}),
    (2038, "WH-C", "OPEN", 2, {}),
    (2039, "WH-A", "OPEN", 2, {}),
    (2040, "WH-B", "OPEN", 1, {"SKU-2210": 30}),  # blocked by the SO-2017 leak
]
SCRIPTED_LINES_ONLY = {2017, 2040}

ADJUSTMENT_REASONS = [
    (-1, "Damaged in handling"),
    (-1, "Used as sample"),
    (1, "Found during bin tidy-up"),
]

OPENING_DAY = 30
FIRST_RECEIPT_DAY = 28
NUM_RECEIPTS = 60
NUM_TRANSFERS = 12
NUM_ADJUSTMENTS = 8
NUM_CLEAN_COUNTS = 12


@dataclass
class Movement:
    sku: str
    warehouse: str
    type: str
    qty: int  # signed: + in, - out
    reference: str
    reason: str | None
    created_by: str
    ts: datetime


@dataclass
class Dataset:
    tables: dict[str, list[tuple]]
    issues: list[dict]


def build_dataset(seed: int, as_of: date) -> Dataset:
    """Generate every row of the demo database, without writing anything."""
    rng = random.Random(seed)
    random_skus = [row[0] for row in SKUS if row[0] not in SCRIPTED_SKUS]
    movements: list[Movement] = []

    def at(days_ago: int, hour: int, minute: int = 0) -> datetime:
        return datetime.combine(as_of - timedelta(days=days_ago), time(hour, minute))

    def add(sku, warehouse, type_, qty, reference, ts, reason=None, by=None):
        movements.append(
            Movement(sku, warehouse, type_, qty, reference, reason, by or rng.choice(STAFF), ts)
        )

    # --- Orders and their picks ---
    orders, order_lines = [], []
    reserved: dict[tuple[str, str], int] = defaultdict(int)
    for index, (number, warehouse, status, day, scripted) in enumerate(ORDERS):
        order_id = f"SO-{number}"
        lines = dict(scripted)
        if number not in SCRIPTED_LINES_ONLY:
            for sku in rng.sample(random_skus, rng.randint(2, 4)):
                lines[sku] = rng.randint(4, 24)

        # Same-day orders are created in order_id order.
        created = at(day, 8 + sum(1 for o in ORDERS[:index] if o[3] == day), rng.randint(0, 59))
        updated = created
        if status == "SHIPPED":
            updated = at(day - 2, rng.randint(13, 17), rng.randint(0, 59))
        elif status in ("READY", "PICKING"):
            updated = at(day - 1, 16, rng.randint(0, 59))
        elif status == "CANCELLED":
            updated = at(day - 3, 11, rng.randint(0, 59))

        for position, (sku, ordered) in enumerate(lines.items()):
            picked = 0
            if status in ("SHIPPED", "READY"):
                picked = ordered
            elif status == "PICKING":
                picked = ordered if position == 0 else ordered // 2 if position == 1 else 0
            order_lines.append((order_id, sku, ordered, picked))
            if picked:
                pick_ts = at(day - 1, 9 + position, rng.randint(0, 59))
                add(sku, warehouse, "PICK", -picked, order_id, pick_ts)
            if status in ("OPEN", "PICKING"):
                reserved[sku, warehouse] += ordered - picked

        customer = rng.choice(CUSTOMERS)
        orders.append((order_id, customer, warehouse, status, str(created), str(updated)))

    # --- Receipts, numbered in time order so that the planted one is GRN-0315 ---
    receipts = [
        (at(rng.randint(2, FIRST_RECEIPT_DAY), rng.randint(8, 16), rng.randint(0, 59)),
         rng.choice(random_skus), rng.choice(WAREHOUSE_CODES), rng.randint(10, 40), None)
        for _ in range(NUM_RECEIPTS)
    ]  # fmt: skip
    receipts.append((at(13, 10, 20), "SKU-1042", "WH-B", 120, None))
    duplicate_ts = at(10, 14, 5)
    planted_receipt = (duplicate_ts, "SKU-2104", "WH-C", 30, LEGACY_USER)
    receipts.append(planted_receipt)
    receipts.sort(key=lambda r: r[0])
    first_number = 315 - receipts.index(planted_receipt)
    for offset, (ts, sku, warehouse, qty, by) in enumerate(receipts):
        add(sku, warehouse, "RECEIPT", qty, f"GRN-{first_number + offset:04d}", ts, by=by)

    # --- Transfers, also numbered in time order; TR-0007 is the planted half transfer ---
    for number in range(1, NUM_TRANSFERS + 1):
        reference = f"TR-{number:04d}"
        day = 27 - 2 * number  # TR-0001 is 25 days ago, TR-0007 13, TR-0012 3
        if number == 7:
            half_transfer_ts = at(day, 15, 40)
            add("SKU-1877", "WH-B", "TRANSFER_OUT", -40, reference, half_transfer_ts,
                by=LEGACY_USER)  # fmt: skip
            continue
        source, target = rng.sample(WAREHOUSE_CODES, 2)
        sku, qty = rng.choice(random_skus), rng.randint(8, 30)
        add(sku, source, "TRANSFER_OUT", -qty, reference, at(day, 9, rng.randint(0, 59)))
        add(sku, target, "TRANSFER_IN", qty, reference, at(day - 1, 14, rng.randint(0, 59)))

    # --- Adjustments, in time order ---
    adjustments = []
    for _ in range(NUM_ADJUSTMENTS):
        sign, reason = rng.choice(ADJUSTMENT_REASONS)
        ts = at(rng.randint(2, 27), rng.randint(8, 17), rng.randint(0, 59))
        sku, warehouse = rng.choice(random_skus), rng.choice(WAREHOUSE_CODES)
        adjustments.append((ts, sku, warehouse, sign * rng.randint(1, 6), reason, None))
    write_off_ts = at(9, 16, 40)
    adjustments.append(
        (write_off_ts, "SKU-1036", "WH-C", -18, "Water damage found at cycle count", None)
    )
    unexplained_ts = at(8, 23, 47)
    adjustments.append((unexplained_ts, "SKU-4410", "WH-A", -60, None, LEGACY_USER))
    adjustments.sort(key=lambda a: a[0])
    for number, (ts, sku, warehouse, qty, reason, by) in enumerate(adjustments, start=1):
        reference = f"ADJ-{number:04d}"
        add(sku, warehouse, "ADJUSTMENT", qty, reference, ts, reason=reason, by=by)
        if ts == unexplained_ts:
            unexplained_ref = reference

    # --- Opening balances: whatever makes the ledger end at the wanted quantity ---
    by_location: dict[tuple[str, str], list[Movement]] = defaultdict(list)
    for movement in sorted(movements, key=lambda m: m.ts):
        by_location[movement.sku, movement.warehouse].append(movement)

    on_hand: dict[tuple[str, str], int] = {}
    for sku in REORDER_LEVEL:
        for position, warehouse in enumerate(WAREHOUSE_CODES):
            running, lowest = 0, 0
            for movement in by_location[sku, warehouse]:
                running += movement.qty
                lowest = min(lowest, running)
            if sku in SCRIPTED_SKUS:
                target = SCRIPTED_ON_HAND[sku][position]
                if (sku, warehouse) == ("SKU-2104", "WH-C"):
                    target -= 30  # the duplicate receipt, added below, brings it back up
                opening = target - running
            else:
                target = reserved[sku, warehouse] + REORDER_LEVEL[sku] + rng.randint(15, 90)
                # Never let the balance dip below zero part-way through the month.
                opening = max(target - running, 5 - lowest)
            on_hand[sku, warehouse] = opening + running
            reference = f"OB-{warehouse[-1]}-{sku[-4:]}"
            add(sku, warehouse, "ADJUSTMENT", opening, reference, at(OPENING_DAY, 7),
                reason="Opening balance", by="system")  # fmt: skip

    # --- Planted: DUPLICATE_RECEIPT (the same receipt posted again two minutes later) ---
    add("SKU-2104", "WH-C", "RECEIPT", 30, "GRN-0315", duplicate_ts + timedelta(minutes=2),
        by=LEGACY_USER)  # fmt: skip
    on_hand["SKU-2104", "WH-C"] += 30

    # --- Planted: RESERVATION_LEAK (SO-2017 was cancelled but never released) ---
    reserved["SKU-2210", "WH-B"] += 25

    # --- Planted: LEDGER_MISMATCH (on hand edited directly, with no movement) ---
    ledger_qty = on_hand["SKU-3305", "WH-B"]
    on_hand["SKU-3305", "WH-B"] += LEDGER_MISMATCH_QTY

    movements.sort(key=lambda m: m.ts)

    # --- Cycle counts ---
    def ledger_at(sku: str, warehouse: str, ts: datetime) -> int:
        return sum(
            m.qty for m in movements if (m.sku, m.warehouse) == (sku, warehouse) and m.ts <= ts
        )

    counts = [("SKU-2104", "WH-C", at(3, 10, 30), -30), ("SKU-1036", "WH-C", at(9, 16, 10), -18)]
    locations = [(sku, warehouse) for sku in random_skus for warehouse in WAREHOUSE_CODES]
    for sku, warehouse in rng.sample(locations, NUM_CLEAN_COUNTS):
        ts = at(rng.randint(2, 25), rng.randint(8, 17), rng.randint(0, 59))
        counts.append((sku, warehouse, ts, 0))
    counts.sort(key=lambda c: c[2])
    cycle_counts = []
    for number, (sku, warehouse, ts, variance) in enumerate(counts, start=1):
        system_qty = ledger_at(sku, warehouse, ts)
        counted = system_qty + variance
        cycle_counts.append(
            (number, sku, warehouse, counted, system_qty, str(ts), rng.choice(STAFF))
        )

    issues = [
        {
            "type": "DUPLICATE_RECEIPT",
            "sku": "SKU-2104",
            "warehouse": "WH-C",
            "references": ["GRN-0315"],
            "evidence": {
                "receipt_qty": 30,
                "times_posted": 2,
                "first_posted_at": str(duplicate_ts),
                "cycle_count_variance": -30,
            },
        },
        {
            "type": "HALF_TRANSFER",
            "sku": "SKU-1877",
            "warehouse": "WH-B",
            "references": ["TR-0007"],
            "evidence": {
                "transfer_out_qty": 40,
                "transfer_out_at": str(half_transfer_ts),
                "missing_side": "TRANSFER_IN",
                "intended_destination": "WH-A",
            },
        },
        {
            "type": "RESERVATION_LEAK",
            "sku": "SKU-2210",
            "warehouse": "WH-B",
            "references": ["SO-2017", "SO-2040"],
            "evidence": {
                "leaked_qty": 25,
                "qty_reserved": reserved["SKU-2210", "WH-B"],
                "expected_reserved": reserved["SKU-2210", "WH-B"] - 25,
                "cancelled_order": "SO-2017",
                "blocked_order": "SO-2040",
            },
        },
        {
            "type": "LEDGER_MISMATCH",
            "sku": "SKU-3305",
            "warehouse": "WH-B",
            "references": [],
            "evidence": {
                "qty_on_hand": ledger_qty + LEDGER_MISMATCH_QTY,
                "ledger_qty": ledger_qty,
                "gap": LEDGER_MISMATCH_QTY,
            },
        },
        {
            "type": "UNEXPLAINED_ADJUSTMENT",
            "sku": "SKU-4410",
            "warehouse": "WH-A",
            "references": [unexplained_ref],
            "evidence": {"qty": -60, "reason": None, "adjusted_at": str(unexplained_ts)},
        },
    ]

    tables = {
        "warehouses": list(WAREHOUSES),
        "skus": list(SKUS),
        "stock": [(*key, qty, reserved.get(key, 0)) for key, qty in on_hand.items()],
        "movements": [
            (number, m.sku, m.warehouse, m.type, m.qty, m.reference, m.reason, m.created_by,
             str(m.ts))
            for number, m in enumerate(movements, start=1)
        ],
        "orders": orders,
        "order_lines": order_lines,
        "cycle_counts": cycle_counts,
    }  # fmt: skip
    return Dataset(tables, issues)


def write_database(dataset: Dataset, path: Path) -> None:
    """Replace the demo tables in one transaction, so a failure keeps the old data."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in reversed(TABLES):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            for statement in SCHEMA:
                conn.execute(statement)
            for table in TABLES:
                rows = dataset.tables[table]
                placeholders = ", ".join("?" * len(rows[0]))
                conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def write_issues(dataset: Dataset, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dataset.issues, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or reset the demo database.")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=date.today(),
        help="demo 'today' as YYYY-MM-DD; data ends the day before (default: today)",
    )
    args = parser.parse_args()

    dataset = build_dataset(args.seed, args.as_of)
    issues_path = config.DB_PATH.with_name("issues.json")
    write_database(dataset, config.DB_PATH)
    write_issues(dataset, issues_path)

    print(f"Seeded {config.DB_PATH} (seed {args.seed}, as of {args.as_of})")
    for table in TABLES:
        print(f"  {table:<13}{len(dataset.tables[table]):>5} rows")
    print(f"Planted issues: {issues_path}")


if __name__ == "__main__":
    main()

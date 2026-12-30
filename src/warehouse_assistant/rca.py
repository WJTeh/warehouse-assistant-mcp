"""Root cause analysis queries, all read-only.

These return facts, never conclusions: the client reasons over them.
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass

LARGE_ADJUSTMENT = 20  # units; larger ones are expected to have a reason

# Anomaly type -> what it means. Also shown by the glossary resource.
ANOMALY_TYPES = {
    "DUPLICATE_REFERENCE": (
        "The same reference was posted more than once for the same SKU, warehouse and type."
    ),
    "TRANSFER_MISMATCH": (
        "A transfer has only its OUT side or only its IN side, or the two quantities differ."
    ),
    "NEGATIVE_STOCK": "The quantity on hand is below zero.",
    "UNEXPLAINED_ADJUSTMENT": f"An adjustment of more than {LARGE_ADJUSTMENT} units has no reason.",
    "LEDGER_MISMATCH": "The quantity on hand differs from the ledger quantity.",
    "RESERVATION_MISMATCH": "The reserved quantity differs from the expected reserved quantity.",
}


@dataclass
class Anomaly:
    type: str
    sku: str
    warehouse: str
    references: str
    fact: str


def ledger(
    conn: sqlite3.Connection, sku: str | None = None, warehouse: str | None = None
) -> list[sqlite3.Row]:
    """On hand against the sum of all movements."""
    return conn.execute(
        """SELECT st.sku, st.warehouse_code, st.qty_on_hand,
                  COALESCE(SUM(m.qty), 0) AS ledger_qty,
                  st.qty_on_hand - COALESCE(SUM(m.qty), 0) AS gap
           FROM stock st
           LEFT JOIN movements m ON m.sku = st.sku AND m.warehouse_code = st.warehouse_code
           WHERE (:sku IS NULL OR st.sku = :sku)
             AND (:warehouse IS NULL OR st.warehouse_code = :warehouse)
           GROUP BY st.sku, st.warehouse_code
           ORDER BY st.sku, st.warehouse_code""",
        {"sku": sku, "warehouse": warehouse},
    ).fetchall()


def reservations(
    conn: sqlite3.Connection, sku: str | None = None, warehouse: str | None = None
) -> list[sqlite3.Row]:
    """Reserved against what OPEN and PICKING orders still need."""
    return conn.execute(
        """WITH expected AS (
               SELECT ol.sku, o.warehouse_code, SUM(ol.qty_ordered - ol.qty_picked) AS qty
               FROM order_lines ol JOIN orders o ON o.order_id = ol.order_id
               WHERE o.status IN ('OPEN', 'PICKING')
               GROUP BY ol.sku, o.warehouse_code
           )
           SELECT st.sku, st.warehouse_code, st.qty_reserved,
                  COALESCE(e.qty, 0) AS expected_reserved,
                  st.qty_reserved - COALESCE(e.qty, 0) AS gap
           FROM stock st
           LEFT JOIN expected e ON e.sku = st.sku AND e.warehouse_code = st.warehouse_code
           WHERE (:sku IS NULL OR st.sku = :sku)
             AND (:warehouse IS NULL OR st.warehouse_code = :warehouse)
           ORDER BY st.sku, st.warehouse_code""",
        {"sku": sku, "warehouse": warehouse},
    ).fetchall()


def unpicked_orders(conn: sqlite3.Connection, sku: str, warehouse: str | None) -> list[sqlite3.Row]:
    """Orders of any status with a quantity of this SKU that was never picked."""
    return conn.execute(
        """SELECT o.order_id, o.warehouse_code, o.status, ol.qty_ordered, ol.qty_picked,
                  ol.qty_ordered - ol.qty_picked AS unpicked, o.updated_at
           FROM order_lines ol JOIN orders o ON o.order_id = ol.order_id
           WHERE ol.sku = :sku AND ol.qty_picked < ol.qty_ordered
             AND (:warehouse IS NULL OR o.warehouse_code = :warehouse)
           ORDER BY o.order_id""",
        {"sku": sku, "warehouse": warehouse},
    ).fetchall()


def cycle_counts(
    conn: sqlite3.Connection, sku: str | None, warehouse: str | None, since: str
) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT counted_at, sku, warehouse_code, counted_qty, system_qty_at_count,
                  counted_qty - system_qty_at_count AS variance, counted_by
           FROM cycle_counts
           WHERE counted_at >= :since
             AND (:sku IS NULL OR sku = :sku)
             AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY counted_at DESC, id DESC""",
        {"sku": sku, "warehouse": warehouse, "since": since},
    ).fetchall()


def transfer_references(conn: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT reference FROM movements"
            " WHERE type IN ('TRANSFER_OUT', 'TRANSFER_IN') ORDER BY reference"
        )
    ]


def transfer_movements(conn: sqlite3.Connection, reference: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM movements
           WHERE reference = ? AND type IN ('TRANSFER_OUT', 'TRANSFER_IN') ORDER BY ts, id""",
        (reference,),
    ).fetchall()


def timeline(
    conn: sqlite3.Connection,
    sku: str | None,
    order_id: str | None,
    warehouse: str | None,
    start: str,
    end: str,
) -> list[tuple[str, str, str, str, str]]:
    """Events as (time, event, warehouse, reference, detail), oldest first.

    Every filter narrows the result. Cycle counts don't belong to an order, so they
    are left out when order_id is given.
    """
    params = {"sku": sku, "order_id": order_id, "warehouse": warehouse, "start": start, "end": end}
    events = []

    for row in conn.execute(
        """SELECT * FROM movements
           WHERE ts BETWEEN :start AND :end
             AND (:sku IS NULL OR sku = :sku)
             AND (:order_id IS NULL OR reference = :order_id)
             AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY id""",
        params,
    ):
        reason = f", reason: {row['reason']}" if row["reason"] else ""
        if row["type"] == "ADJUSTMENT" and not reason:
            reason = ", no reason given"
        detail = f"{row['qty']:+d} x {row['sku']} by {row['created_by']}{reason}"
        events.append((row["ts"], row["type"], row["warehouse_code"], row["reference"], detail))

    for row in conn.execute(
        """SELECT o.*, COUNT(*) AS line_count, SUM(ol.qty_ordered) AS ordered,
                  SUM(ol.qty_picked) AS picked
           FROM orders o JOIN order_lines ol ON ol.order_id = o.order_id
           WHERE (:sku IS NULL OR ol.sku = :sku)
             AND (:order_id IS NULL OR o.order_id = :order_id)
             AND (:warehouse IS NULL OR o.warehouse_code = :warehouse)
           GROUP BY o.order_id ORDER BY o.order_id""",
        params,
    ):
        what = sku or f"units on {row['line_count']} lines"
        created = f"{row['ordered']} x {what} ordered by {row['customer']}"
        place, ref = row["warehouse_code"], row["order_id"]
        if start <= row["created_at"] <= end:
            events.append((row["created_at"], "ORDER_CREATED", place, ref, created))
        # Only the latest status is stored, so earlier changes can't be shown.
        if row["updated_at"] != row["created_at"] and start <= row["updated_at"] <= end:
            status = f"{row['picked']} of {row['ordered']} x {what} picked"
            events.append((row["updated_at"], f"ORDER_{row['status']}", place, ref, status))

    if order_id is None:
        for row in cycle_counts(conn, sku, warehouse, start):
            if row["counted_at"] <= end:
                detail = (
                    f"{row['sku']}: counted {row['counted_qty']}, system "
                    f"{row['system_qty_at_count']}, variance {row['variance']:+d}"
                )
                events.append(
                    (row["counted_at"], "CYCLE_COUNT", row["warehouse_code"], "-", detail)
                )

    return sorted(events, key=lambda event: event[0])


def anomalies(conn: sqlite3.Connection, warehouse: str | None, since: str) -> list[Anomaly]:
    """Facts that break a rule. `since` limits movements; stock is always checked as it is now."""
    found = []

    for row in conn.execute(
        """SELECT reference, sku, warehouse_code, type, COUNT(*) AS times, SUM(qty) AS total,
                  MIN(ts) AS first_ts, MAX(ts) AS last_ts
           FROM movements
           GROUP BY reference, sku, warehouse_code, type
           HAVING COUNT(*) > 1 AND MAX(ts) >= :since
              AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY reference""",
        {"warehouse": warehouse, "since": since},
    ):
        fact = (
            f"{row['type']} posted {row['times']} times, {row['total']:+d} in total "
            f"({row['first_ts']} to {row['last_ts']})"
        )
        found.append(
            Anomaly(
                "DUPLICATE_REFERENCE", row["sku"], row["warehouse_code"], row["reference"], fact
            )
        )

    # Group before filtering, so a filter never hides one side of a good transfer.
    transfers = defaultdict(list)
    for row in conn.execute(
        """SELECT * FROM movements WHERE type IN ('TRANSFER_OUT', 'TRANSFER_IN')
           ORDER BY reference, id"""
    ):
        transfers[row["reference"], row["sku"]].append(row)
    for (reference, sku), sides in transfers.items():
        places = sorted({row["warehouse_code"] for row in sides})
        types = {row["type"] for row in sides}
        if len(types) == 2 and sum(row["qty"] for row in sides) == 0:
            continue
        if max(row["ts"] for row in sides) < since or (warehouse and warehouse not in places):
            continue
        fact = "; ".join(
            f"{row['type']} {row['qty']:+d} at {row['warehouse_code']} on {row['ts']}"
            for row in sides
        )
        for missing in sorted({"TRANSFER_OUT", "TRANSFER_IN"} - types):
            fact += f"; no {missing}"
        found.append(Anomaly("TRANSFER_MISMATCH", sku, ", ".join(places), reference, fact))

    for row in conn.execute(
        """SELECT sku, warehouse_code, qty_on_hand FROM stock
           WHERE qty_on_hand < 0 AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY sku, warehouse_code""",
        {"warehouse": warehouse},
    ):
        fact = f"On hand is {row['qty_on_hand']}"
        found.append(Anomaly("NEGATIVE_STOCK", row["sku"], row["warehouse_code"], "-", fact))

    for row in conn.execute(
        """SELECT * FROM movements
           WHERE type = 'ADJUSTMENT' AND ABS(qty) > :large AND TRIM(COALESCE(reason, '')) = ''
             AND ts >= :since AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY ts, id""",
        {"large": LARGE_ADJUSTMENT, "warehouse": warehouse, "since": since},
    ):
        fact = f"Adjusted by {row['qty']:+d} on {row['ts']} by {row['created_by']}, no reason given"
        found.append(
            Anomaly(
                "UNEXPLAINED_ADJUSTMENT", row["sku"], row["warehouse_code"], row["reference"], fact
            )
        )

    for row in ledger(conn, warehouse=warehouse):
        if row["gap"]:
            fact = f"On hand {row['qty_on_hand']}, ledger {row['ledger_qty']}, gap {row['gap']:+d}"
            found.append(Anomaly("LEDGER_MISMATCH", row["sku"], row["warehouse_code"], "-", fact))

    for row in reservations(conn, warehouse=warehouse):
        if row["gap"]:
            fact = (
                f"Reserved {row['qty_reserved']}, expected {row['expected_reserved']}, "
                f"gap {row['gap']:+d}"
            )
            found.append(
                Anomaly("RESERVATION_MISMATCH", row["sku"], row["warehouse_code"], "-", fact)
            )

    return found

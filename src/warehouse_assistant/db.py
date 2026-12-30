"""Database access: connections, input checks and the inventory queries."""

import difflib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

from fastmcp.exceptions import ToolError

from warehouse_assistant import audit, config

ORDER_STATUSES = ("OPEN", "PICKING", "READY", "SHIPPED", "CANCELLED")


class InputError(ToolError):
    """Bad input. FastMCP passes the message to the client unchanged."""


@contextmanager
def read_only() -> Iterator[sqlite3.Connection]:
    """Open the database in SQLite's read-only mode."""
    if not config.DB_PATH.is_file():
        raise ToolError(
            f"Database not found at {config.DB_PATH}. Create it with: uv run scripts/seed.py"
        )
    uri = f"{config.DB_PATH.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


# --- Input checks: each returns the clean value or raises InputError ---


def find_code(kind: str, value: str, known: list[str]) -> str:
    code = value.strip().upper()
    if code in known:
        return code
    message = f"{code or f'{kind} (empty)'} not found."
    close = difflib.get_close_matches(code, known, n=1)
    if close:
        message += f" Did you mean {close[0]}?"
    raise InputError(message)


def find_sku(conn: sqlite3.Connection, sku: str) -> sqlite3.Row:
    rows = {row["sku"]: row for row in conn.execute("SELECT * FROM skus ORDER BY sku")}
    return rows[find_code("SKU", sku, list(rows))]


def find_order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    rows = {row["order_id"]: row for row in conn.execute("SELECT * FROM orders ORDER BY order_id")}
    return rows[find_code("Order", order_id, list(rows))]


def check_warehouse(conn: sqlite3.Connection, warehouse: str | None) -> str | None:
    """None means every warehouse."""
    if warehouse is None:
        return None
    known = [row["code"] for row in conn.execute("SELECT code FROM warehouses ORDER BY code")]
    code = warehouse.strip().upper()
    if code not in known:
        raise InputError(f"Warehouse {code or '(empty)'} not found. Use one of: {', '.join(known)}")
    return code


def check_days(days: int) -> str:
    """Return the timestamp that many days ago."""
    if not 1 <= days <= 3650:
        raise InputError("days must be between 1 and 3650.")
    return (datetime.now() - timedelta(days=days)).isoformat(" ", "seconds")


def check_time(name: str, value: str | None, default: str, end_of_day: bool = False) -> str:
    """Accept YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS]. A bare end date covers that whole day."""
    if value is None:
        return default
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo:
        raise InputError(f"{name} must be YYYY-MM-DD or YYYY-MM-DD HH:MM, in warehouse local time.")
    if end_of_day and len(text) <= 10:
        moment = moment.replace(hour=23, minute=59, second=59)
    return moment.isoformat(" ", "seconds")


def check_category(conn: sqlite3.Connection, category: str | None) -> str | None:
    if category is None:
        return None
    known = [row[0] for row in conn.execute("SELECT DISTINCT category FROM skus ORDER BY 1")]
    for name in known:
        if name.lower() == category.strip().lower():
            return name
    raise InputError(f"Category '{category}' not found. Use one of: {', '.join(known)}")


def check_status(status: str | None) -> str | None:
    if status is None:
        return None
    clean = status.strip().upper()
    if clean not in ORDER_STATUSES:
        raise InputError(f"Status '{status}' is not valid. Use one of: {', '.join(ORDER_STATUSES)}")
    return clean


# --- Queries. An optional filter is skipped when its parameter is NULL. ---


def stock_for_sku(conn: sqlite3.Connection, sku: str, warehouse: str | None) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT warehouse_code, qty_on_hand, qty_reserved,
                  qty_on_hand - qty_reserved AS available
           FROM stock
           WHERE sku = :sku AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY warehouse_code""",
        {"sku": sku, "warehouse": warehouse},
    ).fetchall()


def low_stock(conn: sqlite3.Connection, warehouse: str | None) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT st.sku, sk.description, st.warehouse_code, st.qty_on_hand, st.qty_reserved,
                  st.qty_on_hand - st.qty_reserved AS available, sk.reorder_level,
                  sk.reorder_level - (st.qty_on_hand - st.qty_reserved) AS below_by
           FROM stock st JOIN skus sk ON sk.sku = st.sku
           WHERE st.qty_on_hand - st.qty_reserved <= sk.reorder_level
             AND (:warehouse IS NULL OR st.warehouse_code = :warehouse)
           ORDER BY below_by DESC, st.sku, st.warehouse_code""",
        {"warehouse": warehouse},
    ).fetchall()


def search_skus(conn: sqlite3.Connection, query: str, category: str | None) -> list[sqlite3.Row]:
    """SKUs whose code or description contains every word of the query."""
    words = [word.lower() for word in query.split()]
    rows = conn.execute(
        "SELECT * FROM skus WHERE (:category IS NULL OR category = :category) ORDER BY sku",
        {"category": category},
    )
    return [
        row
        for row in rows
        if all(word in f"{row['sku']} {row['description']}".lower() for word in words)
    ]


def movements_since(
    conn: sqlite3.Connection, sku: str, warehouse: str | None, since: str
) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM movements
           WHERE sku = :sku AND ts >= :since
             AND (:warehouse IS NULL OR warehouse_code = :warehouse)
           ORDER BY ts DESC, id DESC""",
        {"sku": sku, "warehouse": warehouse, "since": since},
    ).fetchall()


def latest_movement_ts(conn: sqlite3.Connection, sku: str, warehouse: str | None) -> str | None:
    return conn.execute(
        """SELECT MAX(ts) FROM movements
           WHERE sku = :sku AND (:warehouse IS NULL OR warehouse_code = :warehouse)""",
        {"sku": sku, "warehouse": warehouse},
    ).fetchone()[0]


def order_lines(conn: sqlite3.Connection, order_id: str) -> list[sqlite3.Row]:
    """Order lines with what is left to pick and the stock that can cover it.

    qty_reserved already includes this order's own open quantity, so that is taken
    out to get reserved_for_others. Otherwise an order would compete with itself.
    """
    return conn.execute(
        """WITH line AS (
               SELECT ol.sku, sk.description, ol.qty_ordered, ol.qty_picked,
                      CASE WHEN o.status IN ('OPEN', 'PICKING')
                           THEN ol.qty_ordered - ol.qty_picked ELSE 0 END AS to_pick,
                      COALESCE(st.qty_on_hand, 0) AS qty_on_hand,
                      COALESCE(st.qty_reserved, 0) AS qty_reserved
               FROM order_lines ol
               JOIN orders o ON o.order_id = ol.order_id
               JOIN skus sk ON sk.sku = ol.sku
               LEFT JOIN stock st ON st.sku = ol.sku AND st.warehouse_code = o.warehouse_code
               WHERE ol.order_id = ?
           ), cover AS (
               SELECT *, MAX(qty_reserved - to_pick, 0) AS reserved_for_others FROM line
           )
           SELECT *,
                  MAX(to_pick - MAX(qty_on_hand - reserved_for_others, 0), 0) AS shortfall
           FROM cover ORDER BY sku""",
        (order_id,),
    ).fetchall()


def orders(
    conn: sqlite3.Connection, status: str | None, warehouse: str | None
) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT o.*, COUNT(ol.sku) AS line_count,
                  SUM(ol.qty_ordered) AS qty_ordered, SUM(ol.qty_picked) AS qty_picked
           FROM orders o JOIN order_lines ol ON ol.order_id = o.order_id
           WHERE (:status IS NULL OR o.status = :status)
             AND (:warehouse IS NULL OR o.warehouse_code = :warehouse)
           GROUP BY o.order_id
           ORDER BY o.created_at DESC, o.order_id DESC""",
        {"status": status, "warehouse": warehouse},
    ).fetchall()


def warehouses(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT code, name, city FROM warehouses ORDER BY code").fetchall()


# --- Transfers: the only code that changes data ---

FIRST_TRANSFER_NUMBER = 101  # seeded transfers use lower numbers


@contextmanager
def _write_transaction() -> Iterator[sqlite3.Connection]:
    """One transaction: commit at the end, or roll everything back on any error."""
    uri = f"{config.DB_PATH.resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # Take the write lock before reading, so stock can't change after it is checked.
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def available(conn: sqlite3.Connection, sku: str, warehouse: str) -> int:
    rows = stock_for_sku(conn, sku, warehouse)
    return rows[0]["available"] if rows else 0


def check_transfer_stock(conn: sqlite3.Connection, sku: str, source: str, qty: int) -> None:
    on_offer = available(conn, sku, source)
    if qty > on_offer:
        raise InputError(
            f"Not enough stock: {source} has {on_offer} of {sku} available, "
            f"but {qty} were requested. Nothing was changed."
        )


def _next_transfer_reference(conn: sqlite3.Connection) -> str:
    last = conn.execute(
        "SELECT MAX(CAST(SUBSTR(reference, 4) AS INTEGER)) FROM movements"
        " WHERE reference LIKE 'TR-%'"
    ).fetchone()[0]
    return f"TR-{max((last or 0) + 1, FIRST_TRANSFER_NUMBER):04d}"


def transfer(sku: str, source: str, target: str, qty: int, reason: str) -> str:
    """Move stock in one transaction and return the transfer reference."""
    with _write_transaction() as conn:
        # Checked again here: stock may have moved while the user was deciding.
        check_transfer_stock(conn, sku, source, qty)
        reference = _next_transfer_reference(conn)
        now = datetime.now().isoformat(" ", "seconds")
        for warehouse, type_, change in (
            (source, "TRANSFER_OUT", -qty),
            (target, "TRANSFER_IN", qty),
        ):
            updated = conn.execute(
                "UPDATE stock SET qty_on_hand = qty_on_hand + ?"
                " WHERE sku = ? AND warehouse_code = ?",
                (change, sku, warehouse),
            )
            if updated.rowcount != 1:
                raise InputError(f"{sku} has no stock record in {warehouse}. Nothing was changed.")
            conn.execute(
                "INSERT INTO movements"
                " (sku, warehouse_code, type, qty, reference, reason, created_by, ts)"
                " VALUES (?, ?, ?, ?, ?, ?, 'warehouse-assistant', ?)",
                (sku, warehouse, type_, change, reference, reason, now),
            )
        # Written before the commit: if the audit log fails, the transfer rolls back too.
        audit.write(
            "create_transfer",
            reference=reference,
            sku=sku,
            from_warehouse=source,
            to_warehouse=target,
            qty=qty,
            reason=reason,
        )
    return reference

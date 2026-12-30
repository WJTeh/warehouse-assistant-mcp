"""FastMCP app: tools, resources and prompts."""

import argparse
import logging
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Annotated

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError
from pydantic import Field

from warehouse_assistant import config, db, rca

logger = logging.getLogger(__name__)

mcp = FastMCP(
    name="warehouse-assistant",
    instructions=(
        "Answers questions about a fictional warehouse's inventory and orders. "
        "Codes look like WH-A (warehouse), SKU-1042 (item) and SO-2031 (order). "
        "Available stock is on hand minus reserved; it is negative when orders have "
        "reserved more than there is. To investigate a problem, gather evidence with the "
        "reconcile, count, reservation, transfer, timeline and anomaly tools. They return "
        "facts only, so state the cause yourself and cite the evidence."
    ),
)

# output_schema=None: send the text once, without a structured copy of it.
read_only_tool = mcp.tool(
    annotations={"readOnlyHint": True, "openWorldHint": False}, output_schema=None
)


def _table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    lines = [headers, ["---"] * len(headers), *rows]
    return "\n".join("| " + " | ".join(str(cell) for cell in line) + " |" for line in lines)


def _cap(rows: list, limit: int) -> tuple[list, str]:
    """Return the rows to show, and a note if some were left out."""
    if limit < 1:
        raise db.InputError("limit must be at least 1.")
    shown = rows[: min(limit, config.MAX_ROWS)]
    if len(shown) == len(rows):
        return shown, ""
    return shown, f"\n\nTruncated: showing {len(shown)} of {len(rows)}."


@read_only_tool
def check_stock(sku: str, warehouse: str | None = None) -> str:
    """Show on hand, reserved and available stock for one SKU, per warehouse."""
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)
        rows = db.stock_for_sku(conn, item["sku"], db.check_warehouse(conn, warehouse))
    if not rows:
        return f"{item['sku']} has no stock record there."
    cells = [tuple(row) for row in rows]
    if len(cells) > 1:
        cells.append(("Total", *(sum(column) for column in list(zip(*cells, strict=True))[1:])))
    return (
        f"{item['sku']} {item['description']} "
        f"(unit: {item['unit']}, reorder level: {item['reorder_level']} per warehouse)\n\n"
        + _table(["Warehouse", "On hand", "Reserved", "Available"], cells)
    )


@read_only_tool
def find_low_stock(warehouse: str | None = None, limit: int = 20) -> str:
    """List SKUs whose available stock is at or below their reorder level, worst first."""
    with db.read_only() as conn:
        code = db.check_warehouse(conn, warehouse)
        rows = db.low_stock(conn, code)
    shown, note = _cap(rows, limit)
    place = code or "any warehouse"
    if not rows:
        return f"No SKUs are at or below their reorder level in {place}."
    headers = ["SKU", "Description", "Warehouse", "On hand", "Reserved", "Available",
               "Reorder level", "Below by"]  # fmt: skip
    return f"Low stock in {place}: {len(rows)}\n\n{_table(headers, shown)}{note}"


@read_only_tool
def search_skus(query: str, category: str | None = None) -> str:
    """Find SKUs by words in their description or by part of their code."""
    if not query.strip():
        raise db.InputError("query is empty. Give part of a SKU code or description.")
    with db.read_only() as conn:
        category = db.check_category(conn, category)
        rows = db.search_skus(conn, query, category)
    if not rows:
        return f"No SKUs match '{query}'" + (f" in {category}." if category else ".")
    shown, note = _cap(rows, config.MAX_ROWS)
    return _table(["SKU", "Description", "Category", "Unit", "Reorder level"], shown) + note


@read_only_tool
def stock_movement_history(sku: str, warehouse: str | None = None, days: int = 14) -> str:
    """List recent stock movements for one SKU, newest first, with a total per type.

    Quantities are signed: positive is stock in, negative is stock out.
    """
    since = db.check_days(days)
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)["sku"]
        code = db.check_warehouse(conn, warehouse)
        rows = db.movements_since(conn, item, code, since)
        latest = db.latest_movement_ts(conn, item, code)
    where = f"{item} in {code or 'all warehouses'}"
    if not rows:
        hint = f" The latest one was at {latest}." if latest else ""
        return f"No movements for {where} in the last {days} days.{hint}"

    totals: dict[str, list[int]] = defaultdict(list)
    for row in rows:
        totals[row["type"]].append(row["qty"])
    summary = [(type_, len(qtys), f"{sum(qtys):+d}") for type_, qtys in sorted(totals.items())]
    summary.append(("Net change", len(rows), f"{sum(row['qty'] for row in rows):+d}"))

    shown, note = _cap(rows, config.MAX_ROWS)
    detail = [
        (row["ts"], row["warehouse_code"], row["type"], f"{row['qty']:+d}", row["reference"],
         row["reason"] or "-", row["created_by"])
        for row in shown
    ]  # fmt: skip
    return (
        f"Movements for {where}, last {days} days\n\n"
        + _table(["Type", "Count", "Total qty"], summary)
        + "\n\n"
        + _table(["Time", "Warehouse", "Type", "Qty", "Reference", "Reason", "By"], detail)
        + note
    )


@read_only_tool
def get_order_status(order_id: str) -> str:
    """Show an order and its lines, with any shortfall against the stock it can use.

    Shortfall is what is left to pick, minus on-hand stock not reserved for others.
    """
    with db.read_only() as conn:
        order = db.find_order(conn, order_id)
        lines = db.order_lines(conn, order["order_id"])
    header = (
        f"{order['order_id']} for {order['customer']}\n"
        f"Status: {order['status']} | Warehouse: {order['warehouse_code']} | "
        f"Created: {order['created_at']} | Updated: {order['updated_at']}\n\n"
    )
    if order["status"] not in ("OPEN", "PICKING"):
        return header + _table(
            ["SKU", "Description", "Ordered", "Picked"],
            [(ln["sku"], ln["description"], ln["qty_ordered"], ln["qty_picked"]) for ln in lines],
        )
    columns = {
        "sku": "SKU",
        "description": "Description",
        "qty_ordered": "Ordered",
        "qty_picked": "Picked",
        "to_pick": "To pick",
        "qty_on_hand": "On hand",
        "reserved_for_others": "Reserved for others",
        "shortfall": "Shortfall",
    }
    short = sum(1 for line in lines if line["shortfall"])
    return (
        header
        + _table(list(columns.values()), [[line[key] for key in columns] for line in lines])
        + f"\n\nLines with a shortfall: {short} of {len(lines)}"
    )


@read_only_tool
def list_orders(status: str | None = None, warehouse: str | None = None, limit: int = 20) -> str:
    """List orders, newest first. Status: OPEN, PICKING, READY, SHIPPED or CANCELLED."""
    status = db.check_status(status)
    with db.read_only() as conn:
        rows = db.orders(conn, status, db.check_warehouse(conn, warehouse))
    shown, note = _cap(rows, limit)
    if not rows:
        return "No orders match those filters."
    headers = ["Order", "Customer", "Warehouse", "Status", "Created", "Updated", "Lines",
               "Units ordered", "Units picked"]  # fmt: skip
    return _table(headers, shown) + note


# --- Root cause analysis tools: facts and evidence, never conclusions ---


@read_only_tool
def reconcile_stock(sku: str, warehouse: str | None = None) -> str:
    """Compare on hand with the ledger quantity (the sum of all movements), per warehouse."""
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)["sku"]
        rows = rca.ledger(conn, item, db.check_warehouse(conn, warehouse))
    cells = [
        (row["warehouse_code"], row["qty_on_hand"], row["ledger_qty"], f"{row['gap']:+d}")
        for row in rows
    ]
    return f"On hand vs ledger for {item}\n\n" + _table(
        ["Warehouse", "On hand", "Ledger", "Gap"], cells
    )


@read_only_tool
def compare_cycle_count(
    sku: str | None = None, warehouse: str | None = None, days: int = 30
) -> str:
    """List recent cycle counts, newest first: counted vs system quantity, with the variance.

    A negative variance means fewer units were counted than the system had at that time.
    """
    since = db.check_days(days)
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)["sku"] if sku is not None else None
        rows = rca.cycle_counts(conn, item, db.check_warehouse(conn, warehouse), since)
    if not rows:
        return f"No cycle counts match in the last {days} days."
    shown, note = _cap(rows, config.MAX_ROWS)
    cells = [(*tuple(row)[:5], f"{row['variance']:+d}", row["counted_by"]) for row in shown]
    headers = ["Counted at", "SKU", "Warehouse", "Counted", "System", "Variance", "By"]
    return _table(headers, cells) + note


@read_only_tool
def trace_timeline(
    sku: str | None = None,
    order_id: str | None = None,
    warehouse: str | None = None,
    from_: Annotated[str | None, Field(alias="from")] = None,
    to: str | None = None,
) -> str:
    """Merge movements, transfers, order events and cycle counts into one timeline, oldest first.

    Give at least one of sku, order_id or warehouse; each one narrows the result.
    To see which orders affect a SKU, use sku without order_id.
    from and to take YYYY-MM-DD or YYYY-MM-DD HH:MM.
    """
    if sku is None and order_id is None and warehouse is None:
        raise db.InputError("Give at least one of sku, order_id or warehouse.")
    start = db.check_time("from", from_, default="0001-01-01 00:00:00")
    end = db.check_time("to", to, default="9999-12-31 23:59:59", end_of_day=True)
    if start > end:
        raise db.InputError("from must not be later than to.")
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)["sku"] if sku is not None else None
        order = db.find_order(conn, order_id)["order_id"] if order_id is not None else None
        code = db.check_warehouse(conn, warehouse)
        events = rca.timeline(conn, item, order, code, start, end)
    if not events:
        return "No events match those filters."
    note = ""
    if len(events) > config.MAX_ROWS:
        note = (
            f"\n\nTruncated: showing the latest {config.MAX_ROWS} of {len(events)} events. "
            "Use from and to for earlier ones."
        )
    return _table(["Time", "Event", "Warehouse", "Reference", "Detail"],
                  events[-config.MAX_ROWS :]) + note  # fmt: skip


@read_only_tool
def check_transfer(reference: str) -> str:
    """Show both sides of a transfer: found or missing, quantities, and whether they match."""
    with db.read_only() as conn:
        code = db.find_code("Transfer", reference, rca.transfer_references(conn))
        rows = rca.transfer_movements(conn, code)
    cells = []
    totals = {}
    for side in ("TRANSFER_OUT", "TRANSFER_IN"):
        found = [row for row in rows if row["type"] == side]
        totals[side] = sum(row["qty"] for row in found)
        for row in found:
            cells.append((side, "found", row["sku"], row["warehouse_code"], f"{row['qty']:+d}",
                          row["ts"], row["created_by"]))  # fmt: skip
        if not found:
            cells.append((side, "MISSING", "-", "-", "-", "-", "-"))
    match = "yes" if totals["TRANSFER_OUT"] == -totals["TRANSFER_IN"] else "no"
    headers = ["Side", "Status", "SKU", "Warehouse", "Qty", "Time", "By"]
    text = f"Transfer {code}\n\n{_table(headers, cells)}\n\nBoth sides match: {match}"
    if len({row["type"] for row in rows}) == 1:
        text += "\nThe warehouse for the missing side is not recorded."
    return text


@read_only_tool
def check_reservations(sku: str, warehouse: str | None = None) -> str:
    """Compare reserved stock with what OPEN and PICKING orders still need, and list the orders.

    Where the two differ, closed orders that were never fully picked are listed as well.
    """
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)["sku"]
        code = db.check_warehouse(conn, warehouse)
        rows = rca.reservations(conn, item, code)
        orders = rca.unpicked_orders(conn, item, code)
    gaps = {row["warehouse_code"] for row in rows if row["gap"]}
    active = [row for row in orders if row["status"] in ("OPEN", "PICKING")]
    closed = [row for row in orders if row not in active and row["warehouse_code"] in gaps]

    text = f"Reservations for {item}\n\n" + _table(
        ["Warehouse", "Reserved", "Expected", "Gap"],
        [(row["warehouse_code"], row["qty_reserved"], row["expected_reserved"], f"{row['gap']:+d}")
         for row in rows],
    )  # fmt: skip
    headers = ["Order", "Warehouse", "Status", "Ordered", "Picked", "Not picked", "Updated"]
    for title, group in (
        ("Orders that should hold stock (OPEN or PICKING)", active),
        ("Closed orders with unpicked units, which should hold nothing", closed),
    ):
        if group:
            shown, note = _cap(group, config.MAX_ROWS)
            text += f"\n\n{title}\n\n{_table(headers, shown)}{note}"
    return text


@read_only_tool
def find_anomalies(warehouse: str | None = None, days: int = 30, limit: int = 20) -> str:
    """List records that break a rule, such as duplicate references or one-sided transfers.

    days limits the movements that are checked. Stock levels are always checked as they are now.
    The glossary://inventory resource explains each type.
    """
    since = db.check_days(days)
    with db.read_only() as conn:
        code = db.check_warehouse(conn, warehouse)
        found = rca.anomalies(conn, code, since)
    shown, note = _cap(found, limit)
    place = code or "all warehouses"
    if not found:
        return f"No anomalies found in {place}."
    cells = [(a.type, a.sku, a.warehouse, a.references, a.fact) for a in shown]
    headers = ["Type", "SKU", "Warehouse", "References", "Fact"]
    return f"Anomalies in {place}: {len(found)}\n\n{_table(headers, cells)}{note}"


# --- The only tool that changes data ---


@mcp.tool(
    annotations={"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
    output_schema=None,
)
async def create_transfer(
    sku: str, from_warehouse: str, to_warehouse: str, qty: int, reason: str, ctx: Context
) -> str:
    """Move stock between two warehouses. The user is asked to approve before anything changes."""
    reason = " ".join(reason.split())  # one line, so it can't imitate the prompt's other lines
    if not reason:
        raise db.InputError("reason is empty. Say why the stock is being moved.")
    if len(reason) > 200:
        raise db.InputError("reason is too long. Keep it to 200 characters.")
    if qty <= 0:
        raise db.InputError("qty must be more than 0.")
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)
        code = item["sku"]
        source = db.check_warehouse(conn, from_warehouse)
        target = db.check_warehouse(conn, to_warehouse)
        if source == target:
            raise db.InputError("from_warehouse and to_warehouse must be different.")
        db.check_transfer_stock(conn, code, source, qty)
        source_now = db.available(conn, code, source)
        target_now = db.available(conn, code, target)

    question = (
        f"Move {qty} x {code} ({item['description']}) from {source} to {target}?\n"
        f"Reason: {reason}\n"
        f"{source} available: {source_now} -> {source_now - qty}\n"
        f"{target} available: {target_now} -> {target_now + qty}"
    )
    try:
        answer = await ctx.elicit(question, response_type=None)
    except McpError as error:
        logger.warning("Approval prompt failed: %s", error)
        raise ToolError(
            "This client could not show the approval prompt, so nothing was changed. "
            "Use a client that supports MCP elicitation."
        ) from error
    if answer.action != "accept":
        outcome = "declined" if answer.action == "decline" else "cancelled"
        return f"The user {outcome} the transfer. Nothing was changed."

    try:
        reference = db.transfer(code, source, target, qty, reason)
    except (sqlite3.Error, OSError) as error:
        logger.exception("Transfer failed")
        raise ToolError(f"The transfer failed and was rolled back: {error}") from error

    with db.read_only() as conn:
        rows = [row for row in db.stock_for_sku(conn, code, None)
                if row["warehouse_code"] in (source, target)]  # fmt: skip
    return f"Transfer {reference} done: {qty} x {code} from {source} to {target}.\n\n" + _table(
        ["Warehouse", "On hand", "Reserved", "Available"], rows
    )


# --- Resources ---


@mcp.resource("warehouse://list", mime_type="text/markdown")
def warehouse_list() -> str:
    """All warehouses."""
    with db.read_only() as conn:
        return "# Warehouses\n\n" + _table(["Code", "Name", "City"], db.warehouses(conn))


@mcp.resource("sku://{sku}", mime_type="text/markdown")
def sku_details(sku: str) -> str:
    """One SKU's details and its stock in every warehouse."""
    with db.read_only() as conn:
        item = db.find_sku(conn, sku)
        rows = db.stock_for_sku(conn, item["sku"], None)
    return (
        f"# {item['sku']}: {item['description']}\n\n"
        f"- Category: {item['category']}\n"
        f"- Unit: {item['unit']}\n"
        f"- Reorder level: {item['reorder_level']} per warehouse\n\n"
        + _table(["Warehouse", "On hand", "Reserved", "Available"], rows)
    )


@mcp.resource("glossary://inventory", mime_type="text/markdown")
def glossary() -> str:
    """What the stock quantities and anomaly types mean."""
    return (
        "# Inventory glossary\n\n"
        "- **On hand**: units the system says are in the warehouse.\n"
        "- **Reserved**: on-hand units held for orders.\n"
        "- **Available**: on hand minus reserved. Negative when more is reserved than is there.\n"
        "- **Ledger quantity**: the sum of all movements for a SKU in a warehouse. "
        "It should equal on hand.\n"
        "- **Expected reserved**: units still to pick on OPEN and PICKING orders. "
        "It should equal reserved.\n"
        "- **Variance**: counted quantity minus system quantity at a cycle count.\n\n"
        "## Anomaly types\n\n"
        + "\n".join(f"- **{name}**: {text}" for name, text in rca.ANOMALY_TYPES.items())
    )


# --- Prompts ---


@mcp.prompt
def restock_plan(warehouse: str) -> str:
    """Propose transfers that would restock a warehouse, without making them."""
    return f"""Make a restock plan for warehouse {warehouse}.

1. Call find_low_stock for {warehouse}.
2. For each low SKU, call check_stock to find spare stock in the other warehouses. Only count \
stock above that warehouse's own reorder level as spare.
3. Propose transfers as a table: SKU, from, to, quantity, available before and after in both \
warehouses, and why.
4. List any SKU that transfers can't fix and needs a new purchase.

This is a proposal only. Do not call create_transfer."""


@mcp.prompt
def order_readiness(order_id: str) -> str:
    """Explain whether an order can ship and what is blocking it."""
    return f"""Can order {order_id} ship?

1. Call get_order_status for {order_id}.
2. For each line with a shortfall, call check_stock to see whether another warehouse could cover \
it, and check_reservations if stock is reserved for others.
3. Start with a clear answer: ready, not ready, or already shipped or cancelled. Then list what is \
blocking each line, with quantities, and the options for fixing it.

Do not change any data."""


@mcp.prompt
def investigate_issue(description: str) -> str:
    """Guide a root cause analysis of an inventory issue."""
    return f"""Investigate this inventory issue and find its root cause:

{description}

1. Restate the symptom. Pick the SKU, warehouse, order or reference to check.
2. Gather evidence with whichever of these are relevant: reconcile_stock, compare_cycle_count, \
check_reservations, check_transfer.
3. Build the timeline with trace_timeline.
4. Call find_anomalies to look for related problems.
5. Answer in this format:

**Symptom** · **Timeline** · **Root cause** · **Evidence** · **Suggested fix** · **Prevention** · \
**Confidence** (high, medium or low)

Cite references, quantities and dates as evidence. If the evidence doesn't support one clear \
cause, say so and list what else to check. Suggest fixes only; do not change any data."""


def main() -> None:
    parser = argparse.ArgumentParser(description="Warehouse Inventory Assistant MCP server.")
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP, not stdio")
    parser.add_argument("--port", type=int, default=8000, help="port for --http (default: 8000)")
    args = parser.parse_args()

    # stdout carries the MCP protocol, so logs must go to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    if args.http:
        # Local only: the server has no authentication.
        mcp.run(transport="http", host="127.0.0.1", port=args.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()

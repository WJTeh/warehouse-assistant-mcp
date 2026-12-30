# Warehouse Inventory Assistant MCP

A small MCP server that lets Claude answer questions about a fictional warehouse, move stock with
your approval, and find the root cause of inventory issues.

All companies, people, SKUs and orders are synthetic.

<!-- Demo GIF, part 1 (inventory assistant): add docs/demo-inventory.gif and link it here. -->
<!-- Demo GIF, part 2 (root cause analysis): add docs/demo-rca.gif and link it here. -->

## Setup

Requires [uv](https://docs.astral.sh/uv/), which also installs Python if needed.

```
uv sync
uv run scripts/seed.py
uv run warehouse-assistant
```

The last command starts the server over stdio, where it waits silently for a client. Press Ctrl+C to
stop it. Normally your MCP client starts it for you.

## Connect a client

Replace `/path/to/warehouse-assistant-mcp` with the full path to this folder. On Windows, write it
with forward slashes, such as `C:/code/warehouse-assistant-mcp`.

### Claude Code

```
claude mcp add warehouse -- uv run --directory /path/to/warehouse-assistant-mcp warehouse-assistant
```

### Claude Desktop

Open **Settings > Developer > Edit Config**, add this, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "warehouse": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/warehouse-assistant-mcp", "warehouse-assistant"]
    }
  }
}
```

If Claude Desktop can't find `uv`, use its full path as the `command`.

`create_transfer` needs a client that supports MCP elicitation, because that is how it asks for your
approval. If a client can't show the prompt, the tool refuses and nothing changes. Everything else
works without it.

### MCP Inspector

Needs a current Node.js release.

```
npx @modelcontextprotocol/inspector uv run warehouse-assistant
```

### Streamable HTTP

```
uv run warehouse-assistant --http --port 8000
claude mcp add --transport http warehouse http://127.0.0.1:8000/mcp
```

There is no authentication, so it only listens on this computer.

## Demo script

Run `uv run scripts/seed.py` first. It resets both parts.

**Part 1: inventory assistant**

1. "Which items are running low in Warehouse A?"
2. "Why is SKU-1042 low? Show me its recent movements."
3. "Is order SO-2031 ready to ship? What's missing?"
4. "Move 50 units of SKU-1042 from Warehouse B to Warehouse A." Approve the prompt.
5. Ask question 1 again: SKU-1042 is no longer low.

**Part 2: root cause analysis**

6. "The cycle count in WH-C found 30 fewer units of SKU-2104 than the system. Why?"
7. "WH-A says it never received the 40 units of SKU-1877 transferred from WH-B. What happened?"
8. "Order SO-2040 can't be picked even though there's stock. Why?"

### Example investigation

Shortened from a real run of question 6 in Claude Code.

> **You:** The cycle count in WH-C found 30 fewer units of SKU-2104 than the system. Why?
>
> *Claude calls `compare_cycle_count`, `reconcile_stock`, `stock_movement_history`,
> `trace_timeline`, `find_anomalies` and `check_reservations`.*
>
> **Claude:** The same receipt, GRN-0315, was most likely posted twice.
>
> | Time | Event | Qty | System balance |
> |---|---|---|---|
> | 2026-11-28 07:00 | Opening balance | +36 | 36 |
> | 2026-12-18 14:05 | Receipt GRN-0315, by `legacy-sync` | +30 | 66 |
> | 2026-12-18 14:07 | Receipt GRN-0315 again, by `legacy-sync` | +30 | 96 |
> | 2026-12-25 10:30 | Cycle count by `dev.arlen` | counted 66 | 96 (variance -30) |
>
> Without the second receipt, the system would show 66, exactly what was counted. Reconciliation
> misses it: on hand and ledger both say 96, because the duplicate is in both.
>
> Check the GRN-0315 delivery note. If it says 30, reverse the second receipt. Don't also post the
> cycle count variance, or you'll remove the 30 units twice.

## How it works

```mermaid
flowchart LR
    client["MCP client<br/>(Claude)"] <-->|"stdio or<br/>Streamable HTTP"| server["server.py<br/>tools, resources, prompts"]
    server --> db["db.py<br/>inventory queries, transfers"]
    server --> rca["rca.py<br/>root cause queries"]
    db -->|"read-only"| sqlite[("var/warehouse.db")]
    rca -->|"read-only"| sqlite
    db -->|"approved transfers only"| sqlite
    db -->|"approved transfers only"| audit["audit.py<br/>var/audit.log"]
    seed["scripts/seed.py"] -->|"creates or resets"| sqlite
```

- **Facts, not conclusions.** The investigation tools return evidence and Claude does the reasoning,
  so there is no `diagnose()` tool.
- **Read-only by default.** Every tool except `create_transfer` opens the database in read-only mode.
- **All or nothing.** A transfer checks stock again after approval, then updates both warehouses, both
  movements and the audit log together. If any step fails, the database is rolled back.

### Tools

| Tool | Returns |
|---|---|
| `check_stock(sku, warehouse?)` | On hand, reserved and available, per warehouse |
| `find_low_stock(warehouse?, limit=20)` | SKUs at or below their reorder level, worst first |
| `search_skus(query, category?)` | SKUs matching a description or code |
| `stock_movement_history(sku, warehouse?, days=14)` | Movements, newest first, with a total per type |
| `get_order_status(order_id)` | Order and lines, with the shortfall per line |
| `list_orders(status?, warehouse?, limit=20)` | Orders matching the filters |
| `reconcile_stock(sku, warehouse?)` | On hand vs the sum of all movements |
| `compare_cycle_count(sku?, warehouse?, days=30)` | Counted vs system quantity |
| `trace_timeline(sku?, order_id?, warehouse?, from?, to?)` | Everything that happened, oldest first |
| `check_transfer(reference)` | Both sides of a transfer, and whether they match |
| `check_reservations(sku, warehouse?)` | Reserved vs what open orders still need |
| `find_anomalies(warehouse?, days=30, limit=20)` | Records that break a rule |
| `create_transfer(sku, from_warehouse, to_warehouse, qty, reason)` | Moves stock, after you approve |

Available stock is on hand minus reserved. It goes negative when orders reserve more than there is.

**Resources:** `warehouse://list`, `sku://{sku}`, `glossary://inventory`

**Prompts:** `restock_plan(warehouse)`, `order_readiness(order_id)`, `investigate_issue(description)`

## Demo data

`scripts/seed.py` creates `var/warehouse.db`, plus `var/issues.json` with the answers to the planted
issues. It keeps `var/audit.log`.

| Option | Default | Meaning |
|---|---|---|
| `--seed` | 42 | Random seed |
| `--as-of` | today | The demo's "today"; data covers the 30 days before it |

The same `--seed` and `--as-of` always give the same data. Seed again before a demo, so that "last 14
days" has something in it.

## Configuration

| Variable | Default |
|---|---|
| `WAREHOUSE_DB_PATH` | `var/warehouse.db` |
| `WAREHOUSE_AUDIT_LOG` | `var/audit.log` |
| `WAREHOUSE_MAX_ROWS` | 50 (most rows any table shows) |

## Development

```
uv run pytest
uv run ruff check
uv run ruff format --check
```

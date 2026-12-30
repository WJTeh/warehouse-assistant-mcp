# Warehouse Inventory Assistant MCP — Project Spec

## 1. Goal

Build a small MCP server that lets Claude:

1. Answer questions about a fictional warehouse's inventory and orders
2. Move stock between warehouses, with the user's approval
3. Investigate inventory issues and find their root cause

It should be buildable over a weekend or two and demoable live in about 5 minutes.

Use synthetic data only. **Do not use real company names, customers, SKUs or code from any employer.**

### Design principle for root cause analysis

Tools return **facts and evidence, never conclusions**. There is no `diagnose()` tool. Claude reasons over the evidence in the conversation, so every step is visible, and every tool stays simple and testable.

### Demo script it must support

**Part 1: inventory assistant**
1. "Which items are running low in Warehouse A?"
2. "Why is SKU-1042 low? Show me its recent movements."
3. "Is order SO-2031 ready to ship? What's missing?"
4. "Move 50 units of SKU-1042 from Warehouse B to Warehouse A." → approval prompt → stock updates
5. Repeat question 1 and show that SKU-1042 is no longer low

**Part 2: root cause analysis**
6. "The cycle count in WH-C found 30 fewer units of SKU-2104 than the system. Why?" → Claude finds a goods receipt posted twice
7. "WH-A says it never received the 40 units of SKU-1877 transferred from WH-B. What happened?" → Claude finds a transfer with an OUT side but no IN side
8. "Order SO-2040 can't be picked even though there's stock. Why?" → Claude finds stock still reserved by a cancelled order

## 2. Tech stack

- Python 3.11+, managed with `uv`
- `fastmcp` (2.x)
- SQLite (standard library `sqlite3`)
- `pytest` and `ruff`; GitHub Actions for CI

Ask before adding any other dependency.

## 3. Repository layout

```
warehouse-assistant-mcp/
├── SPEC.md
├── README.md
├── pyproject.toml
├── src/warehouse_assistant/
│   ├── server.py        # FastMCP app: tools, resources, prompts
│   ├── db.py            # connection, queries, transactions
│   ├── rca.py           # root cause analysis queries (read-only)
│   ├── config.py        # DB path and limits from env vars
│   └── audit.py         # JSON-lines audit log
├── scripts/
│   └── seed.py          # creates var/warehouse.db
└── tests/
```

`var/` is gitignored and holds `warehouse.db`, `audit.log` and `issues.json`.

## 4. Data (`scripts/seed.py`)

Deterministic (`--seed` flag, default 42). Running it again resets the database, so the demo can be repeated.

### Schema

| Table | Columns |
|---|---|
| `warehouses` | `code` (WH-A, WH-B, WH-C), `name`, `city` |
| `skus` | `sku`, `description`, `category`, `unit`, `reorder_level` |
| `stock` | `sku`, `warehouse_code`, `qty_on_hand`, `qty_reserved` (primary key: sku + warehouse) |
| `movements` | `id`, `sku`, `warehouse_code`, `type` (RECEIPT, PICK, TRANSFER_IN, TRANSFER_OUT, ADJUSTMENT), `qty` (signed: + in, − out), `reference`, `reason` (nullable), `created_by`, `ts` |
| `orders` | `order_id`, `customer`, `warehouse_code`, `status` (OPEN, PICKING, READY, SHIPPED, CANCELLED), `created_at`, `updated_at` |
| `order_lines` | `order_id`, `sku`, `qty_ordered`, `qty_picked` |
| `cycle_counts` | `id`, `sku`, `warehouse_code`, `counted_qty`, `system_qty_at_count`, `counted_at`, `counted_by` |

Definitions:
- Available stock = `qty_on_hand - qty_reserved`
- Ledger quantity = sum of `movements.qty` for that SKU and warehouse
- Expected reserved = sum of `qty_ordered - qty_picked` over order lines whose order is OPEN or PICKING

### Normal seed contents

- 3 warehouses, ~40 SKUs, ~30 days of movements, ~25 orders, fictional customers and staff names
- Every movement after the opening balance is consistent unless planted below

### Planted cases: inventory demo (Part 1)

- `SKU-1042` is below its reorder level in WH-A because of several large picks last week, and WH-B has plenty
- 3–4 other SKUs are low in different warehouses
- `SO-2031` is OPEN and short on SKU-1042
- One SKU has a negative adjustment with a reason, so "why is this low?" has a second kind of answer

### Planted issues: root cause analysis (Part 2)

Use separate SKUs from Part 1 so the two demos don't interfere. Treat these as bad historic data left by "an older integration", not as bugs in this server.

| Issue | Setup | Clues the agent should find |
|---|---|---|
| `DUPLICATE_RECEIPT` | Receipt `GRN-0315` for 30 × SKU-2104 in WH-C posted twice | Two RECEIPT movements with the same reference; cycle count is 30 below system |
| `HALF_TRANSFER` | Transfer `TR-0007`: TRANSFER_OUT of 40 × SKU-1877 from WH-B, no TRANSFER_IN at WH-A | `check_transfer` shows one side only; WH-A stock never increased |
| `RESERVATION_LEAK` | `SO-2017` was CANCELLED, but its 25 units of SKU-2210 are still in `qty_reserved` | Reserved stock is higher than expected reserved; SO-2040 can't be picked |
| `LEDGER_MISMATCH` | `qty_on_hand` for SKU-3305 in WH-B was edited directly (no movement) | `qty_on_hand` differs from the ledger quantity by 15 |
| `UNEXPLAINED_ADJUSTMENT` | ADJUSTMENT of −60 × SKU-4410 in WH-A with an empty `reason` | Large adjustment, no reason, made outside working hours |

Write the ground truth to `var/issues.json`: issue type, SKU, warehouse, references and key evidence.

## 5. MCP interface

### Tools: inventory (read-only)

| Tool | Returns |
|---|---|
| `check_stock(sku, warehouse?)` | On hand, reserved and available, per warehouse |
| `find_low_stock(warehouse?, limit=20)` | SKUs whose available stock is at or below `reorder_level`, with how far below |
| `search_skus(query, category?)` | SKUs matching a description or code |
| `stock_movement_history(sku, warehouse?, days=14)` | Movements newest first, with a total per type |
| `get_order_status(order_id)` | Order header and lines, with a shortfall per line against available stock |
| `list_orders(status?, warehouse?, limit=20)` | Orders matching the filters |

### Tools: root cause analysis (read-only)

| Tool | Returns |
|---|---|
| `reconcile_stock(sku, warehouse?)` | `qty_on_hand` vs ledger quantity per warehouse, with the gap |
| `compare_cycle_count(sku?, warehouse?, days=30)` | Recent cycle counts: counted vs system quantity, with the variance |
| `trace_timeline(sku?, order_id?, warehouse?, from?, to?)` | Movements, order status changes, transfers and cycle counts merged into one timeline, oldest first |
| `check_transfer(reference)` | Both sides of a transfer: found or missing, quantities, and whether they match |
| `check_reservations(sku, warehouse?)` | `qty_reserved` vs expected reserved, with the orders behind it, including cancelled or shipped orders that still hold stock |
| `find_anomalies(warehouse?, days=30, limit=20)` | Duplicate references, one-sided transfers, negative stock, large adjustments (over 20 units) with no reason, ledger mismatches and reservation mismatches. Each item has a type, the SKU, warehouse, references and a one-line fact |

### Tool that changes data

`create_transfer(sku, from_warehouse, to_warehouse, qty, reason)`

1. Validate: both warehouses exist and differ, `qty` > 0, and the source has enough **available** stock. On failure, return a clear message and change nothing.
2. Ask the user to confirm through MCP elicitation, showing SKU, quantity, from, to, reason, and both warehouses' available stock before and after.
3. On approval, in **one database transaction**: update both `stock` rows and insert TRANSFER_OUT and TRANSFER_IN movements with a shared reference like `TR-0101`. Write an audit entry.
4. On decline or cancel: change nothing and say so.
5. Return the transfer reference and the new stock levels.

No tool fixes RCA issues automatically. Fixes are suggested in Claude's answer only.

### Resources

- `warehouse://list`: warehouses as markdown
- `sku://{sku}`: SKU details and stock in every warehouse
- `glossary://inventory`: definitions of available, reserved, ledger quantity and each anomaly type

### Prompts

- `restock_plan(warehouse)`: find low stock in that warehouse, check other warehouses for spare stock, and propose transfers as a table. It proposes only and does not call `create_transfer`.
- `order_readiness(order_id)`: explain whether an order can ship and what's blocking it
- `investigate_issue(description)`: guides Claude through a root cause analysis:
  1. Restate the symptom and pick the SKU, warehouse, order or reference to check
  2. Gather evidence: `reconcile_stock`, `compare_cycle_count`, `check_reservations` or `check_transfer` as relevant
  3. Build the timeline with `trace_timeline`
  4. Check `find_anomalies` for related problems
  5. Answer in this format: **Symptom · Timeline · Root cause · Evidence · Suggested fix · Prevention · Confidence (high/medium/low)**

  If the evidence doesn't support one clear cause, say so and list what else to check.

## 6. Rules

- Tool outputs are short, readable text or small tables, not raw JSON dumps
- Every tool validates its inputs and returns a helpful message for unknown SKUs, warehouses, orders or references (e.g. "SKU-9999 not found. Did you mean SKU-1049?")
- Cap list outputs and say when they are truncated
- Read-only tools use a read-only connection (`mode=ro`); only `create_transfer` opens a writable one
- Use parameterized SQL everywhere; no tool accepts raw SQL
- Log to stderr, never stdout (stdout carries the MCP protocol)

## 7. Transports and clients

- `stdio` by default; `--http --port 8000` for Streamable HTTP
- README shows the config for Claude Desktop and Claude Code, and how to open the server in MCP Inspector

## 8. Tests

**Inventory**
- Each read-only tool against the seeded database (`--seed 42`), including the Part 1 demo cases
- `create_transfer`: approved, declined, not enough stock, same warehouse, unknown SKU
- After an approved transfer: both stock rows changed, two movements written with the same reference, an audit entry exists, and the total across warehouses is unchanged
- A failed write rolls back fully

**Root cause analysis**
- Each planted issue in `var/issues.json` is found by its matching tool:
  - `DUPLICATE_RECEIPT` → `find_anomalies` and `compare_cycle_count`
  - `HALF_TRANSFER` → `check_transfer("TR-0007")` and `find_anomalies`
  - `RESERVATION_LEAK` → `check_reservations("SKU-2210")`
  - `LEDGER_MISMATCH` → `reconcile_stock("SKU-3305")`
  - `UNEXPLAINED_ADJUSTMENT` → `find_anomalies`
- No false positives: `find_anomalies` reports only the planted issues on a fresh seed
- Transfers made by `create_transfer` never show up as anomalies
- `trace_timeline` returns events in time order across all sources

## 9. Milestones

Stop after each one so I can review:

1. Project setup, `seed.py` (all tables and planted cases), README skeleton
2. Database layer and the inventory read-only tools, plus tests
3. Resources and the `restock_plan` and `order_readiness` prompts; manual check in MCP Inspector
4. `create_transfer` with elicitation, transaction and audit log, plus tests
5. Streamable HTTP flag, CI workflow
6. Root cause analysis: `rca.py`, the six RCA tools, the glossary resource, the `investigate_issue` prompt, and their tests; run demo steps 6–8 in Claude Desktop
7. README polish: Mermaid architecture diagram, 3-command setup, client config, both demo scripts, an example RCA transcript, and space for demo GIFs

## 10. Acceptance criteria

- `uv run scripts/seed.py` then `uv run warehouse-assistant` works on a clean machine
- Every step of both demo scripts in section 1 works in Claude Desktop
- For demo steps 6–8, Claude's answer names the correct root cause and cites the matching evidence (reference, quantities, dates)
- `create_transfer` never changes data without approval, and never makes stock negative
- No RCA tool changes data
- Re-running `seed.py` resets both demos
- All tests pass in CI

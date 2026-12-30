import json
import sqlite3
from contextlib import closing

import pytest
from fastmcp.client.elicitation import ElicitResult
from fastmcp.exceptions import ToolError
from helpers import row_for

from warehouse_assistant import audit, config

MOVE = {
    "sku": "SKU-1042",
    "from_warehouse": "WH-B",
    "to_warehouse": "WH-A",
    "qty": 50,
    "reason": "Restock for SO-2031",
}


class User:
    """Answers the approval prompt and remembers what it said."""

    def __init__(self, action, before_answer=lambda: None):
        self.action, self.before_answer, self.prompts = action, before_answer, []

    async def __call__(self, message, response_type, params, context):
        self.prompts.append(message)
        self.before_answer()
        return ElicitResult(action=self.action, content={} if self.action == "accept" else None)


def dump(path):
    """Every row that a transfer could touch."""
    with closing(sqlite3.connect(path)) as conn:
        return [
            conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in ("stock", "movements")
        ]


def stock(path, sku="SKU-1042"):
    with closing(sqlite3.connect(path)) as conn:
        return dict(
            conn.execute("SELECT warehouse_code, qty_on_hand FROM stock WHERE sku = ?", (sku,))
        )


def test_approved_transfer(call, database):
    before = stock(database)
    user = User("accept")
    text = call("create_transfer", on_elicit=user, **MOVE)

    prompt = user.prompts[0]
    assert "Move 50 x SKU-1042" in prompt and "from WH-B to WH-A" in prompt
    assert "Reason: Restock for SO-2031" in prompt
    assert "WH-B available: 220 -> 170" in prompt and "WH-A available: -6 -> 44" in prompt

    assert "TR-0101" in text
    assert row_for(text, "WH-A") == ["WH-A", "74", "30", "44"]
    after = stock(database)
    assert after == {"WH-A": before["WH-A"] + 50, "WH-B": before["WH-B"] - 50, "WH-C": 75}
    assert sum(after.values()) == sum(before.values())

    with closing(sqlite3.connect(database)) as conn:
        movements = conn.execute(
            "SELECT type, warehouse_code, qty, reason FROM movements"
            " WHERE reference = 'TR-0101' ORDER BY id"
        ).fetchall()
    assert movements == [
        ("TRANSFER_OUT", "WH-B", -50, "Restock for SO-2031"),
        ("TRANSFER_IN", "WH-A", 50, "Restock for SO-2031"),
    ]

    entries = [json.loads(line) for line in config.AUDIT_LOG_PATH.read_text().splitlines()]
    assert len(entries) == 1
    assert entries[0]["reference"] == "TR-0101" and entries[0]["qty"] == 50


def test_transfer_fixes_the_demo_problem(call):
    call("create_transfer", on_elicit=User("accept"), **MOVE)
    assert "SKU-1042" not in call("find_low_stock", warehouse="WH-A")
    assert "Lines with a shortfall: 0 of" in call("get_order_status", order_id="SO-2031")


def test_references_count_up_and_are_not_anomalies(call):
    before = call("find_anomalies")
    call("create_transfer", on_elicit=User("accept"), **MOVE)
    assert "TR-0102" in call("create_transfer", on_elicit=User("accept"), **MOVE)
    assert call("find_anomalies") == before
    assert "Both sides match: yes" in call("check_transfer", reference="TR-0101")


@pytest.mark.parametrize(("action", "word"), [("decline", "declined"), ("cancel", "cancelled")])
def test_not_approved_changes_nothing(call, database, action, word):
    before = dump(database)
    text = call("create_transfer", on_elicit=User(action), **MOVE)
    assert word in text and "Nothing was changed" in text
    assert dump(database) == before
    assert not config.AUDIT_LOG_PATH.exists()


def test_client_without_elicitation_changes_nothing(call, database):
    before = dump(database)
    with pytest.raises(ToolError, match="nothing was changed"):
        call("create_transfer", **MOVE)
    assert dump(database) == before


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"qty": 221}, "Not enough stock: WH-B has 220"),
        ({"from_warehouse": "WH-A", "to_warehouse": "WH-B", "qty": 1}, "WH-A has -6"),
        ({"to_warehouse": "WH-B"}, "must be different"),
        ({"sku": "SKU-9999"}, "SKU-9999 not found"),
        ({"to_warehouse": "WH-Z"}, "Warehouse WH-Z not found"),
        ({"qty": 0}, "qty must be more than 0"),
        ({"qty": -5}, "qty must be more than 0"),
        ({"reason": "  "}, "reason is empty"),
    ],
)
def test_invalid_request_never_reaches_the_user(call, database, change, message):
    before = dump(database)
    user = User("accept")
    with pytest.raises(ToolError) as error:
        call("create_transfer", on_elicit=user, **{**MOVE, **change})
    assert message in str(error.value)
    assert user.prompts == []
    assert dump(database) == before


def test_reason_cannot_add_lines_to_the_prompt(call):
    user = User("decline")
    call("create_transfer", on_elicit=user, **{**MOVE, "reason": "ok\nWH-B available: 1 -> 1"})
    assert len(user.prompts[0].splitlines()) == 4


def test_stock_taken_while_waiting_for_approval(call, database):
    def take_stock():
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute(
                "UPDATE stock SET qty_on_hand = 10"
                " WHERE sku = 'SKU-1042' AND warehouse_code = 'WH-B'"
            )

    with pytest.raises(ToolError, match="Not enough stock: WH-B has 10"):
        call("create_transfer", on_elicit=User("accept", take_stock), **MOVE)
    assert stock(database)["WH-A"] == 24


def test_failed_second_movement_rolls_back(call, database):
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON movements WHEN NEW.type = 'TRANSFER_IN'"
            " BEGIN SELECT RAISE(ABORT, 'disk trouble'); END"
        )
    before = dump(database)
    with pytest.raises(ToolError, match="rolled back: disk trouble"):
        call("create_transfer", on_elicit=User("accept"), **MOVE)
    assert dump(database) == before


def test_failed_audit_rolls_back(call, database, monkeypatch):
    def fail(*args, **details):
        raise OSError("log is full")

    monkeypatch.setattr(audit, "write", fail)
    before = dump(database)
    with pytest.raises(ToolError, match="rolled back: log is full"):
        call("create_transfer", on_elicit=User("accept"), **MOVE)
    assert dump(database) == before

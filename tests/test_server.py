"""What the server offers: tool list, resources, prompts and the command line."""

import asyncio
import socket
import subprocess
import sys
import time

import pytest
from fastmcp import Client
from helpers import row_for

from warehouse_assistant import rca
from warehouse_assistant.server import mcp


def ask(action):
    """Run action(client) against the in-process server."""

    async def run():
        async with Client(mcp) as client:
            return await action(client)

    return asyncio.run(run())


def test_only_create_transfer_can_change_data():
    tools = ask(lambda client: client.list_tools())
    assert len(tools) == 13
    assert [t.name for t in tools if not t.annotations.readOnlyHint] == ["create_transfer"]


def test_warehouse_list_resource(database):
    text = ask(lambda client: client.read_resource("warehouse://list"))[0].text
    assert row_for(text, "WH-B") == ["WH-B", "Birchfield", "Eastvale"]


def test_sku_resource(database):
    text = ask(lambda client: client.read_resource("sku://SKU-1042"))[0].text
    assert "Stretch film, 500 mm" in text and "Reorder level: 40" in text
    assert row_for(text, "WH-B") == ["WH-B", "220", "0", "220"]


def test_glossary_defines_every_anomaly_type():
    text = ask(lambda client: client.read_resource("glossary://inventory"))[0].text
    assert all(name in text for name in rca.ANOMALY_TYPES)


@pytest.mark.parametrize(
    ("prompt", "arguments", "expected"),
    [
        ("restock_plan", {"warehouse": "WH-A"}, ["WH-A", "Do not call create_transfer"]),
        ("order_readiness", {"order_id": "SO-2031"}, ["SO-2031", "get_order_status"]),
        ("investigate_issue", {"description": "30 units gone"}, ["30 units gone", "Confidence"]),
    ],
)
def test_prompts(prompt, arguments, expected):
    text = ask(lambda client: client.get_prompt(prompt, arguments)).messages[0].content.text
    assert all(part in text for part in expected)


def test_http_transport():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = [sys.executable, "-m", "warehouse_assistant.server", "--http", "--port", str(port)]
    server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    async def count_tools():
        async with Client(f"http://127.0.0.1:{port}/mcp") as client:
            return len(await client.list_tools())

    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert server.poll() is None and time.monotonic() < deadline, "did not start"
                time.sleep(0.2)
        assert asyncio.run(count_tools()) == 13
    finally:
        server.terminate()
        server.wait(timeout=10)

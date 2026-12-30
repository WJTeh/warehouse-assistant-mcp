import asyncio
from datetime import date

import pytest
from fastmcp import Client
from seed import build_dataset, write_database

from warehouse_assistant import config
from warehouse_assistant.server import mcp


@pytest.fixture
def dataset():
    return build_dataset(42, date.today())


@pytest.fixture
def database(dataset, tmp_path, monkeypatch):
    """A freshly seeded temporary database, and audit log, that the server is pointed at."""
    path = tmp_path / "warehouse.db"
    write_database(dataset, path)
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "AUDIT_LOG_PATH", tmp_path / "audit.log")
    return path


@pytest.fixture
def call(database):
    """Call a tool the way a client does, and return its text.

    on_elicit is the client's elicitation handler; without it, the client has no support.
    """

    def _call(tool: str, on_elicit=None, **arguments) -> str:
        async def run():
            async with Client(mcp, elicitation_handler=on_elicit) as client:
                return await client.call_tool(tool, arguments)

        return asyncio.run(run()).content[0].text

    return _call

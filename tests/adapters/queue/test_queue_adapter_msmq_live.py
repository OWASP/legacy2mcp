"""
Live Microsoft Message Queuing (MSMQ) integration tests, through the same
MCP dispatch path a client takes. Skipped on non-Windows hosts or when no
scratch queue is configured:

    pip install "legacy2mcp[msmq]"
    set LEGACY2MCP_TEST_MSMQ_PATH_NAME=.\\private$\\l2m-scratch
    # or set LEGACY2MCP_TEST_MSMQ_FORMAT_NAME=DIRECT=OS:.\\private$\\l2m-scratch
    pytest tests/adapters/queue/test_queue_adapter_msmq_live.py
"""

from __future__ import annotations

import json
import os
import sys
import uuid

import pytest

if sys.platform != "win32":
    pytest.skip("MSMQ is only available on Windows", allow_module_level=True)

win32com_client = pytest.importorskip("win32com.client")

from legacy2mcp.config import (  # noqa: E402
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp  # noqa: E402

FORMAT_ENV = "LEGACY2MCP_TEST_MSMQ_FORMAT_NAME"
PATH_ENV = "LEGACY2MCP_TEST_MSMQ_PATH_NAME"

if not os.environ.get(FORMAT_ENV) and not os.environ.get(PATH_ENV):
    pytest.skip(f"Neither {FORMAT_ENV} nor {PATH_ENV} is set", allow_module_level=True)


def _queue_entry() -> dict:
    entry: dict = {
        "name": "scratch",
        "direction": "both",
        "max_messages": 10,
        "fields": [
            {"name": "probe", "type": "string", "required": True},
        ],
    }
    if os.environ.get(FORMAT_ENV):
        entry["format_name"] = os.environ[FORMAT_ENV]
    else:
        entry["path_name"] = os.environ[PATH_ENV]
    return entry


@pytest.mark.asyncio
async def test_live_msmq_send_and_non_destructive_peek(tmp_path):
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="msmq-live"),
            adapters=[
                AdapterConfig(
                    id="orders_msmq",
                    type="queue",
                    config={
                        "broker": "msmq",
                        "allow_write_operations": True,
                        "queues": [_queue_entry()],
                    },
                )
            ],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )
    marker = uuid.uuid4().hex
    [send_content] = await app._dispatch("orders_msmq_send_scratch", {"probe": marker})
    assert json.loads(send_content.text)["published"] is True

    [peek_one] = await app._dispatch("orders_msmq_peek_scratch", {"max_messages": 10})
    bodies_one = [m["body"] for m in json.loads(peek_one.text)["messages"]]
    assert {"probe": marker} in bodies_one

    # Second peek must still see the same message (peek never receives/consumes).
    [peek_two] = await app._dispatch("orders_msmq_peek_scratch", {"max_messages": 10})
    bodies_two = [m["body"] for m in json.loads(peek_two.text)["messages"]]
    assert {"probe": marker} in bodies_two

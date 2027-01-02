"""
A real client/server round trip over the actual MCP SDK dispatch path --
`mcp_server.run()` driven by a genuine `ClientSession`, over the SDK's own
in-memory transport. Every other test calls `Legacy2McpApp._dispatch()`
directly, bypassing `on_list_tools`/`on_call_tool` entirely; this is the one
test that would have caught the mcp 1.x -> 2.x break (the SDK dropped the
`@server.list_tools()`/`@server.call_tool()` decorators these handlers used
to be registered with), since construction alone doesn't exercise the
constructor-registered handlers' actual call signature or return shape.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import mcp.types as types
import pytest
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.config import AdapterConfig, AuditConfig, Legacy2McpConfig, SecurityConfig, ServerConfig
from legacy2mcp.security.audit import AuditWriteError
from legacy2mcp.server import Legacy2McpApp
from tests.mock_rest_service import create_app
from tests.live_server import serve_app

PORT = 8295
BASE_URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="module", autouse=True)
def mock_rest_service():
    app = create_app()
    with serve_app(app, PORT):
        yield


def _build_app(audit_path=None) -> Legacy2McpApp:
    config = Legacy2McpConfig(
        server=ServerConfig(name="test-protocol"),
        adapters=[
            AdapterConfig(
                id="legacy",
                type="rest",
                config={
                    "base_url": BASE_URL,
                    "endpoints": [
                        {
                            "name": "get_order",
                            "method": "GET",
                            "path": "/orders/{order_id}",
                            "params": [{"name": "order_id", "location": "path", "type": "integer"}],
                        }
                    ],
                },
            )
        ],
        security=SecurityConfig(
            audit=AuditConfig(enabled=audit_path is not None, path=str(audit_path or "./unused-audit.log"))
        ),
    )
    return Legacy2McpApp(config)


@pytest.mark.asyncio
async def test_real_client_session_lists_and_calls_tools_through_the_sdk():
    app = _build_app()
    try:
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            client_read, client_write = client_streams
            server_read, server_write = server_streams

            server_task = asyncio.create_task(
                app.mcp_server.run(server_read, server_write, app.mcp_server.create_initialization_options())
            )
            try:
                async with ClientSession(client_read, client_write) as session:
                    await session.initialize()

                    tools_result = await session.list_tools()
                    tools_by_name = {t.name: t for t in tools_result.tools}
                    assert set(tools_by_name) == {"legacy_get_order", "describe_capabilities"}
                    assert tools_by_name["legacy_get_order"].input_schema["properties"]["order_id"]["type"] == "integer"

                    call_result = await session.call_tool("legacy_get_order", {"order_id": 1})
                    assert call_result.is_error is not True
                    assert call_result.content[0].type == "text"
                    assert '"id"' in call_result.content[0].text or "1" in call_result.content[0].text

                    # Unknown tool -> a real error *result*, not a crashed connection.
                    error_result = await session.call_tool("legacy_does_not_exist", {})
                    assert error_result.is_error is True

                    # describe_capabilities survives the real SDK dispatch path too,
                    # not just a direct _dispatch() call -- this is the one place
                    # that actually proves it.
                    caps_result = await session.call_tool("describe_capabilities", {})
                    assert caps_result.is_error is not True
                    caps = json.loads(caps_result.content[0].text)
                    assert caps["tool_count"] == 1
                    assert caps["tools"][0]["name"] == "legacy_get_order"
                    assert caps["tools"][0]["side_effect"] == "read"
            finally:
                server_task.cancel()
                try:
                    await server_task
                except (asyncio.CancelledError, Exception):
                    pass
    finally:
        app.close()


@pytest.mark.asyncio
async def test_failure_audit_events_are_exact_for_validation_adapter_and_unexpected(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path / "audit.log")
    adapter, tool_def = app._tools["legacy_get_order"]
    tool_def.metadata["audit_log_arguments"] = ["order_id"]
    invoke = AsyncMock(
        side_effect=[
            AdapterError("backend failed", audit_message="safe adapter audit"),
            RuntimeError("SECRET"),
        ]
    )
    monkeypatch.setattr(adapter, "invoke", invoke)
    identity = "stdio:operator"

    try:
        with pytest.raises(ValueError, match="failed schema validation"):
            await app._dispatch(
                "legacy_get_order", {"order_id": "bad"}, identity=identity
            )
        with pytest.raises(ValueError, match="backend failed"):
            await app._dispatch(
                "legacy_get_order", {"order_id": 1}, identity=identity
            )
        with pytest.raises(RuntimeError, match="SECRET"):
            await app._dispatch(
                "legacy_get_order", {"order_id": 1}, identity=identity
            )
    finally:
        app.close()

    lines = [
        json.loads(line)
        for line in (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    ]
    assert [line["event"] for line in lines] == [
        "tool_call_start",
        "tool_call_error",
        "tool_call_start",
        "tool_call_error",
        "tool_call_start",
        "tool_call_error",
    ]
    assert all(line["tool"] == "legacy_get_order" for line in lines)
    assert all(line["identity"] == identity for line in lines)
    assert [line["error"] for line in lines if line["event"] == "tool_call_error"] == [
        "Arguments failed schema validation.",
        "safe adapter audit",
        "Unexpected error: RuntimeError",
    ]
    assert [line["arguments"] for line in lines if line["event"] == "tool_call_start"] == [
        {"order_id": "[redacted]"},
        {"order_id": 1},
        {"order_id": 1},
    ]
    assert all(
        set(line) == {"event", "tool", "identity", "arguments", "timestamp"}
        for line in lines
        if line["event"] == "tool_call_start"
    )
    assert all(
        set(line) == {
            "event",
            "tool",
            "identity",
            "error",
            "duration_ms",
            "timestamp",
        }
        for line in lines
        if line["event"] == "tool_call_error"
    )
    assert invoke.await_count == 2
 

@pytest.mark.asyncio
async def test_start_audit_failure_prevents_backend_call_and_returns_safe_error(tmp_path, monkeypatch):
    app = _build_app(tmp_path / "audit.log")
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(adapter, "invoke", invoke)

    def fail_start(*args, **kwargs):
        raise AuditWriteError()

    monkeypatch.setattr(app.audit, "log_call_start", fail_start)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    assert result.content[0].text == "Audit log write failed."
    invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_success_audit_failure_after_backend_call_returns_safe_error(tmp_path, monkeypatch):
    app = _build_app(tmp_path / "audit.log")
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(adapter, "invoke", invoke)

    real_write = app.audit._write

    def fail_success(record):
        if record["event"] == "tool_call_success":
            raise AuditWriteError()
        real_write(record)

    monkeypatch.setattr(app.audit, "_write", fail_success)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    assert result.content[0].text == "The call ran but couldn't be audit-logged; don't retry it."
    invoke.assert_awaited_once_with("legacy_get_order", {"order_id": 1})


@pytest.mark.asyncio
async def test_error_audit_failure_after_backend_error_returns_safe_error(tmp_path, monkeypatch):
    app = _build_app(tmp_path / "audit.log")
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(
        side_effect=AdapterError("backend failed", audit_message="safe adapter audit")
    )
    monkeypatch.setattr(adapter, "invoke", invoke)

    def fail_error(*args, **kwargs):
        raise AuditWriteError()

    monkeypatch.setattr(app.audit, "log_call_error", fail_error)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    assert result.content[0].text == "backend failed (This call couldn't be audit-logged.)"
    invoke.assert_awaited_once_with("legacy_get_order", {"order_id": 1})


@pytest.mark.asyncio
async def test_validation_audit_failure_keeps_validation_message(tmp_path, monkeypatch):
    app = _build_app(tmp_path / "audit.log")
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(adapter, "invoke", invoke)

    def fail_error(*args, **kwargs):
        raise AuditWriteError()

    monkeypatch.setattr(app.audit, "log_call_error", fail_error)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": "bad"})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    assert "bad" in result.content[0].text
    assert result.content[0].text.endswith("(This call couldn't be audit-logged.)")
    invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_audit_failure_keeps_exception_message(tmp_path, monkeypatch):
    app = _build_app(tmp_path / "audit.log")
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(side_effect=RuntimeError("SECRET"))
    monkeypatch.setattr(adapter, "invoke", invoke)

    def fail_error(*args, **kwargs):
        raise AuditWriteError()

    monkeypatch.setattr(app.audit, "log_call_error", fail_error)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    assert result.content[0].text == "SECRET (This call couldn't be audit-logged.)"
    invoke.assert_awaited_once_with("legacy_get_order", {"order_id": 1})


def _strict_json_loads(raw: str):
    def reject_constant(constant: str):
        raise ValueError(f"Invalid JSON constant: {constant}")

    return json.loads(raw, parse_constant=reject_constant)


@pytest.mark.asyncio
async def test_non_finite_floats_in_tool_result_become_null(tmp_path, monkeypatch):
    audit_path = tmp_path / "audit.log"
    app = _build_app(audit_path)
    adapter, _ = app._tools["legacy_get_order"]
    payload = {
        "nan": float("nan"),
        "pos_inf": float("inf"),
        "neg_inf": float("-inf"),
        "finite": 42.5,
        "flag": False,
        "nested": {
            "items": [
                float("nan"),
                {"pair": (float("inf"), float("-inf"), 1.0)},
            ],
        },
        float("nan"): "nan_key",
        float("inf"): "inf_key",
    }
    invoke = AsyncMock(return_value=payload)
    monkeypatch.setattr(adapter, "invoke", invoke)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is not True
    data = _strict_json_loads(result.content[0].text)
    assert data == {
        "nan": None,
        "pos_inf": None,
        "neg_inf": None,
        "finite": 42.5,
        "flag": False,
        "nested": {
            "items": [
                None,
                {"pair": [None, None, 1.0]},
            ],
        },
        "NaN": "nan_key",
        "Infinity": "inf_key",
    }
    # Original adapter result should not be mutated.
    assert isinstance(payload["nan"], float)

    # Confirm audit log lines stay strictly valid JSON as well.
    audit_lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 2
    for line in audit_lines:
        _strict_json_loads(line)


@pytest.mark.asyncio
async def test_non_finite_floats_in_arguments_are_logged_as_strings_without_crashing(tmp_path):
    audit_path = tmp_path / "audit.log"
    app = _build_app(audit_path)
    bad_args = {
        "order_id": float("nan"),
        "extra": {"limits": [float("inf"), float("-inf")]},
    }
    params = types.CallToolRequestParams(name="legacy_get_order", arguments=bad_args)
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is True
    audit_records = [
        _strict_json_loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
    ]
    assert audit_records[0]["event"] == "tool_call_start"
    assert audit_records[0]["arguments"] == {
        "order_id": "NaN",
        "extra": {"limits": ["Infinity", "-Infinity"]},
    }
    assert audit_records[1]["event"] == "tool_call_error"


@pytest.mark.asyncio
async def test_non_finite_dict_keys_do_not_overwrite_existing_string_keys(
    tmp_path, monkeypatch
):
    audit_path = tmp_path / "audit.log"
    app = _build_app(audit_path)
    adapter, _ = app._tools["legacy_get_order"]
    invoke = AsyncMock(
        return_value={
            float("inf"): "inf_key",
            "Infinity": "orig_inf",
            float("nan"): "nan_key",
            "NaN": "orig_nan",
        }
    )
    monkeypatch.setattr(adapter, "invoke", invoke)
    params = types.CallToolRequestParams(name="legacy_get_order", arguments={"order_id": 1})
    try:
        result = await app._on_call_tool(None, params)
    finally:
        app.close()

    assert result.is_error is not True
    data = _strict_json_loads(result.content[0].text)
    assert data == {
        "Infinity": "orig_inf",
        "Infinity (float)": "inf_key",
        "NaN": "orig_nan",
        "NaN (float)": "nan_key",
    }

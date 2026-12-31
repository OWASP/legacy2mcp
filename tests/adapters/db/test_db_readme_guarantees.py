"""The README's "What the agent can't do" table, row by row, end to end.

Each test drives a real SQLite file through Legacy2McpApp, the way an MCP
client would: list the tools, then call them. If a row of that table stops
being true, one of these fails.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import mcp.types as types
import pytest

from legacy2mcp.capabilities import META_TOOL_NAME
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp


@pytest.fixture()
def shop(tmp_path, monkeypatch):
    path = tmp_path / "shop.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, total REAL);
            CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT);
            INSERT INTO orders VALUES (1001, 'shipped', 84.98), (1002, 'pending', 30.0);
            INSERT INTO customers VALUES (1, 'someone@example.com');
            """
        )
        conn.commit()
    monkeypatch.setenv("SHOP_DB", str(path))
    return path


def _app(tmp_path, *, tables, allow_writes=False):
    config = {"dialect": "sqlite", "dsn_env": "SHOP_DB", "tables": tables}
    if allow_writes:
        config["allow_write_operations"] = True
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="readme-guarantees"),
            adapters=[AdapterConfig(id="shop", type="db", config=config)],
            security=SecurityConfig(audit=AuditConfig(path=str(tmp_path / "audit.log"))),
        )
    )


async def _tools(app):
    listed = (await app._on_list_tools(None, None)).tools
    return {tool.name: tool for tool in listed if tool.name != META_TOOL_NAME}


async def _call(app, name, arguments):
    return await app._on_call_tool(None, types.CallToolRequestParams(name=name, arguments=arguments))


def _row_count(path, table):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]  # noqa: S608 - fixed test table names


async def test_the_agent_cannot_write_its_own_sql(shop, tmp_path):
    app = _app(tmp_path, tables=[{"name": "orders"}])
    try:
        tools = await _tools(app)
        # Every tool takes a closed set of typed arguments: there is nowhere to put a statement.
        for tool in tools.values():
            schema = tool.input_schema
            assert schema.get("additionalProperties") is False
            assert not {"sql", "query", "statement", "where"} & set(schema.get("properties", {}))
        result = await _call(app, "shop_select_orders", {"sql": "DELETE FROM orders"})
    finally:
        app.close()
    assert result.is_error
    assert _row_count(shop, "orders") == 2


async def test_a_table_you_did_not_list_has_no_tool(shop, tmp_path):
    app = _app(tmp_path, tables=[{"name": "orders"}])
    try:
        tools = await _tools(app)
        result = await _call(app, "shop_select_customers", {})
    finally:
        app.close()
    assert set(tools) == {"shop_select_orders"}
    assert result.is_error
    assert result.content[0].text == "Unknown tool: 'shop_select_customers'"


@pytest.mark.parametrize(
    ("operations", "allow_writes"),
    [(["select", "insert"], False), (["select"], True)],
    ids=["insert-listed-but-writes-off", "writes-on-but-insert-not-listed"],
)
async def test_insert_needs_both_the_operation_and_allow_write_operations(shop, tmp_path, operations, allow_writes):
    app = _app(tmp_path, tables=[{"name": "orders", "operations": operations}], allow_writes=allow_writes)
    try:
        tools = await _tools(app)
        result = await _call(app, "shop_insert_orders", {"id": 1003, "status": "new", "total": 1.0})
    finally:
        app.close()
    assert "shop_insert_orders" not in tools
    assert result.is_error
    assert _row_count(shop, "orders") == 2


async def test_insert_works_only_when_both_are_set(shop, tmp_path):
    app = _app(tmp_path, tables=[{"name": "orders", "operations": ["select", "insert"]}], allow_writes=True)
    try:
        assert "shop_insert_orders" in await _tools(app)
        result = await _call(app, "shop_insert_orders", {"id": 1003, "status": "new", "total": 1.0})
    finally:
        app.close()
    assert not result.is_error
    assert _row_count(shop, "orders") == 3


@pytest.mark.parametrize(
    "arguments",
    [{"limit": "all"}, {"limit": 0}, {"limit": 10, "unexpected": 1}],
    ids=["wrong-type", "out-of-range", "extra-argument"],
)
async def test_bad_or_extra_arguments_are_rejected_before_the_database(shop, tmp_path, monkeypatch, arguments):
    app = _app(tmp_path, tables=[{"name": "orders"}])
    adapter, _ = app._tools["shop_select_orders"]
    calls = []
    real_invoke = adapter.invoke

    async def counting_invoke(name, args):
        calls.append(name)
        return await real_invoke(name, args)

    monkeypatch.setattr(adapter, "invoke", counting_invoke)
    try:
        result = await _call(app, "shop_select_orders", arguments)
    finally:
        app.close()
    assert result.is_error
    assert calls == []


async def test_every_tool_call_is_audit_logged(shop, tmp_path):
    app = _app(tmp_path, tables=[{"name": "orders"}])
    try:
        ok = await _call(app, "shop_select_orders", {"limit": 5})
        bad = await _call(app, "shop_select_orders", {"limit": "all"})
    finally:
        app.close()
    assert not ok.is_error and bad.is_error
    events = [
        json.loads(line)
        for line in (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    ]
    assert [(e["event"], e["tool"]) for e in events] == [
        ("tool_call_start", "shop_select_orders"),
        ("tool_call_success", "shop_select_orders"),
        ("tool_call_start", "shop_select_orders"),
        ("tool_call_error", "shop_select_orders"),
    ]

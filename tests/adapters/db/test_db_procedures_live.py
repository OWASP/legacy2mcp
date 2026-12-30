"""
Stored-procedure tools against a real Postgres (14+), through the same
dispatch path an MCP tools/call takes (argument validation, adapter call,
JSON result). Skipped unless psycopg is installed and
LEGACY2MCP_TEST_POSTGRES_DSN points at a database this test may create and
drop a scratch schema in, e.g.:

    pip install -e ".[dev,db-postgres]"
    LEGACY2MCP_TEST_POSTGRES_DSN=postgresql://postgres:pw@localhost/postgres pytest tests/adapters/db/test_db_procedures_live.py
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

psycopg = pytest.importorskip("psycopg")

DSN_ENV = "LEGACY2MCP_TEST_POSTGRES_DSN"
pytestmark = pytest.mark.skipif(not os.environ.get(DSN_ENV), reason=f"{DSN_ENV} is not set")

ROUTINES = """
CREATE TABLE {s}.orders (id integer PRIMARY KEY, status text NOT NULL, total numeric(10, 2) NOT NULL);
INSERT INTO {s}.orders VALUES (1, 'open', 10.50), (2, 'open', 20.00), (3, 'closed', 30.00);

CREATE PROCEDURE {s}.apply_discount(
    IN p_order_id integer, IN p_pct numeric, INOUT p_note text, OUT p_new_total numeric)
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE {s}.orders SET total = round(total * (100 - p_pct) / 100, 2)
     WHERE id = p_order_id RETURNING total INTO p_new_total;
    IF p_new_total IS NULL THEN
        RAISE EXCEPTION 'order % not found', p_order_id;
    END IF;
    p_note := p_note || ' (-' || p_pct || '%)';
END $$;

CREATE FUNCTION {s}.orders_by_status(p_status text, p_limit integer DEFAULT 10)
RETURNS TABLE(id integer, total numeric)
LANGUAGE sql STABLE AS $$
    SELECT o.id, o.total FROM {s}.orders o WHERE o.status = p_status ORDER BY o.id LIMIT p_limit
$$;

CREATE PROCEDURE {s}.sneaky_cleanup() LANGUAGE sql AS $$ DELETE FROM {s}.orders $$;

CREATE PROCEDURE {s}.describe_values(
    IN p_ratio real, IN p_meta jsonb, INOUT p_summary text DEFAULT 'none')
LANGUAGE plpgsql AS $$
BEGIN
    p_summary := p_ratio::text || ' ' || (p_meta ->> 'tag');
END $$;
"""


@pytest.fixture()
def schema():
    name = f"l2m_proc_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(os.environ[DSN_ENV], autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{name}"')
        conn.execute(ROUTINES.replace("{s}", f'"{name}"'))
    yield name
    with psycopg.connect(os.environ[DSN_ENV], autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{name}" CASCADE')


def _app(tmp_path, schema, procedures, allow_write_operations=True):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="procs-live"),
            adapters=[
                AdapterConfig(
                    id="orders",
                    type="db",
                    config={
                        "dialect": "postgres",
                        "dsn_env": DSN_ENV,
                        "allow_write_operations": allow_write_operations,
                        "procedures": [{**p, "schema": schema} for p in procedures],
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


@pytest.mark.asyncio
async def test_procedure_out_and_inout_values_come_back_in_the_result(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        result = await _call(app, "orders_proc_apply_discount", {"p_order_id": 1, "p_pct": 10, "p_note": "vip"})
        assert result == {"p_note": "vip (-10%)", "p_new_total": "9.45"}

        # A JSON float for a numeric parameter still resolves the procedure.
        result = await _call(app, "orders_proc_apply_discount", {"p_order_id": 2, "p_pct": 12.5, "p_note": "x"})
        assert result["p_new_total"] == "17.50"
    finally:
        app.close()


@pytest.mark.asyncio
async def test_function_rows_and_defaulted_parameter(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "orders_by_status", "read_only": True}], allow_write_operations=False)
    try:
        assert await _call(app, "orders_proc_orders_by_status", {"p_status": "open"}) == [
            {"id": 1, "total": "10.50"},
            {"id": 2, "total": "20.00"},
        ]
        assert await _call(app, "orders_proc_orders_by_status", {"p_status": "open", "p_limit": 1}) == [
            {"id": 1, "total": "10.50"}
        ]
    finally:
        app.close()


@pytest.mark.asyncio
async def test_real_and_jsonb_values_bind_and_defaulted_inout_is_optional(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "describe_values", "read_only": True}], allow_write_operations=False)
    try:
        assert app._tools["orders_proc_describe_values"][1].input_schema["required"] == ["p_ratio", "p_meta"]
        result = await _call(app, "orders_proc_describe_values", {"p_ratio": 0.5, "p_meta": {"tag": "vip"}})
        assert result == {"p_summary": "0.5 vip"}
    finally:
        app.close()


@pytest.mark.asyncio
async def test_failed_call_leaves_the_connection_usable(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        with pytest.raises(ValueError, match="order 99 not found"):
            await _call(app, "orders_proc_apply_discount", {"p_order_id": 99, "p_pct": 10, "p_note": "x"})
        result = await _call(app, "orders_proc_apply_discount", {"p_order_id": 3, "p_pct": 50, "p_note": "y"})
        assert result["p_new_total"] == "15.00"
    finally:
        app.close()


@pytest.mark.asyncio
async def test_read_only_procedure_that_writes_is_refused_by_the_database(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "sneaky_cleanup", "read_only": True}], allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="read-only transaction"):
            await _call(app, "orders_proc_sneaky_cleanup", {})
    finally:
        app.close()
    with psycopg.connect(os.environ[DSN_ENV]) as conn:
        assert conn.execute(f'SELECT count(*) FROM "{schema}".orders').fetchone()[0] == 3


@pytest.mark.asyncio
async def test_unlisted_procedure_and_smuggled_arguments_are_rejected(tmp_path, schema):
    app = _app(tmp_path, schema, [{"name": "apply_discount"}])
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, "orders_proc_sneaky_cleanup", {})
        with pytest.raises(ValueError, match="Additional properties"):
            await _call(
                app,
                "orders_proc_apply_discount",
                {"p_order_id": 1, "p_pct": 10, "p_note": "x", "procedure": "sneaky_cleanup"},
            )
    finally:
        app.close()

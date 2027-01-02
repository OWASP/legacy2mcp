"""No adapter exposes a write by default (#441).

One test, run for every type in the adapter registry. Each adapter starts
through the real server with a config that never mentions
`allow_write_operations`, lists its tools, and gets a call to a write it hides.

Added an adapter? Add its minimal config to CASES. The test fails until you do.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import mcp.types as types
import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.capabilities import META_TOOL_NAME
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.discovery.heuristics import looks_like_write
from legacy2mcp.security.authorization import short_tool_name
from legacy2mcp.server import Legacy2McpApp

FIXTURES = Path(__file__).parent / "fixtures"
ADAPTER_ID = "legacy"


@dataclass(frozen=True)
class Case:
    """How to start one adapter type without its real backend."""

    #: The smallest config that serves at least one read. If the adapter can
    #: write, it also lists a write, so there is something to hide.
    config: Callable[[Path, pytest.MonkeyPatch], dict[str, Any]]
    #: The write to call, without the adapter id prefix.
    hidden_write: str
    #: False for an adapter with no write tools at all. `hidden_write` is then
    #: a name an agent might guess, and allowing writes must add no tool.
    can_write: bool = True


# --- backends that are read at startup, replaced in memory or by a local file ---


def _cassandra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    def execute(query: str, parameters: Any = None) -> list[dict[str, Any]]:
        if query.startswith("SELECT table_name"):
            return [{"table_name": "orders"}]
        return [{"column_name": "id", "kind": "partition_key", "position": 0, "type": "text"}]

    monkeypatch.setattr(
        "legacy2mcp.adapters.cassandra.adapter._build_session",
        lambda settings: SimpleNamespace(execute=execute),
    )
    return {"hosts": ["cassandra.invalid"], "keyspace": "shop", "tables": [{"name": "orders"}]}


def _corba(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    schema = {"input": {"type": "object"}, "output": {"type": "object"}}
    bridge = SimpleNamespace(
        discover=lambda: {"getStock": schema, "setStock": schema}, close=lambda: None
    )
    monkeypatch.setattr("legacy2mcp.adapters.corba.adapter.Bridge", lambda settings: bridge)
    return {
        "idl_file": str(tmp_path / "inventory.idl"),
        "interface_id": "IDL:Inventory:1.0",
        "ior_env": "READ_ONLY_TEST_IOR",
        "operations": [
            {"tool": "get_stock", "operation": "getStock", "write": False},
            {"tool": "set_stock", "operation": "setStock", "write": True},
        ],
    }


def _db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    path = tmp_path / "orders.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, item TEXT)")
    connection.close()
    monkeypatch.setenv("READ_ONLY_TEST_DSN", str(path))
    return {
        "dialect": "sqlite",
        "dsn_env": "READ_ONLY_TEST_DSN",
        "tables": [{"name": "orders", "operations": ["select", "insert"]}],
        # Named queries have their own write gate, separate from the one for tables.
        "queries": [{"name": "purge", "sql": "DELETE FROM orders", "write": True}],
    }


def _domino(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    answers = {"/userinfo": {"sub": "CN=Reader/O=Example"}, "/lists": [{"title": "Orders"}]}
    monkeypatch.setattr(
        "legacy2mcp.adapters.domino.adapter.DominoAdapter._get",
        lambda self, path, *args, **kwargs: answers[path],
    )
    return {
        "base_url": "https://domino.invalid/api/v1",
        "auth": {"type": "bearer", "token_env": "READ_ONLY_TEST_TOKEN"},
        "expected_user": "CN=Reader/O=Example",
        "scopes": [{"name": "demo", "views": [{"name": "Orders"}]}],
    }


def _elasticsearch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    mapping = {"products": {"mappings": {"properties": {"name": {"type": "text"}}}}}
    client = SimpleNamespace(
        indices=SimpleNamespace(get_mapping=lambda index: mapping), close=lambda: None
    )
    monkeypatch.setattr(
        "legacy2mcp.adapters.elasticsearch.adapter.ElasticsearchAdapter._get_client",
        lambda self: client,
    )
    return {
        "backend": "elasticsearch",
        "hosts": ["http://search.invalid:9200"],
        "indices": [{"name": "products", "search_fields": ["name"]}],
    }


def _google_sheets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    def get(self: Any, entry: Any, path: str, params: dict[str, str]) -> dict[str, Any]:
        if path.startswith("/values/"):
            return {"values": [["id", "item"], [1, "bolt"]]}
        sheet = {"title": "Orders", "gridProperties": {"rowCount": 2}}
        return {"properties": {"title": "Shop"}, "sheets": [{"properties": sheet}]}

    monkeypatch.setattr(
        "legacy2mcp.adapters.google_sheets.adapter.GoogleSheetsAdapter._get", get
    )
    return {
        "credentials_env": "READ_ONLY_TEST_KEY_FILE",
        "spreadsheets": [{"name": "shop", "spreadsheet_id": "sheet-id"}],
    }


def _grpc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from tests.grpc_test_service import SERVICE, write_descriptor_set

    return {
        "target": "127.0.0.1:1",
        "insecure": True,
        "descriptor_set": str(write_descriptor_set(tmp_path / "bank.pb")),
        "operations": [
            {"service": SERVICE, "method": "GetAccount"},
            {"service": SERVICE, "method": "TransferFunds"},
        ],
    }


def _rmi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    schema = {"input": {"type": "object", "additionalProperties": False}, "output": {"type": "string"}}
    monkeypatch.setattr(
        "legacy2mcp.adapters.rmi.adapter._request",
        lambda settings, methods, arguments: {method["tool"]: schema for method in methods},
    )
    method = {"binding": "accounts", "interface": "bank.Accounts", "parameter_types": []}
    return {
        "host": "localhost",
        "service_port": 1200,
        "classpath": [str(tmp_path / "client.jar")],
        "methods": [
            {**method, "tool": "balance", "method": "balance", "write": False},
            {**method, "tool": "reset", "method": "reset", "write": True},
        ],
    }


def _sap_rfc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    connection = SimpleNamespace(
        get_function_description=lambda name: SimpleNamespace(name=name, parameters=[]),
        close=lambda: None,
    )
    monkeypatch.setattr(
        "legacy2mcp.adapters.sap_rfc.adapter.build_connection", lambda settings: connection
    )
    return {
        "connection": {
            "user_env": "SAP_USER",
            "password_env": "SAP_PASSWORD",
            "client_env": "SAP_CLIENT",
            "ashost_env": "SAP_ASHOST",
            "sysnr_env": "SAP_SYSNR",
        },
        "functions": [
            {"name": "BAPI_USER_GET_DETAIL", "write": False},
            {"name": "BAPI_USER_DELETE", "write": True},
        ],
    }


def _soap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from tests.mock_soap_service import WSDL

    path = tmp_path / "calculator.wsdl"
    path.write_text(
        WSDL.replace("Divide", "DeleteEntry").replace("{ENDPOINT}", "http://127.0.0.1:1/calculator"),
        encoding="utf-8",
    )
    return {"wsdl_url": str(path)}


def _spreadsheet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    path = tmp_path / "orders.csv"
    path.write_text("id,item\n1,bolt\n", encoding="utf-8")
    return {"path": str(path)}


def _jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    path = tmp_path / "orders.jsonl"
    path.write_text('{"id": 1, "item": "bolt"}\n', encoding="utf-8")
    return {"path": str(path)}


# --- one entry per adapter type -------------------------------------------------

def _apple_health(tmp_path: Path, _: pytest.MonkeyPatch) -> dict[str, Any]:
    export = tmp_path / "export.xml"
    export.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<HealthData locale="en_US">\n'
        '  <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Phone"'
        ' unit="count" startDate="2026-01-01 00:00:00 +0700"'
        ' endDate="2026-01-01 00:05:00 +0700" value="42"/>\n'
        "</HealthData>\n",
        encoding="utf-8",
    )
    return {"path": str(export)}

CASES: dict[str, Case] = {
    "apple_health": Case(_apple_health, "delete_record", can_write=False),
    "cassandra": Case(_cassandra, "insert_orders", can_write=False),
    "com": Case(
        lambda *_: {
            "objects": [
                {
                    "name": "ledger",
                    "prog_id": "Acme.Ledger",
                    "members": [
                        {"name": "Balance", "kind": "property", "parameters": []},
                        {"name": "PostInvoice", "kind": "method", "parameters": []},
                    ],
                }
            ]
        },
        "ledger_PostInvoice",
    ),
    "corba": Case(_corba, "set_stock"),
    "db": Case(_db, "insert_orders"),
    "edi": Case(
        lambda tmp_path, _: {"folders": [{"name": "inbound", "path": str(tmp_path)}]},
        "delete_document",
        can_write=False,
    ),
    "email": Case(
        lambda *_: {
            "imap_url_env": "READ_ONLY_TEST_URL",
            "username_env": "READ_ONLY_TEST_USER",
            "password_env": "READ_ONLY_TEST_PASSWORD",
        },
        "send_message",
        can_write=False,
    ),
    "elasticsearch": Case(_elasticsearch, "delete_products", can_write=False),
    "file_drop": Case(
        lambda *_: {
            "url_env": "READ_ONLY_TEST_URL",
            "host_key_env": "READ_ONLY_TEST_HOST_KEY",
            "drops": [
                {
                    "name": "orders",
                    "folder": "/out/orders",
                    "format": "csv",
                    "columns": [{"name": "id"}],
                    "write": True,
                }
            ],
        },
        "put_orders",
    ),
    "google_sheets": Case(_google_sheets, "delete_shop_orders", can_write=False),
    "graphql": Case(
        lambda *_: {
            "url": "http://127.0.0.1:1/graphql",
            "operations": [
                {"name": "get_invoice", "query": "query Get($id: ID!) { invoice(id: $id) { id } }"},
                {
                    "name": "cancel_invoice",
                    "query": "mutation Cancel($id: ID!) { cancelInvoice(id: $id) { id } }",
                },
            ],
        },
        "cancel_invoice",
    ),
    "grpc": Case(_grpc, "TransferFunds"),
    "hl7": Case(lambda *_: {"host": "127.0.0.1", "port": 1}, "send_message", can_write=False),
    "ibmi": Case(
        lambda *_: {
            "endpoint_url": "https://ibmi.invalid/xmlcgi.pgm",
            "username_env": "READ_ONLY_TEST_USER",
            "password_env": "READ_ONLY_TEST_PASSWORD",
            "programs": [
                {"name": "get_customer", "library": "DATA", "program": "GETCUST", "read_only": True},
                {"name": "update_customer", "library": "DATA", "program": "UPDCUST"},
            ],
        },
        "update_customer",
    ),
    "ims": Case(
        lambda *_: {
            "host": "127.0.0.1",
            "port": 1,
            "datastore": "IMS1",
            "transactions": [
                {"name": "get_part", "code": "PARTGET", "read_only": True},
                {"name": "change_part", "code": "PARTCHG"},
            ],
        },
        "change_part",
    ),
    "iso8583": Case(
        lambda *_: {
            "specs": [
                {"name": "synthetic", "path": str(FIXTURES / "iso8583" / "synthetic_spec.json")}
            ]
        },
        "send_message",
        can_write=False,
    ),
    "jms": Case(
        lambda *_: {"url_env": "READ_ONLY_TEST_URL", "destinations": [{"name": "orders"}]},
        "send_orders",
    ),
    "domino": Case(_domino, "demo_create_order", can_write=False),
    "jsonl": Case(_jsonl, "delete_rows", can_write=False),
    "ldap": Case(
        lambda *_: {
            "url_env": "READ_ONLY_TEST_URL",
            "base_dn": "dc=corp,dc=example",
            "operations": ["find_user"],
            "search_attributes": ["mail"],
            "return_attributes": ["mail"],
        },
        "delete_user",
        can_write=False,
    ),
    "mongodb": Case(
        lambda *_: {
            "dsn_env": "READ_ONLY_TEST_DSN",
            "database": "shop",
            "collections": [{"name": "orders", "fields": [{"name": "status"}]}],
        },
        "insert_orders",
        can_write=False,
    ),
    "mastodon": Case(
        lambda *_: {"instance": "https://social.example.invalid"}, "post_status", can_write=False
    ),
    "mqtt": Case(
        lambda *_: {
            "url_env": "READ_ONLY_TEST_URL",
            "topics": [{"name": "mode", "topic": "plant/mode", "direction": "both"}],
        },
        "publish_mode",
    ),
    "oncrpc": Case(
        lambda *_: {
            "host": "127.0.0.1",
            "port": 1,
            "definition": str(FIXTURES / "oncrpc" / "billing.x"),
            "program": "BILLING_PROG",
            "version": "BILLING_VERS",
            "procedures": [{"name": "GET_BALANCE"}, {"name": "POST_PAYMENT"}],
        },
        "POST_PAYMENT",
    ),
    "opcua": Case(
        lambda *_: {
            "url_env": "READ_ONLY_TEST_URL",
            "nodes": [{"name": "boiler_temp", "node_id": "ns=2;s=Boiler.Temperature"}],
        },
        "write_boiler_temp",
        can_write=False,
    ),
    "pdf": Case(
        lambda tmp_path, _: {"root": str(tmp_path)}, "delete_document", can_write=False
    ),
    "psd": Case(
        lambda tmp_path, _: {"root": str(tmp_path)}, "delete_layer", can_write=False
    ),
    "documents": Case(
        lambda tmp_path, _: {"root": str(tmp_path)}, "delete_document", can_write=False
    ),
    "queue": Case(
        lambda *_: {"url_env": "READ_ONLY_TEST_URL", "queues": [{"name": "orders"}]},
        "publish_orders",
    ),
    "redis": Case(
        lambda *_: {
            "url_env": "READ_ONLY_TEST_URL",
            "keys": [
                {"name": "profile", "key_pattern": "user:{id}", "type": "string", "writes": True}
            ],
        },
        "set_profile",
    ),
    "rest": Case(
        lambda *_: {
            "base_url": "http://127.0.0.1:1",
            "endpoints": [
                {"name": "list_orders", "method": "GET", "path": "/orders"},
                {"name": "create_order", "method": "POST", "path": "/orders"},
            ],
        },
        "create_order",
    ),
    "rmi": Case(_rmi, "reset"),
    "sap_rfc": Case(_sap_rfc, "BAPI_USER_DELETE", can_write=False),
    "soap": Case(_soap, "DeleteEntry"),
    "spreadsheet": Case(_spreadsheet, "delete_orders", can_write=False),
    "swift_mt": Case(
        lambda tmp_path, _: {"folders": [{"name": "inbound", "path": str(tmp_path)}]},
        "send_message",
        can_write=False,
    ),
    "tn3270": Case(
        lambda *_: {
            "host": "127.0.0.1",
            "port": 1,
            "flows": [
                {"name": "get_balance", "read_only": True, "steps": [{"wait": "BALANCE"}]},
                {"name": "post_payment", "steps": [{"wait": "PAYMENT"}]},
            ],
        },
        "post_payment",
    ),
    "tn5250": Case(
        lambda *_: {
            "host": "127.0.0.1",
            "port": 1,
            "flows": [
                {"name": "get_balance", "read_only": True, "steps": [{"wait": "BALANCE"}]},
                {"name": "post_payment", "steps": [{"wait": "PAYMENT"}]},
            ],
        },
        "post_payment",
    ),
}


def _start(adapter_type: str, config: dict[str, Any], tmp_path: Path) -> Legacy2McpApp:
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="read-only-test"),
            adapters=[AdapterConfig(id=ADAPTER_ID, type=adapter_type, config=config)],
            security=SecurityConfig(audit=AuditConfig(path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app: Legacy2McpApp, name: str) -> types.CallToolResult:
    return await app._on_call_tool(None, types.CallToolRequestParams(name=name, arguments={}))


async def _side_effects(app: Legacy2McpApp) -> dict[str, str]:
    """Every tool a client is offered, with the server's own read/write answer."""
    listed = {tool.name for tool in (await app._on_list_tools(None, None)).tools}
    summary = json.loads((await _call(app, META_TOOL_NAME)).content[0].text)
    side_effects = {tool["name"]: tool["side_effect"] for tool in summary["tools"]}
    assert listed == {*side_effects, META_TOOL_NAME}
    return side_effects


@pytest.mark.parametrize("adapter_type", sorted(ADAPTERS))
async def test_no_adapter_exposes_a_write_by_default(adapter_type, tmp_path, monkeypatch):
    case = CASES.get(adapter_type)
    if case is None:
        pytest.fail(
            f"Adapter type '{adapter_type}' is registered but has no entry in CASES "
            f"({Path(__file__).name}), so nothing checks that it is read-only by default. Add one."
        )
    config = case.config(tmp_path, monkeypatch)
    assert "allow_write_operations" not in config, "this test is about the default"
    hidden_write = f"{ADAPTER_ID}_{case.hidden_write}"

    app = _start(adapter_type, config, tmp_path)
    try:
        by_default = await _side_effects(app)
        refused = await _call(app, hidden_write)
    finally:
        app.close()

    assert by_default, "the config serves no tool, so this checks nothing"
    # The name is checked too: a tool with no side_effect metadata counts as a read.
    writes = [
        name
        for name, side_effect in by_default.items()
        if side_effect != "read" or looks_like_write(short_tool_name(ADAPTER_ID, name))
    ]
    assert writes == []
    # #514 adds an audit line for a refused call. Once it lands, also check here
    # that this call wrote exactly one `tool_call_denied` line.
    assert refused.is_error
    assert refused.content[0].text == f"Unknown tool: '{hidden_write}'"

    # Allow writes: the call above was refused because the write is hidden, not
    # because the name is wrong, and an adapter said to have no writes has none.
    try:
        app = _start(adapter_type, {**config, "allow_write_operations": True}, tmp_path)
    except ValidationError as exc:
        # Refused for asking for writes, and for nothing else.
        (error,) = exc.errors()
        assert not case.can_write
        assert "allow_write_operations" in error["loc"] or "write operations" in error["msg"]
        return
    try:
        allowed = await _side_effects(app)
    finally:
        app.close()
    added = {name: allowed[name] for name in allowed.keys() - by_default.keys()}
    if case.can_write:
        assert hidden_write in added
        assert set(added.values()) == {"write"}
    else:
        assert added == {}

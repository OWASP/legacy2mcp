"""Audit-logging contract for every adapter, over offline fixtures.

One parametrized test builds one adapter per case, runs a successful call, a
schema-invalid call and a backend-failure call through Legacy2McpApp._dispatch,
and checks the JSONL audit records each call leaves behind. Configured
passwords, tokens, and other values that must never reach an audit line are
asserted absent from the raw file after every call.

AuditLogger writes a `tool_call_start` record followed by one outcome record
(`tool_call_success` or `tool_call_error`) per call. The test asserts that
pair. It also makes a refused call and checks for exactly one
`tool_call_denied` record without arguments. A separate registry test fails
when a registered adapter has no case here.
"""

from __future__ import annotations

import copy
import json
import shutil
import sqlite3
import struct
import subprocess
import types
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

import pytest

from legacy2mcp import server as server_module
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.cassandra import adapter as cassandra_adapter
from legacy2mcp.adapters.elasticsearch.adapter import ElasticsearchAdapter
from legacy2mcp.adapters.jms import adapter as jms_adapter
from legacy2mcp.adapters.jms.adapter import JmsMessage
from legacy2mcp.adapters.ldap import adapter as ldap_adapter
from legacy2mcp.adapters.mongodb import adapter as mongodb_adapter
from legacy2mcp.adapters.queue import adapter as queue_adapter
from legacy2mcp.adapters.queue.adapter import QueueMessage
from legacy2mcp.adapters.redis.adapter import RedisAdapter
from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.adapters.sap_rfc import adapter as sap_rfc_adapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

FIXTURES = Path(__file__).parent / "fixtures"
AUDIT_FILE = "audit.jsonl"


@dataclass
class AuditFixture:
    adapter_id: str
    adapter_type: str
    config: dict[str, Any]
    tool: str
    success_args: dict[str, Any]
    invalid_args: dict[str, Any]
    failure_args: dict[str, Any]
    # Configured secret sentinels plus adapter-sensitive values that must not
    # reach the raw audit file.
    not_logged: tuple[str, ...] = ()
    before_failure: Callable[[Legacy2McpApp], None] | None = None


@dataclass
class AuditCase:
    name: str
    build: Callable[[Path, pytest.MonkeyPatch, ExitStack], AuditFixture]
    requires: tuple[str, ...] = ()


# --------------------------------------------------------------------------- fakes


class _FakeCassandraSession:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.schema = {
            ("shop", "orders"): [
                {"column_name": "tenant", "kind": "partition_key", "position": 0, "type": "text"},
                {
                    "column_name": "created_at",
                    "kind": "clustering",
                    "position": 0,
                    "type": "timestamp",
                },
                {"column_name": "order_id", "kind": "clustering", "position": 1, "type": "uuid"},
                {"column_name": "total", "kind": "regular", "position": -1, "type": "decimal"},
            ]
        }
        self.rows = [
            {
                "tenant": "acme",
                "created_at": datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc),
                "order_id": UUID("2f9c9b8e-1f4a-4a9a-9f0e-6a1f0d6f2c11"),
                "total": Decimal("42.50"),
            }
        ]

    def prepare(self, cql: str) -> Any:
        return types.SimpleNamespace(cql=cql)

    def execute(self, statement: Any, parameters: Any = None) -> Any:
        if isinstance(statement, str):
            keyspace, table = parameters
            if statement.startswith("SELECT table_name"):
                return [{"table_name": table}] if (keyspace, table) in self.schema else []
            if statement.startswith("SELECT column_name"):
                return [dict(column) for column in self.schema.get((keyspace, table), [])]
            raise AssertionError(f"unexpected raw query: {statement}")
        if self.error is not None:
            raise self.error
        return [dict(row) for row in self.rows]


class _FakeEsIndices:
    def get_mapping(self, index: str) -> dict[str, Any]:
        return {
            index: {
                "mappings": {
                    "properties": {
                        "name": {"type": "text"},
                        "category": {"type": "keyword"},
                    }
                }
            }
        }


class _FakeEsClient:
    def __init__(self) -> None:
        self.indices = _FakeEsIndices()
        self.search_response: Any = {
            "hits": {
                "total": {"value": 1, "relation": "eq"},
                "hits": [{"_id": "1", "_source": {"name": "item", "category": "tools"}}],
            }
        }

    def search(self, **kwargs: Any) -> Any:
        return self.search_response

    def close(self) -> None:
        return None


class _FakeJmsBroker:
    def __init__(self) -> None:
        self.destinations = {"/queue/order-events": [JmsMessage(b'{"orderId":1,"status":"new"}')]}
        self.error: Exception | None = None
        self.closed = False

    def browse(self, destination: str, max_messages: int, timeout_s: float) -> list[JmsMessage]:
        if self.error is not None:
            raise self.error
        return [
            JmsMessage(message.body, dict(message.headers), message.redelivered)
            for message in self.destinations.get(destination, [])[:max_messages]
        ]

    def send(self, destination: str, body: bytes) -> None:
        self.destinations.setdefault(destination, []).append(JmsMessage(body))

    def close(self) -> None:
        self.closed = True


class _FakeQueueBroker:
    def __init__(self) -> None:
        self.queues = {"order-events": [QueueMessage(b'{"orderId":1,"status":"new"}')]}
        self.error: Exception | None = None
        self.closed = False

    def peek(self, queue: str, max_messages: int, timeout_s: float) -> list[QueueMessage]:
        if self.error is not None:
            raise self.error
        return [
            QueueMessage(message.body, dict(message.headers), message.redelivered)
            for message in self.queues.get(queue, [])[:max_messages]
        ]

    def publish(self, queue: str, body: bytes, headers: dict[str, str]) -> str:
        self.queues.setdefault(queue, []).append(QueueMessage(body))
        return "id-1"

    def close(self) -> None:
        self.closed = True


class _FakeLdapConnection:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.response = [
            {
                "type": "searchResEntry",
                "dn": "cn=alice,ou=people,dc=corp,dc=example",
                "attributes": {
                    "sAMAccountName": ["alice"],
                    "mail": ["alice@corp.example"],
                    "displayName": ["Alice"],
                },
            }
        ]
        self.result: dict[str, Any] = {"result": 0, "description": "success"}
        self.closed = False

    def search(self, **kwargs: Any) -> bool:
        if self.error is not None:
            raise self.error
        return True

    def unbind(self) -> None:
        self.closed = True


class _FakeMongoCollection:
    def __init__(self, collection: Any, owner: _FakeMongoClient) -> None:
        self._collection = collection
        self._owner = owner

    def find(self, query: dict[str, Any], projection: dict[str, int]) -> Any:
        if self._owner.error is not None:
            raise self._owner.error
        return self._collection.find(query, projection)


class _FakeMongoDatabase:
    def __init__(self, database: Any, owner: _FakeMongoClient) -> None:
        self._database = database
        self._owner = owner

    def __getitem__(self, name: str) -> _FakeMongoCollection:
        return _FakeMongoCollection(self._database[name], self._owner)


class _FakeMongoClient:
    def __init__(self) -> None:
        import mongomock

        self.inner = mongomock.MongoClient()
        self.inner.shop.orders.insert_many(
            [
                {"status": "pending", "total": 25.0},
                {"status": "shipped", "total": 42.5},
            ]
        )
        self.error: Exception | None = None

    def __getitem__(self, name: str) -> _FakeMongoDatabase:
        return _FakeMongoDatabase(self.inner[name], self)

    def close(self) -> None:
        self.inner.close()


class _ExplodingRedisClient:
    def get(self, key: str) -> bytes:
        raise RuntimeError("connection reset")

    def close(self) -> None:
        return None


class _FakeSapConnection:
    def __init__(self, factory: _FakeSapFactory) -> None:
        self.factory = factory

    def get_function_description(self, function_name: str) -> Any:
        return types.SimpleNamespace(name=function_name, parameters=self.factory.parameters)

    def call(self, function_name: str, options: Any = None, **parameters: Any) -> dict[str, Any]:
        if self.factory.fail:
            return {"RETURN": [{"TYPE": "E", "MESSAGE": "backend rejected the call"}]}
        return {"RETURN": [{"TYPE": "S", "MESSAGE": "Found"}]}

    def close(self) -> None:
        return None


class _FakeSapFactory:
    def __init__(self) -> None:
        field = {
            "field_type": "RFCTYPE_CHAR",
            "nuc_length": 20,
            "decimals": 0,
            "type_description": None,
        }
        return_type = types.SimpleNamespace(
            name="BAPIRET2",
            fields=[
                {"name": "TYPE", **field},
                {"name": "MESSAGE", **field},
            ],
        )
        parameter = {
            "parameter_type": "RFCTYPE_CHAR",
            "direction": "RFC_IMPORT",
            "nuc_length": 12,
            "decimals": 0,
            "default_value": "",
            "parameter_text": "",
            "optional": False,
            "type_description": None,
        }
        self.parameters = [
            {"name": "USERNAME", **parameter},
            {
                "name": "RETURN",
                **parameter,
                "parameter_type": "RFCTYPE_STRUCTURE",
                "direction": "RFC_EXPORT",
                "optional": True,
                "nuc_length": 0,
                "type_description": return_type,
            },
        ]
        self.fail = False

    def __call__(self, settings: Any) -> _FakeSapConnection:
        return _FakeSapConnection(self)


# ------------------------------------------------------------------------ builders


def _build_cassandra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    password = "AUDIT-CASSANDRA-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_CASSANDRA_PASSWORD", password)
    session = _FakeCassandraSession()
    monkeypatch.setattr(cassandra_adapter, "_build_session", lambda settings: session)
    return AuditFixture(
        adapter_id="orders",
        adapter_type="cassandra",
        config={
            "hosts": ["cassandra.internal"],
            "keyspace": "shop",
            "username": "app",
            "password_env": "AUDIT_CASSANDRA_PASSWORD",
            "tables": [
                {
                    "name": "orders",
                    "columns": ["tenant", "created_at", "order_id", "total"],
                    "max_rows": 10,
                }
            ],
        },
        tool="orders_select_orders",
        success_args={"tenant": "acme"},
        invalid_args={"tenant": "acme", "unknown": 1},
        failure_args={"tenant": "acme"},
        not_logged=(password,),
        before_failure=lambda app: setattr(session, "error", RuntimeError("no hosts available")),
    )


def _build_com(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from legacy2mcp.adapters.com import adapter as com_adapter
    from legacy2mcp.adapters.com.bridge import Bridge

    fake_helper = Path(__file__).resolve().parent / "adapters" / "com" / "fake_helper.py"
    monkeypatch.setattr(
        com_adapter,
        "Bridge",
        lambda python, timeout: Bridge(python, timeout, helper=fake_helper),
    )
    secret = "AUDIT-COM-ARGUMENT-SECRET"

    def before_failure(app: Legacy2McpApp) -> None:
        app._adapters["erp"].bridge.close()

    return AuditFixture(
        adapter_id="erp",
        adapter_type="com",
        config={
            "timeout_seconds": 10,
            "objects": [
                {
                    "name": "ledger",
                    "prog_id": "Acme.Ledger",
                    "members": [
                        {
                            "name": "Post",
                            "kind": "method",
                            "read_only": True,
                            "parameters": [{"name": "Text", "type": "string"}],
                        }
                    ],
                }
            ],
        },
        tool="erp_ledger_Post",
        success_args={"Text": secret},
        invalid_args={"Text": 123},
        failure_args={"Text": secret},
        not_logged=(secret,),
        before_failure=before_failure,
    )


def _build_corba(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from legacy2mcp.adapters.corba import adapter as corba_adapter
    from legacy2mcp.adapters.corba.values import describe

    serial = "18446744073709551615"
    find = {
        "return": {"kind": "struct", "fields": {"serial": {"kind": "ulonglong"}}},
        "params": [
            {"name": "serial", "mode": "in", "type": {"kind": "ulonglong"}},
            {"name": "count", "mode": "inout", "type": {"kind": "long"}},
            {"name": "label", "mode": "out", "type": {"kind": "string", "bound": 10}},
        ],
    }
    result = {"return_value": {"serial": serial}, "label": "demo", "count": 2}

    class FakeBridge:
        def __init__(self, config: Any) -> None:
            self.fail = False

        def discover(self) -> dict[str, Any]:
            return {"find": describe(find, None)}

        def invoke(self, operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if self.fail:
                raise AdapterError("CORBA backend unavailable.")
            return result

        def close(self) -> None:
            return None

    monkeypatch.setattr(corba_adapter, "Bridge", FakeBridge)
    monkeypatch.setenv("AUDIT_CORBA_IOR", "IOR:audit-fixture")
    idl_file = tmp_path / "inventory.idl"
    shutil.copy2(
        Path(__file__).resolve().parent / "adapters" / "corba" / "inventory.idl",
        idl_file,
    )
    return AuditFixture(
        adapter_id="stock",
        adapter_type="corba",
        config={
            "idl_file": str(idl_file),
            "interface_id": "IDL:Warehouse/Inventory:1.0",
            "ior_env": "AUDIT_CORBA_IOR",
            "operations": [{"tool": "lookup", "operation": "find", "write": False}],
        },
        tool="stock_lookup",
        success_args={"serial": serial, "count": 1},
        invalid_args={"serial": serial, "count": 1, "unknown": 1},
        failure_args={"serial": serial, "count": 1},
        not_logged=(serial,),
        before_failure=lambda app: setattr(app._adapters["stock"].bridge, "fail", True),
    )


def _build_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            "CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT NOT NULL, total REAL NOT NULL);"
            "INSERT INTO orders (status, total) VALUES ('open', 10.5), ('closed', 20.0);"
        )
    monkeypatch.setenv("AUDIT_DB_DSN", str(db_path))

    def before_failure(app: Legacy2McpApp) -> None:
        adapter = app._adapters["db"]
        if adapter._conn is not None:
            adapter._conn.close()
        monkeypatch.setenv("AUDIT_DB_DSN", str(tmp_path / "missing.db"))

    return AuditFixture(
        adapter_id="db",
        adapter_type="db",
        config={
            "dialect": "sqlite",
            "dsn_env": "AUDIT_DB_DSN",
            "tables": [
                {
                    "name": "orders",
                    "columns": ["id", "status", "total"],
                    "filterable_columns": ["status"],
                }
            ],
        },
        tool="db_select_orders",
        success_args={"status": "open"},
        invalid_args={"status": "open", "unknown": 1},
        failure_args={"status": "open"},
        before_failure=before_failure,
    )


def _build_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    content = "AUDIT-DOCUMENT-CONTENT"
    (tmp_path / "guide.md").write_text(f"# Guide\n\n{content}\n", encoding="utf-8")
    return AuditFixture(
        adapter_id="runbooks",
        adapter_type="documents",
        config={"root": str(tmp_path)},
        tool="runbooks_read",
        success_args={"path": "guide.md"},
        invalid_args={"path": "guide.md", "unknown": 1},
        failure_args={"path": "missing.md"},
        not_logged=(content,),
    )


def _build_domino(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from tests import mock_domino_service
    from tests.live_server import serve_app

    password = "AUDIT-DOMINO-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_DOMINO_PASSWORD", password)
    fake_app = mock_domino_service.create_app(
        {"MCP Reader/Example": password},
    )
    port = stack.enter_context(serve_app(fake_app, 0))

    def before_failure(app: Legacy2McpApp) -> None:
        fake_app.config["FAIL"]["/api/v1/lists/Customers"] = (
            500,
            '{"message": "synthetic failure"}',
            {"Content-Type": "application/json"},
        )

    return AuditFixture(
        adapter_id="crm",
        adapter_type="domino",
        config={
            "base_url": f"http://127.0.0.1:{port}/api/v1",
            "auth": {
                "type": "login",
                "username": "MCP Reader/Example",
                "password_env": "AUDIT_DOMINO_PASSWORD",
            },
            "expected_user": "CN=MCP Reader/O=Example",
            "allow_insecure_credentials": True,
            "timeout_seconds": 10,
            "scopes": [{"name": "demo", "views": [{"name": "Customers", "max_count": 2}]}],
        },
        tool="crm_demo_list_customers",
        success_args={"start": 0, "count": 1, "key": "Ada Example"},
        invalid_args={"start": -1},
        failure_args={"count": 1},
        not_logged=(password, "Ada Example"),
        before_failure=before_failure,
    )


def _build_edi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    inbound = tmp_path / "inbound"
    inbound.mkdir()
    shutil.copy2(FIXTURES / "edi" / "po_850.x12", inbound / "po_850.x12")
    return AuditFixture(
        adapter_id="partner_edi",
        adapter_type="edi",
        config={
            "folders": [
                {
                    "name": "inbound",
                    "path": str(inbound),
                    "format": "x12",
                    "transaction_sets": ["850", "ORDERS"],
                }
            ]
        },
        tool="partner_edi_get_document",
        success_args={"folder": "inbound", "filename": "po_850.x12"},
        invalid_args={"folder": "inbound"},
        failure_args={"folder": "inbound", "filename": "missing.x12"},
    )


def _build_elasticsearch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    api_key = "AUDIT-ES-API-KEY-SECRET"
    monkeypatch.setenv("AUDIT_ES_API_KEY", api_key)
    client = _FakeEsClient()
    monkeypatch.setattr(
        server_module,
        "build_adapter",
        lambda adapter_config: ElasticsearchAdapter(
            adapter_config.id,
            adapter_config.elasticsearch_settings(),
            client=client,
        ),
    )

    def before_failure(app: Legacy2McpApp) -> None:
        client.search_response = types.SimpleNamespace(body=[])

    return AuditFixture(
        adapter_id="catalog",
        adapter_type="elasticsearch",
        config={
            "backend": "elasticsearch",
            "hosts": ["http://127.0.0.1:9200"],
            "api_key_env": "AUDIT_ES_API_KEY",
            "timeout_seconds": 1,
            "indices": [
                {
                    "name": "products",
                    "search_fields": ["name"],
                    "filter_fields": ["category"],
                    "max_size": 5,
                }
            ],
        },
        tool="catalog_search_products",
        success_args={"query": "item"},
        invalid_args={"query": "item", "unknown": 1},
        failure_args={"query": "item"},
        not_logged=(api_key,),
        before_failure=before_failure,
    )


def _build_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from legacy2mcp.adapters.email import adapter as email_adapter

    password = "AUDIT-EMAIL-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_IMAP_URL", "imaps://mail.example.invalid:993")
    monkeypatch.setenv("AUDIT_IMAP_USER", "audit-user")
    monkeypatch.setenv("AUDIT_IMAP_PASSWORD", password)
    failing = {"value": False}
    header = (
        b"From: customer@example.com\r\n"
        b"To: support@example.com\r\n"
        b"Subject: Help request\r\n"
        b"Date: Wed, 30 Dec 2026 10:00:00 +0000\r\n"
        b"\r\n"
    )

    class FakeImap:
        _encoding = "utf-8"
        sock = types.SimpleNamespace(settimeout=lambda timeout: None)

        def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
            return "OK", [b"Logged in"]

        def select(self, folder: bytes, readonly: bool = False) -> tuple[str, list[bytes]]:
            return "OK", [b"1"]

        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            if command == "SEARCH":
                if failing["value"]:
                    return "NO", [b"search failed"]
                return "OK", [b"7"]
            if command == "FETCH":
                metadata = b"1 (BODY[HEADER] {" + str(len(header)).encode() + b"})"
                return "OK", [(metadata, header)]
            raise AssertionError(f"unexpected IMAP command: {command}")

        def logout(self) -> tuple[str, list[bytes]]:
            return "BYE", [b"Logged out"]

    monkeypatch.setattr(
        email_adapter.imaplib,
        "IMAP4_SSL",
        lambda *args, **kwargs: FakeImap(),
    )
    return AuditFixture(
        adapter_id="mail",
        adapter_type="email",
        config={
            "imap_url_env": "AUDIT_IMAP_URL",
            "username_env": "AUDIT_IMAP_USER",
            "password_env": "AUDIT_IMAP_PASSWORD",
            "folders": ["INBOX"],
        },
        tool="mail_support_search",
        success_args={"folder": "INBOX", "subject": "Help", "limit": 3},
        invalid_args={"folder": "INBOX", "subject": "Help", "limit": 0},
        failure_args={"folder": "INBOX", "subject": "Help"},
        not_logged=(password,),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_file_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from tests.file_drop_servers import FtpTestServer

    root = tmp_path / "server"
    (root / "out" / "orders").mkdir(parents=True)
    (root / "out" / "orders" / "a.csv").write_bytes(b"id,item\r\n1,bolt\r\n")
    server = FtpTestServer(root)
    stack.callback(server.stop)
    password = server.password
    monkeypatch.setenv("AUDIT_DROP_URL", f"ftp://{server.user}:{password}@127.0.0.1:{server.port}")
    return AuditFixture(
        adapter_id="files",
        adapter_type="file_drop",
        config={
            "protocol": "ftp",
            "url_env": "AUDIT_DROP_URL",
            "allow_insecure_credentials": True,
            "timeout_seconds": 5,
            "drops": [
                {
                    "name": "orders",
                    "folder": "/out/orders",
                    "patterns": ["*.csv"],
                    "format": "csv",
                    "columns": [{"name": "id"}, {"name": "item"}],
                }
            ],
        },
        tool="files_read_orders",
        success_args={"filename": "a.csv"},
        invalid_args={"filename": "a.csv", "unknown": 1},
        failure_args={"filename": "missing.csv"},
        not_logged=(password,),
    )


def _build_google_sheets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from legacy2mcp.adapters.google_sheets.adapter import GoogleSheetsAdapter

    failing = {"value": False}

    def fake_get(
        self: Any, entry: Any, path: str, params: dict[str, str]
    ) -> dict[str, Any]:
        if failing["value"]:
            raise AdapterError("Google Sheets is unavailable.")
        if path.startswith("/values/"):
            return {"values": [["id", "item"], [1, "bolt"]]}
        sheet = {"title": "Orders", "gridProperties": {"rowCount": 2}}
        return {"properties": {"title": "Shop"}, "sheets": [{"properties": sheet}]}

    monkeypatch.setattr(GoogleSheetsAdapter, "_get", fake_get)
    return AuditFixture(
        adapter_id="fin",
        adapter_type="google_sheets",
        config={
            "credentials_env": "AUDIT_SHEETS_KEY_FILE",
            "cache_seconds": 0,
            "spreadsheets": [{"name": "shop", "spreadsheet_id": "sheet-id"}],
        },
        tool="fin_shop_orders_rows",
        success_args={},
        invalid_args={"filters": [{"column": "nope", "op": "eq", "value": 1}]},
        failure_args={},
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_graphql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from tests import mock_graphql_service
    from tests.live_server import serve_app

    token = "AUDIT-GRAPHQL-TOKEN-SECRET"
    port = stack.enter_context(serve_app(mock_graphql_service.create_app(token=token), 0))
    monkeypatch.setenv("AUDIT_GRAPHQL_TOKEN", token)
    query = "query GetInvoice($id: ID!) { invoice(id: $id) { id total status } }"

    def before_failure(app: Legacy2McpApp) -> None:
        monkeypatch.setenv("AUDIT_GRAPHQL_TOKEN", "WRONG-" + token)

    return AuditFixture(
        adapter_id="billing",
        adapter_type="graphql",
        config={
            "url": f"http://127.0.0.1:{port}/graphql",
            "auth": {"type": "bearer", "token_env": "AUDIT_GRAPHQL_TOKEN"},
            "operations": [{"name": "get_invoice", "query": query}],
        },
        tool="billing_get_invoice",
        success_args={"id": "2"},
        invalid_args={"id": 123},
        failure_args={"id": "2"},
        not_logged=(token,),
        before_failure=before_failure,
    )


def _build_grpc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    import grpc

    from tests.grpc_test_service import CA_CERT, SERVICE, AccountServer, write_descriptor_set

    token = "AUDIT-GRPC-TOKEN-SECRET"
    detail = "AUDIT-GRPC-DETAIL-SECRET"
    descriptor_set = write_descriptor_set(tmp_path / "bank.protoset")
    server = stack.enter_context(AccountServer(tls=True, token=token))
    monkeypatch.setenv("AUDIT_GRPC_CA", str(CA_CERT))
    monkeypatch.setenv("AUDIT_GRPC_TOKEN", token)

    def before_failure(app: Legacy2McpApp) -> None:
        server.fail_with = grpc.StatusCode.UNAVAILABLE
        server.fail_details = detail

    return AuditFixture(
        adapter_id="bank",
        adapter_type="grpc",
        config={
            "target": server.target,
            "insecure": False,
            "ca_bundle_env": "AUDIT_GRPC_CA",
            "token_env": "AUDIT_GRPC_TOKEN",
            "timeout_seconds": 5,
            "descriptor_set": str(descriptor_set),
            "operations": [{"service": SERVICE, "method": "GetAccount"}],
        },
        tool="bank_GetAccount",
        success_args={"accountId": "A-7"},
        invalid_args={"account_id": "A-9"},
        failure_args={"accountId": "A-8"},
        not_logged=(token, detail),
        before_failure=before_failure,
    )


def _build_hl7(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests.mock_mllp_service import FakeMllpEndpoint, rsp_k22

    patient = "MRN-48151623"
    name = "DOE^JANE"
    failing = {"value": False}

    def responder(request: str) -> bytes:
        return rsp_k22(request, [(patient, name)], ack="AR" if failing["value"] else "AA")

    endpoint = stack.enter_context(FakeMllpEndpoint(responder))
    query = {
        "name": "patient",
        "message_type": "QBP",
        "trigger_event": "Q22",
        "message_structure": "QBP_Q21",
        "query_name": "Q22^Find Candidates^HL7",
        "max_rows": 5,
        "params": [
            {"name": "patient_id", "field": 3, "pattern": "[A-Z0-9-]+", "description": "MRN"},
            {"name": "family_name", "field": 4, "required": False},
        ],
    }
    return AuditFixture(
        adapter_id="hl7",
        adapter_type="hl7",
        config={
            "host": endpoint.host,
            "port": endpoint.port,
            "timeout_seconds": 2.0,
            "queries": [query],
        },
        tool="hl7_query_patient",
        success_args={"patient_id": patient, "limit": 2},
        invalid_args={"patient_id": "bad value"},
        failure_args={"patient_id": patient, "limit": 2},
        not_logged=(patient, name),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_ibmi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    import requests

    from legacy2mcp.adapters.ibmi import adapter as ibmi_adapter

    password = "AUDIT-IBMI-PASSWORD-SECRET"
    key = "Z9Q4"
    failing = {"value": False}
    monkeypatch.setenv("AUDIT_IBMI_USER", "audit-user")
    monkeypatch.setenv("AUDIT_IBMI_PASSWORD", password)

    class FakeResponse:
        status_code = 200
        headers: dict[str, str] = {}

        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = chunks
            self.closed = False

        def iter_content(self, chunk_size: int) -> Any:
            yield from self.chunks

        def close(self) -> None:
            self.closed = True

    def fake_post(url: str, **kwargs: Any) -> FakeResponse:
        if failing["value"]:
            raise requests.ConnectionError()
        return FakeResponse(
            [
                b"<script><pgm><parm><data>A</data></parm>"
                b"<parm><data>12.30</data></parm></pgm></script>"
            ]
        )

    monkeypatch.setattr(ibmi_adapter.requests, "post", fake_post)
    return AuditFixture(
        adapter_id="ibmi",
        adapter_type="ibmi",
        config={
            "endpoint_url": "http://127.0.0.1:1234/xmlcgi.pgm",
            "username_env": "AUDIT_IBMI_USER",
            "password_env": "AUDIT_IBMI_PASSWORD",
            "programs": [
                {
                    "name": "read",
                    "library": "DATA",
                    "program": "GET",
                    "read_only": True,
                    "parameters": [
                        {"name": "key", "type": "char(4)"},
                        {"name": "out", "type": "packed(6,2)", "direction": "out"},
                    ],
                }
            ],
        },
        tool="ibmi_read",
        success_args={"KEY": key},
        invalid_args={"KEY": key, "UNKNOWN": 1},
        failure_args={"KEY": key},
        not_logged=(password, key),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_ims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests.adapters.ims.test_ims_adapter import (
        FakeImsConnectServer,
        _csm,
        _llzz,
        _rsm,
        _wrap_reply,
    )

    failing = {"value": False}

    def handler(frame: bytes) -> bytes:
        if failing["value"]:
            return _wrap_reply(_rsm(0x08, 0x06))
        return _wrap_reply(_llzz("OK  001250".encode("cp037")), _csm("cp037"))

    server = stack.enter_context(FakeImsConnectServer(handler))
    account = "Z9Q4ACC1"
    return AuditFixture(
        adapter_id="mainframe",
        adapter_type="ims",
        config={
            "host": server.host,
            "port": server.port,
            "datastore": "IMS1",
            "timeout_seconds": 5,
            "transactions": [
                {
                    "name": "get_balance",
                    "code": "GETBAL",
                    "read_only": True,
                    "fields": [{"name": "account", "type": "string", "length": 8}],
                    "response_fields": [
                        {"name": "status", "type": "string", "length": 4},
                        {"name": "cents", "type": "integer", "length": 6},
                    ],
                }
            ],
        },
        tool="mainframe_get_balance",
        success_args={"account": account},
        invalid_args={"account": account, "unknown": 1},
        failure_args={"account": account},
        not_logged=(account,),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_iso8583(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    spec_path = FIXTURES / "iso8583" / "synthetic_spec.json"
    message_hex = (FIXTURES / "iso8583" / "message.hex").read_text(encoding="utf-8").strip()
    return AuditFixture(
        adapter_id="iso",
        adapter_type="iso8583",
        config={
            "allow_write_operations": False,
            "max_message_bytes": 4096,
            "sensitive_fields": ["56"],
            "specs": [{"name": "synthetic", "path": str(spec_path)}],
        },
        tool="iso_decode_message",
        success_args={"spec": "synthetic", "message_hex": message_hex},
        invalid_args={"spec": "synthetic", "message_hex": "not-a-valid-message-hex"},
        failure_args={"spec": "synthetic", "message_hex": "0200"},
        not_logged=(message_hex, "4111111111111111", "CVV2=123", "1234567890ABCDEF"),
    )


def _build_jms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    password = "AUDIT-JMS-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_JMS_URL", f"stomp://svc:{password}@broker.internal:61613")
    broker = _FakeJmsBroker()
    monkeypatch.setattr(jms_adapter, "build_broker", lambda settings: broker)
    return AuditFixture(
        adapter_id="orders_jms",
        adapter_type="jms",
        config={
            "url_env": "AUDIT_JMS_URL",
            "destinations": [
                {
                    "name": "order-events",
                    "kind": "queue",
                    "direction": "both",
                    "max_messages": 5,
                    "fields": [
                        {"name": "orderId", "type": "integer", "required": True},
                        {"name": "status", "type": "string"},
                    ],
                }
            ],
        },
        tool="orders_jms_browse_order_events",
        success_args={},
        invalid_args={"destination": "payments"},
        failure_args={},
        not_logged=(password,),
        before_failure=lambda app: setattr(broker, "error", RuntimeError("socket reset")),
    )


def _build_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    path = tmp_path / "orders.jsonl"
    path.write_text(
        json.dumps({"id": 1, "item": "bolt", "note": "AUDIT-JSONL-CONTENT"}) + "\n",
        encoding="utf-8",
    )

    def before_failure(app: Legacy2McpApp) -> None:
        path.unlink()

    return AuditFixture(
        adapter_id="orders",
        adapter_type="jsonl",
        config={"path": str(path)},
        tool="orders_rows",
        success_args={"filters": [{"column": "id", "op": "eq", "value": 1}]},
        invalid_args={"filters": [{"column": "nope", "op": "eq", "value": 1}]},
        failure_args={"limit": 1},
        not_logged=("AUDIT-JSONL-CONTENT",),
        before_failure=before_failure,
    )


def _build_ldap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    password = "AUDIT-LDAP-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_LDAP_URL", "ldaps://dc1.corp.example:636")
    monkeypatch.setenv("AUDIT_LDAP_BIND_DN", "cn=reader,dc=corp,dc=example")
    monkeypatch.setenv("AUDIT_LDAP_PASSWORD", password)
    connection = _FakeLdapConnection()
    monkeypatch.setattr(ldap_adapter, "build_connection", lambda settings: connection)
    return AuditFixture(
        adapter_id="corp",
        adapter_type="ldap",
        config={
            "url_env": "AUDIT_LDAP_URL",
            "bind_dn_env": "AUDIT_LDAP_BIND_DN",
            "bind_password_env": "AUDIT_LDAP_PASSWORD",
            "base_dn": "dc=corp,dc=example",
            "operations": ["find_user"],
            "user_object_class": "user",
            "group_object_class": "group",
            "search_attributes": ["sAMAccountName", "mail"],
            "return_attributes": ["sAMAccountName", "mail", "displayName"],
        },
        tool="corp_find_user",
        success_args={"sAMAccountName": "alice"},
        invalid_args={"filter": "(objectClass=*)"},
        failure_args={"sAMAccountName": "alice"},
        not_logged=(password,),
        before_failure=lambda app: setattr(
            connection, "error", RuntimeError(f"ldap://admin:{password}@dc1.corp.example")
        ),
    )


def _build_mastodon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from legacy2mcp.adapters.mastodon import adapter as mastodon_adapter
    from tests.adapters.mastodon.test_mastodon_adapter import FakeMastodon
    from tests.live_server import serve_app

    token = "AUDIT-MASTODON-TOKEN-SECRET"
    monkeypatch.setenv("AUDIT_MASTODON_TOKEN", token)
    fake = FakeMastodon()
    port = stack.enter_context(serve_app(fake.app, 0))
    monkeypatch.setattr(
        mastodon_adapter,
        "_api_origin",
        lambda instance: f"http://127.0.0.1:{port}",
    )
    return AuditFixture(
        adapter_id="masto",
        adapter_type="mastodon",
        config={
            "instance": "https://social.example.invalid",
            "token_env": "AUDIT_MASTODON_TOKEN",
            "timeout_seconds": 5,
        },
        tool="masto_search",
        success_args={"query": "alice"},
        invalid_args={"query": ""},
        failure_args={"query": "alice"},
        not_logged=(token,),
        before_failure=lambda app: setattr(fake, "status", 500),
    )


def _build_mongodb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    password = "AUDIT-MONGO-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_MONGO_DSN", f"mongodb://admin:{password}@db.internal:27017")
    client = _FakeMongoClient()
    monkeypatch.setattr(mongodb_adapter, "build_client", lambda settings: client)
    return AuditFixture(
        adapter_id="shop",
        adapter_type="mongodb",
        config={
            "dsn_env": "AUDIT_MONGO_DSN",
            "database": "shop",
            "collections": [
                {
                    "name": "orders",
                    "max_rows": 3,
                    "fields": [
                        {"name": "status", "type": "string", "filter": "equality"},
                        {"name": "total", "type": "number", "filter": "range"},
                    ],
                }
            ],
        },
        tool="shop_find_orders",
        success_args={"status": "pending"},
        invalid_args={"status": "pending", "unknown": 1},
        failure_args={"status": "pending"},
        not_logged=(password,),
        before_failure=lambda app: setattr(
            client, "error", RuntimeError(f"server selection failed for {password}")
        ),
    )


def _build_mqtt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests.mock_mqtt_broker import MqttTestBroker

    password = "AUDIT-MQTT-PASSWORD-SECRET"
    broker = MqttTestBroker(username="plant", password=password).start()
    stack.callback(broker.stop)
    broker.retained["plant/boiler/1/temperature"] = b"70"
    monkeypatch.setenv("AUDIT_MQTT_URL", f"mqtt://plant:{password}@127.0.0.1:{broker.port}")

    def before_failure(app: Legacy2McpApp) -> None:
        broker.refuse_subscriptions = True

    return AuditFixture(
        adapter_id="plant",
        adapter_type="mqtt",
        config={
            "url_env": "AUDIT_MQTT_URL",
            "timeout_seconds": 2,
            "wait_seconds": 0.5,
            "topics": [
                {
                    "name": "boiler_temp",
                    "topic": "plant/boiler/1/temperature",
                    "description": "Celsius.",
                }
            ],
        },
        tool="plant_latest_boiler_temp",
        success_args={},
        invalid_args={"unknown": 1},
        failure_args={},
        not_logged=(password,),
        before_failure=before_failure,
    )


def _build_oncrpc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from tests.mock_oncrpc_service import FakeRpcServer, accepted, record

    failing = {"value": False}

    def responder(call: Any) -> bytes:
        if failing["value"]:
            return record(accepted(call.xid, stat=4))
        return record(accepted(call.xid, struct.pack(">I", 2)))

    server = stack.enter_context(FakeRpcServer(responder))
    return AuditFixture(
        adapter_id="billing",
        adapter_type="oncrpc",
        config={
            "host": server.host,
            "port": server.port,
            "definition": str(FIXTURES / "oncrpc" / "billing.x"),
            "program": "BILLING_PROG",
            "version": "BILLING_VERS",
            "procedures": [{"name": "GET_ACCOUNT_COUNT"}],
        },
        tool="billing_GET_ACCOUNT_COUNT",
        success_args={},
        invalid_args={"unknown": 1},
        failure_args={},
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_opcua(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests.opcua_test_server import OpcUaTestServer

    user = "plant-reader"
    password = "AUDIT-OPCUA-PASSWORD-SECRET"
    server = OpcUaTestServer(username=user, password=password).start()
    stack.callback(server.stop)
    monkeypatch.setenv(
        "AUDIT_OPCUA_URL", f"opc.tcp://{user}:{password}@127.0.0.1:{server.port}/test/"
    )

    def before_failure(app: Legacy2McpApp) -> None:
        monkeypatch.setenv(
            "AUDIT_OPCUA_URL",
            f"opc.tcp://{user}:wrong-{password}@127.0.0.1:{server.port}/test/",
        )

    return AuditFixture(
        adapter_id="plant",
        adapter_type="opcua",
        config={
            "url_env": "AUDIT_OPCUA_URL",
            "allow_insecure_credentials": True,
            "timeout_seconds": 5,
            "nodes": [{"name": "boiler_temp", "node_id": "ns=2;s=Boiler.Temperature"}],
        },
        tool="plant_read_boiler_temp",
        success_args={},
        invalid_args={"unknown": 1},
        failure_args={},
        not_logged=(password,),
        before_failure=before_failure,
    )


def _build_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    shutil.copy2(FIXTURES / "pdf" / "text.pdf", tmp_path / "text.pdf")
    return AuditFixture(
        adapter_id="manuals",
        adapter_type="pdf",
        config={"root": str(tmp_path)},
        tool="manuals_read_pages",
        success_args={"document": "text.pdf", "from_page": 1, "to_page": 1},
        invalid_args={"document": "text.pdf", "from_page": 0},
        failure_args={"document": "missing.pdf", "from_page": 1},
    )


def _build_psd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from PIL import Image
    from psd_tools import PSDImage

    psd = PSDImage.new("RGB", (400, 300))
    background = psd.create_pixel_layer(
        Image.new("RGB", (400, 300), (240, 240, 240)), name="Background"
    )
    psd.create_group([background], name="Layout")
    psd.create_pixel_layer(
        Image.new("RGB", (120, 60), (10, 120, 200)), name="Banner", top=20, left=30
    )
    psd.save(tmp_path / "campaign.psd")
    return AuditFixture(
        adapter_id="assets",
        adapter_type="psd",
        config={"root": str(tmp_path)},
        tool="assets_layers",
        success_args={"path": "campaign.psd"},
        invalid_args={"path": "campaign.psd", "unknown": 1},
        failure_args={"path": "missing.psd"},
    )


def _build_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    password = "AUDIT-QUEUE-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_QUEUE_URL", f"amqp://svc:{password}@broker.internal:5672/%2F")
    broker = _FakeQueueBroker()
    monkeypatch.setattr(queue_adapter, "build_broker", lambda settings: broker)
    return AuditFixture(
        adapter_id="orders_mq",
        adapter_type="queue",
        config={
            "url_env": "AUDIT_QUEUE_URL",
            "queues": [
                {
                    "name": "order-events",
                    "direction": "both",
                    "max_messages": 5,
                    "fields": [
                        {"name": "orderId", "type": "integer", "required": True},
                        {"name": "status", "type": "string"},
                    ],
                }
            ],
        },
        tool="orders_mq_peek_order_events",
        success_args={},
        invalid_args={"queue": "payments"},
        failure_args={},
        not_logged=(password,),
        before_failure=lambda app: setattr(broker, "error", RuntimeError("broker channel closed")),
    )


def _build_redis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    import fakeredis

    password = "AUDIT-REDIS-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_REDIS_URL", f"redis://svc:{password}@redis.internal:6379/0")
    client = fakeredis.FakeRedis()
    client.set("user:7:profile", "hello")
    monkeypatch.setattr(
        server_module,
        "build_adapter",
        lambda adapter_config: RedisAdapter(
            adapter_config.id,
            adapter_config.redis_settings(),
            client=client,
        ),
    )

    def before_failure(app: Legacy2McpApp) -> None:
        app._adapters["kv"]._injected_client = _ExplodingRedisClient()

    return AuditFixture(
        adapter_id="kv",
        adapter_type="redis",
        config={
            "url_env": "AUDIT_REDIS_URL",
            "keys": [{"name": "profile", "key_pattern": "user:{id}:profile", "type": "string"}],
        },
        tool="kv_get_profile",
        success_args={"id": "7"},
        invalid_args={"id": "7", "unknown": 1},
        failure_args={"id": "7"},
        not_logged=(password,),
        before_failure=before_failure,
    )


def _build_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests import mock_rest_service
    from tests.live_server import serve_app

    token = "AUDIT-REST-TOKEN-SECRET"
    port = stack.enter_context(serve_app(mock_rest_service.create_app(), 0))
    monkeypatch.setenv("AUDIT_REST_TOKEN", token)
    return AuditFixture(
        adapter_id="rest",
        adapter_type="rest",
        config={
            "base_url": f"http://127.0.0.1:{port}",
            "auth": {"type": "bearer", "token_env": "AUDIT_REST_TOKEN"},
            "endpoints": [
                {
                    "name": "get_order",
                    "method": "GET",
                    "path": "/orders/{order_id}",
                    "params": [{"name": "order_id", "location": "path", "type": "integer"}],
                }
            ],
        },
        tool="rest_get_order",
        success_args={"order_id": 1},
        invalid_args={"order_id": "abc"},
        failure_args={"order_id": 999},
        not_logged=(token,),
    )


def _build_rmi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    password = "AUDIT-RMI-PASSWORD-SECRET"
    monkeypatch.setenv("API_PASSWORD", password)
    failing = {"value": False}

    def fake_run(command: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        message = json.loads(kwargs["input"])
        assert "API_PASSWORD" not in kwargs["env"]
        if message["arguments"] is None:
            schema = {
                "input": {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                "output": {"type": "string"},
            }
            result: Any = {method["tool"]: schema for method in message["methods"]}
        elif failing["value"]:
            result = {"error": "call"}
        else:
            result = "42.00"
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps({"result": result}).encode()
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    return AuditFixture(
        adapter_id="bank",
        adapter_type="rmi",
        config={
            "host": "localhost",
            "service_port": 1200,
            "classpath": [str(tmp_path / "client.jar")],
            "methods": [
                {
                    "tool": "balance",
                    "binding": "accounts",
                    "interface": "bank.Accounts",
                    "method": "balance",
                    "parameter_types": ["long"],
                    "write": False,
                }
            ],
        },
        tool="bank_balance",
        success_args={"id": 123456789},
        invalid_args={"id": "not-an-integer"},
        failure_args={"id": 123456789},
        not_logged=(password, "123456789"),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


def _build_sap_rfc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    password = "AUDIT-SAP-PASSWORD-SECRET"
    monkeypatch.setenv("AUDIT_SAP_USER", "reader")
    monkeypatch.setenv("AUDIT_SAP_PASSWORD", password)
    monkeypatch.setenv("AUDIT_SAP_CLIENT", "100")
    monkeypatch.setenv("AUDIT_SAP_ASHOST", "sap.example.test")
    monkeypatch.setenv("AUDIT_SAP_SYSNR", "00")
    factory = _FakeSapFactory()
    monkeypatch.setattr(sap_rfc_adapter, "build_connection", factory)
    return AuditFixture(
        adapter_id="sap",
        adapter_type="sap_rfc",
        config={
            "connection": {
                "user_env": "AUDIT_SAP_USER",
                "password_env": "AUDIT_SAP_PASSWORD",
                "client_env": "AUDIT_SAP_CLIENT",
                "ashost_env": "AUDIT_SAP_ASHOST",
                "sysnr_env": "AUDIT_SAP_SYSNR",
            },
            "functions": [
                {
                    "name": "BAPI_USER_GET_DETAIL",
                    "description": "Get a synthetic user.",
                    "write": False,
                }
            ],
        },
        tool="sap_BAPI_USER_GET_DETAIL",
        success_args={"USERNAME": "ALICE"},
        invalid_args={"USERNAME": "ALICE", "UNKNOWN": 1},
        failure_args={"USERNAME": "ALICE"},
        not_logged=(password,),
        before_failure=lambda app: setattr(factory, "fail", True),
    )


def _build_soap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack) -> AuditFixture:
    from tests import mock_soap_service
    from tests.live_server import serve_app

    password = "AUDIT-SOAP-PASSWORD-SECRET"
    # The port is only known after serve_app binds; WSDL discovery uses the env
    # URL, and service_address overrides the placeholder location in the WSDL.
    port = stack.enter_context(
        serve_app(mock_soap_service.create_app("http://127.0.0.1:9/calculator"), 0)
    )
    endpoint = f"http://127.0.0.1:{port}/calculator"
    monkeypatch.setenv("AUDIT_SOAP_PASSWORD", password)
    return AuditFixture(
        adapter_id="calc",
        adapter_type="soap",
        config={
            "wsdl_url": f"{endpoint}?wsdl",
            "service_address": endpoint,
            "auth": {"type": "basic", "username": "svc", "password_env": "AUDIT_SOAP_PASSWORD"},
        },
        tool="calc_Divide",
        success_args={"intA": 6, "intB": 3},
        invalid_args={"intA": 6, "intB": 3, "unknown": 1},
        failure_args={"intA": 1, "intB": 0},
        not_logged=(password,),
    )


def _build_spreadsheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    csv_path = tmp_path / "orders.csv"
    csv_path.write_text(
        "order_id,customer,amount,paid,ordered_on\n"
        "1001,Acme Corp,250.50,true,2026-11-02\n"
        "1002,Globex,99,false,2026-11-15\n",
        encoding="utf-8",
    )

    def before_failure(app: Legacy2McpApp) -> None:
        csv_path.unlink()

    return AuditFixture(
        adapter_id="sales",
        adapter_type="spreadsheet",
        config={"path": str(csv_path)},
        tool="sales_orders_rows",
        success_args={"filters": [{"column": "order_id", "op": "eq", "value": 1002}]},
        invalid_args={"filters": [{"column": "nope", "op": "eq", "value": 1}]},
        failure_args={},
        before_failure=before_failure,
    )


def _build_swift_mt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    inbox = tmp_path / "in"
    inbox.mkdir()
    statement = (
        ":20:STMT1\n"
        ":25:37040044/0532013000EUR\n"
        ":28C:00001/001\n"
        ":60F:C251230EUR1000,00\n"
        ":61:2512301231C100,00NTRFREF1//BANK1\n"
        "FIRST ENTRY\n"
        ":86:ONE LINE\n"
        "AND ANOTHER\n"
        ":61:2601020102D30,50NCHGNONREF\n"
        ":61:2601020102RC10,00NRTIREF3\n"
        ":86:166?00TRANSFER?20PURPOSE ?21TEXT?32A NAME\n"
        ":62F:C260102EUR1059,50\n"
        ":64:C260102EUR1059,50\n"
        ":86:END OF STATEMENT\n"
    )
    (inbox / "a.sta").write_text(statement, encoding="utf-8")
    return AuditFixture(
        adapter_id="mt",
        adapter_type="swift_mt",
        config={"folders": [{"name": "in", "path": str(inbox)}]},
        tool="mt_get_message",
        success_args={"folder": "in", "file": "a.sta"},
        invalid_args={"folder": "nope", "file": "a.sta"},
        failure_args={"folder": "in", "file": "missing.sta"},
        not_logged=("0532013000", "STMT1", "PURPOSE"),
    )


def _build_tn3270(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from tests.adapters.tn3270.fake_host import FakeHost

    user, password = "ALICE01", "pw-77XQ"
    monkeypatch.setenv("BANK_USER", user)
    monkeypatch.setenv("BANK_PASSWORD", password)
    host = stack.enter_context(FakeHost())

    def typed(row: int, col: int, **source: Any) -> dict[str, Any]:
        return {"type": {"row": row, "col": col, **source}}

    flow = {
        "name": "look",
        "read_only": True,
        "params": [{"name": "account", "max_length": 8, "pattern": "[0-9]+"}],
        "steps": [
            {"wait": "FAKEBANK LOGON"},
            typed(5, 24, env="BANK_USER"),
            typed(7, 25, env="BANK_PASSWORD"),
            {"press": "enter"},
            {"wait": "ACCOUNT INQUIRY"},
            typed(4, 19, param="account"),
            {"press": "enter"},
            {"wait": "BALANCE"},
        ],
        "outputs": [
            {"name": "name", "row": 6, "col": 15, "length": 14},
            {"name": "balance", "row": 7, "col": 15, "length": 12},
        ],
        "logoff": [
            {"press": "pf3"},
            {"wait": "READY"},
            typed(2, 2, text="LOGOFF"),
            {"press": "enter"},
        ],
    }

    def before_failure(app: Legacy2McpApp) -> None:
        host.mode = "hangup"

    return AuditFixture(
        adapter_id="bank",
        adapter_type="tn3270",
        config={
            "host": "127.0.0.1",
            "port": host.port,
            "tls": False,
            "allow_insecure_credentials": True,
            "settle_ms": 50,
            "timeout_seconds": 5,
            "flows": [flow],
        },
        tool="bank_look",
        success_args={"account": "12"},
        invalid_args={"account": "12\n"},
        failure_args={"account": "12"},
        not_logged=(user, password, "TOPSECRET"),
        before_failure=before_failure,
    )


def _build_tn5250(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack: ExitStack
) -> AuditFixture:
    from legacy2mcp.adapters.tn5250 import adapter as tn5250_adapter
    from legacy2mcp.adapters.tn5250.client import ClientError, ClientErrorReason
    from tests.adapters.tn5250.test_tn5250_adapter import FLOW, FakeClient

    user, password = "ALICE01", "pw-77XQ"
    account = "98765432"
    monkeypatch.setenv("IBMI_USER", user)
    monkeypatch.setenv("IBMI_PASSWORD", password)
    failing = {"value": False}

    class FlakyClient(FakeClient):
        def wait_ready(self, text: str | None, deadline: float, settle: float) -> None:
            if failing["value"]:
                raise ClientError(ClientErrorReason.CONNECTION_FAILED)
            super().wait_ready(text, deadline, settle)

    monkeypatch.setattr(tn5250_adapter, "_new_client", lambda settings, ca_file: FlakyClient())
    return AuditFixture(
        adapter_id="ibmi",
        adapter_type="tn5250",
        config={
            "host": "pub400.example.test",
            "port": 992,
            "tls": True,
            "timeout_seconds": 5,
            "settle_ms": 50,
            "flows": [copy.deepcopy(FLOW)],
        },
        tool="ibmi_lookup",
        success_args={"account": account},
        invalid_args={"account": "12\n"},
        failure_args={"account": account},
        not_logged=(user, password, account),
        before_failure=lambda app: failing.__setitem__("value", True),
    )


CASES = [
    AuditCase("cassandra", _build_cassandra),
    AuditCase("com", _build_com),
    AuditCase("corba", _build_corba),
    AuditCase("db", _build_db),
    AuditCase("documents", _build_documents),
    AuditCase("domino", _build_domino, ("flask",)),
    AuditCase("edi", _build_edi),
    AuditCase("elasticsearch", _build_elasticsearch),
    AuditCase("email", _build_email),
    AuditCase("file_drop", _build_file_drop, ("paramiko",)),
    AuditCase("google_sheets", _build_google_sheets),
    AuditCase("graphql", _build_graphql, ("graphql", "flask")),
    AuditCase("grpc", _build_grpc, ("grpc",)),
    AuditCase("hl7", _build_hl7, ("hl7",)),
    AuditCase("ibmi", _build_ibmi),
    AuditCase("ims", _build_ims),
    AuditCase("iso8583", _build_iso8583, ("iso8583",)),
    AuditCase("jms", _build_jms),
    AuditCase("jsonl", _build_jsonl),
    AuditCase("ldap", _build_ldap),
    AuditCase("mastodon", _build_mastodon, ("flask",)),
    AuditCase("mongodb", _build_mongodb, ("mongomock",)),
    AuditCase("mqtt", _build_mqtt, ("paho.mqtt.client",)),
    AuditCase("oncrpc", _build_oncrpc),
    AuditCase("opcua", _build_opcua, ("asyncua",)),
    AuditCase("pdf", _build_pdf, ("pypdf",)),
    AuditCase("psd", _build_psd, ("psd_tools",)),
    AuditCase("queue", _build_queue),
    AuditCase("redis", _build_redis, ("fakeredis",)),
    AuditCase("rest", _build_rest, ("flask",)),
    AuditCase("rmi", _build_rmi),
    AuditCase("sap_rfc", _build_sap_rfc),
    AuditCase("soap", _build_soap, ("zeep", "flask", "lxml")),
    AuditCase("spreadsheet", _build_spreadsheet),
    AuditCase("swift_mt", _build_swift_mt),
    AuditCase("tn3270", _build_tn3270, ("tnz",)),
    AuditCase("tn5250", _build_tn5250),
]


# --------------------------------------------------------------------------- test


def _config(fixture: AuditFixture, audit_path: Path) -> Legacy2McpConfig:
    return Legacy2McpConfig(
        server=ServerConfig(name="audit-test"),
        adapters=[
            AdapterConfig(
                id=fixture.adapter_id,
                type=fixture.adapter_type,
                config=fixture.config,
            )
        ],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit_path))),
    )


async def _assert_audited_call(
    app: Legacy2McpApp,
    audit_path: Path,
    tool: str,
    arguments: dict[str, Any],
    outcome: str,
    not_logged: tuple[str, ...],
    *,
    invalid: bool = False,
) -> None:
    audit_path.write_text("", encoding="utf-8")
    if outcome == "success":
        [content] = await app._dispatch(tool, arguments)
        assert content.text
    else:
        with pytest.raises(ValueError):
            await app._dispatch(tool, arguments)

    raw = audit_path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert [record["event"] for record in records] == [
        "tool_call_start",
        f"tool_call_{outcome}",
    ]
    assert all(record["tool"] == tool for record in records)
    assert all(record["identity"] == "unknown" for record in records)
    if outcome == "error":
        assert records[1]["error"]
        if invalid:
            assert "schema validation" in records[1]["error"].lower()
        else:
            assert "schema validation" not in records[1]["error"].lower()
    else:
        assert "error" not in records[1]
    for value in not_logged:
        assert value not in raw, f"{value!r} leaked into the audit log for {tool}"


async def _assert_refused_call(
    app: Legacy2McpApp,
    audit_path: Path,
    tool: str,
    not_logged: tuple[str, ...],
) -> None:
    audit_path.write_text("", encoding="utf-8")
    caller_value = "AUDIT-REFUSED-ARGUMENT-SECRET"
    with pytest.raises(ValueError) as refused:
        await app._dispatch(tool, {"caller-value": caller_value})
    assert str(refused.value) == f"Unknown tool: '{tool}'"

    raw = audit_path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert len(records) == 1
    record = records[0]
    assert isinstance(record.pop("timestamp"), float)
    assert record == {
        "event": "tool_call_denied",
        "tool": tool,
        "identity": "unknown",
        "reason": "not_served",
    }
    for value in (*not_logged, caller_value):
        assert value not in raw, f"{value!r} leaked into the denied audit line for {tool}"


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
async def test_audit_records_for_each_adapter_call(
    case: AuditCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for package in case.requires:
        pytest.importorskip(package)

    with ExitStack() as stack:
        fixture = case.build(tmp_path, monkeypatch, stack)
        audit_path = tmp_path / AUDIT_FILE
        app = Legacy2McpApp(_config(fixture, audit_path))
        try:
            await _assert_audited_call(
                app,
                audit_path,
                fixture.tool,
                fixture.success_args,
                "success",
                fixture.not_logged,
            )
            await _assert_audited_call(
                app,
                audit_path,
                fixture.tool,
                fixture.invalid_args,
                "error",
                fixture.not_logged,
                invalid=True,
            )
            if fixture.before_failure is not None:
                fixture.before_failure(app)
            await _assert_audited_call(
                app,
                audit_path,
                fixture.tool,
                fixture.failure_args,
                "error",
                fixture.not_logged,
            )
            await _assert_refused_call(
                app,
                audit_path,
                f"{fixture.adapter_id}_not_a_served_tool",
                fixture.not_logged,
            )
        finally:
            app.close()


@pytest.mark.parametrize("adapter_type", sorted(ADAPTERS))
def test_every_registered_adapter_has_an_audit_case(adapter_type: str) -> None:
    if adapter_type not in {case.name for case in CASES}:
        pytest.fail(
            f"Adapter type '{adapter_type}' is registered but has no case in CASES "
            f"({Path(__file__).name}), so nothing checks its audit logging. Add one."
        )

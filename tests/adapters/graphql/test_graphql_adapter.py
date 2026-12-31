from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import ValidationError as PydanticValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.graphql.adapter import GraphQLAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    GraphQLAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.security.validation import ValidationError, validate_arguments
from legacy2mcp.server import Legacy2McpApp

# The graphql extra is optional: without it this module is skipped and the
# rest of the suite still runs on the core install.
pytest.importorskip("graphql")

from tests import mock_graphql_service  # noqa: E402  (imports graphql-core)
from tests.live_server import serve_app

PORT = 8297
URL = f"http://127.0.0.1:{PORT}/graphql"
TOKEN = "test-graphql-token"

GET_INVOICE = "query GetInvoice($id: ID!) { invoice(id: $id) { id total status } }"
LIST_INVOICES = (
    "query ListInvoices($status: String, $limit: Int = 10) "
    "{ invoices(status: $status, limit: $limit) { id status } }"
)
CANCEL_INVOICE = "mutation Cancel($id: ID!) { cancelInvoice(id: $id) { id status } }"


@pytest.fixture(scope="module", autouse=True)
def graphql_server():
    app =mock_graphql_service.create_app(token=TOKEN)
    with serve_app(app, PORT):
        yield


@pytest.fixture(autouse=True)
def graphql_token(monkeypatch):
    monkeypatch.setenv("GRAPHQL_TOKEN", TOKEN)


def _config(allow_write_operations: bool = False, url: str = URL, operations=None) -> dict:
    return {
        "url": url,
        "auth": {"type": "bearer", "token_env": "GRAPHQL_TOKEN"},
        "allow_write_operations": allow_write_operations,
        "operations": operations
        if operations is not None
        else [
            {"name": "get_invoice", "query": GET_INVOICE},
            {"name": "list_invoices", "query": LIST_INVOICES},
            {"name": "cancel_invoice", "query": CANCEL_INVOICE},
        ],
    }


def _adapter(**kwargs) -> GraphQLAdapter:
    adapter = GraphQLAdapter("billing", GraphQLAdapterSettings.model_validate(_config(**kwargs)))
    adapter.discover_tools()
    return adapter


def test_mutations_hidden_by_default():
    tools = GraphQLAdapter("billing", GraphQLAdapterSettings.model_validate(_config())).discover_tools()
    assert {t.name for t in tools} == {"billing_get_invoice", "billing_list_invoices"}
    assert all(t.metadata["side_effect"] == "read" for t in tools)


def test_mutations_exposed_when_allowed():
    tools = GraphQLAdapter(
        "billing", GraphQLAdapterSettings.model_validate(_config(allow_write_operations=True))
    ).discover_tools()
    cancel = next(t for t in tools if t.name == "billing_cancel_invoice")
    assert cancel.metadata["write"] is True
    assert cancel.metadata["graphql_operation_type"] == "mutation"


def test_input_schema_comes_from_variable_definitions():
    tools = GraphQLAdapter("billing", GraphQLAdapterSettings.model_validate(_config())).discover_tools()
    by_name = {t.name: t for t in tools}
    assert by_name["billing_get_invoice"].input_schema == {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
        "additionalProperties": False,
    }
    # Nullable and defaulted variables are optional; Int keeps its 32-bit bounds.
    listing = by_name["billing_list_invoices"].input_schema
    assert listing["required"] == []
    assert listing["properties"]["limit"] == {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1}


def test_lists_non_null_and_mapped_custom_scalars():
    settings = GraphQLAdapterSettings.model_validate(
        {
            "url": URL,
            "scalars": {"DateTime": "string"},
            "operations": [
                {
                    "name": "search",
                    "query": "query S($ids: [ID!]!, $since: DateTime, $paid: Boolean!) { invoices { id } }",
                }
            ],
        }
    )
    [tool] = GraphQLAdapter("billing", settings).discover_tools()
    assert tool.input_schema["properties"] == {
        "ids": {"type": "array", "items": {"type": "string"}},
        "since": {"type": "string"},
        "paid": {"type": "boolean"},
    }
    assert tool.input_schema["required"] == ["ids", "paid"]


def test_extra_arguments_are_rejected_by_the_schema():
    adapter = _adapter()
    tool = next(t for t in adapter.discover_tools() if t.name == "billing_get_invoice")
    with pytest.raises(ValidationError):
        validate_arguments({"id": "1", "query": "{ __schema { types { name } } }"}, tool.input_schema, tool.name)


@pytest.mark.parametrize(
    ("query", "operation_name", "message"),
    [
        ("subscription S { invoices { id } }", None, "subscriptions are not supported"),
        (GET_INVOICE + " " + LIST_INVOICES, None, "more than one operation"),
        (GET_INVOICE, "Nope", "is not an operation in the document"),
        ("query Q($f: InvoiceFilter) { invoices { id } }", None, "InvoiceFilter"),
        ("query { invoices { id }", None, "not a valid GraphQL document"),
        ("fragment F on Invoice { id }", None, "no query or mutation"),
    ],
)
def test_unsafe_documents_fail_config_validation(query, operation_name, message):
    with pytest.raises(PydanticValidationError, match=message):
        GraphQLAdapterSettings.model_validate(
            _config(operations=[{"name": "op", "query": query, "operation_name": operation_name}])
        )


def test_duplicate_operation_names_fail_config_validation():
    with pytest.raises(PydanticValidationError, match="more than once"):
        GraphQLAdapterSettings.model_validate(
            _config(operations=[{"name": "op", "query": GET_INVOICE}, {"name": "op", "query": LIST_INVOICES}])
        )


def test_operation_name_picks_one_operation_of_several():
    adapter = _adapter(
        operations=[{"name": "listing", "query": GET_INVOICE + " " + LIST_INVOICES, "operation_name": "ListInvoices"}]
    )
    result = asyncio.run(adapter.invoke("billing_listing", {"status": "open"}))
    assert result == {"invoices": [{"id": "2", "status": "open"}]}


def test_a_mutation_next_to_the_selected_query_never_reaches_the_server():
    # operation_name picks the query, so the tool is a read and is exposed --
    # but the mutation stored beside it must not be sent at all, whether or
    # not the server honours operationName.
    document = GET_INVOICE + " mutation Wipe { cancelInvoice(id: \"1\") { id } }"
    adapter = _adapter(operations=[{"name": "get", "query": document, "operation_name": "GetInvoice"}])
    [tool] = adapter.discover_tools()
    assert tool.metadata["side_effect"] == "read"

    mock_graphql_service.RECEIVED.clear()
    result = asyncio.run(adapter.invoke("billing_get", {"id": "1"}))
    assert result["invoice"]["status"] == "paid"
    [sent] = mock_graphql_service.RECEIVED
    assert "GetInvoice" in sent
    assert "mutation" not in sent and "cancelInvoice" not in sent


def test_fragments_are_sent_with_the_selected_operation():
    document = (
        "query GetInvoice($id: ID!) { invoice(id: $id) { ...Core } } "
        "query Other { invoices { ...Core } } "
        "fragment Core on Invoice { id status }"
    )
    adapter = _adapter(operations=[{"name": "get", "query": document, "operation_name": "GetInvoice"}])
    mock_graphql_service.RECEIVED.clear()
    result = asyncio.run(adapter.invoke("billing_get", {"id": "2"}))
    assert result == {"invoice": {"id": "2", "status": "open"}}
    [sent] = mock_graphql_service.RECEIVED
    assert "fragment Core" in sent and "Other" not in sent


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ({**_config(), "allow_write_operation": True}, "allow_write_operation"),
        (_config(operations=[{"name": "op", "query": GET_INVOICE, "write": True}]), "write"),
    ],
)
def test_unknown_config_keys_are_rejected(config, key):
    with pytest.raises(PydanticValidationError, match=key):
        GraphQLAdapterSettings.model_validate(config)


def test_query_returns_plain_data():
    result = asyncio.run(_adapter().invoke("billing_get_invoice", {"id": "1"}))
    assert result == {"invoice": {"id": "1", "total": 42.5, "status": "paid"}}


def test_mutation_runs_when_allowed():
    result = asyncio.run(_adapter(allow_write_operations=True).invoke("billing_cancel_invoice", {"id": "2"}))
    assert result == {"cancelInvoice": {"id": "2", "status": "cancelled"}}


def test_hidden_mutation_cannot_be_invoked():
    with pytest.raises(AdapterError, match="Unknown tool"):
        asyncio.run(_adapter().invoke("billing_cancel_invoice", {"id": "2"}))


def test_graphql_errors_are_adapter_errors_even_with_partial_data():
    adapter = _adapter(operations=[{"name": "partial", "query": "query P { invoices { id } broken }"}])
    with pytest.raises(AdapterError, match="database is down"):
        asyncio.run(adapter.invoke("billing_partial", {}))


def test_http_failures_are_adapter_errors(monkeypatch):
    monkeypatch.setenv("GRAPHQL_TOKEN", "wrong")
    with pytest.raises(AdapterError, match="unauthorized"):
        asyncio.run(_adapter().invoke("billing_get_invoice", {"id": "1"}))

    adapter = _adapter(url=f"http://127.0.0.1:{PORT}/not-graphql")
    with pytest.raises(AdapterError, match="HTTP 502"):
        asyncio.run(adapter.invoke("billing_get_invoice", {"id": "1"}))

    adapter = _adapter(url="http://127.0.0.1:1/graphql")
    with pytest.raises(AdapterError, match="HTTP error"):
        asyncio.run(adapter.invoke("billing_get_invoice", {"id": "1"}))


def test_missing_token_env_is_an_adapter_error(monkeypatch):
    monkeypatch.delenv("GRAPHQL_TOKEN")
    with pytest.raises(AdapterError, match="GRAPHQL_TOKEN"):
        asyncio.run(_adapter().invoke("billing_get_invoice", {"id": "1"}))


def test_bearer_token_redacted_in_request_exception(monkeypatch):
    import requests

    secret = "super-secret-bearer-token-xyz"
    monkeypatch.setenv("GRAPHQL_TOKEN", secret)
    adapter = _adapter()

    def boom(*args, **kwargs):
        raise requests.exceptions.ConnectionError(f"failed with Authorization: Bearer {secret}")

    monkeypatch.setattr(requests, "post", boom)
    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(adapter.invoke("billing_get_invoice", {"id": "1"}))
    assert secret not in str(exc_info.value)
    assert "[redacted]" in str(exc_info.value)


def test_bearer_token_redacted_before_error_truncation(monkeypatch):
    import requests

    secret = "super-secret-bearer-token-1234567890"
    monkeypatch.setenv("GRAPHQL_TOKEN", secret)
    adapter = _adapter()

    class _FakeResponse:
        ok = True
        status_code = 200

        def json(self):
            return {"errors": [{"message": ("x" * 190) + secret + " tail"}]}

    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _FakeResponse())
    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(adapter.invoke("billing_get_invoice", {"id": "1"}))
    message = str(exc_info.value)
    assert "super-secret" not in message
    assert secret not in message
    assert "[redacted]" in message


def test_basic_auth_secrets_redacted_in_errors(monkeypatch):
    import base64

    import requests

    password = "basic-secret-password!"
    encoded = base64.b64encode(f"svc:{password}".encode("utf-8")).decode("ascii")
    monkeypatch.setenv("GRAPHQL_PASS", password)
    settings = GraphQLAdapterSettings.model_validate(
        {
            "url": URL,
            "auth": {"type": "basic", "username": "svc", "password_env": "GRAPHQL_PASS"},
            "operations": [{"name": "get_invoice", "query": GET_INVOICE}],
        }
    )
    adapter = GraphQLAdapter("billing", settings)
    adapter.discover_tools()

    class _FakeResponse:
        ok = True
        status_code = 200

        def json(self):
            return {"errors": [{"message": f"bad auth {encoded} for {password}"}]}

    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: _FakeResponse())
    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(adapter.invoke("billing_get_invoice", {"id": "1"}))
    message = str(exc_info.value)
    assert password not in message
    assert encoded not in message
    assert "[redacted]" in message


def test_end_to_end_call_is_audit_logged(tmp_path):
    config = Legacy2McpConfig(
        server=ServerConfig(name="test"),
        adapters=[AdapterConfig(id="billing", type="graphql", config=_config())],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    app = Legacy2McpApp(config)
    try:
        assert "billing_cancel_invoice" not in app._tools
        [content] = asyncio.run(app._dispatch("billing_get_invoice", {"id": "2"}))
        assert json.loads(content.text) == {"invoice": {"id": "2", "total": 10.0, "status": "open"}}
        events = [json.loads(line)["event"] for line in app.audit.path.read_text().splitlines()]
        assert events == ["tool_call_start", "tool_call_success"]
    finally:
        app.close()


def test_schema_sdl_enums_and_nested_input_objects():
    schema_sdl = """
        enum InvoiceStatus {
            OPEN
            PAID
        }
        input AmountRange {
            min: Float!
            max: Float = 100.0
            limit: Int! = 25
        }
        input InvoiceFilter {
            statuses: [InvoiceStatus!]!
            since: DateTime
            amount: AmountRange
            tax: AmountRange
        }
    """
    settings = GraphQLAdapterSettings.model_validate(
        {
            "url": URL,
            "scalars": {"DateTime": "string"},
            "schema_sdl": schema_sdl,
            "operations": [
                {
                    "name": "search",
                    "query": (
                        "query Search($filter: InvoiceFilter!, $status: InvoiceStatus) "
                        "{ invoices { id } }"
                    ),
                }
            ],
        }
    )
    [tool] = GraphQLAdapter("billing", settings).discover_tools()
    assert tool.input_schema == {
        "type": "object",
        "properties": {
            "filter": {
                "type": "object",
                "properties": {
                    "statuses": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["OPEN", "PAID"]},
                    },
                    "since": {"type": "string"},
                    "amount": {
                        "type": "object",
                        "properties": {
                            "min": {"type": "number"},
                            "max": {"type": "number"},
                            "limit": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
                        },
                        "required": ["min"],
                        "additionalProperties": False,
                    },
                    "tax": {
                        "type": "object",
                        "properties": {
                            "min": {"type": "number"},
                            "max": {"type": "number"},
                            "limit": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
                        },
                        "required": ["min"],
                        "additionalProperties": False,
                    },
                },
                "required": ["statuses"],
                "additionalProperties": False,
            },
            "status": {"type": "string", "enum": ["OPEN", "PAID"]},
        },
        "required": ["filter"],
        "additionalProperties": False,
    }
    validate_arguments(
        {"filter": {"statuses": ["OPEN"], "amount": {"min": 5.0}}, "status": "PAID"},
        tool.input_schema,
        tool.name,
    )
    with pytest.raises(ValidationError):
        validate_arguments({"filter": {"statuses": ["UNKNOWN"]}}, tool.input_schema, tool.name)
    with pytest.raises(ValidationError):
        validate_arguments({"filter": {"statuses": ["OPEN"], "extra": 1}}, tool.input_schema, tool.name)


@pytest.mark.parametrize(
    ("extra", "operations", "match"),
    [
        ({"schema_sdl": "enum Bad {"}, [], "not a valid GraphQL document"),
        ({"schema_sdl": "type Query { id: ID }"}, [], "only contain enum and input"),
        (
            {"scalars": {"DateTime": "string"}, "schema_sdl": "enum DateTime { NOW }"},
            [],
            "collides",
        ),
        (
            {"schema_sdl": "enum Dup { A } input Dup { x: String }"},
            [],
            "more than once",
        ),
        (
            {"schema_sdl": "enum Status { OPEN OPEN }"},
            [],
            "defines value 'OPEN' more than once",
        ),
        (
            {"schema_sdl": "input Filter { id: ID!, id: Int }"},
            [],
            "defines field 'id' more than once",
        ),
        (
            {"schema_sdl": "enum E"},
            [],
            "must define at least one value",
        ),
        (
            {"schema_sdl": "input I"},
            [],
            "must define at least one field",
        ),
        (
            {"schema_sdl": "input A { b: B } input B { a: A }"},
            [],
            "recursive input object type 'A'",
        ),
        (
            {"schema_sdl": "input Filter { and: [Filter!] }"},
            [],
            "recursive input object type 'Filter'",
        ),
        (
            {"schema_sdl": "input Filter { nested: MissingType }"},
            [],
            "MissingType",
        ),
    ],
)
def test_schema_sdl_rejects_invalid_definitions(extra, operations, match):
    with pytest.raises(PydanticValidationError, match=match):
        GraphQLAdapterSettings.model_validate({"url": URL, "operations": operations, **extra})


def test_schema_sdl_rejects_deep_diamond_and_excessive_nesting():
    # Branching factor 3 across 8 levels stays within depth 10 but expands past 5,000 nodes.
    diamond = "\n".join(
        f"input L{i} {{ a: L{i + 1} b: L{i + 1} c: L{i + 1} }}" for i in range(8)
    ) + "\ninput L8 { leaf: String }"
    with pytest.raises(PydanticValidationError, match="maximum size .*trim schema_sdl"):
        GraphQLAdapterSettings.model_validate(
            {
                "url": URL,
                "schema_sdl": diamond,
                "operations": [{"name": "q", "query": "query Q($f: L0) { invoices { id } }"}],
            }
        )

    chain = "\n".join(f"input D{i} {{ next: D{i + 1} }}" for i in range(11)) + "\ninput D11 { leaf: String }"
    with pytest.raises(PydanticValidationError, match="maximum depth .*trim schema_sdl"):
        GraphQLAdapterSettings.model_validate(
            {
                "url": URL,
                "schema_sdl": chain,
                "operations": [{"name": "q", "query": "query Q($f: D0) { invoices { id } }"}],
            }
        )



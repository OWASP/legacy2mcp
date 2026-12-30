"""Offline tests for the read-only SAP RFC/BAPI adapter.

The metadata below is hand written from the FunctionDescription and
STFC_STRUCTURE examples in SAP's archived PyRFC documentation. BAPIRET2 is
represented with the fields the adapter needs to test RETURN handling. No SAP
system, PyRFC package, or NW RFC SDK is imported by this test module.
"""

from __future__ import annotations

import json
from datetime import date, time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.sap_rfc import adapter as sap_rfc_adapter
from legacy2mcp.adapters.sap_rfc.adapter import SapRfcAdapter, build_connection
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SapAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

CONNECTION = {
    "user_env": "SAP_USER",
    "password_env": "SAP_PASSWORD",
    "client_env": "SAP_CLIENT",
    "ashost_env": "SAP_ASHOST",
    "sysnr_env": "SAP_SYSNR",
}


def _field(name, field_type, *, length=0, decimals=0, type_description=None):
    return {
        "name": name,
        "field_type": field_type,
        "nuc_length": length,
        "decimals": decimals,
        "type_description": type_description,
    }


RETURN_TYPE = SimpleNamespace(
    name="BAPIRET2",
    fields=[
        _field("TYPE", "RFCTYPE_CHAR", length=1),
        _field("ID", "RFCTYPE_CHAR", length=20),
        _field("NUMBER", "RFCTYPE_NUM", length=3),
        _field("MESSAGE", "RFCTYPE_CHAR", length=220),
    ],
)

FILTER_TYPE = SimpleNamespace(
    name="ZUSER_FILTER",
    fields=[
        _field("ACCOUNT", "RFCTYPE_NUM", length=10),
        _field("MIN_BALANCE", "RFCTYPE_BCD", length=16, decimals=2),
        _field("CREATED_ON", "RFCTYPE_DATE", length=8),
        _field("START_TIME", "RFCTYPE_TIME", length=6),
        _field("TOKEN", "RFCTYPE_BYTE", length=8),
    ],
)

ROW_TYPE = SimpleNamespace(
    name="ZUSER_ROW",
    fields=[
        _field("USERNAME", "RFCTYPE_CHAR", length=12),
        _field("ACCOUNT", "RFCTYPE_NUM", length=10),
        _field("BALANCE", "RFCTYPE_BCD", length=16, decimals=2),
        _field("FILTER", "RFCTYPE_STRUCTURE", type_description=FILTER_TYPE),
    ],
)


def _parameter(
    name,
    parameter_type,
    direction,
    *,
    optional=False,
    length=0,
    decimals=0,
    type_description=None,
):
    return {
        "name": name,
        "parameter_type": parameter_type,
        "direction": direction,
        "nuc_length": length,
        "decimals": decimals,
        "default_value": "",
        "parameter_text": "",
        "optional": optional,
        "type_description": type_description,
    }


READ_PARAMETERS = [
    _parameter("USERNAME", "RFCTYPE_CHAR", "RFC_IMPORT", length=12),
    _parameter("MAX_ROWS", "RFCTYPE_INT", "RFC_IMPORT", optional=True),
    _parameter(
        "FILTER",
        "RFCTYPE_STRUCTURE",
        "RFC_IMPORT",
        optional=True,
        type_description=FILTER_TYPE,
    ),
    _parameter("STATE", "RFCTYPE_CHAR", "RFC_CHANGING", optional=True, length=1),
    _parameter(
        "ROWS", "RFCTYPE_TABLE", "RFC_TABLES", optional=True, type_description=ROW_TYPE
    ),
    _parameter("DETAIL", "RFCTYPE_STRUCTURE", "RFC_EXPORT", type_description=ROW_TYPE),
    _parameter("RETURN", "RFCTYPE_STRUCTURE", "RFC_EXPORT", type_description=RETURN_TYPE),
]


class FakeConnection:
    def __init__(self, descriptions, results, calls):
        self.descriptions = descriptions
        self.results = results
        self.calls = calls
        self.closed = False

    def get_function_description(self, function_name):
        self.calls.append(("describe", function_name))
        value = self.descriptions[function_name]
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(name=function_name, parameters=value)

    def call(self, function_name, options=None, **parameters):
        self.calls.append(("call", function_name, options, parameters))
        value = self.results[function_name]
        if isinstance(value, Exception):
            raise value
        return value

    def close(self):
        self.closed = True
        self.calls.append(("close",))


class FakeConnectionFactory:
    def __init__(self, results=None, descriptions=None):
        self.results = results or {
            "BAPI_USER_GET_DETAIL": {
                "DETAIL": {
                    "USERNAME": "ALICE",
                    "ACCOUNT": "0000000042",
                    "BALANCE": Decimal("123.4500"),
                    "FILTER": {
                        "CREATED_ON": date(2026, 12, 2),
                        "START_TIME": time(9, 30),
                        "TOKEN": b"abc",
                    },
                },
                "STATE": "S",
                "ROWS": [],
                "RETURN": [{"TYPE": "S", "MESSAGE": "Found"}],
            }
        }
        self.descriptions = descriptions or {"BAPI_USER_GET_DETAIL": READ_PARAMETERS}
        self.connections = []
        self.calls = []

    def __call__(self, settings):
        connection = FakeConnection(self.descriptions, self.results, self.calls)
        self.connections.append(connection)
        return connection


def _settings(**overrides):
    config = {
        "connection": CONNECTION,
        "functions": [
            {
                "name": "BAPI_USER_GET_DETAIL",
                "description": "Get a synthetic user.",
                "write": False,
            }
        ],
    }
    config.update(overrides)
    return SapAdapterSettings.model_validate(config)


def _adapter(factory=None, **overrides):
    factory = factory or FakeConnectionFactory()
    return SapRfcAdapter("sap", _settings(**overrides), connection_factory=factory), factory


def _app(tmp_path, monkeypatch, factory):
    monkeypatch.setattr(sap_rfc_adapter, "build_connection", factory)
    config = Legacy2McpConfig(
        server=ServerConfig(name="sap-test"),
        adapters=[
            AdapterConfig(
                id="sap",
                type="sap_rfc",
                config=_settings().model_dump(),
            )
        ],
        security=SecurityConfig(audit=AuditConfig(path=str(tmp_path / "audit.log"))),
    )
    return Legacy2McpApp(config)


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


def test_discover_builds_closed_lossless_schemas_from_metadata():
    adapter, factory = _adapter()

    [tool] = adapter.discover_tools()

    assert tool.name == "sap_BAPI_USER_GET_DETAIL"
    assert tool.description == "Get a synthetic user."
    assert tool.input_schema["additionalProperties"] is False
    assert tool.input_schema["required"] == ["USERNAME"]
    assert set(tool.input_schema["properties"]) == {
        "USERNAME",
        "MAX_ROWS",
        "FILTER",
        "STATE",
        "ROWS",
    }
    filter_schema = tool.input_schema["properties"]["FILTER"]
    assert filter_schema["additionalProperties"] is False
    assert filter_schema["properties"]["ACCOUNT"] == {
        "type": "string",
        "maxLength": 10,
        "pattern": "^[0-9]*$",
    }
    assert filter_schema["properties"]["MIN_BALANCE"]["type"] == "string"
    assert filter_schema["properties"]["CREATED_ON"]["pattern"] == "^[0-9]{8}$"
    assert filter_schema["properties"]["START_TIME"]["pattern"] == "^[0-9]{6}$"
    assert filter_schema["properties"]["TOKEN"]["contentEncoding"] == "base64"
    row_schema = tool.input_schema["properties"]["ROWS"]["items"]
    assert row_schema["additionalProperties"] is False
    assert row_schema["properties"]["FILTER"]["additionalProperties"] is False
    assert set(tool.output_schema["properties"]) == {"STATE", "ROWS", "DETAIL", "RETURN"}
    assert tool.output_schema["additionalProperties"] is False
    assert tool.metadata["side_effect"] == "read"
    assert tool.metadata["live_tested"] is False
    assert factory.connections[0].closed is True


def test_namespaced_names_are_mcp_safe_and_collisions_are_rejected():
    settings = _settings(functions=[{"name": "/abc/get_x", "write": False}])
    factory = FakeConnectionFactory(descriptions={"/ABC/GET_X": []})
    [tool] = SapRfcAdapter("sap", settings, connection_factory=factory).discover_tools()
    assert tool.name == "sap__ABC_GET_X"

    with pytest.raises(ValidationError, match="same tool name"):
        _settings(
            functions=[
                {"name": "/ABC/GET_X", "write": False},
                {"name": "_ABC_GET_X", "write": False},
            ]
        )


@pytest.mark.parametrize(
    "name",
    [
        "rfc_read_table",
        "RFC_ABAP_INSTALL_AND_RUN",
        "SXPG_COMMAND_EXECUTE",
        "SXPG_CALL_SYSTEM",
        "BBP_RFC_READ_TABLE",
        "/BODS/RFC_READ_TABLE",
        "RFC_GET_TABLE_ENTRIES",
        "TABLE_ENTRIES_GET_VIA_RFC",
        "BAPI_TRANSACTION_COMMIT",
        "BAPI_TRANSACTION_ROLLBACK",
    ],
)
def test_dangerous_and_internal_functions_are_refused(name):
    with pytest.raises(ValidationError, match="cannot be exposed"):
        _settings(functions=[{"name": name, "write": False}])


def test_write_entries_are_accepted_but_never_exposed(caplog):
    adapter, factory = _adapter(
        allow_write_operations=True,
        functions=[
            {"name": "BAPI_USER_GET_DETAIL", "write": False},
            {"name": "BAPI_SALESORDER_CREATEFROMDAT2", "write": True},
        ],
    )
    with caplog.at_level("WARNING"):
        tools = adapter.discover_tools()
    assert [tool.name for tool in tools] == ["sap_BAPI_USER_GET_DETAIL"]
    assert "writes are not supported until they can be validated on a live system" in caplog.text
    assert not any(call[1] == "BAPI_SALESORDER_CREATEFROMDAT2" for call in factory.calls if len(call) > 1)


async def test_invoke_uses_a_fresh_connection_timeout_and_json_safe_values():
    adapter, factory = _adapter()
    adapter.discover_tools()

    result = await adapter.invoke(
        "sap_BAPI_USER_GET_DETAIL",
        {
            "USERNAME": "ALICE",
            "FILTER": {"TOKEN": "YWJj", "ACCOUNT": "0000000042"},
        },
    )

    assert len(factory.connections) == 2
    assert all(connection.closed for connection in factory.connections)
    call = next(call for call in factory.calls if call[0] == "call")
    assert call[1] == "BAPI_USER_GET_DETAIL"
    assert call[2] == {"timeout": 15.0}
    assert call[3]["FILTER"]["TOKEN"] == b"abc"
    assert result["DETAIL"]["ACCOUNT"] == "0000000042"
    assert result["DETAIL"]["BALANCE"] == "123.4500"
    assert result["DETAIL"]["FILTER"] == {
        "CREATED_ON": "20261202",
        "START_TIME": "093000",
        "TOKEN": "YWJj",
    }
    assert result["RETURN"] == [{"TYPE": "S", "MESSAGE": "Found"}]


async def test_decimal_results_never_use_exponent_notation():
    factory = FakeConnectionFactory(
        results={
            "BAPI_USER_GET_DETAIL": {
                "DETAIL": {"BALANCE": Decimal("1E+3")},
                "RETURN": [],
            }
        }
    )
    adapter, _ = _adapter(factory=factory)
    adapter.discover_tools()

    result = await adapter.invoke("sap_BAPI_USER_GET_DETAIL", {"USERNAME": "ALICE"})

    assert result["DETAIL"]["BALANCE"] == "1000"


@pytest.mark.parametrize("message_type", ["A", "E", "X"])
async def test_read_bapi_return_errors_raise_adapter_error(message_type):
    factory = FakeConnectionFactory(
        results={
            "BAPI_USER_GET_DETAIL": {
                "RETURN": [
                    {
                        "TYPE": message_type,
                        "ID": "01",
                        "NUMBER": "007",
                        "MESSAGE": "User not found",
                    }
                ]
            }
        }
    )
    adapter, _ = _adapter(factory=factory)
    adapter.discover_tools()
    with pytest.raises(AdapterError, match=f"returned {message_type} 01007: User not found"):
        await adapter.invoke("sap_BAPI_USER_GET_DETAIL", {"USERNAME": "MISSING"})
    assert factory.connections[-1].closed is True


async def test_backend_failures_are_clean_and_do_not_leak_details():
    factory = FakeConnectionFactory(results={"BAPI_USER_GET_DETAIL": RuntimeError("secret host")})
    adapter, _ = _adapter(factory=factory)
    adapter.discover_tools()
    with pytest.raises(AdapterError) as error:
        await adapter.invoke("sap_BAPI_USER_GET_DETAIL", {"USERNAME": "ALICE"})
    assert str(error.value) == "SAP RFC call 'BAPI_USER_GET_DETAIL' failed (RuntimeError)."
    assert "secret host" not in str(error.value)


async def test_conversion_failures_are_adapter_errors():
    adapter, factory = _adapter()
    adapter.discover_tools()

    with pytest.raises(AdapterError, match=r"failed \(KeyError\)"):
        await adapter.invoke(
            "sap_BAPI_USER_GET_DETAIL",
            {"USERNAME": "ALICE", "FILTER": {"NOT_IN_METADATA": "x"}},
        )

    assert len(factory.connections) == 1  # discovery only; the call was never opened


async def test_unknown_tool_is_an_adapter_error():
    adapter, _ = _adapter()
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("sap_RFC_READ_TABLE", {})


async def test_server_call_is_audit_logged(tmp_path, monkeypatch):
    factory = FakeConnectionFactory()
    app = _app(tmp_path, monkeypatch, factory)

    result = await _call(app, "sap_BAPI_USER_GET_DETAIL", {"USERNAME": "ALICE"})

    assert result["DETAIL"]["USERNAME"] == "ALICE"
    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    events = [event for event in events if event.get("tool") == "sap_BAPI_USER_GET_DETAIL"]
    assert [event["event"] for event in events] == ["tool_call_start", "tool_call_success"]


def test_build_adapter_makes_a_sap_adapter_without_importing_pyrfc():
    adapter = build_adapter(
        AdapterConfig(
            id="sap",
            type="sap_rfc",
            config=_settings(functions=[]).model_dump(),
        )
    )
    assert isinstance(adapter, SapRfcAdapter)


def test_connection_settings_resolve_only_from_named_environment_variables(monkeypatch):
    values = {
        "SAP_USER": "reader",
        "SAP_PASSWORD": "secret",
        "SAP_CLIENT": "100",
        "SAP_ASHOST": "sap.example.test",
        "SAP_SYSNR": "00",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    assert _settings().connection.resolve() == {
        "user": "reader",
        "passwd": "secret",
        "client": "100",
        "ashost": "sap.example.test",
        "sysnr": "00",
        "lang": "EN",
    }


def test_missing_pyrfc_has_a_clean_install_message(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(sap_rfc_adapter.importlib, "import_module", missing)
    with pytest.raises(AdapterError, match="needs a 'pyrfc' module and SAP's NW RFC SDK"):
        build_connection(_settings())


def test_connection_error_includes_a_safe_pyrfc_key(monkeypatch):
    class LogonError(Exception):
        key = "RFC_LOGON_FAILURE"

    def connection(**parameters):
        raise LogonError("credentials and host details that must not be shown")

    for name, value in {
        "SAP_USER": "reader",
        "SAP_PASSWORD": "secret",
        "SAP_CLIENT": "100",
        "SAP_ASHOST": "sap.example.test",
        "SAP_SYSNR": "00",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        sap_rfc_adapter.importlib,
        "import_module",
        lambda name: SimpleNamespace(Connection=connection),
    )

    with pytest.raises(
        AdapterError,
        match=r"Could not open the SAP RFC connection \(LogonError: RFC_LOGON_FAILURE\)",
    ) as error:
        build_connection(_settings())
    assert "credentials" not in str(error.value)
    assert "sap.example.test" not in str(error.value)

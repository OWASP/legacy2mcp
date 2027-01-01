from __future__ import annotations

import asyncio
import json
import logging
import time

import jsonschema
import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.tn5250.adapter import Tn5250Adapter
from legacy2mcp.adapters.tn5250.client import ClientError, ClientErrorReason
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    Tn5250AdapterSettings,
)
from legacy2mcp.server import Legacy2McpApp

USER, PASSWORD = "ALICE01", "pw-77XQ"
TOOL = "ibmi_lookup"


def type_(row: int, col: int, **source: str) -> dict:
    return {"type": {"row": row, "col": col, **source}}


FLOW = {
    "name": "lookup",
    "read_only": True,
    "params": [{"name": "account", "max_length": 8, "pattern": "[0-9]+"}],
    "steps": [
        {"wait": "IBM i sign on"},
        type_(2, 10, env="IBMI_USER"),
        type_(3, 10, env="IBMI_PASSWORD"),
        {"press": "enter"},
        {"wait": "ACCOUNT INQUIRY"},
        type_(5, 20, param="account"),
        {"press": "enter"},
        {"wait": "BALANCE"},
    ],
    "outputs": [{"name": "balance", "row": 7, "col": 20, "length": 12}],
}


class FakeClient:
    def __init__(self):
        self.alive = False
        self.steps: list[tuple] = []
        self.stopped = False

    def start(self, host: str, port: int) -> None:
        self.steps.append(("start", host, port))
        self.alive = True

    def wait_ready(self, text: str | None, deadline: float, settle: float) -> None:
        assert time.monotonic() < deadline
        self.steps.append(("wait", text))

    def type_text(self, row: int, col: int, value: str) -> None:
        self.steps.append(("type", row, col, value))

    def press(self, key: str) -> None:
        self.steps.append(("press", key))

    def read(self, row: int, col: int, length: int) -> str:
        self.steps.append(("read", row, col, length))
        return "1,234.56    "

    def shutdown(self) -> None:
        self.stopped = True
        self.alive = False


def config(port: int = 992, *flows: dict, **changes) -> dict:
    return {
        "host": "pub400.example.test",
        "port": port,
        "tls": True,
        "timeout_seconds": 5,
        "settle_ms": 50,
        "flows": list(flows) or [FLOW],
        **changes,
    }


def make_adapter(*flows: dict, **changes):
    made_clients: list[FakeClient] = []

    def factory(settings, ca_file):
        made = FakeClient()
        made_clients.append(made)
        return made

    settings = Tn5250AdapterSettings.model_validate(config(992, *flows, **changes))
    made = Tn5250Adapter("ibmi", settings, client_factory=factory)
    tools = {tool.name: tool for tool in made.discover_tools()}
    return made, tools, made_clients


@pytest.fixture(autouse=True)
def _credentials(monkeypatch):
    monkeypatch.setenv("IBMI_USER", USER)
    monkeypatch.setenv("IBMI_PASSWORD", PASSWORD)


def call(made: Tn5250Adapter, arguments: dict | None = None, tool: str = TOOL):
    return asyncio.run(made.invoke(tool, {"account": "12"} if arguments is None else arguments))


def test_flow_uses_only_the_declared_steps_and_named_output():
    made, tools, clients = make_adapter()
    assert call(made) == {"balance": "1,234.56"}
    client = clients[0]
    assert client.steps == [
        ("start", "pub400.example.test", 992),
        ("wait", "IBM i sign on"),
        ("type", 2, 10, USER),
        ("type", 3, 10, PASSWORD),
        ("press", "enter"),
        ("wait", "ACCOUNT INQUIRY"),
        ("type", 5, 20, "12"),
        ("press", "enter"),
        ("wait", "BALANCE"),
        ("read", 7, 20, 12),
    ]
    assert client.stopped
    assert tools[TOOL].output_schema["additionalProperties"] is False


def test_server_audit_records_call_but_redacts_all_arguments(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    audit_file = tmp_path / "audit.jsonl"
    adapter, _, _ = make_adapter()
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="test"),
            adapters=[AdapterConfig(id="ibmi", type="tn5250", config=config())],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit_file))),
        )
    )
    # Replace the production factory with the same offline client used by the direct tests.
    app._adapters["ibmi"]._client_factory = adapter._client_factory
    result = asyncio.run(app._dispatch(TOOL, {"account": "12"}))
    assert json.loads(result[0].text) == {"balance": "1,234.56"}
    events = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    assert [event["event"] for event in events] == ["tool_call_start", "tool_call_success"]
    assert events[0]["arguments"] == {"account": "[redacted]"}
    assert USER not in audit_file.read_text(encoding="utf-8")
    assert PASSWORD not in caplog.text


def test_write_flow_is_hidden_until_both_flags_are_set():
    write = {**FLOW, "name": "update_account", "read_only": False}
    made, tools, _ = make_adapter(write)
    assert tools == {}
    made, tools, _ = make_adapter(write, allow_write_operations=True)
    assert set(tools) == {"ibmi_update_account"}
    assert tools["ibmi_update_account"].metadata["side_effect"] == "write"


def test_input_schema_is_closed_and_enforces_the_full_pattern():
    _, tools, _ = make_adapter()
    schema = tools[TOOL].input_schema
    assert schema["additionalProperties"] is False
    jsonschema.validate({"account": "123"}, schema)
    for value in ("", "1x", "123456789"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"account": value}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"account": "12", "extra": "x"}, schema)


def test_unlisted_tool_is_rejected_without_opening_a_client():
    made, _, clients = make_adapter()
    with pytest.raises(AdapterError, match="Unknown tool"):
        call(made, {}, "ibmi_other")
    assert clients == []


def test_client_error_is_clean_and_does_not_echo_screen_content():
    def factory(settings, ca_file):
        class BrokenClient(FakeClient):
            def wait_ready(self, text, deadline, settle):
                raise ClientError(ClientErrorReason.CONNECTION_FAILED)

        return BrokenClient()

    made = Tn5250Adapter(
        "ibmi", Tn5250AdapterSettings.model_validate(config()), client_factory=factory
    )
    made.discover_tools()
    with pytest.raises(AdapterError) as error:
        call(made)
    assert "screen containing" not in str(error.value)
    assert PASSWORD not in str(error.value)


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: c.update(host="tn5250://pub400"), "without a URL scheme"),
        (lambda c: c.update(host=""), "without a URL scheme"),
        (lambda c: c.update(port=65536), "less than or equal to 65535"),
        (lambda c: c.update(code_page="utf-8"), "CCSID 37"),
        (lambda c: c.update(timeout_seconds=float("inf")), "finite number"),
        (lambda c: c.update(unknown=True), "Extra inputs"),
    ],
)
def test_bad_adapter_config_is_refused(change, message):
    options = config()
    change(options)
    with pytest.raises(ValidationError, match=message):
        AdapterConfig(id="ibmi", type="tn5250", config=options).tn5250_settings()


def test_bad_flow_config_is_refused():
    bad = {**FLOW, "params": [], "steps": [{"press": "enter"}]}
    with pytest.raises(ValidationError, match="steps must start with a wait"):
        Tn5250AdapterSettings.model_validate(config(992, bad))


def test_client_factory_is_not_called_during_tool_discovery(monkeypatch):
    from legacy2mcp.adapters.tn5250 import adapter as adapter_module

    called = False

    def missing(settings, ca_file):
        nonlocal called
        called = True
        raise AdapterError("test client factory called")

    monkeypatch.setattr(adapter_module, "_new_client", missing)
    made = Tn5250Adapter("ibmi", Tn5250AdapterSettings.model_validate(config()))
    assert made.discover_tools()
    assert not called
    with pytest.raises(AdapterError, match="test client factory called"):
        call(made)
    assert called

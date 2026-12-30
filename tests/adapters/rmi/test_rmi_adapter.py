"""Adapter and server contract tests without Java or a registry."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.rmi.adapter import RmiAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    RmiAdapterSettings,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter


@pytest.mark.skipif(os.name == "nt", reason="the template's classpath uses POSIX absolute paths")
def test_template_loads():
    path = Path(__file__).parents[3] / "examples/rmi/config.template.yaml"
    [adapter] = load_config(str(path)).adapters
    assert adapter.rmi_settings().allow_write_operations is False


@pytest.fixture
def config(tmp_path):
    method = dict(tool="balance", binding="accounts", interface="bank.Accounts",
                  method="balance", parameter_types=["long"], write=False)
    return dict(
        host="localhost", service_port=1200, classpath=[str(tmp_path / "client.jar")],
        methods=[method, dict(method, tool="reset", method="reset", write=True)],
    )


@pytest.fixture
def bridge(monkeypatch):
    calls = []

    def run(command, **kwargs):
        message = json.loads(kwargs["input"])
        calls.append(message)
        assert "API_PASSWORD" not in kwargs["env"]
        assert kwargs["timeout"] == 15
        if message["arguments"] is None:
            schema = {
                "input": {"type": "object", "properties": {"id": {"type": "integer"}},
                          "required": ["id"], "additionalProperties": False},
                "output": {"type": "string"},
            }
            result = {method["tool"]: schema for method in message["methods"]}
        else:
            result = "42.00"
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({"result": result}).encode())

    monkeypatch.setenv("API_PASSWORD", "private")
    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize("enable", [False, True])
def test_write_policy_and_exact_signature(config, bridge, enable):
    config["allow_write_operations"] = enable
    adapter = build_adapter(AdapterConfig(id="bank", type="rmi", config=config))
    tools = adapter.discover_tools()
    assert [tool.name for tool in tools] == (["bank_balance", "bank_reset"] if enable else ["bank_balance"])
    assert tools[0].input_schema["additionalProperties"] is False
    assert bridge[0]["methods"] == config["methods"][:len(tools)]
    assert tools[-1].metadata["side_effect"] == ("write" if enable else "read")


def test_only_disabled_writes_skip_jvm_startup(config, bridge):
    config["methods"] = config["methods"][1:]
    assert RmiAdapter("bank", RmiAdapterSettings(**config)).discover_tools() == []
    assert bridge == []


@pytest.mark.parametrize("field", ["write", "parameter_types", "interface", "binding"])
def test_method_requires_explicit_declarations(config, field):
    del config["methods"][0][field]
    with pytest.raises(ValidationError):
        AdapterConfig(id="bank", type="rmi", config=config)


@pytest.mark.parametrize("duplicate", [{"tool": "balance"}, {"method": "balance"}])
def test_collisions_fail_closed(config, duplicate):
    config["methods"][1].update(duplicate)
    with pytest.raises(ValidationError, match="Duplicate"):
        RmiAdapterSettings(**config)


@pytest.mark.asyncio
async def test_disabled_write_and_unknown_arguments_never_cross_bridge(config, bridge):
    adapter = RmiAdapter("bank", RmiAdapterSettings(**config))
    adapter.discover_tools()
    with pytest.raises(AdapterError):
        await adapter.invoke("bank_reset", {"id": 1})
    with pytest.raises(AdapterError):
        await adapter.invoke("bank_balance", {"id": 1, "method": "reset"})
    assert len(bridge) == 1


@pytest.mark.asyncio
async def test_server_audits_read_without_values(config, bridge, tmp_path):
    path = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig(
        server=ServerConfig(name="bank"),
        adapters=[AdapterConfig(id="bank", type="rmi", config=config)],
        security=SecurityConfig(audit=AuditConfig(path=str(path))),
    ))
    try:
        [content] = await app._dispatch("bank_balance", {"id": 123456789})
        assert json.loads(content.text) == "42.00"
        assert bridge[-1]["methods"] == [config["methods"][0]]
        assert bridge[-1]["arguments"] == {"id": 123456789}
        log = path.read_text()
        assert "123456789" not in log
        assert [json.loads(line)["event"] for line in log.splitlines()] == [
            "tool_call_start", "tool_call_success"
        ]
    finally:
        app.close()


@pytest.mark.parametrize("failure", [
    FileNotFoundError("private"),
    subprocess.TimeoutExpired("private", 1),
    subprocess.CalledProcessError(1, "private"),
    b'{"error":"private"}',
    b'{"error":"lookup"}',
    b'{"error":"call"}',
    b"private",
])
def test_sanitized_failures(config, monkeypatch, failure):
    def fail(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return subprocess.CompletedProcess(args, 0, stdout=failure)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(AdapterError) as exc:
        RmiAdapter("bank", RmiAdapterSettings(**config)).discover_tools()
    assert "private" not in str(exc.value)

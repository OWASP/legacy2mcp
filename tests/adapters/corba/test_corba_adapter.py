"""Normal CI runs without native packages. Exercise the server and real pipe lifecycle."""

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.corba import bridge
from legacy2mcp.adapters.corba.adapter import CorbaAdapter
from legacy2mcp.adapters.corba.settings import CorbaAdapterSettings
from legacy2mcp.adapters.corba.values import convert, describe, schema
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

HERE = Path(__file__).resolve().parent
READ = dict(tool="lookup", operation="find", write=False)
WRITE = dict(tool="hold", operation="reserve", write=True)
SERIAL = {"kind": "ulonglong"}
FIND = {
    "return": {"kind": "struct", "fields": {"serial": SERIAL}},
    "params": [
        {"name": "serial", "mode": "in", "type": SERIAL},
        {"name": "count", "mode": "inout", "type": {"kind": "long"}},
        {"name": "label", "mode": "out", "type": {"kind": "string", "bound": 10}},
    ],
}
ARGS = {"serial": "18446744073709551615", "count": 1}
RESULT = {"return_value": {"serial": ARGS["serial"]}, "label": "demo", "count": 2}


def settings(**overrides):
    return CorbaAdapterSettings(**dict(
        dict(idl_file=HERE / "inventory.idl", interface_id="IDL:Warehouse/Inventory:1.0",
             ior_env="INVENTORY_IOR", operations=[READ, WRITE]), **overrides,
    ))


class FakeBridge:
    def __init__(self, config):
        self.config = config
        self.calls = []

    def discover(self):
        return {"find": describe(FIND, None), "reserve": describe({"return": {"kind": "void"}, "params": []}, None)}

    def invoke(self, operation, arguments):
        self.calls.append((operation, arguments))
        return RESULT

    def close(self):
        pass


@pytest.mark.skipif(os.name == "nt", reason="The example uses POSIX absolute paths")
def test_template():
    path = HERE.parents[2] / "examples/corba/config.template.yaml"
    [adapter] = load_config(str(path)).adapters
    assert adapter.corba_settings().allow_write_operations is False


@pytest.mark.parametrize("override", [
    {"operations": [dict(tool="one", operation="find")]},
    {"operations": [dict(READ, write="false")]},
    {"operations": [READ, dict(WRITE, tool="lookup")]},
    {"operations": [READ, dict(READ, tool="different")]},
    {"ior_env": None},
    {"ior": "IOR:deadbeef"},
    {"naming_endpoint": "corbaloc:iiop:localhost:2809/NameService", "name_path": ["x"]},
    {"idl_file": "https://example.invalid/api.idl"},
    {"orb_args": ["private"]},
])
def test_ambiguous_or_unsafe_config_fails(override):
    with pytest.raises(ValidationError):
        settings(**override)


@pytest.mark.parametrize("enabled", [False, True])
def test_registered_tools_and_closed_schemas(monkeypatch, enabled):
    monkeypatch.setattr("legacy2mcp.adapters.corba.adapter.Bridge", FakeBridge)
    config = settings(allow_write_operations=enabled)
    adapter = build_adapter(AdapterConfig(id="stock", type="corba", config=config.model_dump()))
    tools = adapter.discover_tools()
    assert [t.name for t in tools] == (["stock_lookup", "stock_hold"] if enabled else ["stock_lookup"])
    assert set(tools[0].input_schema["properties"]) == {"serial", "count"}
    assert tools[0].input_schema["additionalProperties"] is False
    assert tools[0].input_schema["properties"]["serial"]["type"] == "string"
    output = tools[0].output_schema["properties"]
    assert set(output) == {"return_value", "label", "count"}
    assert output["return_value"]["additionalProperties"] is False


@pytest.mark.asyncio
async def test_call_is_bound_and_audited(tmp_path, monkeypatch):
    monkeypatch.setattr("legacy2mcp.adapters.corba.adapter.Bridge", FakeBridge)
    path = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig(
        server=ServerConfig(name="stock"),
        adapters=[AdapterConfig(id="stock", type="corba", config=settings().model_dump())],
        security=SecurityConfig(audit=AuditConfig(path=str(path))),
    ))
    try:
        [content] = await app._dispatch("stock_lookup", ARGS)
        assert json.loads(content.text) == RESULT
        adapter = app._adapters["stock"]
        with pytest.raises(AdapterError):
            await adapter.invoke("stock_hold", {})
        with pytest.raises(AdapterError):
            await adapter.invoke("stock_lookup", dict(ARGS, operation="reserve"))
        assert adapter.bridge.calls == [("find", ARGS)]
        audit = path.read_text()
        assert ARGS["serial"] not in audit
        assert [json.loads(row)["event"] for row in audit.splitlines()] == [
            "tool_call_start", "tool_call_success",
        ]
    finally:
        app.close()


def test_naming_target_must_be_complete_and_fixed():
    endpoint = "corbaloc:iiop:localhost:2809/NameService"
    config = settings(ior_env=None, naming_endpoint=endpoint, name_path=["warehouse", "stock"])
    assert config.name_path == ["warehouse", "stock"]
    with pytest.raises(ValidationError):
        settings(ior_env=None, naming_endpoint=endpoint)
    with pytest.raises(ValidationError):
        settings(ior_env=None, naming_endpoint=endpoint.replace("2809", "99999"), name_path=["x"])


def test_only_writes_stay_offline_by_default():
    adapter = CorbaAdapter("stock", settings(operations=[WRITE]))
    assert adapter.discover_tools() == []
    assert adapter.bridge.process is None


def test_bounds_and_lossless_types():
    seq = {"kind": "sequence", "item": SERIAL, "bound": 0}
    with pytest.raises(ValueError):
        schema(seq, None)
    assert schema(seq, 4)["maxItems"] == 4
    assert convert(seq, [ARGS["serial"]], 4, to_idl=True) == [2**64 - 1]
    with pytest.raises(ValueError):
        convert(SERIAL, str(2**64), None, to_idl=True)
    data = dict(seq, item={"kind": "octet"}, bound=2)
    assert convert(data, "AP8=", None, to_idl=True) == b"\x00\xff"
    with pytest.raises(ValueError):
        convert(data, "AAAA", None, to_idl=True)
    with pytest.raises(ValueError):
        schema({"kind": "any"}, None)


def test_timeout_reaps_helper_before_next_request(tmp_path, monkeypatch):
    fake = tmp_path / "fake.py"
    fake.write_text("""
import json, os, sys, time
config = json.loads(sys.stdin.readline())
assert config["operations"] == ["find"]
assert "OTHER_SECRET" not in os.environ
print(json.dumps({"result": {"find": {"ready": True}}}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if "close" in request:
        break
    if request["arguments"].get("delay"):
        time.sleep(5)
    print(json.dumps({"result": request["arguments"]["id"]}), flush=True)
""")
    monkeypatch.setattr(bridge, "_HELPER", fake)
    monkeypatch.setenv("INVENTORY_IOR", "IOR:1234")
    monkeypatch.setenv("OTHER_SECRET", "private")
    client = bridge.Bridge(settings(timeout_seconds=1))
    try:
        client.discover()
        old = client.process
        with pytest.raises(AdapterError, match="timed out"):
            client.invoke("find", {"delay": True, "id": "late"})
        assert old.poll() is not None
        assert client.invoke("find", {"id": "fresh"}) == "fresh"
        assert client.process is not old
    finally:
        client.close()
    assert client.process is None


def test_resolution_failure_discards_backend_detail(monkeypatch, tmp_path):
    fake = tmp_path / "fake.py"
    fake.write_text("""
import json, sys
sys.stdin.readline()
print(json.dumps({"error":"resolution", "detail":"private IOR:deadbeef"}))
""")
    monkeypatch.setattr(bridge, "_HELPER", fake)
    monkeypatch.setenv("INVENTORY_IOR", "IOR:deadbeef")
    adapter = CorbaAdapter("stock", settings())
    with pytest.raises(AdapterError, match="resolution") as error:
        adapter.discover_tools()
    assert "deadbeef" not in str(error.value)
    assert adapter.bridge.process is None

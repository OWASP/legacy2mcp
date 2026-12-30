"""Run with RMI_GSON_JAR and a JDK 21 on PATH. All traffic stays on loopback."""

import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.rmi.adapter import RmiAdapter
from legacy2mcp.config import RmiAdapterSettings

pytestmark = pytest.mark.skipif("RMI_GSON_JAR" not in os.environ, reason="dedicated RMI job")


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def registry(tmp_path_factory):
    classes = tmp_path_factory.mktemp("classes")
    source = Path(__file__).parents[2] / "fixtures/rmi/RegistryFixture.java"
    subprocess.run(["javac", "-parameters", "-d", str(classes), str(source)], check=True)
    port, service = _port(), _port()
    while service == port:
        service = _port()
    with subprocess.Popen(
        ["java", "-cp", str(classes), "RegistryFixture", str(port), str(service)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as server:
        try:
            assert server.stdout.readline().strip() == "ready"
            yield dict(
                host="127.0.0.1", registry_port=port, service_port=service,
                java=shutil.which("java"), classpath=[os.environ["RMI_GSON_JAR"], str(classes)],
                dto_classes=["RegistryFixture$Order"],
            )
        finally:
            server.kill()


def _method(tool, method, *types, write=False):
    return dict(tool=tool, binding="orders", interface="RegistryFixture$Orders",
                method=method, parameter_types=list(types), write=write)


@pytest.mark.asyncio
async def test_real_registry(registry):
    methods = [
        _method("order", "find", "RegistryFixture$Order"),
        _method("lookup", "find", "java.lang.String"),
        _method("change", "update", "int", write=True),
        _method("bad", "unexpected"),
    ]
    adapter = RmiAdapter("shop", RmiAdapterSettings(**registry, methods=methods, allow_write_operations=True))
    order, lookup, change, bad = adapter.discover_tools()
    dto = order.input_schema["properties"]["order"]
    assert dto["additionalProperties"] is False
    assert set(dto["properties"]["state"]["enum"]) == {"OPEN", "CLOSED"}
    assert dto["properties"]["amount"]["type"] == "string"
    data = dict(id="42", state="OPEN", amount="9007199254740993.01", lines=[1, 2])
    assert await adapter.invoke(order.name, {"order": data}) == dict(data, amount="9007199254740994.01")
    assert await adapter.invoke(lookup.name, {"id": "42"}) == "Found 42"
    assert await adapter.invoke(change.name, {"id": 42}) is None
    with pytest.raises(AdapterError, match="filter rejected"):
        await adapter.invoke(bad.name, {})
    with pytest.raises(AdapterError) as failure:
        await adapter.invoke(lookup.name, {"id": "error"})
    assert "private backend" not in str(failure.value)


@pytest.mark.asyncio
async def test_registry_rejects_an_unexpected_stub_before_invocation(registry):
    method = dict(_method("lookup", "find", "java.lang.String"), binding="wrong")
    adapter = RmiAdapter("shop", RmiAdapterSettings(**registry, methods=[method]))
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError, match="filter rejected"):
        await adapter.invoke(tool.name, {"id": "42"})


@pytest.mark.asyncio
async def test_stub_cannot_change_the_configured_endpoint(registry):
    settings = RmiAdapterSettings(
        **dict(registry, service_port=registry["registry_port"]),
        methods=[_method("lookup", "find", "java.lang.String")],
    )
    adapter = RmiAdapter("shop", settings)
    [tool] = adapter.discover_tools()
    with pytest.raises(AdapterError):
        await adapter.invoke(tool.name, {"id": "42"})


@pytest.mark.parametrize("method", [
    _method("unsafe", "unsafe"),
    _method("incorrect", "find", "long"),
    _method("unapproved", "find", "RegistryFixture$Order"),
])
def test_unsupported_signature_fails_during_discovery(registry, method):
    settings = RmiAdapterSettings(**dict(registry, dto_classes=[]), methods=[method])
    with pytest.raises(AdapterError, match="Unsupported RMI"):
        RmiAdapter("shop", settings).discover_tools()

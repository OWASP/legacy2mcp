"""Dedicated loopback job. Set CORBA_PYTHON to a Python with omniORBpy."""

import os
import subprocess
from pathlib import Path

import pytest

from legacy2mcp.adapters.corba.adapter import CorbaAdapter
from legacy2mcp.adapters.corba.settings import CorbaAdapterSettings

HERE = Path(__file__).resolve().parent


@pytest.mark.skipif("CORBA_PYTHON" not in os.environ, reason="CORBA integration job")
@pytest.mark.asyncio
async def test_loopback_idl_read_and_write(monkeypatch):
    python = os.environ["CORBA_PYTHON"]
    env = {"PATH": str(Path(python).parent) + os.pathsep + os.defpath}
    with subprocess.Popen([python, "-I", str(HERE / "servant.py")], env=env,
                          stdout=subprocess.PIPE, text=True) as server:
        try:
            ior = server.stdout.readline().strip()
            assert ior.startswith("IOR:")
            monkeypatch.setenv("INVENTORY_IOR", ior)
            settings = CorbaAdapterSettings(
                python=python, idl_file=HERE / "inventory.idl",
                interface_id="IDL:Warehouse/Inventory:1.0", ior_env="INVENTORY_IOR",
                allow_write_operations=True,
                operations=[
                    dict(tool="find", operation="find", write=False),
                    dict(tool="reserve", operation="reserve", write=True),
                    dict(tool="unsupported", operation="unsupported", write=False),
                ],
            )
            adapter = CorbaAdapter("inventory", settings)
            try:
                read, write = adapter.discover_tools()
                serial = "18446744073709551615"
                args = {"serial": serial, "count": 2}
                expected = {"serial": serial, "state": "AVAILABLE", "data": "AP8="}
                assert await adapter.invoke(read.name, args) == {
                    "return_value": expected, "label": "demo", "count": 3,
                }
                assert await adapter.invoke(write.name, {"serial": serial}) == {}
                result = await adapter.invoke(read.name, args)
                assert result["return_value"]["state"] == "RESERVED"
            finally:
                adapter.close()
        finally:
            server.kill()

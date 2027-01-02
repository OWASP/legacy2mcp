from __future__ import annotations

import json

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.roku.adapter import RokuAdapter
from legacy2mcp.adapters.roku.settings import RokuAdapterSettings


class FakeClient:
    def __init__(self):
        self.closed = False
        self.calls = []

    def _call(self, name):
        self.calls.append(name)
        return {"result": name}

    def get_device_info(self): return self._call("device_info")
    def get_active_app(self): return self._call("active_app")
    def get_apps(self): return self._call("apps")
    def get_media_player(self): return self._call("media_player")
    def close(self): self.closed = True


def test_discovers_exactly_four_closed_read_tools():
    adapter = RokuAdapter("tv", RokuAdapterSettings(host="roku"), FakeClient())
    tools = adapter.discover_tools()
    assert [tool.name for tool in tools] == ["tv_tv_device_info", "tv_tv_active_app", "tv_tv_apps", "tv_tv_media_player"]
    assert all(tool.input_schema["additionalProperties"] is False for tool in tools)
    assert all(tool.metadata["side_effect"] == "read" for tool in tools)
    assert json.dumps([tool.input_schema for tool in tools])


@pytest.mark.parametrize("suffix,method", [
    ("tv_device_info", "device_info"), ("tv_active_app", "active_app"),
    ("tv_apps", "apps"), ("tv_media_player", "media_player"),
])
async def test_invokes_each_dedicated_query(suffix, method):
    client = FakeClient()
    adapter = RokuAdapter("tv", RokuAdapterSettings(host="roku"), client)
    result = await adapter.invoke(f"tv_{suffix}", {})
    assert result == {"result": method}
    assert client.calls == [method]
    json.dumps(result)


async def test_unknown_tool_and_arguments_fail():
    adapter = RokuAdapter("tv", RokuAdapterSettings(host="roku"), FakeClient())
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("tv_keypress", {})
    with pytest.raises(AdapterError, match="does not accept arguments"):
        await adapter.invoke("tv_tv_apps", {"method": "POST", "path": "/keypress"})


def test_close_closes_client():
    client = FakeClient()
    RokuAdapter("tv", RokuAdapterSettings(host="roku"), client).close()
    assert client.closed

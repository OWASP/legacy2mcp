"""Four read-only Roku ECP query tools."""

from __future__ import annotations

from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.roku.client import RokuECPClient
from legacy2mcp.adapters.roku.settings import RokuAdapterSettings

_TOOLS = (
    ("device_info", "tv_device_info", "Retrieve Roku device information.", "get_device_info"),
    ("active_app", "tv_active_app", "Retrieve the currently active Roku application.", "get_active_app"),
    ("apps", "tv_apps", "List applications installed on the Roku device.", "get_apps"),
    ("media_player", "tv_media_player", "Retrieve current Roku media-player state and item details.", "get_media_player"),
)


class RokuAdapter(BaseAdapter):
    adapter_type = "roku"

    def __init__(self, adapter_id: str, settings: RokuAdapterSettings, client: RokuECPClient | None = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.client = client or RokuECPClient(settings)
        self._methods = {f"{adapter_id}_{suffix}": method for _, suffix, _, method in _TOOLS}

    def discover_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_{suffix}",
                description=description,
                input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                output_schema={"type": "object"},
                metadata={"adapter_type": self.adapter_type, "side_effect": "read", "confidence": "high"},
            )
            for _, suffix, description, _ in _TOOLS
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        method_name = self._methods.get(tool_name)
        if method_name is None:
            raise AdapterError(f"Unknown tool '{tool_name}'.")
        if arguments:
            raise AdapterError("This Roku tool does not accept arguments.")
        return getattr(self.client, method_name)()

    def close(self) -> None:
        self.client.close()

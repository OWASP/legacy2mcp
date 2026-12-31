"""One closed tool per explicitly enabled CORBA operation."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from jsonschema import ValidationError, validate

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.corba.bridge import Bridge
from legacy2mcp.adapters.corba.settings import CorbaAdapterSettings

logger = logging.getLogger(__name__)


class CorbaAdapter(BaseAdapter):
    adapter_type = "corba"

    def __init__(self, adapter_id: str, settings: CorbaAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.bridge = Bridge(settings)
        self._tools: dict[str, tuple[str, ToolDefinition]] = {}

    def discover_tools(self) -> list[ToolDefinition]:
        self._tools.clear()
        enabled = [op for op in self.settings.operations
                   if not op.write or self.settings.allow_write_operations]
        if not enabled:
            return []
        schemas = self.bridge.discover()
        for op in enabled:
            schema = schemas[op.operation]
            if schema is None:
                logger.warning("Skipping CORBA tool %s: review unsupported IDL types or sequence bounds.", op.tool)
                continue
            tool = ToolDefinition(
                name=f"{self.adapter_id}_{op.tool}",
                description=f"Call {op.operation} on {self.settings.interface_id}.",
                input_schema=schema["input"],
                output_schema=schema["output"],
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "write" if op.write else "read",
                    "audit_log_arguments": [],
                    "live_tested": False,
                },
            )
            self._tools[tool.name] = (op.operation, tool)
        return [tool for _, tool in self._tools.values()]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tools:
            raise AdapterError("Unknown or disabled CORBA tool.")
        operation, tool = self._tools[tool_name]
        try:
            validate(arguments, tool.input_schema)
            result = await asyncio.to_thread(self.bridge.invoke, operation, arguments)
            validate(result, tool.output_schema)
            return result
        except ValidationError:
            raise AdapterError("CORBA value does not match the IDL schema.") from None

    def close(self) -> None:
        self.bridge.close()

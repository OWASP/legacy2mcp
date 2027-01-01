"""One tool per allowlisted member of a local COM object."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.com.bridge import Bridge
from legacy2mcp.adapters.com.settings import (
    ComAdapterSettings,
    ComMemberSettings,
    ComObjectSettings,
)

logger = logging.getLogger(__name__)

_SCHEMAS: dict[str, dict[str, Any]] = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "description": "Local date and time without an offset, such as 2026-01-31T09:30:00."},
    "any": {"type": ["string", "number", "boolean"]},
}


@dataclass
class _Call:
    prog_id: str
    member: str
    kind: str
    parameters: list[dict[str, Any]]


class ComAdapter(BaseAdapter):
    adapter_type = "com"

    def __init__(self, adapter_id: str, settings: ComAdapterSettings, *, bridge: Bridge | None = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self.bridge = bridge or Bridge(settings.python, settings.timeout_seconds)
        self._calls: dict[str, _Call] = {}

    def discover_tools(self) -> list[ToolDefinition]:
        self._calls.clear()
        tools = []
        for target in self.settings.objects:
            signatures = self._signatures(target)
            for member in target.members:
                signature = signatures[member.name]
                if signature is None:
                    raise AdapterError(f"{target.prog_id} has no method or readable property '{member.name}'.")
                if "unsupported" in signature:
                    logger.warning("Skipping COM %s.%s: %s.", target.prog_id, member.name, signature["unsupported"])
                    continue
                # A type library can't tell a read from a write, so a method is a write. So is
                # a property with parameters: reading a missing Scripting.Dictionary Item adds it.
                plain_property = signature["kind"] == "property" and not signature["parameters"]
                read = plain_property if member.read_only is None else member.read_only
                if read or self.settings.allow_write_operations:
                    tools.append(self._tool(target, member, signature, read))
        return tools

    def _signatures(self, target: ComObjectSettings) -> dict[str, Any]:
        signatures: dict[str, Any] = {
            m.name: {"kind": m.kind, "parameters": [p.model_dump() for p in m.parameters]}
            for m in target.members
            if m.parameters is not None
        }
        unknown = [m.name for m in target.members if m.parameters is None]
        if unknown:
            signatures |= self.bridge.request({"op": "describe", "prog_id": target.prog_id, "members": unknown})
        return signatures

    def _tool(
        self, target: ComObjectSettings, member: ComMemberSettings, signature: dict[str, Any], read: bool
    ) -> ToolDefinition:
        name = f"{self.adapter_id}_{target.name}_{member.name}"
        self._calls[name] = _Call(target.prog_id, member.name, signature["kind"], signature["parameters"])
        properties = {}
        for parameter in signature["parameters"]:
            if parameter["type"] is None:
                continue  # an optional parameter that can't be a plain value is left to its default
            schema = dict(_SCHEMAS[parameter["type"]])
            for bound in ("minimum", "maximum"):
                if parameter.get(bound) is not None:
                    schema[bound] = parameter[bound]
            properties[parameter["name"]] = schema
        verb = "Call" if signature["kind"] == "method" else "Read"
        return ToolDefinition(
            name=name,
            description=member.description or f"{verb} {member.name} on the COM object {target.prog_id}.",
            input_schema={
                "type": "object",
                "properties": properties,
                "required": [p["name"] for p in signature["parameters"] if p["required"]],
                "additionalProperties": False,
            },
            metadata={
                "adapter_type": self.adapter_type,
                "side_effect": "read" if read else "write",
                "com_member": f"{target.prog_id}.{member.name}",
                "audit_log_arguments": [],  # COM methods often take passwords and personal data
            },
        )

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        call = self._calls.get(tool_name)
        if call is None:
            raise AdapterError(f"Unknown tool '{tool_name}'.")
        values = [
            {"value": arguments[p["name"]], "type": p["type"]} if p["name"] in arguments else None
            for p in call.parameters
        ]
        return await asyncio.to_thread(
            self.bridge.request,
            {"op": "call", "prog_id": call.prog_id, "member": call.member, "kind": call.kind, "arguments": values},
        )

    def close(self) -> None:
        self.bridge.close()

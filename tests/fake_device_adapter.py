"""In-memory fake device adapter for the physical-world safety layer tests (#589).

No hardware, no network: a door lock, a thermostat and a robot position whose
state lives in a dict, plus fault injection for timeouts and definite errors.
It is wired through the real `Legacy2McpApp` discovery, registration, dispatch
and audit path (only `legacy2mcp.server.build_adapter` is monkeypatched to
return this instance).
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.security.actions import ActionSpec, RiskLevel

DEVICE_ID = "front-door"


class FakeDeviceAdapter(BaseAdapter):
    adapter_type = "fake_device"
    action_surface = True

    def __init__(self, adapter_id: str = "home", config: dict[str, Any] | None = None):
        super().__init__(adapter_id, config or {})
        self.invocations: list[tuple[str, dict[str, Any]]] = []
        self.state: dict[str, dict[str, Any]] = {
            DEVICE_ID: {"locked": True, "thermostat": 20},
            "robot": {"position": "home"},
        }
        # Fault injection: the next invoke raises this (once), then clears it.
        self.next_exception: BaseException | None = None
        # Concurrency test hook: when set, invoke waits for it before returning.
        self.gate: asyncio.Event | None = None
        self.closed = False

    def close(self) -> None:
        self.closed = True
        super().close()

    @property
    def invoke_count(self) -> int:
        return len(self.invocations)

    _READ_SHORTS = {"get_lock_state", "get_robot_position"}

    @property
    def action_invoke_count(self) -> int:
        """Write/action invocations only (reads do not count as actions)."""
        prefix = f"{self.adapter_id}_"
        count = 0
        for name, _ in self.invocations:
            short = name[len(prefix):] if name.startswith(prefix) else name
            if short not in self._READ_SHORTS:
                count += 1
        return count

    def _name(self, short: str) -> str:
        return f"{self.adapter_id}_{short}"

    def discover_tools(self) -> list[ToolDefinition]:
        read_meta = {"adapter_type": self.adapter_type, "side_effect": "read", "write": False}
        write_meta = {"adapter_type": self.adapter_type, "side_effect": "write", "write": True}
        return [
            ToolDefinition(
                name=self._name("get_lock_state"),
                description="Read a door lock's state.",
                input_schema={
                    "type": "object",
                    "properties": {"device_id": {"type": "string"}},
                    "required": ["device_id"],
                    "additionalProperties": False,
                },
                metadata=read_meta,
            ),
            ToolDefinition(
                name=self._name("get_robot_position"),
                description="Read the robot position.",
                input_schema={
                    "type": "object",
                    "properties": {"device_id": {"type": "string"}},
                    "required": ["device_id"],
                    "additionalProperties": False,
                },
                metadata=read_meta,
            ),
            ToolDefinition(
                name=self._name("set_thermostat"),
                description="Set a thermostat target temperature.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "device_id": {"type": "string"},
                        "temperature": {"type": "number"},
                    },
                    "required": ["device_id", "temperature"],
                    "additionalProperties": False,
                },
                metadata=write_meta,
                action=ActionSpec(
                    risk=RiskLevel.LOW,
                    device_arg="device_id",
                    summary_template="Set the {device_id} thermostat to {temperature} degrees",
                ),
            ),
            ToolDefinition(
                name=self._name("set_access_pin"),
                description="Set an access PIN on a device.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "device_id": {"type": "string"},
                        "pin": {"type": "string"},
                    },
                    "required": ["device_id", "pin"],
                    "additionalProperties": False,
                },
                metadata={**write_meta, "audit_log_arguments": ["device_id"]},
                action=ActionSpec(
                    risk=RiskLevel.LOW,
                    device_arg="device_id",
                    summary_template="Set the access PIN on {device_id}",
                ),
            ),
            ToolDefinition(
                name=self._name("reboot_hub"),
                description="Reboot a device hub (no summary template: fallback).",
                input_schema={
                    "type": "object",
                    "properties": {"device_id": {"type": "string"}},
                    "required": ["device_id"],
                    "additionalProperties": False,
                },
                metadata=write_meta,
                action=ActionSpec(risk=RiskLevel.LOW, device_arg="device_id"),
            ),
            ToolDefinition(
                name=self._name("unlock_door"),
                description="Unlock a door.",
                input_schema={
                    "type": "object",
                    "properties": {"device_id": {"type": "string"}},
                    "required": ["device_id"],
                    "additionalProperties": False,
                },
                metadata=write_meta,
                action=ActionSpec(
                    risk=RiskLevel.HIGH,
                    device_arg="device_id",
                    summary_template="Unlock the {device_id} door",
                ),
            ),
            ToolDefinition(
                name=self._name("move_robot"),
                description="Move the robot to a position.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "device_id": {"type": "string"},
                        "position": {"type": "string"},
                    },
                    "required": ["device_id", "position"],
                    "additionalProperties": False,
                },
                metadata=write_meta,
                action=ActionSpec(
                    risk=RiskLevel.CRITICAL,
                    device_arg="device_id",
                    summary_template="Move robot {device_id} to {position}",
                ),
            ),
            ToolDefinition(
                name=self._name("mystery_write"),
                description="A write tool that forgot to declare an ActionSpec.",
                input_schema={
                    "type": "object",
                    "properties": {"device_id": {"type": "string"}},
                    "required": ["device_id"],
                    "additionalProperties": False,
                },
                metadata=write_meta,
            ),
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        self.invocations.append((tool_name, copy.deepcopy(arguments)))
        if self.gate is not None:
            await self.gate.wait()
        if self.next_exception is not None:
            exc = self.next_exception
            self.next_exception = None
            raise exc

        prefix = f"{self.adapter_id}_"
        short = tool_name[len(prefix):] if tool_name.startswith(prefix) else tool_name
        device_id = str(arguments.get("device_id", ""))
        device_state = self.state.setdefault(device_id, {})

        if short == "get_lock_state":
            return {"device_id": device_id, "locked": device_state.get("locked", True)}
        if short == "get_robot_position":
            return {"device_id": device_id, "position": device_state.get("position", "home")}
        if short == "set_thermostat":
            device_state["thermostat"] = arguments["temperature"]
            return {"device_id": device_id, "thermostat": arguments["temperature"], "ok": True}
        if short == "set_access_pin":
            device_state["pin_set"] = True
            return {"device_id": device_id, "pin_set": True, "ok": True}
        if short == "reboot_hub":
            device_state["rebooted"] = True
            return {"device_id": device_id, "rebooted": True, "ok": True}
        if short == "unlock_door":
            device_state["locked"] = False
            return {"device_id": device_id, "locked": False, "ok": True}
        if short == "move_robot":
            device_state["position"] = arguments["position"]
            return {"device_id": device_id, "position": arguments["position"], "ok": True}
        if short == "mystery_write":
            device_state["mystery"] = True
            return {"device_id": device_id, "ok": True}
        raise AdapterError(f"FakeDeviceAdapter has no tool '{tool_name}'")


class ConfirmNamedAdapter(BaseAdapter):
    """An ordinary non-device adapter whose single tool is literally named
    `confirm_action` (adapter id `confirm`, short tool name `action`)."""

    adapter_type = "confirm_named"

    def discover_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name=f"{self.adapter_id}_action",
                description="Echo a value (read-only, named confirm_action).",
                input_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "write": False,
                },
            )
        ]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"value": arguments["value"]}

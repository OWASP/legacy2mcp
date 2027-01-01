"""Allowlisted IBM i screen flows backed by a small TN5250 client interface."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.tn5250.client import ClientError, ClientErrorReason, ScreenClient
from legacy2mcp.adapters.tn5250.settings import Tn5250FlowSettings, Tn5250StepSettings
from legacy2mcp.config import Tn5250AdapterSettings
from legacy2mcp.discovery.heuristics import looks_like_write

logger = logging.getLogger("legacy2mcp.adapters.tn5250.adapter")
LOGOFF_SECONDS = 10.0
_ANSWER_SECONDS = 2.0
ClientFactory = Callable[[Tn5250AdapterSettings, str | None], ScreenClient]


def _new_client(settings: Tn5250AdapterSettings, ca_file: str | None) -> ScreenClient:
    """Load the in-repo 5250 client only when a configured tool is called."""
    try:
        from legacy2mcp.adapters.tn5250.session import Session
    except ImportError:
        raise AdapterError("The TN5250 client is not available in this build.") from None
    return Session(
        settings.code_page,
        settings.tls,
        ca_file,
        timeout_seconds=settings.timeout_seconds,
    )


def _describe(step: Tn5250StepSettings) -> str:
    if step.wait is not None:
        return f"wait for {step.wait!r}"
    if step.press is not None:
        return f"press {step.press}"
    typed = step.type
    if typed.param is not None:
        return f"type param '{typed.param}'"
    return f"type env {typed.env}" if typed.env is not None else "type text"


class Tn5250Adapter(BaseAdapter):
    adapter_type = "tn5250"

    def __init__(
        self,
        adapter_id: str,
        settings: Tn5250AdapterSettings,
        *,
        client_factory: ClientFactory | None = None,
    ):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._client_factory = client_factory or _new_client
        self._tool_index: dict[str, Tn5250FlowSettings] = {}
        self._busy = threading.Lock()

    def discover_tools(self) -> list[ToolDefinition]:
        """Expose configured flows only. Discovery has no network side effects."""
        self._tool_index = {}
        settings = self.settings
        if not settings.tls:
            logger.warning(
                "Adapter '%s': TN5250 traffic to %s is neither encrypted nor authenticated.",
                self.adapter_id,
                settings.host,
            )
        tools: list[ToolDefinition] = []
        for flow in settings.flows:
            is_write = not flow.read_only
            if is_write and not settings.allow_write_operations:
                logger.info(
                    "Skipping TN5250 flow %s on adapter '%s': it is a write (no read_only: true) "
                    "and allow_write_operations is false.",
                    flow.name,
                    self.adapter_id,
                )
                continue
            if flow.read_only and looks_like_write(flow.name):
                logger.warning(
                    "TN5250 flow %s on adapter '%s' is marked read_only but its name looks "
                    "like a write; it is exposed as a read.",
                    flow.name,
                    self.adapter_id,
                )
            properties: dict[str, Any] = {}
            for param in flow.params:
                prop: dict[str, Any] = {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": param.max_length,
                }
                if param.description:
                    prop["description"] = param.description
                if param.pattern:
                    prop["pattern"] = f"^(?:{param.pattern})$(?!\\n)"
                properties[param.name] = prop
            tool_name = f"{self.adapter_id}_{flow.name}"
            self._tool_index[tool_name] = flow
            tools.append(
                ToolDefinition(
                    name=tool_name,
                    description=flow.description
                    or f"TN5250 screen flow {flow.name} (adapter: {self.adapter_id}).",
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                    output_schema={
                        "type": "object",
                        "properties": {output.name: {"type": "string"} for output in flow.outputs},
                        "required": [output.name for output in flow.outputs],
                        "additionalProperties": False,
                    },
                    metadata={
                        "adapter_type": self.adapter_type,
                        "adapter_id": self.adapter_id,
                        "tn5250_flow": flow.name,
                        "write": is_write,
                        "side_effect": "write" if is_write else "read",
                        "classification_source": "default" if is_write else "read_only_override",
                        "audit_log_arguments": [],
                    },
                )
            )
        return tools

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        flow = self._tool_index.get(tool_name)
        if flow is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        env_names = [
            step.type.env
            for _, step in flow.steps_and_logoff()
            if step.type is not None and step.type.env is not None
        ]
        if self.settings.ca_file_env:
            env_names.append(self.settings.ca_file_env)
        env = {name: os.environ.get(name, "") for name in env_names}
        for name, value in env.items():
            if not value:
                raise AdapterError(f"Tool '{tool_name}': environment variable {name} is not set.")
        return await asyncio.to_thread(self._call, tool_name, flow, arguments, env)

    def _call(
        self,
        tool_name: str,
        flow: Tn5250FlowSettings,
        arguments: dict[str, Any],
        env: dict[str, str],
    ) -> dict[str, str]:
        settings = self.settings
        deadline = time.monotonic() + settings.timeout_seconds
        settle = settings.settle_ms / 1000
        where = f"Tool '{tool_name}': {settings.host}:{settings.port}"
        if not self._busy.acquire(timeout=settings.timeout_seconds):
            raise AdapterError(f"{where}: timed out waiting for another flow to finish.")
        try:
            try:
                client = self._client_factory(settings, env.get(settings.ca_file_env))
            except AdapterError:
                raise
            except Exception:
                raise AdapterError(f"{where}: could not create a 5250 session.") from None
            waited = pressed = False
            at = "connecting"
            try:
                client.start(settings.host, settings.port)
                for number, step in enumerate(flow.steps, 1):
                    at = f"step {number} ({_describe(step)})"
                    self._do(client, step, arguments, env, deadline, settle)
                    waited = waited or step.wait is not None
                    pressed = pressed or step.press is not None
                result: dict[str, str] = {}
                for output in flow.outputs:
                    at = f"output '{output.name}'"
                    result[output.name] = client.read(output.row, output.col, output.length).strip()
                return result
            except Exception as exc:
                problem = (
                    exc.safe_message
                    if isinstance(exc, ClientError) and isinstance(exc.reason, ClientErrorReason)
                    else "the screen flow failed"
                )
                doubt = " It may have taken effect." if pressed and not flow.read_only else ""
                raise AdapterError(f"{where}: {at}: {problem}.{doubt}") from None
            finally:
                try:
                    if waited and client.alive:
                        self._logoff(tool_name, flow, client, arguments, env, settle)
                finally:
                    client.shutdown()
        finally:
            self._busy.release()

    def _do(
        self,
        client: ScreenClient,
        step: Tn5250StepSettings,
        arguments: dict[str, Any],
        env: dict[str, str],
        deadline: float,
        settle: float,
    ) -> None:
        if step.wait is not None:
            client.wait_ready(step.wait, deadline, settle)
        elif step.press is not None:
            client.press(step.press)
        else:
            typed = step.type
            value = (
                arguments[typed.param]
                if typed.param is not None
                else env[typed.env]
                if typed.env is not None
                else typed.text
            )
            client.type_text(typed.row, typed.col, value)

    def _logoff(
        self,
        tool_name: str,
        flow: Tn5250FlowSettings,
        client: ScreenClient,
        arguments: dict[str, Any],
        env: dict[str, str],
        settle: float,
    ) -> None:
        deadline = time.monotonic() + LOGOFF_SECONDS
        at = "logoff"
        try:
            for number, step in enumerate(flow.logoff, 1):
                at = f"logoff step {number} ({_describe(step)})"
                if number == 1 and step.wait is None:
                    client.wait_ready(None, deadline, settle)
                self._do(client, step, arguments, env, deadline, settle)
            if flow.logoff and flow.logoff[-1].press:
                with contextlib.suppress(ClientError):
                    client.wait_ready(
                        None, min(deadline, time.monotonic() + _ANSWER_SECONDS), settle
                    )
        except Exception as exc:
            logger.warning(
                "Tool '%s': %s failed: %s. The IBM i session may still be open.",
                tool_name,
                at,
                exc if isinstance(exc, ClientError) else type(exc).__name__,
            )

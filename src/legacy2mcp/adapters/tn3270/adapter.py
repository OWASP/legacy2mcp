"""TN3270 (IBM mainframe terminal) adapter: one tool per screen flow in the config.

The model supplies only a flow's declared parameters: it sends no keys and sees
only the named outputs. A flow is a write unless it says ``read_only: true``, and
writes are hidden unless ``allow_write_operations`` is set. Each call is one new
session with one deadline, one call at a time, and nothing is retried. Errors
name the step, never screen content or a typed value.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.tn3270.settings import Tn3270FlowSettings, Tn3270StepSettings
from legacy2mcp.config import Tn3270AdapterSettings
from legacy2mcp.discovery.heuristics import looks_like_write

if TYPE_CHECKING:  # imports tnz, an optional extra
    from legacy2mcp.adapters.tn3270.session import Session

logger = logging.getLogger("legacy2mcp.adapters.tn3270.adapter")

# Logoff has its own limit: it matters most when the flow's deadline has run out.
LOGOFF_SECONDS = 10.0
# How long to give the host to answer logoff's last key before hanging up.
_ANSWER_SECONDS = 2.0


def _describe(step: Tn3270StepSettings) -> str:
    """A step in words that come from the config, not from the host or the caller."""
    if step.wait is not None:
        return f"wait for {step.wait!r}"
    if step.press is not None:
        return f"press {step.press}"
    typed = step.type
    if typed.param is not None:
        return f"type param '{typed.param}'"
    return f"type env {typed.env}" if typed.env is not None else "type text"


class Tn3270Adapter(BaseAdapter):
    adapter_type = "tn3270"

    def __init__(self, adapter_id: str, settings: Tn3270AdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._tool_index: dict[str, Tn3270FlowSettings] = {}
        # A mainframe user id normally allows one session.
        self._busy = threading.Lock()

    def discover_tools(self) -> list[ToolDefinition]:
        """From the config only; nothing is sent to the host."""
        self._tool_index = {}
        settings = self.settings
        if not settings.tls:
            logger.warning(
                "Adapter '%s': TN3270 traffic to %s is neither encrypted nor authenticated.",
                self.adapter_id,
                settings.host,
            )
        tools: list[ToolDefinition] = []
        for flow in settings.flows:
            is_write = not flow.read_only
            if is_write and not settings.allow_write_operations:
                logger.info(
                    "Skipping TN3270 flow %s on adapter '%s': it is a write (no read_only: true) "
                    "and allow_write_operations is false.",
                    flow.name,
                    self.adapter_id,
                )
                continue
            if flow.read_only and looks_like_write(flow.name):
                logger.warning(
                    "TN3270 flow %s on adapter '%s' is marked read_only but its name looks "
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
                    # JSON Schema's `pattern` is a search; match the whole value.
                    prop["pattern"] = f"^(?:{param.pattern})$(?!\n)"
                properties[param.name] = prop
            tool_name = f"{self.adapter_id}_{flow.name}"
            self._tool_index[tool_name] = flow
            tools.append(
                ToolDefinition(
                    name=tool_name,
                    description=flow.description
                    or f"TN3270 screen flow {flow.name} (adapter: {self.adapter_id}).",
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": list(properties),
                        "additionalProperties": False,
                    },
                    metadata={
                        "adapter_type": "tn3270",
                        "adapter_id": self.adapter_id,
                        "tn3270_flow": flow.name,
                        "write": is_write,
                        "side_effect": "write" if is_write else "read",
                        "classification_source": "default" if is_write else "read_only_override",
                    },
                )
            )
        return tools

    # --- invocation -------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        flow = self._tool_index.get(tool_name)
        if flow is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        names = [step.type.env for _, step in flow.steps_and_logoff() if step.type and step.type.env]
        if self.settings.ca_file_env:
            names.append(self.settings.ca_file_env)
        env: dict[str, str] = {}
        for name in names:
            env[name] = os.environ.get(name, "")
            if not env[name]:
                raise AdapterError(f"Tool '{tool_name}': environment variable {name} is not set.")
        try:
            from legacy2mcp.adapters.tn3270 import session  # noqa: F401
        except ImportError:
            raise AdapterError(
                "The tn3270 adapter needs tnz: pip install 'legacy2mcp[tn3270]'"
            ) from None
        return await asyncio.to_thread(self._call, tool_name, flow, arguments, env)

    def _call(
        self,
        tool_name: str,
        flow: Tn3270FlowSettings,
        arguments: dict[str, Any],
        env: dict[str, str],
    ) -> dict[str, str]:
        """One blocking flow; the deadline covers connect, steps and outputs."""
        from legacy2mcp.adapters.tn3270.session import HostError, Session

        settings = self.settings
        deadline = time.monotonic() + settings.timeout_seconds
        settle = settings.settle_ms / 1000
        where = f"Tool '{tool_name}': {settings.host}:{settings.port}"
        if not self._busy.acquire(timeout=settings.timeout_seconds):
            raise AdapterError(f"{where}: timed out waiting for another flow to finish.")
        try:
            session = Session(settings.code_page, settings.tls, env.get(settings.ca_file_env))
            waited = pressed = False
            at = "connecting"
            try:
                session.start(settings.host, settings.port)
                for number, step in enumerate(flow.steps, 1):
                    at = f"step {number} ({_describe(step)})"
                    self._do(session, step, arguments, env, deadline, settle)
                    waited = waited or step.wait is not None
                    pressed = pressed or step.press is not None
                result = {}
                for output in flow.outputs:
                    at = f"output '{output.name}'"
                    result[output.name] = session.read(output.row, output.col, output.length).strip()
                return result
            except Exception as exc:
                # Only HostError's words are known to hold no screen data.
                problem = str(exc) if isinstance(exc, HostError) else "the screen flow failed"
                doubt = " It may have taken effect." if pressed and not flow.read_only else ""
                raise AdapterError(f"{where}: {at}: {problem}.{doubt}") from None
            finally:
                try:
                    if waited and session.alive:
                        self._logoff(tool_name, flow, session, arguments, env, settle)
                finally:
                    session.shutdown()
        finally:
            self._busy.release()

    def _do(
        self,
        session: Session,
        step: Tn3270StepSettings,
        arguments: dict[str, Any],
        env: dict[str, str],
        deadline: float,
        settle: float,
    ) -> None:
        if step.wait is not None:
            session.wait_ready(step.wait, deadline, settle)
        elif step.press is not None:
            session.press(step.press)
        else:
            typed = step.type
            if typed.param is not None:
                value = arguments[typed.param]
            else:
                value = env[typed.env] if typed.env is not None else typed.text
            session.type_text(typed.row, typed.col, value)

    def _logoff(
        self,
        tool_name: str,
        flow: Tn3270FlowSettings,
        session: Session,
        arguments: dict[str, Any],
        env: dict[str, str],
        settle: float,
    ) -> None:
        """Best effort: a problem here never replaces the flow's result or error."""
        from legacy2mcp.adapters.tn3270.session import HostError

        deadline = time.monotonic() + LOGOFF_SECONDS
        at = "logoff"
        try:
            for number, step in enumerate(flow.logoff, 1):
                at = f"logoff step {number} ({_describe(step)})"
                if number == 1 and step.wait is None:
                    # After a failure the screen may still be arriving.
                    session.wait_ready(None, deadline, settle)
                self._do(session, step, arguments, env, deadline, settle)
            if flow.logoff and flow.logoff[-1].press:
                # Hanging up at once could lose the key.
                with contextlib.suppress(HostError):
                    session.wait_ready(
                        None, min(deadline, time.monotonic() + _ANSWER_SECONDS), settle
                    )
        except Exception as exc:
            logger.warning(
                "Tool '%s': %s failed: %s. The session on the host may still be open.",
                tool_name,
                at,
                exc if isinstance(exc, HostError) else type(exc).__name__,
            )

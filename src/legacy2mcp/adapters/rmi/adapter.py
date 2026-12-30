"""Standard Java RMI via a private, single request JVM process."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from jsonschema import ValidationError, validate

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import RmiAdapterSettings

_HELPER = Path(__file__).with_name("RmiBridge.java")
_ERRORS = {
    "signature": "Unsupported RMI interface, method or value type. Check the signature and client JARs.",
    "lookup": "RMI registry lookup or interface check failed.",
    "filter": "RMI deserialization filter rejected a response.",
    "call": "RMI remote call or result conversion failed.",
    "setup": "RMI requires JDK 21, Gson and the configured client classes.",
}


def _request(settings: RmiAdapterSettings, methods: list[dict], arguments: dict | None) -> Any:
    # Each process gets only the enabled entries for this request. A timeout
    # kills and reaps it, so a late response can never reach another caller.
    payload = {
        "host": settings.host,
        "registryPort": settings.registry_port,
        "servicePort": settings.service_port,
        "dtos": settings.dto_classes,
        "methods": methods,
        "arguments": arguments,
    }
    try:
        data = json.dumps(payload, allow_nan=False).encode("ascii")
        if len(data) > 1048576:
            raise AdapterError("RMI request exceeds 1 MiB.")
        response = subprocess.run(
            [settings.java, "-Xmx128m", "-Djava.rmi.server.useCodebaseOnly=true", "-cp",
             os.pathsep.join(settings.classpath), str(_HELPER)],
            input=data + b"\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={k: os.environ[k] for k in ("PATH", "SystemRoot", "JAVA_HOME") if k in os.environ},
            timeout=settings.timeout_seconds,
            check=True,
        )
        reply = json.loads(response.stdout)
        if not isinstance(reply, dict):
            raise AdapterError("Invalid RMI bridge message.")
        if "error" in reply:
            raise AdapterError(_ERRORS.get(reply["error"], "RMI bridge failed."))
        return reply["result"]
    except subprocess.TimeoutExpired:
        raise AdapterError("RMI bridge timed out. Call outcome may be unknown.") from None
    except (OSError, subprocess.CalledProcessError):
        raise AdapterError(_ERRORS["setup"]) from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise AdapterError("Invalid RMI bridge message.") from None


class RmiAdapter(BaseAdapter):
    adapter_type = "rmi"

    def __init__(self, adapter_id: str, settings: RmiAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._tools: dict[str, tuple[dict, ToolDefinition]] = {}

    def discover_tools(self) -> list[ToolDefinition]:
        self._tools.clear()
        methods = [m.model_dump() for m in self.settings.methods
                   if not m.write or self.settings.allow_write_operations]
        if not methods:
            return []
        schemas = _request(self.settings, methods, None)
        if not isinstance(schemas, dict) or set(schemas) != {m["tool"] for m in methods}:
            raise AdapterError("Invalid RMI discovery response.")
        tools = {}
        for entry in methods:
            name = f"{self.adapter_id}_{entry['tool']}"
            schema = schemas[entry["tool"]]
            if not isinstance(schema, dict) or not all(
                isinstance(schema.get(key), dict) for key in ("input", "output")
            ):
                raise AdapterError("Invalid RMI schema.")
            tool = ToolDefinition(
                name=name,
                description=f"Call {entry['interface']}.{entry['method']} via Java RMI.",
                input_schema=schema["input"],
                output_schema=schema["output"],
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "write" if entry["write"] else "read",
                    "audit_log_arguments": [],
                    "live_tested": False,
                },
            )
            tools[name] = (entry, tool)
        self._tools = tools
        return [tool for _, tool in tools.values()]

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tools:
            raise AdapterError("Unknown or disabled RMI tool.")
        entry, tool = self._tools[tool_name]
        try:
            validate(arguments, tool.input_schema)
            result = await asyncio.to_thread(_request, self.settings, [entry], arguments)
            validate(result, tool.output_schema)
            return result
        except ValidationError:
            raise AdapterError("RMI value does not match the interface schema.") from None

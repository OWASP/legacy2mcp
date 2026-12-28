"""
REST adapter.

Points at a base URL and exposes one MCP tool per allowlisted endpoint in
config -- there's no WSDL or live DB schema to introspect a plain HTTP API
from, so (unlike the SOAP/DB adapters) the endpoint list and parameter
shapes here come entirely from config, typically written by `legacy2mcp
init` after it scans a repo's route decorators.

Safety defaults match the other adapters: endpoints marked `write: true`
(anything that isn't a GET in practice) are excluded unless
`allow_write_operations: true` is set on the adapter.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any
from urllib.parse import quote

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    REST_ARGUMENT_NAME,
    ApiKeyAuthConfig,
    BasicAuthConfig,
    BearerAuthConfig,
    RestAdapterSettings,
    RestEndpointSettings,
)

logger = logging.getLogger("legacy2mcp.rest")

_PARAM_TYPE_TO_JSONSCHEMA = {
    "string": {"type": "string"},
    "integer": {"type": "integer"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
}


def _typed_enum(values: list[str], param_type: str) -> list[Any]:
    """Config enums are strings (a contract keeps every declared or observed
    value as text), but the schema also says `type: integer` etc. -- left as
    strings, no argument could pass both checks. A value that doesn't parse
    as the param's type is kept as-is, and so is a non-finite number: NaN
    and Infinity would make `tools/list` invalid JSON."""
    typed: list[Any] = []
    for value in values:
        number = _finite_float(value) if param_type == "number" else None
        if param_type == "integer" and re.fullmatch(r"-?\d+", value):
            typed.append(int(value))
        elif number is not None:
            typed.append(number)
        elif param_type == "boolean" and value.strip().lower() in ("true", "false"):
            typed.append(value.strip().lower() == "true")
        else:
            typed.append(value)
    return typed


def _finite_float(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


class RestAdapter(BaseAdapter):
    adapter_type = "rest"

    def __init__(self, adapter_id: str, settings: RestAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        # tool name -> endpoint settings
        self._tool_index: dict[str, RestEndpointSettings] = {}

    def _tool_name(self, endpoint_name: str) -> str:
        return f"{self.adapter_id}_{endpoint_name}"

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []

        for endpoint in self.settings.endpoints:
            if endpoint.is_write and not self.settings.allow_write_operations:
                logger.info(
                    "Skipping REST endpoint '%s' on adapter '%s': a write (write=true or a non-GET method) and "
                    "allow_write_operations is false.",
                    endpoint.name,
                    self.adapter_id,
                )
                continue
            tools.append(self._endpoint_tool(endpoint))

        return tools

    def _endpoint_tool(self, endpoint: RestEndpointSettings) -> ToolDefinition:
        properties: dict[str, Any] = {}
        required: list[str] = []
        param_enums: dict[str, list[Any]] = {}
        wire_names: dict[str, str] = {}
        for param in endpoint.params:
            if not REST_ARGUMENT_NAME.fullmatch(param.name):
                logger.warning(
                    "REST endpoint '%s' on adapter '%s': argument name %r is not accepted by some MCP clients "
                    "(Claude allows only letters, digits, '_', '.', '-', up to 64 characters). Use a plain "
                    "name and set wire_name: %r so the backend still receives the original name.",
                    endpoint.name,
                    self.adapter_id,
                    param.name,
                    param.name,
                )
            if param.wire_name:
                wire_names[param.name] = param.wire_name
            schema = dict(_PARAM_TYPE_TO_JSONSCHEMA[param.type])
            if param.enum:
                # Real enforcement via security/validation.py, not just a
                # description -- an out-of-range value is rejected before
                # it ever reaches the backend.
                schema["enum"] = _typed_enum(param.enum, param.type)
                param_enums[param.name] = schema["enum"]
            properties[param.name] = schema
            if param.required or param.location == "path":
                required.append(param.name)

        tool_name = self._tool_name(endpoint.name)
        self._tool_index[tool_name] = endpoint
        return ToolDefinition(
            name=tool_name,
            description=endpoint.description
            or f"{endpoint.method} {endpoint.path} (adapter: {self.adapter_id}).",
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            metadata={
                "adapter_type": "rest",
                "adapter_id": self.adapter_id,
                "rest_method": endpoint.method,
                "rest_path": endpoint.path,
                "write": endpoint.is_write,
                "side_effect": "write" if endpoint.is_write else "read",
                "confidence": endpoint.confidence,
                "error_codes": endpoint.error_codes,
                "param_enums": param_enums,
                # argument name -> name sent to the backend, where they differ
                "param_wire_names": wire_names,
            },
        )

    def _auth(self) -> Any:
        if isinstance(self.settings.auth, BasicAuthConfig):
            from requests.auth import HTTPBasicAuth

            return HTTPBasicAuth(self.settings.auth.username, self.settings.auth.resolve_password())
        return None

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if isinstance(self.settings.auth, BearerAuthConfig):
            headers["Authorization"] = f"Bearer {self.settings.auth.resolve_token()}"
        elif isinstance(self.settings.auth, ApiKeyAuthConfig):
            try:
                headers[self.settings.auth.header_name] = self.settings.auth.resolve_key()
            except ValueError as exc:
                raise AdapterError(str(exc)) from None
        if self.settings.accept is not None:
            headers["Accept"] = self.settings.accept
        return headers

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        endpoint = self._tool_index[tool_name]
        by_location: dict[str, dict[str, Any]] = {"path": {}, "query": {}, "body": {}}
        params = {p.name: p for p in endpoint.params}
        for key, value in arguments.items():
            param = params.get(key)
            # The backend gets the parameter's own name (e.g. `$top`), not the argument name.
            if param is None:
                by_location["query"][key] = value
            else:
                by_location[param.location][param.wire_name or param.name] = value

        path = endpoint.path
        for key, value in by_location["path"].items():
            if str(value) in ("", ".", ".."):
                raise AdapterError(f"Invalid path parameter '{key}' for tool '{tool_name}': value must not be empty, '.' or '..'.")
        try:
            # Keep each value inside its own path segment (no extra "/", "?" or "#").
            path = path.format(**{k: quote(str(v), safe="") for k, v in by_location["path"].items()})
        except KeyError as exc:
            raise AdapterError(f"Missing path parameter {exc} for tool '{tool_name}'.") from exc

        url = f"{self.settings.base_url.rstrip('/')}/{path.lstrip('/')}"

        import requests

        api_key_auth = isinstance(self.settings.auth, ApiKeyAuthConfig)
        try:
            response = requests.request(
                endpoint.method,
                url,
                params=by_location["query"] or None,
                json=by_location["body"] or None,
                auth=self._auth(),
                headers=self._headers(),
                timeout=self.settings.timeout_seconds,
                # requests strips Authorization on cross-host redirects, but
                # does not know that a custom header contains a credential.
                allow_redirects=not api_key_auth,
            )
            if api_key_auth and 300 <= response.status_code < 400:
                raise AdapterError(f"HTTP {response.status_code} calling '{tool_name}': redirects are disabled for API key auth.")
            response.raise_for_status()
        except requests.exceptions.RequestException as exc:
            if api_key_auth:
                # Invalid-header errors and backend reason phrases can
                # contain credential values; don't expose raw exception text.
                detail = f"HTTP {exc.response.status_code}" if exc.response is not None else type(exc).__name__
                raise AdapterError(f"HTTP error calling '{tool_name}': {detail}") from None
            raise AdapterError(f"HTTP error calling '{tool_name}' ({endpoint.method} {url}): {exc}") from exc

        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            content_type = response.headers.get("Content-Type", "")
            if "html" in content_type.lower():
                # A legacy app with no real JSON API (or exactly a
                # discovery/webpage.py "read this page" tool) returns a
                # full HTML document here -- strip markup rather than
                # handing the caller a page's worth of tags.
                from legacy2mcp.htmltext import html_to_text

                return {"text": html_to_text(response.text)}
            return {"text": response.text}

    def close(self) -> None:
        return None

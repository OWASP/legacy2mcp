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

import base64
import logging
import math
import re
import unicodedata
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    ApiKeyAuthConfig,
    BasicAuthConfig,
    BearerAuthConfig,
    OAuth2AuthConfig,
    RestAdapterSettings,
    RestEndpointSettings,
)
from legacy2mcp.oauth2 import OAuth2BearerAuth
from legacy2mcp.security.audit import REDACTED

logger = logging.getLogger("legacy2mcp.rest")

_ERROR_BODY_MAX_CHARS = 200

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


def _url_value(value: Any) -> Any:
    """A boolean as it's written in a URL. str() would send Python's "True" and
    "False", which some backends don't read as booleans."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _redact_secrets(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def _error_body_excerpt(
    response: Any,
    secrets: Sequence[str],
    max_chars: int = _ERROR_BODY_MAX_CHARS,
) -> str:
    """Short, single-line excerpt of an HTTP error body with control characters
    stripped and configured secrets redacted before truncation."""
    if response is None or not getattr(response, "content", None):
        return ""
    try:
        text = response.text
    except Exception:
        return ""
    if not isinstance(text, str) or not text:
        return ""

    # Redact before truncating so a secret straddling the cutoff cannot leak partially.
    text = _redact_secrets(text, secrets)

    out: list[str] = []
    pending_space = False
    truncated = False
    for ch in text:
        if ch in (" ", "\t", "\n", "\r") or unicodedata.category(ch) == "Zs":
            if out:
                pending_space = True
            continue
        if unicodedata.category(ch)[0] == "C":
            continue
        if pending_space:
            if len(out) >= max_chars:
                truncated = True
                break
            out.append(" ")
            pending_space = False
        if len(out) >= max_chars:
            truncated = True
            break
        out.append(ch)

    excerpt = "".join(out)
    if truncated:
        if max_chars > 3:
            return f"{excerpt[: max_chars - 3].rstrip()}..."
        return excerpt[:max_chars]
    return excerpt


class RestAdapter(BaseAdapter):
    adapter_type = "rest"

    def __init__(self, adapter_id: str, settings: RestAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        # tool name -> endpoint settings
        self._tool_index: dict[str, RestEndpointSettings] = {}
        # Kept for the adapter's lifetime, so calls share one cached token.
        self._oauth_auth = OAuth2BearerAuth(settings.auth) if isinstance(settings.auth, OAuth2AuthConfig) else None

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
        for param in endpoint.params:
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
            },
        )

    def _auth(self) -> Any:
        if isinstance(self.settings.auth, BasicAuthConfig):
            from requests.auth import HTTPBasicAuth

            return HTTPBasicAuth(self.settings.auth.username, self.settings.auth.resolve_password())
        if self._oauth_auth is not None:
            try:
                self._oauth_auth.get_token()
            except ValueError as exc:  # a missing secret or auth file
                raise AdapterError(str(exc)) from None
        return self._oauth_auth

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

    def _configured_secrets(self, auth: Any, headers: dict[str, str]) -> list[str]:
        candidates: set[str] = set()
        if isinstance(self.settings.auth, BasicAuthConfig) and auth is not None:
            password = getattr(auth, "password", "")
            if password:
                candidates.add(password)
                raw = f"{self.settings.auth.username}:{password}"
                candidates.add(base64.b64encode(raw.encode("utf-8")).decode("ascii"))
                try:
                    candidates.add(base64.b64encode(raw.encode("latin1")).decode("ascii"))
                except UnicodeEncodeError:
                    pass
        elif isinstance(self.settings.auth, (BearerAuthConfig, OAuth2AuthConfig)):
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            if token:
                candidates.add(token)
        elif isinstance(self.settings.auth, ApiKeyAuthConfig):
            key = headers.get(self.settings.auth.header_name, "")
            if key:
                candidates.add(key)

        for value in list(candidates):
            encoded = quote(value, safe="")
            if encoded != value:
                candidates.add(encoded)
        # Longest first so encoded forms or longer secrets match before substrings.
        return sorted(candidates, key=len, reverse=True)

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        endpoint = self._tool_index[tool_name]
        by_location: dict[str, dict[str, Any]] = {"path": {}, "query": {}, "body": {}}
        param_locations = {p.name: p.location for p in endpoint.params}
        for key, value in arguments.items():
            by_location[param_locations.get(key, "query")][key] = value

        path = endpoint.path
        for key, value in by_location["path"].items():
            # A `{file:path}` route gets the "/" in the value back, so check every segment.
            if str(value) in ("", ".") or ".." in re.split(r"[/\\]", str(value)):
                raise AdapterError(
                    f"Invalid path parameter '{key}' for tool '{tool_name}': "
                    "value must not be empty or '.', or have a '..' segment."
                )
        try:
            # Keep each value inside its own path segment (no extra "/", "?" or "#").
            path = path.format(**{k: quote(str(_url_value(v)), safe="") for k, v in by_location["path"].items()})
        except KeyError as exc:
            raise AdapterError(f"Missing path parameter {exc} for tool '{tool_name}'.") from exc

        url = f"{self.settings.base_url.rstrip('/')}/{path.lstrip('/')}"

        import requests

        api_key_auth = isinstance(self.settings.auth, ApiKeyAuthConfig)
        auth = self._auth()
        headers = self._headers()

        def send() -> requests.Response:
            return requests.request(
                endpoint.method,
                url,
                params={k: _url_value(v) for k, v in by_location["query"].items()} or None,
                json=by_location["body"] or None,
                auth=auth,
                headers=headers,
                timeout=self.settings.timeout_seconds,
                # requests strips Authorization on cross-host redirects, but
                # does not know that a custom header contains a credential.
                allow_redirects=not api_key_auth,
            )

        try:
            response = send()
            if self._oauth_auth is not None and response.status_code == 401:
                logger.warning("Received 401 calling '%s'; dropping the cached OAuth2 token.", tool_name)
                self._oauth_auth.invalidate_token()
                # A write that was redirected may have run already, so it is not sent again.
                if not (endpoint.is_write and response.history):
                    response = send()
            if api_key_auth and 300 <= response.status_code < 400:
                raise AdapterError(f"HTTP {response.status_code} calling '{tool_name}': redirects are disabled for API key auth.")
            response.raise_for_status()
        except requests.exceptions.Timeout:
            timeout = f"{self.settings.timeout_seconds:g}"
            audit_msg = f"HTTP timeout calling '{tool_name}' after {timeout} seconds."
            raise AdapterError(audit_msg, audit_message=audit_msg) from None
        except requests.exceptions.RequestException as exc:
            if self._oauth_auth is not None and exc.request is not None:
                # The OAuth2 token is added while sending, so only the sent request has it.
                headers = dict(exc.request.headers)
            secrets = self._configured_secrets(auth, headers)
            excerpt = _error_body_excerpt(exc.response, secrets)
            if api_key_auth:
                # Invalid-header errors and backend reason phrases can
                # contain credential values; don't expose raw exception text.
                detail = f"HTTP {exc.response.status_code}" if exc.response is not None else type(exc).__name__
                audit_msg = f"HTTP error calling '{tool_name}': {detail}"
                msg = f"{audit_msg}: {excerpt}" if excerpt else audit_msg
                raise AdapterError(msg, audit_message=audit_msg) from None
            exc_text = _redact_secrets(str(exc), secrets)
            audit_msg = f"HTTP error calling '{tool_name}' ({endpoint.method} {url}): {exc_text}"
            msg = f"{audit_msg}: {excerpt}" if excerpt else audit_msg
            raise AdapterError(msg, audit_message=audit_msg) from exc

        if not response.content:
            return None
        content_type = response.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if not media_type or media_type == "application/json" or media_type.endswith("+json"):
            try:
                return response.json()
            except ValueError:
                pass
        if "html" in media_type:
            # A legacy app with no real JSON API (or exactly a
            # discovery/webpage.py "read this page" tool) returns a
            # full HTML document here -- strip markup rather than
            # handing the caller a page's worth of tags.
            from legacy2mcp.htmltext import html_to_text

            return {"text": html_to_text(response.text)}
        return {"text": response.text}

    def close(self) -> None:
        return None

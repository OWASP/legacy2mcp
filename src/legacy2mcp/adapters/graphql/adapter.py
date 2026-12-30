"""
GraphQL adapter.

Exposes one MCP tool per operation allowlisted in config. Each operation
stores its full GraphQL document, so the LLM never sends query text --
it only supplies values for the variables that document declares, and
the input schema is built from those variable definitions (see
schema/graphql_to_jsonschema.py). Introspection isn't needed: it's often
disabled in production, and the stored documents are enough.

Read-vs-write comes from the parsed operation type: a `mutation` is a
write and stays hidden unless `allow_write_operations: true`, the same
posture as the other adapters.
"""

from __future__ import annotations

import base64
import copy
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.rest.adapter import _redact_secrets
from legacy2mcp.config import (
    BasicAuthConfig,
    BearerAuthConfig,
    GraphQLAdapterSettings,
    GraphQLOperationSettings,
)

logger = logging.getLogger("legacy2mcp.graphql")

# How many GraphQL error messages, and how much of each, go into one
# AdapterError -- enough to tell what went wrong without echoing a whole
# backend stack trace back to the model.
_MAX_ERRORS = 3
_MAX_ERROR_CHARS = 200


def _errors_message(errors: Any, secrets: Sequence[str] = ()) -> str:
    if not isinstance(errors, list):
        return _redact_secrets(str(errors), secrets)[:_MAX_ERROR_CHARS]
    messages = []
    for error in errors[:_MAX_ERRORS]:
        message = error.get("message") if isinstance(error, dict) else None
        # Redact before truncating so a secret straddling the cutoff cannot leak partially.
        messages.append(_redact_secrets(str(message or error), secrets)[:_MAX_ERROR_CHARS])
    if len(errors) > _MAX_ERRORS:
        messages.append(f"(+{len(errors) - _MAX_ERRORS} more)")
    return "; ".join(messages)


class GraphQLAdapter(BaseAdapter):
    adapter_type = "graphql"

    def __init__(self, adapter_id: str, settings: GraphQLAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        # tool name -> operation settings
        self._tool_index: dict[str, GraphQLOperationSettings] = {}

    def _tool_name(self, operation_name: str) -> str:
        return f"{self.adapter_id}_{operation_name}"

    def discover_tools(self) -> list[ToolDefinition]:
        tools: list[ToolDefinition] = []
        for op in self.settings.operations:
            is_write = op.parsed.operation_type == "mutation"
            if is_write and not self.settings.allow_write_operations:
                logger.info(
                    "Skipping GraphQL operation '%s' on adapter '%s': it is a mutation and "
                    "allow_write_operations is false.",
                    op.name,
                    self.adapter_id,
                )
                continue
            tools.append(self._operation_tool(op, is_write))
        return tools

    def _operation_tool(self, op: GraphQLOperationSettings, is_write: bool) -> ToolDefinition:
        parsed = op.parsed
        tool_name = self._tool_name(op.name)
        self._tool_index[tool_name] = op
        label = parsed.operation_name or "(anonymous)"
        return ToolDefinition(
            name=tool_name,
            description=op.description
            or f"GraphQL {parsed.operation_type} {label} (adapter: {self.adapter_id}).",
            # A copy, so nothing downstream can edit the parsed schema in place.
            input_schema=copy.deepcopy(parsed.input_schema),
            metadata={
                "adapter_type": "graphql",
                "adapter_id": self.adapter_id,
                "graphql_operation_type": parsed.operation_type,
                "graphql_operation_name": parsed.operation_name,
                "write": is_write,
                "side_effect": "write" if is_write else "read",
            },
        )

    def _auth(self) -> Any:
        if isinstance(self.settings.auth, BasicAuthConfig):
            from requests.auth import HTTPBasicAuth

            return HTTPBasicAuth(self.settings.auth.username, self.settings.auth.resolve_password())
        return None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if isinstance(self.settings.auth, BearerAuthConfig):
            headers["Authorization"] = f"Bearer {self.settings.auth.resolve_token()}"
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
        elif isinstance(self.settings.auth, BearerAuthConfig):
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            if token:
                candidates.add(token)

        for value in list(candidates):
            encoded = quote(value, safe="")
            if encoded != value:
                candidates.add(encoded)
        # Longest first so encoded forms or longer secrets match before substrings.
        return sorted(candidates, key=len, reverse=True)

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        op = self._tool_index.get(tool_name)
        if op is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        payload: dict[str, Any] = {"query": op.parsed.document, "variables": arguments}
        if op.operation_name:
            payload["operationName"] = op.operation_name

        import requests

        auth: Any = None
        headers: dict[str, str] = {}
        try:
            auth = self._auth()
            headers = self._headers()
            response = requests.post(
                self.settings.url,
                json=payload,
                auth=auth,
                headers=headers,
                timeout=self.settings.timeout_seconds,
            )
        except ValueError as exc:  # an auth env var that isn't set
            raise AdapterError(str(exc)) from exc
        except requests.exceptions.RequestException as exc:
            secrets = self._configured_secrets(auth, headers)
            raise AdapterError(
                f"HTTP error calling '{tool_name}': {_redact_secrets(str(exc), secrets)}"
            ) from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        # GraphQL usually reports failures as HTTP 200 with an `errors`
        # array, sometimes next to partial `data`. Any error fails the call:
        # partial data passed through as a success would hide what broke.
        if isinstance(body, dict) and body.get("errors"):
            secrets = self._configured_secrets(auth, headers)
            raise AdapterError(
                f"GraphQL error from '{tool_name}': {_errors_message(body['errors'], secrets)}"
            )
        if not response.ok:
            raise AdapterError(f"HTTP {response.status_code} calling '{tool_name}'.")
        if not isinstance(body, dict) or "data" not in body:
            raise AdapterError(f"'{tool_name}' got a response that is not a GraphQL result.")
        return body["data"]

    def close(self) -> None:
        return None

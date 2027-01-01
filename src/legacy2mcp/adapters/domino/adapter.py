"""
HCL Notes / Domino adapter, read-only, over the HCL Domino REST API (DRAPI).

Each allowlisted view becomes `<id>_<scope>_list_<view>` and each form
`<id>_<scope>_get_<form>`. Scope, view, form and mode come only from config;
the model supplies paging, an exact key, or a document UNID.

At startup the adapter signs in, checks with `/userinfo` that it is the user
config expects, and checks every view, form and mode exists. Domino applies the
ACL and Readers fields for that one service user; the adapter never does.

Some DRAPI reads write: `markRead` changes unread marks and `computeWithForm`
runs form formulas. Both are pinned to false on every call that takes them. The
only POST ever sent is `/auth`.

Not yet tested against a live Domino server: it follows HCL's published
`openapi.basis.json` 1.3.7.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.domino.settings import (
    DominoFormSettings,
    DominoScopeSettings,
    DominoViewSettings,
)
from legacy2mcp.adapters.rest.adapter import _error_body_excerpt
from legacy2mcp.config import BearerAuthConfig, DominoAdapterSettings

logger = logging.getLogger("legacy2mcp.domino")

# A login is renewed at least this long before its token runs out.
_MIN_RENEWAL_MARGIN_SECONDS = 60


@dataclass(frozen=True)
class _Call:
    """What one tool sends, fixed at startup."""

    path: str
    params: dict[str, Any]
    max_count: int = 0
    # get_<form> only: the form, and every name its documents may carry (casefolded).
    form: str = ""
    form_names: frozenset[str] = frozenset()


class DominoAdapter(BaseAdapter):
    adapter_type = "domino"

    def __init__(self, adapter_id: str, settings: DominoAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._tool_index: dict[str, _Call] = {}
        # The login's JWT, in memory only, and when to replace it.
        self._jwt = ""
        self._renew_at = 0.0

    # --- startup --------------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        if self.settings.allow_write_operations:
            logger.warning(
                "Domino adapter '%s': allow_write_operations is true, but this version has no write tools.",
                self.adapter_id,
            )
        self._check_identity()
        tools = []
        for scope in self.settings.scopes:
            if scope.views:
                lists = self._get(
                    "/lists", {"dataSource": scope.name}, f"listing the views of scope '{scope.name}'", list
                )
                known = {name for item in lists for name in _names(item, "title", "aliases", "alias")}
            for view in scope.views:
                if view.name not in known:
                    raise AdapterError(f"Domino scope '{scope.name}' has no view '{view.name}' this user can see.")
                tools.append(self._view_tool(scope, view))
            for form in scope.forms:
                tools.append(self._form_tool(scope, form))
        return tools

    def _check_identity(self) -> None:
        user = self._get("/userinfo", {}, "checking who the token belongs to", dict).get("sub")
        expected = self.settings.expected_user
        if str(user).casefold() != expected.casefold():
            raise AdapterError(
                f"The Domino token belongs to someone else: expected_user is '{expected}', "
                f"but /userinfo says '{user}'. No tools are exposed."
            )

    def _view_tool(self, scope: DominoScopeSettings, view: DominoViewSettings) -> ToolDefinition:
        name = f"{self.adapter_id}_{scope.view_tool(view)}"
        self._tool_index[name] = _Call(
            path=f"/lists/{quote(view.name, safe='')}",
            params={"dataSource": scope.name, "documents": "false", "markRead": "false"},
            max_count=view.max_count,
        )
        return ToolDefinition(
            name=name,
            description=(
                f"List entries of the Domino view '{view.name}' (scope '{scope.name}'), "
                f"at most {view.max_count} per call. Each entry has its document's `@unid`."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "start": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "First entry to return, counted from 0.",
                    },
                    "count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": view.max_count,
                        "default": view.max_count,
                    },
                    "key": {
                        "type": "string",
                        "maxLength": 256,
                        "description": "Only entries whose first sorted column is exactly this.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
            output_schema={"type": "array", "items": {"type": "object"}},
            metadata=self._metadata(scope, domino_view=view.name),
        )

    def _form_tool(self, scope: DominoScopeSettings, form: DominoFormSettings) -> ToolDefinition:
        where = f"Domino scope '{scope.name}'"
        design = self._get(
            f"/scope/form/{quote(form.name, safe='')}",
            {"dataSource": scope.name},
            f"reading form '{form.name}' of scope '{scope.name}'",
            dict,
            not_found=f"{where} has no form '{form.name}' this user can see.",
        )
        modes = [m for m in design.get("formModes") or [] if isinstance(m, dict)]
        mode = next((m for m in modes if m.get("modeName") == form.mode), None)
        if mode is None:
            raise AdapterError(f"Form '{form.name}' in {where} has no mode '{form.mode}'.")
        fields = _readable_fields(mode)

        name = f"{self.adapter_id}_{scope.form_tool(form)}"
        self._tool_index[name] = _Call(
            path="/document/",
            params={
                "dataSource": scope.name,
                "mode": form.mode,
                "markRead": "false",
                "computeWithForm": "false",
            },
            form=form.name,
            form_names=frozenset(n.casefold() for n in [form.name, *_names(design, "formName", "alias")]),
        )
        return ToolDefinition(
            name=name,
            description=(
                f"Read one '{form.name}' document from Domino (scope '{scope.name}') by its UNID. "
                f"Fields: {', '.join(fields) or 'none listed'}."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "unid": {
                        "type": "string",
                        "pattern": "^[0-9A-Fa-f]{32}$",
                        "description": "The document's universal id, for example an `@unid` from a list tool.",
                    }
                },
                "required": ["unid"],
                "additionalProperties": False,
            },
            output_schema={"type": "object", "properties": fields},
            metadata=self._metadata(scope, domino_form=form.name, domino_mode=form.mode),
        )

    def _metadata(self, scope: DominoScopeSettings, **source: str) -> dict[str, Any]:
        return {
            "adapter_type": "domino",
            "adapter_id": self.adapter_id,
            "domino_scope": scope.name,
            **source,
            "write": False,
            "side_effect": "read",
            # `key` can be a person's name, so the audit log redacts it.
            "audit_log_arguments": ["unid", "start", "count"],
        }

    # --- calls ----------------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        call = self._tool_index.get(tool_name)
        if call is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        action = f"calling '{tool_name}'"

        if not call.form:
            params = {
                **call.params,
                "start": arguments.get("start", 0),
                # Always sent: the server's own default is 1000.
                "count": arguments.get("count", call.max_count),
            }
            if "key" in arguments:
                params |= {"key": arguments["key"], "keyAllowPartial": "false"}
            return self._get(call.path, params, action, list)

        document = self._get(
            call.path + quote(arguments["unid"], safe=""),
            call.params,
            action,
            dict,
            # One answer for "no such document" and "not yours to read".
            not_found=f"{call.form} document not found.",
        )
        # A UNID can name any document in the database, whatever tool it's given to.
        if str(document.get("Form")).casefold() not in call.form_names:
            raise AdapterError(f"The document is not a {call.form}.")
        return document

    # --- HTTP -----------------------------------------------------------------

    def _get(
        self, path: str, params: dict[str, Any], action: str, expect: type, not_found: str | None = None
    ) -> Any:
        response = self._send("GET", path, token=self._token(), params=params)
        if response.status_code == 401 and not isinstance(self.settings.auth, BearerAuthConfig):
            # Revoked, or the clocks disagree: sign in again once.
            self._jwt = ""
            response = self._send("GET", path, token=self._token(), params=params)
        if not_found and response.status_code in (403, 404):
            # Only the audit log says which it was.
            raise AdapterError(not_found, audit_message=f"{not_found} (HTTP {response.status_code})")
        return self._body(response, action, expect)

    def _token(self) -> str:
        auth = self.settings.auth
        try:
            if isinstance(auth, BearerAuthConfig):
                return auth.resolve_token()
            if self._jwt and time.monotonic() < self._renew_at:
                return self._jwt
            password = auth.resolve_password()
        except ValueError as exc:  # the variable isn't set; the message names it
            raise AdapterError(str(exc)) from None

        asked_at = time.monotonic()
        scopes = " ".join(scope.name for scope in self.settings.scopes)
        response = self._send(
            "POST", "/auth", payload={"username": auth.username, "password": password, "scope": scopes}
        )
        login = self._body(response, f"signing in as '{auth.username}'", dict)
        token = login.get("bearer")
        if not isinstance(token, str) or not token:
            raise AdapterError("The Domino REST API accepted the login but sent no token.")
        # Without a usable lifetime, the 401 retry in _get is what renews it.
        lifetime = _seconds(login.get("expSeconds"), math.inf)
        margin = max(_seconds(login.get("leeway"), 0), _MIN_RENEWAL_MARGIN_SECONDS)
        self._jwt = token
        self._renew_at = asked_at + lifetime - margin
        return token

    def _send(
        self, method: str, path: str, *, token: str = "", params: dict[str, Any] | None = None, payload: Any = None
    ) -> Any:
        """Every request the adapter makes: only to base_url, never following a redirect."""
        import requests

        def authorize(request: Any) -> Any:
            # As `auth`, not a header: requests lets a .netrc entry for the host
            # replace an Authorization header, which would call as someone else.
            if token:
                request.headers["Authorization"] = f"Bearer {token}"
            return request

        try:
            response = requests.request(
                method,
                f"{self.settings.base_url}{path}",
                params=params,
                json=payload,
                auth=authorize,
                timeout=self.settings.timeout_seconds,
                allow_redirects=False,
            )
        except (requests.exceptions.RequestException, ValueError) as exc:
            # Its text can quote the URL (with `key` in it) or the token, so only its type is used.
            raise AdapterError(f"The request to the Domino REST API failed ({type(exc).__name__}).") from None
        if 300 <= response.status_code < 400:
            raise AdapterError(
                f"The Domino REST API answered with a redirect (HTTP {response.status_code}), which is not followed."
            )
        return response

    def _body(self, response: Any, action: str, expect: type) -> Any:
        """The JSON answer, or an AdapterError without a secret in it."""
        auth = self.settings.auth
        if response.status_code == 401 and isinstance(auth, BearerAuthConfig):
            raise AdapterError(
                f"The Domino REST API rejected the token in {auth.token_env}: it expired or is not valid."
            )
        if not response.ok:
            message = f"HTTP {response.status_code} {action}"
            excerpt = _error_body_excerpt(response, self._secrets())
            # The server's text could quote a key, so it stays out of the audit log.
            raise AdapterError(f"{message}: {excerpt}" if excerpt else message, audit_message=message)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, expect):
            raise AdapterError(f"Unexpected answer from the Domino REST API {action}.")
        return body

    def _secrets(self) -> list[str]:
        auth = self.settings.auth
        env_name = auth.token_env if isinstance(auth, BearerAuthConfig) else auth.password_env
        values = [v for v in (self._jwt, os.environ.get(env_name)) if v]
        # As is, in a URL, and in a JSON string. Longest first, so no part of one is left over.
        forms = {form for v in values for form in (v, quote(v, safe=""), json.dumps(v)[1:-1])}
        return sorted(forms, key=len, reverse=True)


def _seconds(value: Any, otherwise: float) -> float:
    return value if isinstance(value, (int, float)) else otherwise


def _names(item: Any, *keys: str) -> list[str]:
    """The name and aliases of a view or form. The 1.3.7 spec calls a view's
    aliases `aliases` in its schema and `alias` in its examples."""
    names: list[str] = []
    for key in keys:
        value = item.get(key) if isinstance(item, dict) else None
        names += [n for n in (value if isinstance(value, list) else [value]) if isinstance(n, str)]
    return names


def _readable_fields(mode: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Field name -> JSON Schema, for the fields the Domino developer made readable in this mode."""
    fields: dict[str, dict[str, Any]] = {}
    for field in mode.get("readAccessFields") or mode.get("fields") or []:
        if isinstance(field, str):  # `fields` may be a plain list of names
            fields[field] = {}
        elif isinstance(field, dict) and isinstance(field.get("name"), str) and field.get("fieldAccess") != "WO":
            schema = {"type": field["type"]} if field.get("type") else {}
            if field.get("type") == "array" and isinstance(field.get("items"), dict) and field["items"].get("type"):
                schema["items"] = {"type": field["items"]["type"]}
            fields[field["name"]] = schema
    return fields

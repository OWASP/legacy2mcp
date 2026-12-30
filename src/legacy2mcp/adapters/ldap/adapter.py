"""
LDAP / Active Directory adapter (read-only lookups).

Exposes up to four fixed tools, only the ones listed under `operations:`:

  * `<id>_find_user` / `<id>_find_group`: entries whose allowlisted search
    attributes equal the values given;
  * `<id>_user_groups`: the groups one user is a member of;
  * `<id>_group_members`: the users in one group, read in pages.

The model never writes a filter. Each tool's arguments are the attributes in
`search_attributes` (plain strings, equality only) plus `limit`; the adapter
escapes every value (RFC 4515), so `*`, `(`, `)` and `\\` can't change the
filter's meaning, and builds the filter itself. Only `return_attributes` come
back, and attributes that hold passwords or keys (`userPassword`,
`unicodePwd`, LAPS passwords, ...) are dropped from both lists and from every
result, even when a config lists them.

Every search is bounded: a size limit from `max_results` (or
`max_group_members`), a server-side time limit from `timeout_seconds`, and
group members are read with the simple paged results control. The connection
is opened read-only, and a simple bind with a password needs `ldaps://` or
`start_tls: true` unless `allow_insecure_credentials: true`.

The URL and bind credentials are read from the environment variables named in
config on the first call and never logged or echoed in errors. `ldap3` is only
imported inside `build_connection`, so tool listing and `inspect` work without
it; tests inject an `ldap3` mock connection (`MOCK_SYNC`).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import threading
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import LdapAdapterSettings, is_ldap_secret_attribute

logger = logging.getLogger("legacy2mcp.ldap")

_PAGED_RESULTS_OID = "1.2.840.113556.1.4.319"
_RESULT_SUCCESS = 0
_RESULT_SIZE_LIMIT_EXCEEDED = 4
_MAX_VALUE_LENGTH = 256

_DESCRIPTIONS = {
    "find_user": "Find user entries",
    "find_group": "Find group entries",
    "user_groups": "List the groups one user is a member of",
    "group_members": "List the users in one group",
}


def escape_filter_value(value: str) -> str:
    """Escape a value for an LDAP filter (RFC 4515 section 3)."""
    out = []
    for ch in value:
        if ch in "\\*()\x00":
            out.append(f"\\{ord(ch):02x}")
        else:
            out.append(ch)
    return "".join(out)


def build_connection(settings: LdapAdapterSettings) -> Any:
    try:
        import ldap3
    except ImportError as exc:
        raise AdapterError("The LDAP adapter needs ldap3: pip install 'legacy2mcp[ldap]'") from exc
    try:
        url = settings.resolve_url()
        bind = settings.resolve_bind()
        ca_file = settings.resolve_ca_file()
    except ValueError as exc:
        raise AdapterError(str(exc)) from exc

    scheme = urlsplit(url).scheme.lower()
    if scheme not in ("ldap", "ldaps"):
        raise AdapterError(f"'{settings.url_env}' must hold an ldap:// or ldaps:// URL.")
    use_ssl = scheme == "ldaps"
    if use_ssl and settings.start_tls:
        raise AdapterError("start_tls is for ldap:// URLs; an ldaps:// connection is already encrypted.")
    encrypted = use_ssl or settings.start_tls
    if bind is not None and not encrypted and not settings.allow_insecure_credentials:
        raise AdapterError(
            "A password bind over ldap:// would send the password unencrypted. Use an ldaps:// URL "
            "or start_tls: true, or allow_insecure_credentials: true for a lab or isolated network."
        )

    import ssl

    timeout = settings.timeout_seconds
    tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=ca_file) if encrypted else None
    try:
        server = ldap3.Server(
            url, use_ssl=use_ssl, tls=tls, get_info=ldap3.NONE, connect_timeout=timeout
        )
        connection = ldap3.Connection(
            server,
            user=bind[0] if bind else None,
            password=bind[1] if bind else None,
            authentication=ldap3.SIMPLE if bind else ldap3.ANONYMOUS,
            read_only=True,
            receive_timeout=timeout,
            raise_exceptions=False,
        )
        connection.open()
        if settings.start_tls and not connection.start_tls():
            raise AdapterError(f"StartTLS failed: {_result_description(connection)}")
        if not connection.bind():
            raise AdapterError(f"The LDAP bind failed: {_result_description(connection)}")
    except AdapterError:
        raise
    except Exception as exc:
        # Don't echo the URL, DN or the library's message: any can carry secrets.
        raise AdapterError(
            f"Could not connect to the LDAP server in '{settings.url_env}': {type(exc).__name__}"
        ) from exc
    return connection


class LdapAdapter(BaseAdapter):
    adapter_type = "ldap"

    def __init__(self, adapter_id: str, settings: LdapAdapterSettings, connection: Any = None):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._connection = connection
        self._lock = threading.Lock()
        self._search_attributes = settings.allowed_search_attributes()
        self._return_attributes = settings.allowed_return_attributes()
        dropped = sorted(
            {
                n
                for n in settings.search_attributes + settings.return_attributes
                if is_ldap_secret_attribute(n)
            }
        )
        if dropped:
            logger.warning(
                "LDAP adapter '%s': ignoring secret attribute(s) %s; they are never searched "
                "on or returned.",
                adapter_id,
                ", ".join(dropped),
            )
        # tool name -> operation
        self._tool_index: dict[str, str] = {}

    # --- tools/list -----------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        return [self._tool(operation) for operation in self.settings.operations]

    def _tool(self, operation: str) -> ToolDefinition:
        name = f"{self.adapter_id}_{operation}"
        self._tool_index[name] = operation
        entity = "group" if operation in ("find_group", "group_members") else "user"
        cap = self._cap(operation)

        properties: dict[str, Any] = {
            attr: {
                "type": "string",
                "minLength": 1,
                "maxLength": _MAX_VALUE_LENGTH,
                "description": f"Exact {attr} of the {entity}.",
            }
            for attr in self._search_attributes
        }
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": cap}

        if operation in ("find_user", "find_group"):
            what = f"{_DESCRIPTIONS[operation]} (at most {cap})"
            result_key = "entries"
        elif operation == "user_groups":
            what = f"{_DESCRIPTIONS[operation]} (at most {cap}); the user must match exactly one entry"
            result_key = "groups"
        else:
            what = f"{_DESCRIPTIONS[operation]} (at most {cap}); the group must match exactly one entry"
            result_key = "members"

        entry_schema = {
            "type": "object",
            "properties": {
                "dn": {"type": "string"},
                **{
                    attr: {"type": "array", "items": {"type": "string"}}
                    for attr in self._return_attributes
                },
            },
        }
        return ToolDefinition(
            name=name,
            description=(
                f"{what} in the LDAP directory (adapter: {self.adapter_id}). Give at least one "
                f"of: {', '.join(self._search_attributes)} (exact values, combined with AND). "
                f"Returns: dn, {', '.join(self._return_attributes)}."
            ),
            input_schema={
                "type": "object",
                "properties": properties,
                # "at least one search attribute" is checked in invoke(): some MCP
                # clients reject anyOf at the top of a tool's input schema.
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    result_key: {"type": "array", "items": entry_schema},
                    "count": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                },
            },
            metadata={
                "adapter_type": "ldap",
                "adapter_id": self.adapter_id,
                "ldap_operation": operation,
                "ldap_base_dn": self.settings.base_dn,
                "write": False,
                "side_effect": "read",
            },
        )

    def _cap(self, operation: str) -> int:
        if operation == "group_members":
            return self.settings.max_group_members
        return self.settings.max_results

    # --- tools/call -----------------------------------------------------------

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        operation = self._tool_index.get(tool_name)
        if operation is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        values, limit = self._check_arguments(operation, arguments)
        try:
            return await asyncio.to_thread(self._run, operation, values, limit)
        except AdapterError:
            raise
        except Exception as exc:
            # Library messages can carry host names or DNs; keep only the type.
            raise AdapterError(f"LDAP {operation} failed: {type(exc).__name__}") from exc

    def _check_arguments(
        self, operation: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, str], int]:
        """Re-checks what the schema already enforces, so only plain strings on
        allowlisted attributes can reach a filter."""
        allowed = {a.lower(): a for a in self._search_attributes}
        values: dict[str, str] = {}
        limit = self._cap(operation)
        for key, value in arguments.items():
            if key == "limit":
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise AdapterError("Argument 'limit' must be a positive integer.")
                limit = min(value, limit)
                continue
            attr = allowed.get(str(key).lower())
            if attr is None:
                raise AdapterError(f"Argument '{key}' is not a search attribute of this adapter.")
            if not isinstance(value, str) or not value or len(value) > _MAX_VALUE_LENGTH:
                raise AdapterError(
                    f"Argument '{key}' must be a non-empty string of at most "
                    f"{_MAX_VALUE_LENGTH} characters."
                )
            values[attr] = value
        if not values:
            raise AdapterError(
                f"Give at least one of: {', '.join(self._search_attributes)}."
            )
        return values, limit

    def _run(self, operation: str, values: dict[str, str], limit: int) -> dict[str, Any]:
        settings = self.settings
        with self._lock:
            connection = self._get_connection()
            if operation == "find_user":
                entries, truncated = self._search(
                    connection, self._filter(settings.user_object_class, values), limit
                )
                return {"entries": entries, "count": len(entries), "truncated": truncated}
            if operation == "find_group":
                entries, truncated = self._search(
                    connection, self._filter(settings.group_object_class, values), limit
                )
                return {"entries": entries, "count": len(entries), "truncated": truncated}
            if operation == "user_groups":
                user_dn = self._one_dn(connection, "user", settings.user_object_class, values)
                if user_dn is None:
                    return {"found": False, "groups": [], "count": 0, "truncated": False}
                group_filter = (
                    f"(&(objectClass={settings.group_object_class})"
                    f"({settings.member_attribute}={escape_filter_value(user_dn)}))"
                )
                groups, truncated = self._search(connection, group_filter, limit)
                return {
                    "found": True,
                    "user": user_dn,
                    "groups": groups,
                    "count": len(groups),
                    "truncated": truncated,
                }
            # group_members
            group_dn = self._one_dn(connection, "group", settings.group_object_class, values)
            if group_dn is None:
                return {"found": False, "members": [], "count": 0, "truncated": False}
            member_filter = (
                f"(&(objectClass={settings.user_object_class})"
                f"({settings.member_of_attribute}={escape_filter_value(group_dn)}))"
            )
            members, truncated = self._paged_search(connection, member_filter, limit)
            return {
                "found": True,
                "group": group_dn,
                "members": members,
                "count": len(members),
                "truncated": truncated,
            }

    def _get_connection(self) -> Any:
        if self._connection is not None and getattr(self._connection, "closed", False):
            self._connection = None
        if self._connection is None:
            self._connection = build_connection(self.settings)
        return self._connection

    @staticmethod
    def _filter(object_class: str, values: dict[str, str]) -> str:
        parts = "".join(f"({attr}={escape_filter_value(v)})" for attr, v in values.items())
        return f"(&(objectClass={object_class}){parts})"

    def _time_limit(self) -> int:
        return max(1, math.ceil(self.settings.timeout_seconds))

    def _one_dn(
        self, connection: Any, kind: str, object_class: str, values: dict[str, str]
    ) -> str | None:
        """The DN of the single entry matching `values`, None when nothing matches."""
        self._check(
            connection.search(
                search_base=self.settings.base_dn,
                search_filter=self._filter(object_class, values),
                search_scope="SUBTREE",
                attributes=[],
                size_limit=2,
                time_limit=self._time_limit(),
            ),
            connection,
        )
        dns = [r["dn"] for r in _entries(connection)]
        if len(dns) > 1:
            raise AdapterError(
                f"More than one {kind} matched; add another search attribute to pick one."
            )
        return dns[0] if dns else None

    def _search(self, connection: Any, search_filter: str, limit: int) -> tuple[list[dict], bool]:
        # One extra entry tells us whether the result was cut at the limit.
        self._check(
            connection.search(
                search_base=self.settings.base_dn,
                search_filter=search_filter,
                search_scope="SUBTREE",
                attributes=self._return_attributes,
                size_limit=limit + 1,
                time_limit=self._time_limit(),
            ),
            connection,
        )
        entries = [self._entry(r) for r in _entries(connection)]
        return entries[:limit], len(entries) > limit or _size_limit_hit(connection)

    def _paged_search(
        self, connection: Any, search_filter: str, limit: int
    ) -> tuple[list[dict], bool]:
        entries: list[dict] = []
        cookie: Any = None
        while True:
            self._check(
                connection.search(
                    search_base=self.settings.base_dn,
                    search_filter=search_filter,
                    search_scope="SUBTREE",
                    attributes=self._return_attributes,
                    time_limit=self._time_limit(),
                    paged_size=self.settings.page_size,
                    paged_cookie=cookie,
                ),
                connection,
            )
            entries.extend(self._entry(r) for r in _entries(connection))
            cookie = _paged_cookie(connection)
            if len(entries) > limit or not cookie:
                break
        if cookie:
            # Tell the server we're done so it can drop the paging state.
            try:
                connection.search(
                    search_base=self.settings.base_dn,
                    search_filter=search_filter,
                    search_scope="SUBTREE",
                    attributes=[],
                    paged_size=0,
                    paged_cookie=cookie,
                )
            except Exception:  # pragma: no cover - best effort
                logger.debug("Abandoning the LDAP paged search failed.", exc_info=True)
        return entries[:limit], len(entries) > limit

    @staticmethod
    def _check(ok: Any, connection: Any) -> None:
        result = getattr(connection, "result", None) or {}
        code = result.get("result", _RESULT_SUCCESS if ok else None)
        if code in (_RESULT_SUCCESS, _RESULT_SIZE_LIMIT_EXCEEDED):
            return
        raise AdapterError(f"LDAP search failed: {_result_description(connection)}")

    def _entry(self, response: dict[str, Any]) -> dict[str, Any]:
        wanted = {a.lower(): a for a in self._return_attributes}
        out: dict[str, Any] = {"dn": response.get("dn", "")}
        attributes = response.get("attributes") or {}
        for key, value in attributes.items():
            # Strip options like ";binary" or ";range=0-1499" before matching.
            name = wanted.get(str(key).split(";", 1)[0].lower())
            if name is None or is_ldap_secret_attribute(name):
                continue
            items = value if isinstance(value, (list, tuple)) else [value]
            values = [_json_safe(v) for v in items]
            if values:
                out[name] = values
        return out

    def close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.unbind()
            except Exception:  # pragma: no cover - best effort
                logger.debug("Closing the LDAP connection failed.", exc_info=True)
            self._connection = None


def _entries(connection: Any) -> list[dict[str, Any]]:
    return [r for r in (connection.response or []) if r.get("type") == "searchResEntry"]


def _size_limit_hit(connection: Any) -> bool:
    result = getattr(connection, "result", None) or {}
    return result.get("result") == _RESULT_SIZE_LIMIT_EXCEEDED


def _paged_cookie(connection: Any) -> Any:
    result = getattr(connection, "result", None) or {}
    control = (result.get("controls") or {}).get(_PAGED_RESULTS_OID) or {}
    return (control.get("value") or {}).get("cookie") or None


def _result_description(connection: Any) -> str:
    result = getattr(connection, "result", None) or {}
    # The description is the result code's name (e.g. invalidCredentials). The
    # server's free-text message can carry DNs, so it's left out.
    return str(result.get("description") or "unknown error")


def _json_safe(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)

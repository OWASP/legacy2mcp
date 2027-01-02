"""Allowlist ancestry checks, data-source resolution, and closed filter schemas."""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import Any

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.notion.client import NotionClient
from legacy2mcp.adapters.notion.settings import (
    NotionAdapterSettings,
    normalize_notion_id,
)

logger = logging.getLogger("legacy2mcp.notion")

_NON_SLUG = re.compile(r"[^a-z0-9]+")
_DATE_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}"
    r"(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?$"
)
_TEXT_TYPES = frozenset({"title", "rich_text", "url", "email", "phone_number"})
_EMPTY_OPERATORS = ("is_empty", "is_not_empty")
_DEFAULT_MAX_PARENT_DEPTH = 16


def _try_normalize_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize_notion_id(value)
    except ValueError:
        return None


def _is_trashed(obj: dict[str, Any]) -> bool:
    return bool(obj.get("in_trash") or obj.get("archived"))


def _is_access_or_missing_error(exc: AdapterError) -> bool:
    msg = str(exc)
    return "(HTTP 403)" in msg or "(HTTP 404)" in msg


def extract_plain_text(value: Any) -> str:
    """Extract plain text from a Notion rich-text list or string."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                text = item.get("plain_text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts).strip()
    return ""


def slugify(text: str, fallback: str, max_length: int = 32) -> str:
    """Convert a Notion title into a lowercase underscore-delimited tool-name segment."""
    slug = _NON_SLUG.sub("_", text.lower()).strip("_")
    if len(slug) > max_length:
        slug = slug[:max_length].rstrip("_")
    return slug or fallback


# --- data-source metadata & closed filter schemas ----------------------------


@dataclass(frozen=True)
class PropertySpec:
    """Filterable property metadata extracted from a live Notion data source."""

    name: str
    prop_id: str
    prop_type: str
    options: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedDataSource:
    """One allowlisted Notion data source resolved to a query tool definition."""

    database_id: str
    data_source_id: str
    database_title: str
    data_source_title: str
    tool_name: str
    filter_property_ids: tuple[str, ...]
    properties: dict[str, PropertySpec]


def _extract_option_names(items: Any) -> tuple[str, ...]:
    if not isinstance(items, list):
        return ()
    names: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            names.append(name)
    return tuple(names)


def _extract_properties(
    raw_props: Any,
    ) -> tuple[tuple[str, ...], dict[str, PropertySpec]]:
    
    if not isinstance(raw_props, dict):
        return (), {}
    filter_ids: list[str] = []
    specs: dict[str, PropertySpec] = {}
    for prop_name, prop_def in raw_props.items():
        if not isinstance(prop_name, str) or not isinstance(prop_def, dict):
            continue
        prop_id = prop_def.get("id")
        prop_type = prop_def.get("type")
        if isinstance(prop_id, str) and prop_id:
            filter_ids.append(prop_id)
        if not isinstance(prop_id, str) or not isinstance(prop_type, str):
            continue

        if prop_type == "select":
            options = _extract_option_names(
                (prop_def.get("select") or {}).get("options")
                if isinstance(prop_def.get("select"), dict)
                else None
            )
            specs[prop_name] = PropertySpec(prop_name, prop_id, prop_type, options=options)
        elif prop_type == "multi_select":
            options = _extract_option_names(
                (prop_def.get("multi_select") or {}).get("options")
                if isinstance(prop_def.get("multi_select"), dict)
                else None
            )
            specs[prop_name] = PropertySpec(prop_name, prop_id, prop_type, options=options)
        elif prop_type == "status":
            status_def = prop_def.get("status")
            options = (
                _extract_option_names(status_def.get("options"))
                if isinstance(status_def, dict)
                else ()
            )
            groups = (
                _extract_option_names(status_def.get("groups"))
                if isinstance(status_def, dict)
                else ()
            )
            specs[prop_name] = PropertySpec(
                prop_name, prop_id, prop_type, options=options, groups=groups
            )
        elif prop_type in {"date", "number", "checkbox"} or prop_type in _TEXT_TYPES:
            specs[prop_name] = PropertySpec(prop_name, prop_id, prop_type)
    return tuple(filter_ids), specs


def _property_filter_schema(spec: PropertySpec) -> dict[str, Any]:
    """Return a closed JSON Schema for one filterable Notion property."""
    ops: dict[str, Any] = {}
    if spec.prop_type == "checkbox":
        ops["equals"] = {"type": "boolean"}
    elif spec.prop_type == "select":
        if spec.options:
            enum_vals = list(spec.options)
            ops["equals"] = {"type": "string", "enum": enum_vals}
            ops["does_not_equal"] = {"type": "string", "enum": enum_vals}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}
    elif spec.prop_type == "multi_select":
        if spec.options:
            enum_vals = list(spec.options)
            ops["contains"] = {"type": "string", "enum": enum_vals}
            ops["does_not_contain"] = {"type": "string", "enum": enum_vals}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}
    elif spec.prop_type == "status":
        if spec.options:
            enum_vals = list(spec.options)
            ops["equals"] = {"type": "string", "enum": enum_vals}
            ops["does_not_equal"] = {"type": "string", "enum": enum_vals}
        if spec.groups:
            group_vals = list(spec.groups)
            ops["group_equals"] = {"type": "string", "enum": group_vals}
            ops["group_does_not_equal"] = {"type": "string", "enum": group_vals}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}
    elif spec.prop_type == "number":
        for op in (
            "equals",
            "does_not_equal",
            "greater_than",
            "less_than",
            "greater_than_or_equal_to",
            "less_than_or_equal_to",
        ):
            ops[op] = {"type": "number"}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}
    elif spec.prop_type == "date":
        for op in ("equals", "before", "after", "on_or_before", "on_or_after"):
            ops[op] = {"type": "string", "pattern": _DATE_PATTERN}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}
    elif spec.prop_type in _TEXT_TYPES:
        for op in (
            "equals",
            "does_not_equal",
            "contains",
            "does_not_contain",
            "starts_with",
            "ends_with",
        ):
            ops[op] = {"type": "string", "maxLength": 500}
        for op in _EMPTY_OPERATORS:
            ops[op] = {"type": "boolean", "const": True}

    return {
        "type": "object",
        "properties": ops,
        "minProperties": 1,
        "maxProperties": 1,
        "additionalProperties": False,
    }


def build_query_input_schema(
    data_source: ResolvedDataSource,
    max_results: int,
    ) -> dict[str, Any]:

    """Build the closed MCP tool input schema for querying one Notion data source."""
    properties: dict[str, Any] = {
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": max_results,
            "description": f"Maximum rows to return (default and most: {max_results}).",
        }
    }
    if data_source.properties:
        properties["filters"] = {
            "type": "object",
            "description": (
                "Optional typed property filters combined with AND. "
                "Each property accepts exactly one operator."
            ),
            "properties": {
                prop_name: _property_filter_schema(spec)
                for prop_name, spec in data_source.properties.items()
            },
            "additionalProperties": False,
        }
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }


def _allowed_operators(spec: PropertySpec) -> frozenset[str]:
    schema = _property_filter_schema(spec)
    return frozenset(schema["properties"])


def compile_notion_filter(
    data_source: ResolvedDataSource,
    filters: dict[str, Any] | None,
    ) -> dict[str, Any] | None:

    """Compile validated MCP `filters` into a Notion data-source query filter object."""
    if not filters:
        return None
    if not isinstance(filters, dict):
        raise AdapterError("Query 'filters' must be an object.")

    clauses: list[dict[str, Any]] = []
    for prop_name, condition in filters.items():
        spec = data_source.properties.get(prop_name)
        if spec is None:
            raise AdapterError(f"Unsupported filter property '{prop_name}'.")
        if not isinstance(condition, dict) or len(condition) != 1:
            raise AdapterError(
                f"Filter for property '{prop_name}' must specify exactly one operator."
            )
        op, value = next(iter(condition.items()))
        if op not in _allowed_operators(spec):
            raise AdapterError(
                f"Unsupported filter operator '{op}' for property '{prop_name}'."
            )
        if op in _EMPTY_OPERATORS:
            if value is not True:
                raise AdapterError(f"Operator '{op}' on '{prop_name}' requires true.")
            clauses.append({"property": spec.name, spec.prop_type: {op: True}})
            continue
        if op in {"equals", "does_not_equal"} and spec.prop_type in {"select", "status"}:
            if value not in spec.options:
                raise AdapterError(f"Invalid option for property '{prop_name}'.")
        elif op in {"contains", "does_not_contain"} and spec.prop_type == "multi_select":
            if value not in spec.options:
                raise AdapterError(f"Invalid option for property '{prop_name}'.")
        elif op in {"group_equals", "group_does_not_equal"} and spec.prop_type == "status":
            if value not in spec.groups:
                raise AdapterError(f"Invalid status group for property '{prop_name}'.")
        clauses.append({"property": spec.name, spec.prop_type: {op: value}})

    if len(clauses) == 1:
        return clauses[0]
    return {"and": clauses}


def _unique_tool_name(base: str, ds_id: str, used: set[str]) -> str:
    candidate = base
    if candidate in used:
        short = ds_id.replace("-", "")[:6]
        candidate = f"{base.removesuffix('_query')}_{short}_query"
    counter = 2
    while candidate in used:
        candidate = f"{base.removesuffix('_query')}_{counter}_query"
        counter += 1
    used.add(candidate)
    return candidate


def resolve_data_sources(
    adapter_id: str,
    client: NotionClient,
    settings: NotionAdapterSettings,
    ) -> list[ResolvedDataSource]:

    """Resolve every configured database ID to its live, non-trashed data sources."""
    resolved: list[ResolvedDataSource] = []
    used_names: set[str] = set()

    for db_id in settings.databases:
        db = client.get_database(db_id)
        if _is_trashed(db):
            logger.warning("Skipping trashed Notion database '%s'.", db_id)
            continue

        raw_sources = db.get("data_sources")
        if not isinstance(raw_sources, list):
            raise AdapterError(
                f"Notion database '{db_id}' did not include a 'data_sources' list. "
                f"Verify notion_version ('{settings.notion_version}') supports data sources."
            )

        db_title = extract_plain_text(db.get("title")) or f"db_{db_id.replace('-', '')[:6]}"
        db_slug = slugify(db_title, f"db_{db_id.replace('-', '')[:6]}")

        active_sources: list[tuple[str, dict[str, Any], str]] = []
        for entry in raw_sources:
            if not isinstance(entry, dict):
                continue
            ds_id = _try_normalize_id(entry.get("id"))
            if ds_id is None:
                continue
            ds_schema = client.get_data_source(ds_id)
            if _is_trashed(ds_schema):
                logger.warning("Skipping trashed Notion data source '%s'.", ds_id)
                continue
            ds_title = (
                extract_plain_text(ds_schema.get("name"))
                or extract_plain_text(ds_schema.get("title"))
                or extract_plain_text(entry.get("name"))
                or f"ds_{ds_id.replace('-', '')[:6]}"
            )
            active_sources.append((ds_id, ds_schema, ds_title))

        multi = len(active_sources) > 1
        for ds_id, ds_schema, ds_title in active_sources:
            if multi:
                ds_slug = slugify(ds_title, f"ds_{ds_id.replace('-', '')[:6]}")
                base_name = f"{adapter_id}_{db_slug}_{ds_slug}_query"
            else:
                base_name = f"{adapter_id}_{db_slug}_query"
            tool_name = _unique_tool_name(base_name, ds_id, used_names)
            filter_ids, props = _extract_properties(ds_schema.get("properties"))
            resolved.append(
                ResolvedDataSource(
                    database_id=db_id,
                    data_source_id=ds_id,
                    database_title=db_title,
                    data_source_title=ds_title,
                    tool_name=tool_name,
                    filter_property_ids=filter_ids,
                    properties=props,
                )
            )

    return resolved


# --- parent-chain allowlist checker ------------------------------------------


class ParentAllowlist:
    """Checks whether a Notion object descends from an allowlisted root."""

    def __init__(
        self,
        client: NotionClient,
        *,
        allowed_pages: frozenset[str],
        allowed_databases: frozenset[str],
        allowed_data_sources: frozenset[str],
        max_depth: int = _DEFAULT_MAX_PARENT_DEPTH,
    ):
        self._client = client
        self._allowed_pages = allowed_pages
        self._allowed_databases = allowed_databases
        self._allowed_data_sources = allowed_data_sources
        self._max_depth = max_depth
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], bool] = {}

    def _is_direct_root(self, obj_type: str, obj_id: str) -> bool:
        if obj_type == "page":
            return obj_id in self._allowed_pages
        if obj_type == "database":
            return obj_id in self._allowed_databases
        if obj_type == "data_source":
            return obj_id in self._allowed_data_sources
        return False

    def _get_cached(self, key: tuple[str, str]) -> bool | None:
        with self._lock:
            return self._cache.get(key)

    def _set_cached(self, key: tuple[str, str], value: bool) -> None:
        with self._lock:
            self._cache[key] = value

    def _fetch_ancestor(self, obj_type: str, obj_id: str) -> dict[str, Any] | None:
        try:
            if obj_type == "page":
                return self._client.get_page(obj_id)
            if obj_type == "data_source":
                return self._client.get_data_source(obj_id)
            if obj_type == "database":
                return self._client.get_database(obj_id)
            if obj_type == "block":
                return self._client.get_block(obj_id)
        except AdapterError as exc:
            if _is_access_or_missing_error(exc):
                return None
            raise
        return None

    def _resolve_ancestor(
        self,
        obj_type: str,
        obj_id: str,
        visited: set[tuple[str, str]],
        depth: int,
    ) -> tuple[bool, bool]:
        if self._is_direct_root(obj_type, obj_id):
            return True, True

        key = (obj_type, obj_id)
        cached = self._get_cached(key)
        if cached is not None:
            return cached, True

        if key in visited or depth >= self._max_depth:
            return False, False

        visited.add(key)
        try:
            obj = self._fetch_ancestor(obj_type, obj_id)
            if obj is None or _is_trashed(obj):
                self._set_cached(key, False)
                return False, True
            allowed, cacheable = self._is_parent_allowed(
                obj.get("parent"), visited, depth + 1
            )
            if cacheable:
                self._set_cached(key, allowed)
            return allowed, cacheable
        finally:
            visited.discard(key)

    def _is_parent_allowed(
        self,
        parent: Any,
        visited: set[tuple[str, str]],
        depth: int,
    ) -> tuple[bool, bool]:
        if not isinstance(parent, dict):
            return False, True
        ptype = parent.get("type")
        if ptype == "page_id":
            pid = _try_normalize_id(parent.get("page_id"))
            if pid is None:
                return False, True
            return self._resolve_ancestor("page", pid, visited, depth)
        if ptype == "data_source_id":
            ds_id = _try_normalize_id(parent.get("data_source_id"))
            if ds_id is None:
                return False, True
            return self._resolve_ancestor("data_source", ds_id, visited, depth)
        if ptype == "database_id":
            db_id = _try_normalize_id(parent.get("database_id"))
            if db_id is None:
                return False, True
            return self._resolve_ancestor("database", db_id, visited, depth)
        if ptype == "block_id":
            bid = _try_normalize_id(parent.get("block_id"))
            if bid is None:
                return False, True
            return self._resolve_ancestor("block", bid, visited, depth)
        return False, True

    def is_allowed(self, item: dict[str, Any]) -> bool:
        """Return True iff `item` is not trashed and is/descends from an allowlisted root."""
        if not isinstance(item, dict) or _is_trashed(item):
            return False
        obj_type = item.get("object")
        obj_id = _try_normalize_id(item.get("id"))
        if not isinstance(obj_type, str) or obj_id is None:
            return False
        if self._is_direct_root(obj_type, obj_id):
            return True
        key = (obj_type, obj_id)
        cached = self._get_cached(key)
        if cached is not None:
            return cached
        allowed, cacheable = self._is_parent_allowed(item.get("parent"), {key}, 0)
        if cacheable:
            self._set_cached(key, allowed)
        return allowed

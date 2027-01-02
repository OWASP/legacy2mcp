"""Read-only Notion adapter.

Exposes explicitly allowlisted Notion pages and databases through three read-only
tool shapes:
  * `<id>_search` -- workspace search filtered in code against allowlisted roots.
  * `<id>_read_page` -- Markdown export of an allowlisted (or descendant) page.
  * `<id>_<db_slug>[_<ds_slug>]_query` -- typed, closed-schema query per active
    data source.

Safety model:
  * Read-only: no write tools exist, so `allow_write_operations: true`
    adds nothing.
  * Two-layer allowlisting: Notion UI sharing plus parent-chain ancestry checks
    in code (search has no root filter). Trashed/archived objects are skipped.
  * Bounded: `max_results` caps returned items on search/query with cursor
    pagination and ID deduplication; `max_chars` caps Markdown and long string
    property values, setting `truncated: true` when output is cut or incomplete.
  * Audit hygiene: `audit_log_arguments` redacts free-text search queries and
    filter values in the server audit log.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.notion.client import NotionClient
from legacy2mcp.adapters.notion.schema import (
    ParentAllowlist,
    ResolvedDataSource,
    build_query_input_schema,
    compile_notion_filter,
    extract_plain_text,
    resolve_data_sources,
)
from legacy2mcp.adapters.notion.settings import (
    NotionAdapterSettings,
    normalize_notion_id,
)

logger = logging.getLogger("legacy2mcp.notion")

NOTION_PAGE_SIZE = 100
_MAX_SEARCH_PAGES = 10
_MAX_UNKNOWN_BLOCK_IDS = 50
_NOTION_ID_PATTERN = (
    r"^(?:[0-9a-fA-F]{32}|"
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)


def _try_normalize_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return normalize_notion_id(value)
    except ValueError:
        return None


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def _extract_page_title(props: Any) -> str:
    if not isinstance(props, dict):
        return ""
    for prop in props.values():
        if not isinstance(prop, dict) or prop.get("type") != "title":
            continue
        title = extract_plain_text(prop.get("title"))
        if title:
            return title
    return ""


def _extract_item_title(item: dict[str, Any]) -> str:
    if item.get("object") == "page":
        page_title = _extract_page_title(item.get("properties"))
        if page_title:
            return page_title
    return extract_plain_text(item.get("name")) or extract_plain_text(item.get("title"))


def _simplify_scalar_or_text(value: Any, max_chars: int) -> tuple[Any, bool]:
    if isinstance(value, str):
        return _truncate_text(value, max_chars)
    return value, False


def _simplify_date(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("start", "end", "time_zone"):
        if value.get(key) is not None:
            out[key] = value[key]
    return out or None


def _simplify_property(prop: Any, max_chars: int) -> tuple[Any, bool]:
    """Convert one Notion property object into compact JSON-serializable data."""
    if not isinstance(prop, dict):
        return None, False
    prop_type = prop.get("type")
    if not isinstance(prop_type, str):
        return None, False
    raw = prop.get(prop_type)

    if prop_type in {"title", "rich_text"}:
        return _truncate_text(extract_plain_text(raw), max_chars)
    if prop_type in {"number", "checkbox", "created_time", "last_edited_time"}:
        return raw, False
    if prop_type in {"url", "email", "phone_number"}:
        return _simplify_scalar_or_text(raw, max_chars)
    if prop_type in {"select", "status"}:
        return (raw.get("name") if isinstance(raw, dict) else None), False
    if prop_type == "multi_select":
        if not isinstance(raw, list):
            return [], False
        return [
            item.get("name")
            for item in raw
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ], False
    if prop_type == "date":
        return _simplify_date(raw), False
    if prop_type == "people":
        if not isinstance(raw, list):
            return [], False
        return [
            person.get("name") or person.get("id")
            for person in raw
            if isinstance(person, dict) and (person.get("name") or person.get("id"))
        ], False
    if prop_type == "relation":
        if not isinstance(raw, list):
            return [], False
        return [
            rel.get("id")
            for rel in raw
            if isinstance(rel, dict) and isinstance(rel.get("id"), str)
        ], False
    if prop_type in {"created_by", "last_edited_by"}:
        if not isinstance(raw, dict):
            return None, False
        return raw.get("name") or raw.get("id"), False
    if prop_type == "unique_id":
        if not isinstance(raw, dict):
            return None, False
        number = raw.get("number")
        prefix = raw.get("prefix")
        if prefix and number is not None:
            return f"{prefix}-{number}", False
        return number, False
    if prop_type == "files":
        if not isinstance(raw, list):
            return [], False
        return [
            entry.get("name")
            for entry in raw
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        ], False
    if prop_type == "formula" and isinstance(raw, dict):
        ftype = raw.get("type")
        if ftype == "string":
            return _simplify_scalar_or_text(raw.get("string"), max_chars)
        if ftype == "date":
            return _simplify_date(raw.get("date")), False
        if ftype in {"number", "boolean"}:
            return raw.get(ftype), False
        return None, False
    if prop_type == "rollup" and isinstance(raw, dict):
        rtype = raw.get("type")
        if rtype == "number":
            return raw.get("number"), False
        if rtype == "date":
            return _simplify_date(raw.get("date")), False
        if rtype == "array" and isinstance(raw.get("array"), list):
            items: list[Any] = []
            truncated = False
            for entry in raw["array"]:
                val, cut = _simplify_property(entry, max_chars)
                items.append(val)
                truncated = truncated or cut
            return items, truncated
        return None, False
    return None, False


class NotionAdapter(BaseAdapter):
    """Read-only access to explicitly allowlisted Notion pages and databases."""

    adapter_type = "notion"

    def __init__(self, adapter_id: str, settings: NotionAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._client = NotionClient(settings)
        self._lock = threading.Lock()
        self._allowlist: ParentAllowlist | None = None
        self._data_sources: dict[str, ResolvedDataSource] = {}
        self._tools: dict[str, str] = {}

    # --- discovery -----------------------------------------------------------

    def discover_tools(self) -> list[ToolDefinition]:
        data_sources = (
            resolve_data_sources(self.adapter_id, self._client, self.settings)
            if self.settings.databases
            else []
        )
        allowlist = ParentAllowlist(
            self._client,
            allowed_pages=frozenset(self.settings.pages),
            allowed_databases=frozenset(self.settings.databases),
            allowed_data_sources=frozenset(ds.data_source_id for ds in data_sources),
        )

        search_tool_name = f"{self.adapter_id}_search"
        read_tool_name = f"{self.adapter_id}_read_page"
        tools_map: dict[str, str] = {
            search_tool_name: "search",
            read_tool_name: "read_page",
        }
        ds_map: dict[str, ResolvedDataSource] = {}

        definitions: list[ToolDefinition] = [
            ToolDefinition(
                name=search_tool_name,
                description=(
                    "Search allowlisted Notion pages and data sources by title "
                    "(read-only; results outside the configured allowlist are excluded)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "Text to match against Notion titles.",
                        },
                        "object_type": {
                            "type": "string",
                            "enum": ["page", "data_source"],
                            "description": "Optional filter to restrict hits to one object type.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": self.settings.max_results,
                            "description": (
                                f"Maximum results to return "
                                f"(default and most: {self.settings.max_results})."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "audit_log_arguments": ["object_type", "limit"],
                },
            ),
            ToolDefinition(
                name=read_tool_name,
                description=(
                    "Read an allowlisted Notion page (or a descendant page inside an "
                    "allowlisted root) as Markdown, capped at max_chars."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "page_id": {
                            "type": "string",
                            "pattern": _NOTION_ID_PATTERN,
                            "description": "Notion page UUID (with or without hyphens).",
                        },
                    },
                    "required": ["page_id"],
                    "additionalProperties": False,
                },
                metadata={
                    "adapter_type": self.adapter_type,
                    "side_effect": "read",
                    "confidence": "high",
                    "audit_log_arguments": ["page_id"],
                },
            ),
        ]

        for ds in data_sources:
            tools_map[ds.tool_name] = "query"
            ds_map[ds.tool_name] = ds
            definitions.append(
                ToolDefinition(
                    name=ds.tool_name,
                    description=(
                        f"Query rows from Notion database '{ds.database_title}' "
                        f"(data source '{ds.data_source_title}', read-only) with "
                        "typed property filters."
                    ),
                    input_schema=build_query_input_schema(ds, self.settings.max_results),
                    metadata={
                        "adapter_type": self.adapter_type,
                        "side_effect": "read",
                        "confidence": "high",
                        "audit_log_arguments": ["limit"],
                        "database_id": ds.database_id,
                        "data_source_id": ds.data_source_id,
                    },
                )
            )

        with self._lock:
            self._allowlist = allowlist
            self._data_sources = ds_map
            self._tools = tools_map

        return definitions

    # --- helpers -------------------------------------------------------------

    def _clamp_limit(self, arguments: dict[str, Any]) -> int:
        raw = arguments.get("limit", self.settings.max_results)
        return min(max(1, int(raw)), self.settings.max_results)

    def _shape_search_item(self, item: dict[str, Any], norm_id: str) -> tuple[dict[str, Any], bool]:
        title, cut = _truncate_text(_extract_item_title(item), self.settings.max_chars)
        return {
            "id": norm_id,
            "object": item.get("object"),
            "title": title,
            "url": item.get("url"),
            "last_edited_time": item.get("last_edited_time"),
        }, cut

    def _shape_row(self, item: dict[str, Any], norm_id: str) -> tuple[dict[str, Any], bool]:
        raw_props = item.get("properties")
        properties: dict[str, Any] = {}
        truncated = False
        if isinstance(raw_props, dict):
            for prop_name, prop_value in raw_props.items():
                if not isinstance(prop_name, str):
                    continue
                val, cut = _simplify_property(prop_value, self.settings.max_chars)
                properties[prop_name] = val
                truncated = truncated or cut
        return {
            "id": norm_id,
            "url": item.get("url"),
            "last_edited_time": item.get("last_edited_time"),
            "properties": properties,
        }, truncated

    # --- operations ----------------------------------------------------------

    def _search(self, arguments: dict[str, Any], allowlist: ParentAllowlist) -> dict[str, Any]:
        limit = self._clamp_limit(arguments)
        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        truncated = False
        hit_page_cap = False
        any_title_cut = False

        for page_num in range(_MAX_SEARCH_PAGES):
            payload: dict[str, Any] = {"page_size": min(NOTION_PAGE_SIZE, max(limit, 20))}
            if arguments.get("query"):
                payload["query"] = arguments["query"]
            if arguments.get("object_type"):
                payload["filter"] = {"property": "object", "value": arguments["object_type"]}
            if cursor is not None:
                payload["start_cursor"] = cursor

            data = self._client.search(payload)
            batch = data.get("results")
            if not isinstance(batch, list):
                raise AdapterError("The Notion API answered search with an unexpected shape.")

            for item in batch:
                if not isinstance(item, dict):
                    continue
                norm_id = _try_normalize_id(item.get("id"))
                if norm_id is None or norm_id in seen_ids:
                    continue
                if not allowlist.is_allowed(item):
                    continue
                seen_ids.add(norm_id)
                shaped, cut = self._shape_search_item(item, norm_id)
                any_title_cut = any_title_cut or cut
                results.append(shaped)
                if len(results) >= limit:
                    # Mark truncated if more items remain in this batch or later pages.
                    has_more = bool(data.get("has_more") and data.get("next_cursor"))
                    if has_more or item is not batch[-1]:
                        truncated = True
                    break

            if len(results) >= limit:
                break

            has_more = bool(data.get("has_more"))
            next_cursor = data.get("next_cursor")
            if not has_more or not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen_cursors:
                logger.warning(
                    "Stopping Notion search pagination after repeated cursor on adapter '%s'.",
                    self.adapter_id,
                )
                truncated = True
                break
            if page_num + 1 >= _MAX_SEARCH_PAGES:
                hit_page_cap = True
                truncated = True
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        output: dict[str, Any] = {
            "results": results,
            "count": len(results),
            "truncated": truncated or any_title_cut,
        }
        if hit_page_cap:
            output["note"] = (
                "Search stopped after scanning the maximum number of API pages; "
                "narrow the query or specify object_type for more matches."
            )
        elif output["truncated"]:
            output["note"] = (
                "Results were truncated to max_results or max_chars. "
                "Narrow the query to see fewer matches."
            )
        return output

    def _read_page(self, arguments: dict[str, Any], allowlist: ParentAllowlist) -> dict[str, Any]:
        try:
            page_id = normalize_notion_id(arguments["page_id"])
        except (KeyError, ValueError):
            raise AdapterError("Invalid Notion page ID.") from None

        page = self._client.get_page(page_id)
        if not allowlist.is_allowed(page):
            raise AdapterError(
                "Page not found or not within the allowlisted Notion pages and databases."
            )

        md_response = self._client.get_page_markdown(page_id)
        raw_markdown = md_response.get("markdown")
        if not isinstance(raw_markdown, str):
            raise AdapterError("The Notion API answered with unexpected page markdown content.")

        markdown, char_truncated = _truncate_text(raw_markdown, self.settings.max_chars)
        remote_truncated = bool(md_response.get("truncated"))
        raw_unknown = md_response.get("unknown_block_ids")
        unknown_blocks = (
            [str(bid) for bid in raw_unknown[:_MAX_UNKNOWN_BLOCK_IDS]]
            if isinstance(raw_unknown, list)
            else []
        )
        unknown_count = len(raw_unknown) if isinstance(raw_unknown, list) else 0

        title, title_cut = _truncate_text(_extract_item_title(page), self.settings.max_chars)
        truncated = char_truncated or remote_truncated or title_cut or unknown_count > 0

        output: dict[str, Any] = {
            "id": page_id,
            "title": title,
            "url": page.get("url"),
            "last_edited_time": page.get("last_edited_time"),
            "markdown": markdown,
            "truncated": truncated,
        }
        if unknown_count > 0:
            output["unknown_block_ids"] = unknown_blocks
            output["unknown_block_count"] = unknown_count
        if truncated:
            reasons: list[str] = []
            if char_truncated or title_cut:
                reasons.append(f"max_chars ({self.settings.max_chars})")
            if remote_truncated:
                reasons.append("Notion reported truncated content")
            if unknown_count > 0:
                reasons.append(f"{unknown_count} unsupported/unknown block(s)")
            output["note"] = "Page content is incomplete: " + "; ".join(reasons) + "."
        return output

    def _query_data_source(
        self,
        data_source: ResolvedDataSource,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        limit = self._clamp_limit(arguments)
        compiled_filter = compile_notion_filter(data_source, arguments.get("filters"))

        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        truncated = False
        any_cell_cut = False

        while len(rows) < limit:
            remaining = limit - len(rows)
            payload: dict[str, Any] = {"page_size": min(NOTION_PAGE_SIZE, remaining)}
            if compiled_filter is not None:
                payload["filter"] = compiled_filter
            if cursor is not None:
                payload["start_cursor"] = cursor

            data = self._client.query_data_source(
                data_source.data_source_id,
                payload,
                filter_properties=data_source.filter_property_ids or None,
            )
            batch = data.get("results")
            if not isinstance(batch, list):
                raise AdapterError(
                    "The Notion API answered data-source query with an unexpected shape."
                )

            has_more = bool(data.get("has_more"))
            next_cursor = data.get("next_cursor")

            for item in batch:
                if not isinstance(item, dict) or item.get("in_trash") or item.get("archived"):
                    continue
                norm_id = _try_normalize_id(item.get("id"))
                if norm_id is None or norm_id in seen_ids:
                    continue
                seen_ids.add(norm_id)
                shaped, cut = self._shape_row(item, norm_id)
                any_cell_cut = any_cell_cut or cut
                rows.append(shaped)
                if len(rows) >= limit:
                    if (has_more and isinstance(next_cursor, str) and next_cursor) or (
                        item is not batch[-1]
                    ):
                        truncated = True
                    break

            if len(rows) >= limit:
                break
            if not has_more or not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen_cursors:
                logger.warning(
                    "Stopping Notion query pagination after repeated cursor on adapter '%s'.",
                    self.adapter_id,
                )
                truncated = True
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        output: dict[str, Any] = {
            "database_id": data_source.database_id,
            "data_source_id": data_source.data_source_id,
            "results": rows,
            "count": len(rows),
            "truncated": truncated or any_cell_cut,
        }
        if output["truncated"]:
            output["note"] = (
                "Results were truncated to max_results or max_chars. "
                "Add filters or narrow the query to retrieve remaining rows."
            )
        return output

    # --- dispatch ------------------------------------------------------------

    def _run(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        with self._lock:
            operation = self._tools.get(tool_name)
            allowlist = self._allowlist
            data_source = self._data_sources.get(tool_name)

        if operation is None or allowlist is None:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")
        if operation == "search":
            return self._search(arguments, allowlist)
        if operation == "read_page":
            return self._read_page(arguments, allowlist)
        if operation == "query" and data_source is not None:
            return self._query_data_source(data_source, arguments)
        raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        with self._lock:
            initialized = bool(self._tools)
        if not initialized:
            await asyncio.to_thread(self.discover_tools)
        return await asyncio.to_thread(self._run, tool_name, arguments)

    def close(self) -> None:
        self._client.close()

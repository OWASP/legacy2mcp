"""Offline tests for the read-only Notion adapter using an in-process Flask server."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import mcp.types as types
import pytest
from flask import Flask, Response, request
from pydantic import ValidationError
from werkzeug.serving import make_server

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.notion.adapter import NotionAdapter
from legacy2mcp.adapters.notion.client import NotionClient, _parse_retry_after
from legacy2mcp.adapters.notion.schema import (
    ParentAllowlist,
    PropertySpec,
    ResolvedDataSource,
    compile_notion_filter,
)
from legacy2mcp.adapters.notion.settings import (
    DEFAULT_NOTION_VERSION,
    NotionAdapterSettings,
    normalize_notion_id,
)
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

TOKEN_ENV = "NOTION_TEST_TOKEN"
TOKEN_VALUE = "ntn_synthetic_test_token_do_not_leak"

ROOT_PAGE_ID = "10000000-0000-0000-0000-000000000001"
CHILD_PAGE_ID = "10000000-0000-0000-0000-000000000002"
GRANDCHILD_PAGE_ID = "10000000-0000-0000-0000-000000000003"
BLOCK_ID = "10000000-0000-0000-0000-0000000000b1"
OUTSIDE_PAGE_ID = "90000000-0000-0000-0000-000000000001"
INACCESSIBLE_PARENT_ID = "90000000-0000-0000-0000-000000000002"
TRASHED_PAGE_ID = "10000000-0000-0000-0000-0000000000ff"
CYCLE_A_ID = "80000000-0000-0000-0000-000000000001"
CYCLE_B_ID = "80000000-0000-0000-0000-000000000002"

DB_SINGLE_ID = "20000000-0000-0000-0000-000000000001"
DS_SINGLE_ID = "30000000-0000-0000-0000-000000000001"
DB_MULTI_ID = "20000000-0000-0000-0000-000000000002"
DS_MULTI_A_ID = "30000000-0000-0000-0000-00000000000a"
DS_MULTI_B_ID = "30000000-0000-0000-0000-00000000000b"
DB_TRASHED_ID = "20000000-0000-0000-0000-0000000000ff"
DS_TRASHED_ID = "30000000-0000-0000-0000-0000000000ff"
DS_CHILD_PAGE_ID = "10000000-0000-0000-0000-0000000000d1"

ROW_1_ID = "40000000-0000-0000-0000-000000000001"
ROW_2_ID = "40000000-0000-0000-0000-000000000002"
ROW_3_ID = "40000000-0000-0000-0000-000000000003"
ROW_TRASHED_ID = "40000000-0000-0000-0000-0000000000ff"


def _title_prop(text: str) -> dict[str, Any]:
    return {"id": "title", "type": "title", "title": [{"plain_text": text}]}


def _json_response(
    payload: Any,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    return Response(
        json.dumps(payload),
        status=status,
        mimetype="application/json",
        headers=headers,
    )


class FakeNotionServer:
    """In-process Flask stand-in for https://api.notion.com using synthetic data."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.redirect_hits = 0
        self.scripted: dict[tuple[str, str], list[tuple[int, Any, dict[str, str]]]] = {}

        self.databases: dict[str, dict[str, Any]] = {}
        self.data_sources: dict[str, dict[str, Any]] = {}
        self.pages: dict[str, dict[str, Any]] = {}
        self.markdown: dict[str, dict[str, Any]] = {}
        self.blocks: dict[str, dict[str, Any]] = {}
        self.search_responses: list[dict[str, Any]] = []
        self.query_responses: dict[str, list[dict[str, Any]]] = {}

        app = Flask(__name__)

        @app.route("/v1/search", methods=["POST"])
        def search() -> Response:
            self._record()
            queued = self._pop_scripted("POST", "/v1/search")
            if queued is not None:
                return queued
            with self._lock:
                body = (
                    self.search_responses.pop(0)
                    if self.search_responses
                    else {"results": [], "has_more": False, "next_cursor": None}
                )
            return _json_response(body)

        @app.route("/v1/databases/<db_id>", methods=["GET"])
        def get_database(db_id: str) -> Response:
            path = f"/v1/databases/{db_id}"
            self._record()
            queued = self._pop_scripted("GET", path)
            if queued is not None:
                return queued
            obj = self.databases.get(db_id)
            if obj is None:
                return _json_response({"message": "secret-db-miss"}, status=404)
            return _json_response(obj)

        @app.route("/v1/data_sources/<ds_id>", methods=["GET"])
        def get_data_source(ds_id: str) -> Response:
            path = f"/v1/data_sources/{ds_id}"
            self._record()
            queued = self._pop_scripted("GET", path)
            if queued is not None:
                return queued
            obj = self.data_sources.get(ds_id)
            if obj is None:
                return _json_response({"message": "secret-ds-miss"}, status=404)
            return _json_response(obj)

        @app.route("/v1/data_sources/<ds_id>/query", methods=["POST"])
        def query_data_source(ds_id: str) -> Response:
            path = f"/v1/data_sources/{ds_id}/query"
            self._record()
            queued = self._pop_scripted("POST", path)
            if queued is not None:
                return queued
            with self._lock:
                pages = self.query_responses.get(ds_id, [])
                body = (
                    pages.pop(0)
                    if pages
                    else {"results": [], "has_more": False, "next_cursor": None}
                )
            return _json_response(body)

        @app.route("/v1/pages/<page_id>", methods=["GET"])
        def get_page(page_id: str) -> Response:
            path = f"/v1/pages/{page_id}"
            self._record()
            queued = self._pop_scripted("GET", path)
            if queued is not None:
                return queued
            obj = self.pages.get(page_id)
            if obj is None:
                return _json_response({"message": "secret-page-miss"}, status=404)
            return _json_response(obj)

        @app.route("/v1/pages/<page_id>/markdown", methods=["GET"])
        def get_page_markdown(page_id: str) -> Response:
            path = f"/v1/pages/{page_id}/markdown"
            self._record()
            queued = self._pop_scripted("GET", path)
            if queued is not None:
                return queued
            obj = self.markdown.get(page_id)
            if obj is None:
                return _json_response({"message": "secret-md-miss"}, status=404)
            return _json_response(obj)

        @app.route("/v1/blocks/<block_id>", methods=["GET"])
        def get_block(block_id: str) -> Response:
            path = f"/v1/blocks/{block_id}"
            self._record()
            queued = self._pop_scripted("GET", path)
            if queued is not None:
                return queued
            obj = self.blocks.get(block_id)
            if obj is None:
                return _json_response({"message": "secret-block-miss"}, status=404)
            return _json_response(obj)

        @app.route("/redirect-target", methods=["GET", "POST"])
        def redirect_target() -> Response:
            with self._lock:
                self.redirect_hits += 1
            return _json_response({"unexpected": True})

        self._server = make_server("127.0.0.1", 0, app, threaded=True)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _record(self) -> None:
        entry = {
            "method": request.method,
            "path": request.path,
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "filter_properties": request.args.getlist("filter_properties"),
            "json": request.get_json(silent=True),
        }
        with self._lock:
            self.requests.append(entry)

    def _pop_scripted(self, method: str, path: str) -> Response | None:
        with self._lock:
            queue = self.scripted.get((method, path))
            if not queue:
                return None
            status, payload, headers = queue.pop(0)
        if isinstance(payload, str):
            return Response(payload, status=status, mimetype="application/json", headers=headers)
        return _json_response(payload, status=status, headers=headers)

    def queue_response(
        self,
        method: str,
        path: str,
        status: int,
        payload: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            self.scripted.setdefault((method, path), []).append((status, payload, headers or {}))

    def count_requests(self, method: str, path: str) -> int:
        with self._lock:
            return sum(1 for r in self.requests if r["method"] == method and r["path"] == path)

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)
        self._server.server_close()


def _seed_defaults(server: FakeNotionServer) -> None:
    server.databases[DB_SINGLE_ID] = {
        "object": "database",
        "id": DB_SINGLE_ID,
        "title": [{"plain_text": "Sample Tasks"}],
        "data_sources": [{"id": DS_SINGLE_ID, "name": "Primary"}],
    }
    server.data_sources[DS_SINGLE_ID] = {
        "object": "data_source",
        "id": DS_SINGLE_ID,
        "name": "Primary",
        "parent": {"type": "database_id", "database_id": DB_SINGLE_ID},
        "properties": {
            "Name": {"id": "title", "type": "title"},
            "Status": {
                "id": "st1",
                "type": "status",
                "status": {
                    "options": [{"name": "Todo"}, {"name": "In Progress"}, {"name": "Done"}],
                    "groups": [{"name": "To-do"}, {"name": "Complete"}],
                },
            },
            "Priority": {
                "id": "pr1",
                "type": "select",
                "select": {"options": [{"name": "Low"}, {"name": "High"}]},
            },
            "Tags": {
                "id": "tg1",
                "type": "multi_select",
                "multi_select": {"options": [{"name": "backend"}, {"name": "docs"}]},
            },
            "Done": {"id": "dn1", "type": "checkbox"},
            "Points": {"id": "pt1", "type": "number"},
            "Due": {"id": "du1", "type": "date"},
            "Notes": {"id": "nt1", "type": "rich_text"},
        },
    }
    server.pages[ROOT_PAGE_ID] = {
        "object": "page",
        "id": ROOT_PAGE_ID,
        "url": "https://www.notion.so/root",
        "last_edited_time": "2026-12-01T10:00:00.000Z",
        "parent": {"type": "workspace", "workspace": True},
        "properties": {"Title": _title_prop("Root Handbook")},
    }
    server.pages[CHILD_PAGE_ID] = {
        "object": "page",
        "id": CHILD_PAGE_ID,
        "url": "https://www.notion.so/child",
        "last_edited_time": "2026-12-01T11:00:00.000Z",
        "parent": {"type": "page_id", "page_id": ROOT_PAGE_ID},
        "properties": {"Title": _title_prop("Runbook")},
    }
    server.blocks[BLOCK_ID] = {
        "object": "block",
        "id": BLOCK_ID,
        "parent": {"type": "page_id", "page_id": CHILD_PAGE_ID},
    }
    server.pages[GRANDCHILD_PAGE_ID] = {
        "object": "page",
        "id": GRANDCHILD_PAGE_ID,
        "url": "https://www.notion.so/grandchild",
        "parent": {"type": "block_id", "block_id": BLOCK_ID},
        "properties": {"Title": _title_prop("Deep Note")},
    }
    server.pages[DS_CHILD_PAGE_ID] = {
        "object": "page",
        "id": DS_CHILD_PAGE_ID,
        "url": "https://www.notion.so/ds-child",
        "parent": {"type": "data_source_id", "data_source_id": DS_SINGLE_ID},
        "properties": {"Title": _title_prop("Task Row Page")},
    }
    server.pages[OUTSIDE_PAGE_ID] = {
        "object": "page",
        "id": OUTSIDE_PAGE_ID,
        "url": "https://www.notion.so/outside",
        "parent": {"type": "workspace", "workspace": True},
        "properties": {"Title": _title_prop("Private Outside Page")},
    }
    server.pages[TRASHED_PAGE_ID] = {
        "object": "page",
        "id": TRASHED_PAGE_ID,
        "in_trash": True,
        "parent": {"type": "page_id", "page_id": ROOT_PAGE_ID},
        "properties": {"Title": _title_prop("Old Trashed Note")},
    }
    server.markdown[GRANDCHILD_PAGE_ID] = {
        "markdown": "# Deep Note\n\nSynthetic runbook content for tests.",
        "truncated": False,
        "unknown_block_ids": [],
    }


@pytest.fixture
def fake_notion(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeNotionServer]:
    server = FakeNotionServer()
    _seed_defaults(server)
    monkeypatch.setattr("legacy2mcp.adapters.notion.client._api_origin", lambda: server.url)
    monkeypatch.setenv(TOKEN_ENV, TOKEN_VALUE)
    try:
        yield server
    finally:
        server.close()


def _make_settings(**overrides: Any) -> NotionAdapterSettings:
    data: dict[str, Any] = {
        "token_env": TOKEN_ENV,
        "pages": [ROOT_PAGE_ID],
        "databases": [DB_SINGLE_ID],
    }
    data.update(overrides)
    return NotionAdapterSettings(**data)


# --- settings validation -----------------------------------------------------


def test_settings_normalizes_ids_and_defaults():
    settings = NotionAdapterSettings(
        token_env="NOTION_TOKEN",
        pages=[ROOT_PAGE_ID.replace("-", "").upper()],
        databases=[DB_SINGLE_ID.replace("-", "")],
    )
    assert settings.pages == [ROOT_PAGE_ID]
    assert settings.databases == [DB_SINGLE_ID]
    assert settings.notion_version == DEFAULT_NOTION_VERSION
    assert settings.allow_write_operations is False


def test_settings_rejects_bad_inputs():
    with pytest.raises(ValidationError):
        NotionAdapterSettings(token_env="ntn_secret-token-value", pages=[ROOT_PAGE_ID])
    with pytest.raises(ValidationError):
        NotionAdapterSettings(token_env="NOTION_TOKEN", pages=[ROOT_PAGE_ID], extra_key="nope")
    with pytest.raises(ValidationError):
        NotionAdapterSettings(token_env="NOTION_TOKEN")
    with pytest.raises(ValidationError):
        NotionAdapterSettings(
            token_env="NOTION_TOKEN",
            pages=[ROOT_PAGE_ID, ROOT_PAGE_ID.replace("-", "")],
        )
    with pytest.raises(ValidationError):
        NotionAdapterSettings(
            token_env="NOTION_TOKEN",
            pages=[ROOT_PAGE_ID],
            notion_version="2026/12/01",
        )


def test_settings_hides_rejected_token_value():
    pasted = "ntn_super_secret_pasted_value"
    with pytest.raises(ValidationError) as exc_info:
        NotionAdapterSettings(token_env=pasted, pages=[ROOT_PAGE_ID])
    assert pasted not in str(exc_info.value)


def test_settings_resolve_token_checks_env(monkeypatch: pytest.MonkeyPatch):
    settings = _make_settings()
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(ValueError, match="not set or empty"):
        settings.resolve_token()
    monkeypatch.setenv(TOKEN_ENV, " bad-space ")
    with pytest.raises(ValueError, match="whitespace"):
        settings.resolve_token()


def test_normalize_notion_id_rejects_urls():
    with pytest.raises(ValueError):
        normalize_notion_id("https://www.notion.so/some-page")


# --- discovery & schema ------------------------------------------------------


def test_discover_tools_single_and_closed_schemas(fake_notion: FakeNotionServer):
    adapter = NotionAdapter("wiki", _make_settings())
    try:
        tools = adapter.discover_tools()
    finally:
        adapter.close()

    assert [t.name for t in tools] == [
        "wiki_search",
        "wiki_read_page",
        "wiki_sample_tasks_query",
    ]
    for tool in tools:
        assert tool.metadata["side_effect"] == "read"
        assert tool.input_schema["additionalProperties"] is False

    query_tool = tools[2]
    filters_schema = query_tool.input_schema["properties"]["filters"]
    assert filters_schema["additionalProperties"] is False
    status_schema = filters_schema["properties"]["Status"]
    assert status_schema["additionalProperties"] is False
    assert status_schema["properties"]["equals"]["enum"] == ["Todo", "In Progress", "Done"]
    assert status_schema["properties"]["group_equals"]["enum"] == ["To-do", "Complete"]
    tags_schema = filters_schema["properties"]["Tags"]
    assert tags_schema["properties"]["contains"]["enum"] == ["backend", "docs"]
    assert "equals" not in tags_schema["properties"]

    # allow_write_operations: true adds nothing in v1.
    writable = NotionAdapter("wiki", _make_settings(allow_write_operations=True))
    try:
        assert [t.name for t in writable.discover_tools()] == [t.name for t in tools]
    finally:
        writable.close()


def test_discover_tools_multi_data_source_and_skips_trashed(fake_notion: FakeNotionServer):
    fake_notion.databases[DB_MULTI_ID] = {
        "object": "database",
        "id": DB_MULTI_ID,
        "title": [{"plain_text": "Roadmap"}],
        "data_sources": [
            {"id": DS_MULTI_A_ID, "name": "Sprint"},
            {"id": DS_MULTI_B_ID, "name": "Sprint"},
            {"id": DS_TRASHED_ID, "name": "Old"},
        ],
    }
    for ds_id in (DS_MULTI_A_ID, DS_MULTI_B_ID):
        fake_notion.data_sources[ds_id] = {
            "object": "data_source",
            "id": ds_id,
            "name": "Sprint",
            "properties": {"Name": {"id": "title", "type": "title"}},
        }
    fake_notion.data_sources[DS_TRASHED_ID] = {
        "object": "data_source",
        "id": DS_TRASHED_ID,
        "name": "Old",
        "in_trash": True,
        "properties": {},
    }
    fake_notion.databases[DB_TRASHED_ID] = {
        "object": "database",
        "id": DB_TRASHED_ID,
        "title": [{"plain_text": "Gone"}],
        "in_trash": True,
        "data_sources": [],
    }

    adapter = NotionAdapter("wiki", _make_settings(databases=[DB_MULTI_ID, DB_TRASHED_ID]))
    try:
        names = [t.name for t in adapter.discover_tools()]
    finally:
        adapter.close()

    assert names == [
        "wiki_search",
        "wiki_read_page",
        "wiki_roadmap_sprint_query",
        f"wiki_roadmap_sprint_{DS_MULTI_B_ID.replace('-', '')[:6]}_query",
    ]


def test_discover_tools_missing_data_sources_raises(fake_notion: FakeNotionServer):
    fake_notion.databases[DB_SINGLE_ID] = {
        "object": "database",
        "id": DB_SINGLE_ID,
        "title": [{"plain_text": "Legacy DB"}],
    }
    adapter = NotionAdapter("wiki", _make_settings())
    try:
        with pytest.raises(AdapterError, match="data_sources"):
            adapter.discover_tools()
    finally:
        adapter.close()


# --- allowlist & search ------------------------------------------------------


async def test_search_allowlists_pages_dedups_and_paginates(fake_notion: FakeNotionServer):
    fake_notion.search_responses = [
        {
            "results": [
                fake_notion.pages[OUTSIDE_PAGE_ID],
                fake_notion.pages[TRASHED_PAGE_ID],
                fake_notion.pages[GRANDCHILD_PAGE_ID],
            ],
            "has_more": True,
            "next_cursor": "cur-2",
        },
        {
            "results": [
                fake_notion.pages[GRANDCHILD_PAGE_ID],  # duplicate across pages
                fake_notion.pages[DS_CHILD_PAGE_ID],
                fake_notion.pages[CHILD_PAGE_ID],
            ],
            "has_more": True,
            "next_cursor": "cur-3",
        },
    ]

    adapter = NotionAdapter("wiki", _make_settings(max_results=2))
    try:
        adapter.discover_tools()
        result = await adapter.invoke("wiki_search", {"query": "Note"})
    finally:
        adapter.close()

    assert [item["id"] for item in result["results"]] == [GRANDCHILD_PAGE_ID, DS_CHILD_PAGE_ID]
    assert result["count"] == 2
    assert result["truncated"] is True

    search_reqs = [r for r in fake_notion.requests if r["path"] == "/v1/search"]
    assert len(search_reqs) == 2
    assert search_reqs[0]["headers"]["notion-version"] == "2026-12-01"
    assert search_reqs[0]["headers"]["authorization"] == f"Bearer {TOKEN_VALUE}"
    assert search_reqs[1]["json"]["start_cursor"] == "cur-2"


async def test_search_stops_on_repeated_cursor(fake_notion: FakeNotionServer):
    fake_notion.search_responses = [
        {"results": [fake_notion.pages[ROOT_PAGE_ID]], "has_more": True, "next_cursor": "same"},
        {"results": [], "has_more": True, "next_cursor": "same"},
    ]
    adapter = NotionAdapter("wiki", _make_settings(databases=[], max_results=5))
    try:
        adapter.discover_tools()
        result = await adapter.invoke("wiki_search", {})
    finally:
        adapter.close()

    assert result["count"] == 1
    assert result["truncated"] is True


def test_parent_allowlist_caches_handles_cycles_403_and_propagates_529(
    fake_notion: FakeNotionServer,
):
    fake_notion.pages[CYCLE_A_ID] = {
        "object": "page",
        "id": CYCLE_A_ID,
        "parent": {"type": "page_id", "page_id": CYCLE_B_ID},
    }
    fake_notion.pages[CYCLE_B_ID] = {
        "object": "page",
        "id": CYCLE_B_ID,
        "parent": {"type": "page_id", "page_id": CYCLE_A_ID},
    }
    fake_notion.queue_response(
        "GET", f"/v1/pages/{INACCESSIBLE_PARENT_ID}", 403, {"message": "hidden"}
    )

    client = NotionClient(_make_settings(), max_retries=0)
    allow = ParentAllowlist(
        client,
        allowed_pages=frozenset({ROOT_PAGE_ID}),
        allowed_databases=frozenset(),
        allowed_data_sources=frozenset(),
    )
    try:
        assert allow.is_allowed(fake_notion.pages[GRANDCHILD_PAGE_ID]) is True
        first_hits = fake_notion.count_requests("GET", f"/v1/pages/{CHILD_PAGE_ID}")
        assert allow.is_allowed(fake_notion.pages[GRANDCHILD_PAGE_ID]) is True
        assert fake_notion.count_requests("GET", f"/v1/pages/{CHILD_PAGE_ID}") == first_hits

        assert allow.is_allowed(fake_notion.pages[CYCLE_A_ID]) is False

        orphan = {
            "object": "page",
            "id": "90000000-0000-0000-0000-000000000003",
            "parent": {"type": "page_id", "page_id": INACCESSIBLE_PARENT_ID},
        }
        assert allow.is_allowed(orphan) is False
        assert allow.is_allowed(orphan) is False
        assert fake_notion.count_requests("GET", f"/v1/pages/{INACCESSIBLE_PARENT_ID}") == 1

        transient_parent = "90000000-0000-0000-0000-000000000004"
        fake_notion.queue_response("GET", f"/v1/pages/{transient_parent}", 529, {"message": "busy"})
        transient_child = {
            "object": "page",
            "id": "90000000-0000-0000-0000-000000000005",
            "parent": {"type": "page_id", "page_id": transient_parent},
        }
        with pytest.raises(AdapterError, match="529"):
            allow.is_allowed(transient_child)
    finally:
        client.close()


# --- read_page ---------------------------------------------------------------


async def test_read_page_markdown_truncation_and_unknown_blocks(fake_notion: FakeNotionServer):
    fake_notion.markdown[GRANDCHILD_PAGE_ID] = {
        "markdown": "# Deep Note\n\n01234567890123456789",
        "truncated": True,
        "unknown_block_ids": ["blk-a", "blk-b"],
    }
    adapter = NotionAdapter("wiki", _make_settings(max_chars=18))
    try:
        adapter.discover_tools()
        result = await adapter.invoke("wiki_read_page", {"page_id": GRANDCHILD_PAGE_ID})
    finally:
        adapter.close()

    assert result["markdown"] == "# Deep Note\n\n01234"
    assert result["truncated"] is True
    assert result["unknown_block_ids"] == ["blk-a", "blk-b"]
    assert result["unknown_block_count"] == 2
    assert "note" in result


async def test_read_page_refuses_outside_allowlist(fake_notion: FakeNotionServer):
    adapter = NotionAdapter("wiki", _make_settings())
    try:
        adapter.discover_tools()
        with pytest.raises(AdapterError, match="allowlisted"):
            await adapter.invoke("wiki_read_page", {"page_id": OUTSIDE_PAGE_ID})
    finally:
        adapter.close()
    assert fake_notion.count_requests("GET", f"/v1/pages/{OUTSIDE_PAGE_ID}/markdown") == 0


# --- data-source query & filters --------------------------------------------


async def test_query_sends_filter_properties_paginates_and_simplifies(
    fake_notion: FakeNotionServer,
):
    fake_notion.query_responses[DS_SINGLE_ID] = [
        {
            "results": [
                {
                    "object": "page",
                    "id": ROW_TRASHED_ID,
                    "in_trash": True,
                    "properties": {"Name": _title_prop("Skip me")},
                },
                {
                    "object": "page",
                    "id": ROW_1_ID,
                    "url": "https://www.notion.so/row1",
                    "properties": {
                        "Name": _title_prop("Row One Long Title"),
                        "Status": {"type": "status", "status": {"name": "Done"}},
                        "Priority": {"type": "select", "select": {"name": "High"}},
                        "Tags": {
                            "type": "multi_select",
                            "multi_select": [{"name": "backend"}, {"name": "docs"}],
                        },
                        "Done": {"type": "checkbox", "checkbox": True},
                        "Points": {"type": "number", "number": 3},
                        "Due": {"type": "date", "date": {"start": "2027-01-15"}},
                        "Owner": {"type": "people", "people": [{"name": "Alex"}]},
                        "Ref": {"type": "unique_id", "unique_id": {"prefix": "TASK", "number": 7}},
                        "Score": {"type": "formula", "formula": {"type": "number", "number": 9}},
                        "Related": {"type": "relation", "relation": [{"id": CHILD_PAGE_ID}]},
                        "Files": {"type": "files", "files": [{"name": "spec.pdf"}]},
                    },
                },
            ],
            "has_more": True,
            "next_cursor": "q-2",
        },
        {
            "results": [
                {
                    "object": "page",
                    "id": ROW_1_ID,  # dup
                    "properties": {"Name": _title_prop("Row One Dup")},
                },
                {
                    "object": "page",
                    "id": ROW_2_ID,
                    "properties": {"Name": _title_prop("Row Two")},
                },
                {
                    "object": "page",
                    "id": ROW_3_ID,
                    "properties": {"Name": _title_prop("Row Three")},
                },
            ],
            "has_more": False,
            "next_cursor": None,
        },
    ]

    adapter = NotionAdapter("wiki", _make_settings(max_results=2, max_chars=10))
    try:
        adapter.discover_tools()
        result = await adapter.invoke(
            "wiki_sample_tasks_query",
            {"filters": {"Status": {"equals": "Done"}, "Done": {"equals": True}}},
        )
    finally:
        adapter.close()

    assert [r["id"] for r in result["results"]] == [ROW_1_ID, ROW_2_ID]
    assert result["count"] == 2
    assert result["truncated"] is True
    row1 = result["results"][0]["properties"]
    assert row1["Name"] == "Row One Lo"
    assert row1["Status"] == "Done"
    assert row1["Tags"] == ["backend", "docs"]
    assert row1["Due"] == {"start": "2027-01-15"}
    assert row1["Owner"] == ["Alex"]
    assert row1["Ref"] == "TASK-7"
    assert row1["Score"] == 9
    assert row1["Related"] == [CHILD_PAGE_ID]
    assert row1["Files"] == ["spec.pdf"]

    query_reqs = [r for r in fake_notion.requests if r["path"] == f"/v1/data_sources/{DS_SINGLE_ID}/query"]
    assert len(query_reqs) == 2
    assert set(query_reqs[0]["filter_properties"]) == {
        "title",
        "st1",
        "pr1",
        "tg1",
        "dn1",
        "pt1",
        "du1",
        "nt1",
    }
    assert query_reqs[0]["json"]["filter"] == {
        "and": [
            {"property": "Status", "status": {"equals": "Done"}},
            {"property": "Done", "checkbox": {"equals": True}},
        ]
    }
    assert query_reqs[1]["json"]["start_cursor"] == "q-2"


def test_compile_notion_filter_validation():
    ds = ResolvedDataSource(
        database_id=DB_SINGLE_ID,
        data_source_id=DS_SINGLE_ID,
        database_title="Tasks",
        data_source_title="Primary",
        tool_name="wiki_tasks_query",
        filter_property_ids=("title", "st1", "nt1"),
        properties={
            "Status": PropertySpec("Status", "st1", "status", ("Todo", "Done"), ("Complete",)),
            "Notes": PropertySpec("Notes", "nt1", "rich_text"),
        },
    )
    assert compile_notion_filter(ds, {"Status": {"group_equals": "Complete"}}) == {
        "property": "Status",
        "status": {"group_equals": "Complete"},
    }
    assert compile_notion_filter(ds, {"Notes": {"is_empty": True}}) == {
        "property": "Notes",
        "rich_text": {"is_empty": True},
    }
    for bad in (
        {"Unknown": {"equals": "x"}},
        {"Status": {"equals": "Todo", "is_empty": True}},
        {"Status": {"equals": "NotAnOption"}},
        {"Notes": {"is_empty": False}},
    ):
        with pytest.raises(AdapterError):
            compile_notion_filter(ds, bad)


# --- HTTP client hardening ---------------------------------------------------


def test_client_retries_429_and_529_with_retry_after(fake_notion: FakeNotionServer):
    delays: list[float] = []
    http_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=2), usegmt=True)
    fake_notion.queue_response("GET", f"/v1/pages/{ROOT_PAGE_ID}", 429, {"err": "rate"}, {"Retry-After": "1.5"})
    fake_notion.queue_response(
        "GET", f"/v1/pages/{ROOT_PAGE_ID}", 529, {"err": "overloaded"}, {"Retry-After": http_date}
    )

    client = NotionClient(
        _make_settings(),
        max_retries=2,
        retry_base_seconds=0.25,
        sleep=delays.append,
    )
    try:
        page = client.get_page(ROOT_PAGE_ID)
    finally:
        client.close()

    assert page["id"] == ROOT_PAGE_ID
    assert delays[0] == 1.5
    assert 0.0 <= delays[1] <= 5.0


def test_client_exhausted_retries_and_sanitized_errors(fake_notion: FakeNotionServer):
    delays: list[float] = []
    fake_notion.queue_response("GET", f"/v1/pages/{ROOT_PAGE_ID}", 429, {"message": "leak-me"})
    fake_notion.queue_response("GET", f"/v1/pages/{ROOT_PAGE_ID}", 429, {"message": "leak-me"})
    client = NotionClient(
        _make_settings(),
        max_retries=1,
        retry_base_seconds=0.5,
        sleep=delays.append,
    )
    try:
        with pytest.raises(AdapterError, match="429") as exc_info:
            client.get_page(ROOT_PAGE_ID)
        assert "leak-me" not in str(exc_info.value)
        assert TOKEN_VALUE not in str(exc_info.value)
        assert delays == [0.5]

        fake_notion.queue_response(
            "GET",
            f"/v1/pages/{ROOT_PAGE_ID}",
            403,
            {"message": "upstream-secret-body"},
        )
        with pytest.raises(AdapterError, match="403") as exc_info:
            client.get_page(ROOT_PAGE_ID)
        assert "upstream-secret-body" not in str(exc_info.value)
        assert TOKEN_VALUE not in str(exc_info.value)
    finally:
        client.close()


def test_client_refuses_redirects_size_cap_bad_json_and_bad_id(fake_notion: FakeNotionServer):
    fake_notion.queue_response(
        "GET",
        f"/v1/pages/{ROOT_PAGE_ID}",
        302,
        {"redirect": True},
        {"Location": f"{fake_notion.url}/redirect-target"},
    )
    client = NotionClient(_make_settings(), max_response_bytes=64)
    try:
        with pytest.raises(AdapterError, match="redirect"):
            client.get_page(ROOT_PAGE_ID)
        assert fake_notion.redirect_hits == 0

        with pytest.raises(AdapterError, match="max_response_bytes"):
            client.get_page(ROOT_PAGE_ID)

        fake_notion.queue_response("GET", f"/v1/pages/{ROOT_PAGE_ID}", 200, "{not-json")
        client._max_response_bytes = 1024 * 1024
        with pytest.raises(AdapterError, match="invalid JSON"):
            client.get_page(ROOT_PAGE_ID)

        fake_notion.queue_response("GET", f"/v1/pages/{ROOT_PAGE_ID}", 200, ["not", "a", "dict"])
        with pytest.raises(AdapterError, match="unexpected JSON shape"):
            client.get_page(ROOT_PAGE_ID)

        with pytest.raises(AdapterError, match="Invalid Notion page ID"):
            client.get_page("../etc/passwd")
    finally:
        client.close()


def test_parse_retry_after_variants():
    assert _parse_retry_after("3") == 3.0
    assert _parse_retry_after("-2") == 0.0
    assert _parse_retry_after("nan") is None
    assert _parse_retry_after("not-a-date") is None
    assert _parse_retry_after("") is None
    assert _parse_retry_after(None) is None


# --- server end-to-end & audit log redaction ---------------------------------


async def test_end_to_end_server_and_audit_redaction(
    fake_notion: FakeNotionServer,
    tmp_path: Path,
):
    fake_notion.search_responses = [
        {"results": [fake_notion.pages[GRANDCHILD_PAGE_ID]], "has_more": False, "next_cursor": None}
    ]
    fake_notion.query_responses[DS_SINGLE_ID] = [
        {
            "results": [
                {
                    "object": "page",
                    "id": ROW_1_ID,
                    "properties": {"Name": _title_prop("Alpha"), "Status": {"type": "status", "status": {"name": "Done"}}},
                }
            ],
            "has_more": False,
            "next_cursor": None,
        }
    ]

    audit_path = tmp_path / "audit.log"
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="notion-test"),
            adapters=[
                AdapterConfig(
                    id="wiki",
                    type="notion",
                    config={
                        "token_env": TOKEN_ENV,
                        "pages": [ROOT_PAGE_ID],
                        "databases": [DB_SINGLE_ID],
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(path=str(audit_path))),
        )
    )
    try:
        listed = {t.name for t in (await app._on_list_tools(None, None)).tools}
        assert {"wiki_search", "wiki_read_page", "wiki_sample_tasks_query"} <= listed

        secret_query = "CONFIDENTIAL_SEARCH_TERM"
        secret_note = "CONFIDENTIAL_FILTER_VALUE"

        search_res = await app._on_call_tool(
            None,
            types.CallToolRequestParams(
                name="wiki_search",
                arguments={"query": secret_query, "object_type": "page", "limit": 5},
            ),
        )
        assert not search_res.is_error

        read_res = await app._on_call_tool(
            None,
            types.CallToolRequestParams(
                name="wiki_read_page",
                arguments={"page_id": GRANDCHILD_PAGE_ID},
            ),
        )
        assert not read_res.is_error

        query_res = await app._on_call_tool(
            None,
            types.CallToolRequestParams(
                name="wiki_sample_tasks_query",
                arguments={"limit": 3, "filters": {"Notes": {"contains": secret_note}}},
            ),
        )
        assert not query_res.is_error

        bad_res = await app._on_call_tool(
            None,
            types.CallToolRequestParams(
                name="wiki_sample_tasks_query",
                arguments={"raw_filter": {"nope": True}},
            ),
        )
        assert bad_res.is_error
    finally:
        app.close()

    audit_text = audit_path.read_text(encoding="utf-8")
    assert secret_query not in audit_text
    assert secret_note not in audit_text
    assert TOKEN_VALUE not in audit_text
    assert GRANDCHILD_PAGE_ID in audit_text
    assert '"object_type": "page"' in audit_text

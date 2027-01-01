"""The read-only JSON Lines adapter: .jsonl/.ndjson files and .json arrays (#585)."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.jsonl import adapter as jsonl
from legacy2mcp.adapters.jsonl.adapter import JsonlAdapter, escape_key, split_path
from legacy2mcp.config import JsonlAdapterSettings, Legacy2McpConfig
from legacy2mcp.server import Legacy2McpApp

TICKETS = [
    {"id": 1, "subject": "Refund", "open": True, "score": 1.5, "on": "2026-11-02",
     "customer": {"name": "Acme", "country": "US"}, "tags": ["billing", "urgent"]},
    {"id": 2, "subject": "Login", "open": False, "score": 3, "on": "2026-11-15",
     "customer": {"name": "Globex", "country": "DE"}, "tags": []},
    {"id": 3, "subject": "refund again", "open": True, "score": None, "on": "2026-12-01",
     "customer": {"name": "Köln AG"}, "tags": ["login"]},
]


def _write(path: Path, rows: list) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _adapter(path: Path, **cfg) -> JsonlAdapter:
    return JsonlAdapter("tickets", JsonlAdapterSettings(path=str(path), **cfg))


def _rows(adapter: JsonlAdapter, **args):
    return asyncio.run(adapter.invoke("tickets_rows", args))


def _describe(adapter: JsonlAdapter):
    return asyncio.run(adapter.invoke("tickets_describe", {}))


def _filter(column: str, op: str, value) -> dict:
    return {"column": column, "op": op, "value": value}


@pytest.fixture
def tickets(tmp_path: Path) -> Path:
    return _write(tmp_path / "tickets.jsonl", TICKETS)


# --- tools and filters --------------------------------------------------------------


def test_tools_and_types(tickets):
    a = _adapter(tickets)
    tools = a.discover_tools()
    assert [t.name for t in tools] == ["tickets_describe", "tickets_rows"]
    assert all(t.metadata["side_effect"] == "read" for t in tools)
    schema = tools[1].input_schema
    assert set(schema["properties"]) == {"filters", "fields", "limit", "offset"}
    assert schema["additionalProperties"] is False
    described = _describe(a)
    assert described["row_count"] == 3 and described["skipped"] == 0 and "notes" not in described
    types = {f["name"]: f["type"] for f in described["fields"]}
    assert types == {
        "id": "integer", "subject": "string", "open": "boolean", "score": "number", "on": "date",
        "customer": "object", "tags": "array", "customer.name": "string", "customer.country": "string",
    }
    assert schema["properties"]["fields"]["items"]["enum"] == list(types)


def test_rows_are_the_original_objects(tickets):
    out = _rows(_adapter(tickets))
    assert out["rows"] == TICKETS
    assert out["total_matching"] == out["returned"] == 3
    assert not {"next_offset", "cut_rows", "notes"} & set(out)


@pytest.mark.parametrize(
    ("filters", "ids"),
    [
        ([_filter("customer.country", "eq", "us")], [1]),
        ([_filter("customer.country", "eq", None)], [3]),  # missing
        ([_filter("score", "eq", None)], [3]),  # null
        ([_filter("score", "ne", None)], [1, 2]),
        ([_filter("score", "gt", None)], []),
        ([_filter("score", "gte", 1.5)], [1, 2]),
        ([_filter("subject", "contains", "REFUND"), _filter("open", "eq", True)], [1, 3]),
        ([_filter("on", "gte", "2026-11-15")], [2, 3]),
        ([_filter("tags", "contains", "urgent")], [1]),
        ([_filter("customer", "contains", "köln")], [3]),
    ],
)
def test_filters(tickets, filters, ids):
    out = _rows(_adapter(tickets), filters=filters)
    assert [r["id"] for r in out["rows"]] == ids


def test_null_filter_does_not_match_the_text_none(tmp_path):
    a = _adapter(_write(tmp_path / "t.jsonl", [{"v": "None"}, {"v": None}]))
    assert _rows(a, filters=[_filter("v", "eq", None)])["rows"] == [{"v": None}]


@pytest.mark.parametrize("wanted", [9007199254740993, "9007199254740993"])
def test_64_bit_ids_compare_exactly(tmp_path, wanted):
    a = _adapter(_write(tmp_path / "t.jsonl", [{"id": 9007199254740992}, {"id": 9007199254740993}]))
    assert _rows(a, filters=[_filter("id", "eq", wanted)])["rows"] == [{"id": 9007199254740993}]


def test_field_selection_and_paging(tickets):
    a = _adapter(tickets, max_rows_per_call=2)
    first = _rows(a, fields=["id", "customer.country"], limit=50)
    assert first["rows"] == [{"id": 1, "customer.country": "US"}, {"id": 2, "customer.country": "DE"}]
    assert first["next_offset"] == 2
    last = _rows(a, fields=["id", "customer.country"], offset=2)
    assert last["rows"] == [{"id": 3, "customer.country": None}] and "next_offset" not in last


# --- dotted keys --------------------------------------------------------------------


@pytest.mark.parametrize("key", ["a.b", "a\\", "\\.", "a\\.b", ".", "", "plain"])
def test_escaped_keys_round_trip(key):
    assert split_path(escape_key(key)) == [key]
    assert split_path(f"{escape_key(key)}.x") == [key, "x"]


def test_a_dot_in_a_key_is_never_taken_for_nesting(tmp_path):
    a = _adapter(_write(tmp_path / "t.jsonl", [{"a.b": 1, "n": 1}, {"a": {"b": 1}, "n": 2}]))
    assert [f["name"] for f in _describe(a)["fields"]] == ["a\\.b", "n", "a", "a.b"]
    assert [r["n"] for r in _rows(a, filters=[_filter("a\\.b", "eq", 1)])["rows"]] == [1]
    assert [r["n"] for r in _rows(a, filters=[_filter("a.b", "eq", 1)])["rows"]] == [2]


def test_the_unescaped_name_of_a_dotted_key_is_refused(tmp_path):
    a = _adapter(_write(tmp_path / "t.jsonl", [{"a.b": 1}]))
    with pytest.raises(AdapterError, match=r"written \\\."):
        _rows(a, filters=[_filter("a.b", "eq", 1)])


# --- bad input ----------------------------------------------------------------------


def test_bad_lines_are_skipped_and_counted(tmp_path):
    p = tmp_path / "t.ndjson"
    deep = b'{"d": ' + b"[" * 5000 + b"]" * 5000 + b"}"
    p.write_bytes(b"\n".join([
        b'\xef\xbb\xbf{"id": 1}', b"", b"   ", b'{"id": 2', b"[1, 2]", b"7", b'{"id": "\xff"}', b'{"id": NaN}',
        b'{"id": 1e999}', deep, b'{"id": 3}\r',
    ]))
    a = _adapter(p)
    out = _rows(a)
    assert out["rows"] == [{"id": 1}, {"id": 3}]
    described = _describe(a)
    assert described["row_count"] == 2 and described["skipped"] == 7
    assert "7 line(s)" in described["notes"][0] and "7 line(s)" in out["notes"][0]


def test_line_separator_characters_inside_text_do_not_split_a_line(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"t": "a\u2028b\x85c"}\n', encoding="utf-8")
    assert _rows(_adapter(p))["rows"] == [{"t": "a\u2028b\x85c"}]


def test_utf16_is_a_clear_error(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text('{"id": 1}\n', encoding="utf-16")
    with pytest.raises(AdapterError, match="save it as UTF-8"):
        _adapter(p).discover_tools()


def test_an_empty_file_still_has_both_tools(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text("", encoding="utf-8")
    a = _adapter(p)
    assert len(a.discover_tools()) == 2
    assert "enum" not in a.discover_tools()[1].input_schema["properties"]["fields"]["items"]
    assert _rows(a)["rows"] == []


def test_missing_file_is_a_clear_error(tmp_path):
    with pytest.raises(AdapterError, match="could not be found"):
        _adapter(tmp_path / "nope.jsonl").discover_tools()


# --- .json arrays -------------------------------------------------------------------


@pytest.mark.parametrize("chunk", [1, 7, 64 * 1024])
@pytest.mark.parametrize("indent", [None, 2])
def test_json_array_is_read_across_chunks(tmp_path, monkeypatch, chunk, indent):
    monkeypatch.setattr(jsonl, "_CHUNK", chunk)
    p = tmp_path / "t.json"
    p.write_text(json.dumps([*TICKETS, 12345], indent=indent, ensure_ascii=False), encoding="utf-8")
    a = _adapter(p)
    assert _rows(a)["rows"] == TICKETS
    assert _describe(a)["skipped"] == 1


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"data": []}', "must hold a JSON array of objects.*rename it to .jsonl"),
        ("", "must hold a JSON array of objects"),
        ('"SECRET"', "must hold a JSON array of objects"),
        ("[1, 2]", "not of objects"),
        ('[{"a": 1}, {"a": ', "damaged or cut off"),
        ('[{"a": 1} {"a": 2}]', "damaged or cut off"),
        ('[{"a": 1},]', "damaged or cut off"),
    ],
)
def test_other_json_shapes_are_a_clear_error(tmp_path, text, message):
    p = tmp_path / "t.json"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(AdapterError, match=message) as exc:
        _adapter(p).discover_tools()
    assert "SECRET" not in str(exc.value)


def test_empty_json_array_has_no_rows(tmp_path):
    p = tmp_path / "t.json"
    p.write_text(" [ ] ", encoding="utf-8")
    assert _describe(_adapter(p))["row_count"] == 0


# --- limits -------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", ["jsonl", "json"])
def test_max_rows_loaded_cuts_and_says_so(tmp_path, suffix):
    rows = [{"n": i} for i in range(50)]
    p = tmp_path / f"t.{suffix}"
    p.write_text(json.dumps(rows) if suffix == "json" else "\n".join(map(json.dumps, rows)), encoding="utf-8")
    a = _adapter(p, max_rows_loaded=10)
    out = _rows(a)
    assert out["total_matching"] == 10 and "max_rows_loaded" in out["notes"][0]
    assert "max_rows_loaded" in _describe(a)["notes"][0]
    assert "notes" not in _describe(_adapter(p, max_rows_loaded=50))


def test_a_huge_row_loses_its_largest_fields_and_says_which(tmp_path):
    row = {"id": 1, "body": "x" * 50_000, "note": "y" * 6_000}
    a = _adapter(_write(tmp_path / "t.jsonl", [{"id": 0}, row]), max_bytes_per_row=8192)
    out = _rows(a)
    assert out["rows"] == [{"id": 0}, {"id": 1, "note": "y" * 6_000}]
    assert out["cut_rows"] == [
        {"row": 1, "row_bytes": len(json.dumps(row)), "left_out": ["body"], "left_out_count": 1}
    ]
    assert "max_bytes_per_row" in out["notes"][-1]
    assert "cut_rows" not in _rows(a, fields=["id", "note"])


def test_max_bytes_per_call_stops_early_and_every_row_is_reachable(tmp_path):
    rows = [{"n": i, "text": "é" * 500} for i in range(20)]  # 3000 bytes each as the server sends them
    a = _adapter(_write(tmp_path / "t.jsonl", rows), max_bytes_per_call=10_000)
    seen, offset = [], 0
    while offset is not None:
        out = _rows(a, offset=offset)
        assert out["returned"] and len(json.dumps(out["rows"])) <= 10_000 + 2 * out["returned"]
        assert ("next_offset" in out) == any("max_bytes_per_call" in n for n in out.get("notes", []))
        seen += out["rows"]
        offset = out.get("next_offset")
    assert seen == rows


def test_a_row_of_many_long_keys_still_fits(tmp_path):
    row = {f"{i:04}" + "\U0001f600" * 200: "v" for i in range(300)}
    a = _adapter(_write(tmp_path / "t.jsonl", [row]), max_bytes_per_call=8192)
    out = _rows(a)
    assert out["returned"] == 1
    assert len(json.dumps(out["rows"][0])) + len(json.dumps(out["cut_rows"][0])) <= 8192 + 20


def test_many_fields_are_capped_but_still_usable(tmp_path):
    rows = [{"scores": {f"user_{i}": i for i in range(500)}, "id": 1}, {"id": 2, "late": True}]
    a = _adapter(_write(tmp_path / "t.jsonl", rows))
    described = _describe(a)
    names = [f["name"] for f in described["fields"]]
    assert len(names) == jsonl.MAX_LISTED_FIELDS and names[:2] == ["scores", "id"]
    assert "Only the first 200 fields" in described["notes"][0]
    column = a.discover_tools()[1].input_schema["properties"]["filters"]["items"]["properties"]["column"]
    assert "enum" not in column
    assert _rows(a, filters=[_filter("late", "eq", True)])["rows"] == [rows[1]]
    assert _rows(a, fields=["scores.user_499"], limit=1)["rows"] == [{"scores.user_499": 499}]
    with pytest.raises(AdapterError, match="No field 'typo'"):
        _rows(a, filters=[_filter("typo", "eq", 1)])


def test_file_size_cap(tickets):
    with pytest.raises(AdapterError, match="max_file_bytes"):
        _adapter(tickets, max_file_bytes=10).discover_tools()


def test_timeout(tickets, monkeypatch):
    # A clock that moves one second per look: the real one is too coarse on Windows.
    monkeypatch.setattr(jsonl, "time", SimpleNamespace(monotonic=itertools.count().__next__))
    with pytest.raises(AdapterError, match="timeout_seconds"):
        _adapter(tickets, timeout_seconds=1.5).discover_tools()
    assert len(_adapter(tickets, timeout_seconds=60).discover_tools()) == 2


def test_file_changes_are_picked_up(tickets):
    a = _adapter(tickets)
    assert _rows(a)["total_matching"] == 3
    _write(tickets, [{"id": 9}])
    os.utime(tickets, ns=(1, 2_000_000_000_000_000_000))
    assert _rows(a)["rows"] == [{"id": 9}]


# --- settings, server and init --------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        ({"path": "a.csv"}, "must end in"),
        ({"path": "a.jsonl", "max_rows_per_call": 0}, "greater than 0"),
        ({"path": "a.jsonl", "max_bytes_per_row": 10}, "greater than or equal"),
        ({"path": "a.jsonl", "allow_write_operations": True}, "False"),
        ({"path": "a.jsonl", "query": "x"}, "Extra inputs"),
    ],
)
def test_settings_validation(cfg, message):
    with pytest.raises(ValidationError, match=message):
        JsonlAdapterSettings(**cfg)


def test_served_through_the_mcp_server_and_audited(tickets, tmp_path):
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig.model_validate({
        "security": {"audit": {"path": str(audit)}},
        "adapters": [{"id": "tickets", "type": "jsonl", "config": {"path": str(tickets)}}],
    }))
    out = asyncio.run(app._dispatch("tickets_rows", {"filters": [_filter("customer.country", "eq", "DE")]}))
    assert json.loads(out[0].text)["rows"] == [TICKETS[1]]
    events = [json.loads(line)["event"] for line in audit.read_text().splitlines()]
    assert events == ["tool_call_start", "tool_call_success"]
    with pytest.raises(Exception, match="schema validation"):
        asyncio.run(app._dispatch("tickets_rows", {"filters": [_filter("nope", "eq", 1)]}))


def test_detect(tmp_path):
    from legacy2mcp import detect

    for name in ("a.jsonl", "a.NDJSON"):
        # Text that would otherwise be taken for a WSDL.
        p = _write(tmp_path / name, [{"t": "<definitions xmlns='http://schemas.xmlsoap.org/wsdl/'>"}])
        assert detect.detect(str(p)).kind == "jsonl"
    spec = tmp_path / "api.json"
    spec.write_text(json.dumps({"openapi": "3.0.0", "paths": {}}), encoding="utf-8")
    assert detect.detect(str(spec)).kind == "openapi_file"
    array = tmp_path / "rows.json"
    array.write_text('[{"a": 1}]', encoding="utf-8")
    with pytest.raises(detect.DetectError, match="type: jsonl"):
        detect.detect(str(array))


def test_init_writes_a_runnable_config_and_lists_its_tools(tmp_path, capsys):
    from legacy2mcp.cli import main
    from legacy2mcp.config import load_config

    source = _write(tmp_path / f"2026 {'Tickets ' * 12}.jsonl", TICKETS)
    with source.open("a", encoding="utf-8") as fh:
        fh.write("oops\n")
    out = tmp_path / "config.yaml"
    main(["init", str(source), "--out", str(out), "--no-html-report", "--no-chat"])
    err = capsys.readouterr().err
    assert "Detected: JSON Lines file" in err
    assert "jsonl adapter, 2 tool source(s)" in err and "(3 rows, 1 line skipped)" in err
    assert "_jsonl_tools" not in out.read_text()
    names = set(Legacy2McpApp(load_config(str(out)))._tools)
    assert all(len(name) <= 64 for name in names)
    listed = {line.split()[1] for line in err.splitlines() if line.startswith("  - ")}
    assert listed == names - {"describe_capabilities"}
    assert "Next: paste the client config below" in err


def test_init_on_a_file_without_objects_fails_before_writing(tmp_path, capsys):
    from legacy2mcp.cli import main

    bad = tmp_path / "pretty.jsonl"
    bad.write_text(json.dumps([{"a": 1}], indent=2), encoding="utf-8")
    out = tmp_path / "config.yaml"
    with pytest.raises(SystemExit):
        main(["init", str(bad), "--out", str(out), "--no-html-report", "--no-chat"])
    assert "expected one object per line" in capsys.readouterr().err
    assert not out.exists()

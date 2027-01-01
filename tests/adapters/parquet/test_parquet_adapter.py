"""The read-only Parquet / Arrow / Feather adapter (#584)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

pa = pytest.importorskip("pyarrow")
feather = pytest.importorskip("pyarrow.feather")
pq = pytest.importorskip("pyarrow.parquet")

from legacy2mcp.adapters.base import AdapterError  # noqa: E402
from legacy2mcp.adapters.parquet.adapter import ParquetAdapter  # noqa: E402
from legacy2mcp.config import Legacy2McpConfig, ParquetAdapterSettings  # noqa: E402
from legacy2mcp.server import Legacy2McpApp  # noqa: E402


def _adapter(path: Path, **cfg) -> ParquetAdapter:
    return ParquetAdapter("events", ParquetAdapterSettings(path=str(path), **cfg))


def _call(adapter: ParquetAdapter, tool: str, args: dict | None = None):
    return asyncio.run(adapter.invoke(tool, args or {}))


@pytest.fixture
def events_parquet(tmp_path: Path) -> Path:
    table = pa.table(
        {
            "id": pa.array([1, 2, 3, 4], type=pa.int64()),
            "name": pa.array(["Acme", "Globex", "acme corp", None], type=pa.string()),
            "amount": pa.array(
                [Decimal("12345678901234567890.12"), Decimal("99.50"), Decimal("250.00"), None],
                type=pa.decimal128(24, 2),
            ),
            "created_at": pa.array(
                [
                    dt.datetime(2026, 11, 2, 10, 30, 0, tzinfo=dt.timezone.utc),
                    dt.datetime(2026, 11, 15, 8, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))),
                    dt.datetime(2026, 12, 1, 14, 15, 0, tzinfo=dt.timezone.utc),
                    None,
                ],
                type=pa.timestamp("us", tz="UTC"),
            ),
            "payload": pa.array([b"\x00\x01\x02", b"hello", None, b"\xff"], type=pa.binary()),
            "tags": pa.array([["a", "b"], ["c"], [], None], type=pa.list_(pa.string())),
            "meta": pa.array(
                [
                    {"region": "us", "price": Decimal("1.25")},
                    {"region": "eu", "price": Decimal("2.50")},
                    {"region": "in", "price": None},
                    None,
                ],
                type=pa.struct([("region", pa.string()), ("price", pa.decimal128(10, 2))]),
            ),
        }
    )
    path = tmp_path / "events.parquet"
    pq.write_table(table, path)
    return path


def test_discover_and_describe(events_parquet: Path):
    adapter = _adapter(events_parquet)
    tools = adapter.discover_tools()
    assert [t.name for t in tools] == ["events_describe", "events_rows"]

    rows_schema = tools[1].input_schema
    assert rows_schema["additionalProperties"] is False
    filter_enum = rows_schema["properties"]["filters"]["items"]["properties"]["column"]["enum"]
    assert "id" in filter_enum
    assert "name" in filter_enum
    assert "amount" in filter_enum
    assert "created_at" in filter_enum
    assert "tags" not in filter_enum
    assert "meta" not in filter_enum
    assert "payload" not in filter_enum

    desc = _call(adapter, "events_describe")
    assert desc["files"] == ["events.parquet"]
    assert desc["format"] == "parquet"
    assert desc["row_count"] == 4
    types = {c["name"]: c["type"] for c in desc["columns"]}
    assert types["amount"].startswith("decimal128")
    assert types["created_at"].startswith("timestamp")
    assert "notes" in desc


def test_types_decimal_timestamp_binary_and_nested(events_parquet: Path):
    rows = _call(_adapter(events_parquet), "events_rows")["rows"]
    assert rows[0]["amount"] == "12345678901234567890.12"
    assert isinstance(rows[0]["amount"], str)
    assert rows[0]["created_at"] == "2026-11-02T10:30:00+00:00"
    assert "+00:00" in rows[1]["created_at"]
    assert rows[0]["payload"] == "<binary: 3 bytes omitted>"
    assert rows[1]["payload"] == "<binary: 5 bytes omitted>"
    assert rows[2]["payload"] is None
    assert rows[0]["tags"] == ["a", "b"]
    assert rows[0]["meta"] == {"region": "us", "price": "1.25"}
    assert rows[3]["meta"] is None


@pytest.mark.parametrize(
    ("filters", "ids"),
    [
        ([{"column": "name", "op": "eq", "value": "ACME"}], [1]),
        ([{"column": "name", "op": "contains", "value": "acme"}], [1, 3]),
        ([{"column": "name", "op": "eq", "value": None}], [4]),
        ([{"column": "name", "op": "ne", "value": None}], [1, 2, 3]),
        ([{"column": "id", "op": "gt", "value": 2}], [3, 4]),
        ([{"column": "id", "op": "lte", "value": 2}], [1, 2]),
        ([{"column": "id", "op": "ne", "value": 2}], [1, 3, 4]),
        ([{"column": "amount", "op": "gt", "value": "100.00"}], [1, 3]),
        ([{"column": "amount", "op": "eq", "value": "99.50"}], [2]),
        ([{"column": "created_at", "op": "gte", "value": "2026-11-15T00:00:00+00:00"}], [2, 3]),
    ],
)
def test_filters(events_parquet: Path, filters: list[dict], ids: list[int]):
    out = _call(_adapter(events_parquet), "events_rows", {"filters": filters})
    assert [r["id"] for r in out["rows"]] == ids


def test_64bit_integer_id_filter_is_not_rounded(tmp_path: Path):
    big_id_1 = 9_007_199_254_740_993  # 2**53 + 1; float() rounds this to 2**53
    big_id_2 = 9_007_199_254_740_992  # 2**53
    path = tmp_path / "ids.parquet"
    pq.write_table(pa.table({"id": pa.array([big_id_1, big_id_2], type=pa.int64())}), path)
    out = _call(
        _adapter(path),
        "events_rows",
        {"filters": [{"column": "id", "op": "eq", "value": str(big_id_1)}]},
    )
    assert [r["id"] for r in out["rows"]] == [big_id_1]


def test_refuses_filter_on_nested_and_binary_columns(events_parquet: Path):
    adapter = _adapter(events_parquet)
    for col in ("tags", "meta"):
        with pytest.raises(AdapterError, match="nested column"):
            _call(adapter, "events_rows", {"filters": [{"column": col, "op": "eq", "value": "x"}]})
    with pytest.raises(AdapterError, match="binary column"):
        _call(adapter, "events_rows", {"filters": [{"column": "payload", "op": "eq", "value": "x"}]})


def test_column_selection_and_paging(events_parquet: Path):
    adapter = _adapter(events_parquet, max_rows_per_call=2)
    first = _call(adapter, "events_rows", {"columns": ["id", "name"], "limit": 50})
    assert first["rows"] == [{"id": 1, "name": "Acme"}, {"id": 2, "name": "Globex"}]
    assert first["next_offset"] == 2
    assert first["returned"] == 2
    second = _call(adapter, "events_rows", {"columns": ["id"], "offset": 2})
    assert second["rows"] == [{"id": 3}, {"id": 4}]
    assert "next_offset" not in second


def test_directory_dataset_and_max_files(tmp_path: Path):
    data_dir = tmp_path / "parts"
    data_dir.mkdir()
    pq.write_table(pa.table({"id": [1, 2], "v": ["a", "b"]}), data_dir / "part1.parquet")
    pq.write_table(pa.table({"id": [3], "v": ["c"]}), data_dir / "part2.parquet")

    adapter = _adapter(data_dir, max_files=5)
    desc = _call(adapter, "events_describe")
    assert desc["files"] == ["part1.parquet", "part2.parquet"]
    assert desc["row_count"] == 3
    rows = _call(adapter, "events_rows")["rows"]
    assert [r["id"] for r in rows] == [1, 2, 3]

    with pytest.raises(AdapterError, match="max_files"):
        _call(_adapter(data_dir, max_files=1), "events_describe")


def test_symlink_escape_is_blocked(tmp_path: Path):
    data_dir = tmp_path / "dataset"
    data_dir.mkdir()
    pq.write_table(pa.table({"id": [1]}), data_dir / "inside.parquet")
    outside = tmp_path / "secret.parquet"
    pq.write_table(pa.table({"id": [999]}), outside)

    escape = data_dir / "escape.parquet"
    try:
        escape.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    desc = _call(_adapter(data_dir), "events_describe")
    assert desc["files"] == ["inside.parquet"]
    assert desc["row_count"] == 1
    assert any("symlink" in n.lower() for n in desc.get("notes", []))

    single_escape = tmp_path / "single_dir"
    single_escape.mkdir()
    link = single_escape / "link.parquet"
    link.symlink_to(outside)
    with pytest.raises(AdapterError, match="symlink"):
        _call(_adapter(link), "events_describe")


def test_arrow_and_feather_files(tmp_path: Path):
    table = pa.table({"id": [10, 20], "label": ["x", "y"]})
    feather_path = tmp_path / "sample.feather"
    feather.write_feather(table, feather_path)
    desc = _call(_adapter(feather_path), "events_describe")
    assert desc["format"] == "ipc"
    assert desc["row_count"] == 2
    assert _call(_adapter(feather_path), "events_rows")["rows"] == [
        {"id": 10, "label": "x"},
        {"id": 20, "label": "y"},
    ]

    arrow_path = tmp_path / "sample.arrow"
    with pa.OSFile(str(arrow_path), "wb") as sink:
        with pa.ipc.new_file(sink, table.schema) as writer:
            writer.write_table(table)
    assert _call(_adapter(arrow_path), "events_rows")["returned"] == 2


def test_max_rows_scanned_and_max_bytes_caps(tmp_path: Path):
    path = tmp_path / "many.parquet"
    pq.write_table(pa.table({"id": list(range(50)), "text": ["x" * 40] * 50}), path)

    scanned = _call(_adapter(path, max_rows_scanned=10), "events_rows", {"limit": 50})
    assert scanned["truncated"] is True
    assert "max_rows_scanned" in scanned["note"]
    assert scanned["rows_scanned"] == 10

    by_bytes = _call(_adapter(path, max_bytes_per_call=120), "events_rows", {"limit": 50})
    assert by_bytes["truncated"] is True
    assert "max_bytes_per_call" in by_bytes["note"]
    assert by_bytes["returned"] < 50


def test_timeout_seconds_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "timed.parquet"
    pq.write_table(pa.table({"id": [1, 2, 3]}), path)

    ticks = iter([0.0, 0.0, 100.0, 100.0])
    monkeypatch.setattr(
        "legacy2mcp.adapters.parquet.adapter.time.monotonic",
        lambda: next(ticks, 100.0),
    )
    out = _call(_adapter(path, timeout_seconds=1.0), "events_rows", {"limit": 10})
    assert out["truncated"] is True
    assert "timeout_seconds" in out["note"]


def test_settings_validation():
    with pytest.raises(ValidationError):
        ParquetAdapterSettings(path="   ")
    with pytest.raises(ValidationError):
        ParquetAdapterSettings(path="a.parquet", max_files=0)
    with pytest.raises(ValidationError):
        ParquetAdapterSettings(path="a.parquet", max_rows_scanned=0)
    with pytest.raises(ValidationError):
        ParquetAdapterSettings(path="a.parquet", timeout_seconds=float("inf"))
    with pytest.raises(ValidationError, match="allow_write_operations"):
        ParquetAdapterSettings(path="a.parquet", allow_write_operations=True)


def test_served_through_mcp_server_and_audited(events_parquet: Path, tmp_path: Path):
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(
        Legacy2McpConfig.model_validate(
            {
                "security": {"audit": {"path": str(audit)}},
                "adapters": [
                    {"id": "events", "type": "parquet", "config": {"path": str(events_parquet)}}
                ],
            }
        )
    )
    out = asyncio.run(
        app._dispatch("events_rows", {"filters": [{"column": "id", "op": "eq", "value": 2}]})
    )
    payload = json.loads(out[0].text)
    assert payload["rows"][0]["name"] == "Globex"
    events = [json.loads(line)["event"] for line in audit.read_text().splitlines()]
    assert events == ["tool_call_start", "tool_call_success"]


def test_detect_and_cli_init(events_parquet: Path, tmp_path: Path, capsys):
    from legacy2mcp import detect
    from legacy2mcp.cli import main
    from legacy2mcp.config import load_config

    assert detect.detect(str(events_parquet)).kind == "parquet"

    data_dir = tmp_path / "pq_dir"
    data_dir.mkdir()
    pq.write_table(pa.table({"id": [1]}), data_dir / "a.parquet")
    assert detect.detect(str(data_dir)).kind == "parquet"

    # A folder containing source code stays a source folder even with a parquet file.
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    pq.write_table(pa.table({"id": [1]}), repo_dir / "sample.parquet")
    (repo_dir / "app.py").write_text("print('hi')\n", encoding="utf-8")
    assert detect.detect(str(repo_dir)).kind == "local_path"

    out = tmp_path / "config.yaml"
    main(["init", str(events_parquet), "--out", str(out), "--no-html-report", "--no-chat"])
    err = capsys.readouterr().err
    assert "Detected: Parquet file" in err
    assert "parquet adapter, 2 tool source(s)" in err
    assert "events_describe" in err
    assert "events_rows" in err
    cfg = load_config(str(out))
    assert cfg.adapters[0].type == "parquet"

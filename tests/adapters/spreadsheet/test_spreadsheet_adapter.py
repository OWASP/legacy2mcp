"""The read-only spreadsheet adapter: Excel (.xlsx) and CSV/TSV files (#525)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import time
from pathlib import Path

import openpyxl  # a core dependency
import pytest
from openpyxl.chart import BarChart, Reference
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.spreadsheet.adapter import SpreadsheetAdapter
from legacy2mcp.config import Legacy2McpConfig, SpreadsheetAdapterSettings
from legacy2mcp.server import Legacy2McpApp
from legacy2mcp.tabular import matches

ORDERS_CSV = """order_id,customer,amount,paid,ordered_on
1001,Acme Corp,250.50,true,2026-11-02
1002,Globex,99,false,2026-11-15
1003,acme corp,1200,true,2026-12-01

1004,Initech,,false,2026-12-20
"""


def _adapter(path: Path, **cfg) -> SpreadsheetAdapter:
    return SpreadsheetAdapter("sales", SpreadsheetAdapterSettings(path=str(path), **cfg))


def _call(adapter: SpreadsheetAdapter, tool: str, args: dict | None = None):
    return asyncio.run(adapter.invoke(tool, args or {}))


@pytest.fixture
def orders_csv(tmp_path: Path) -> Path:
    p = tmp_path / "orders.csv"
    p.write_text(ORDERS_CSV, encoding="utf-8")
    return p


@pytest.fixture
def workbook(tmp_path: Path) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    ws.append([None])  # a blank first row: the header is the first non-empty row
    ws.append(["Order ID", "Customer", "Amount", "Ordered", "Total"])
    ws.append([1001, "Acme Corp", 250.5, dt.datetime(2026, 11, 2), "=C3*2"])
    ws.append([1002, "Globex", 99.0, dt.datetime(2026, 11, 15), "=C4*2"])
    customers = wb.create_sheet("Customers")
    customers.append(["name", "name", None, "country"])
    customers.append(["Acme Corp", "ACME", "x", "US"])
    wb.create_sheet("Empty")
    wb.create_sheet("Secret")["A1"] = "salary"
    p = tmp_path / "sales.xlsx"
    wb.save(p)
    return p


# --- CSV ------------------------------------------------------------------------


def test_csv_tools_and_types(orders_csv):
    a = _adapter(orders_csv)
    names = [t.name for t in a.discover_tools()]
    assert names == ["sales_describe", "sales_orders_rows"]
    described = _call(a, "sales_describe")
    sheet = described["sheets"][0]
    assert sheet["row_count"] == 4  # the blank line is skipped
    assert {c["name"]: c["type"] for c in sheet["columns"]} == {
        "order_id": "integer", "customer": "string", "amount": "number", "paid": "boolean", "ordered_on": "date",
    }


def test_csv_values_are_typed_and_empty_cells_are_null(orders_csv):
    rows = _call(_adapter(orders_csv), "sales_orders_rows")["rows"]
    assert rows[0] == {"order_id": 1001, "customer": "Acme Corp", "amount": 250.5, "paid": True, "ordered_on": "2026-11-02"}
    assert rows[1]["amount"] == 99 and rows[1]["paid"] is False
    assert rows[3]["amount"] is None


@pytest.mark.parametrize(
    ("filters", "ids"),
    [
        ([{"column": "customer", "op": "eq", "value": "ACME CORP"}], [1001, 1003]),  # case-insensitive
        ([{"column": "customer", "op": "contains", "value": "glob"}], [1002]),
        ([{"column": "amount", "op": "gt", "value": 100}], [1001, 1003]),
        ([{"column": "amount", "op": "lte", "value": "99"}], [1002]),
        ([{"column": "paid", "op": "eq", "value": True}], [1001, 1003]),
        ([{"column": "paid", "op": "eq", "value": "no"}], [1002, 1004]),
        ([{"column": "ordered_on", "op": "gte", "value": "2026-12-01"}], [1003, 1004]),
        ([{"column": "amount", "op": "eq", "value": None}], [1004]),
        ([{"column": "amount", "op": "ne", "value": None}], [1001, 1002, 1003]),
        ([{"column": "amount", "op": "lt", "value": 1000}], [1001, 1002]),  # an empty cell is never < x
        ([{"column": "customer", "op": "contains", "value": "acme"},
          {"column": "amount", "op": "gt", "value": 500}], [1003]),
    ],
)
def test_filters(orders_csv, filters, ids):
    out = _call(_adapter(orders_csv), "sales_orders_rows", {"filters": filters})
    assert [r["order_id"] for r in out["rows"]] == ids
    assert out["total_matching"] == len(ids)


def test_csv_ids_keep_their_leading_zeros(tmp_path):
    p = tmp_path / "customers.csv"
    p.write_text("name,zip,account\nAnn,02134,000123\nBob,10001,4567\n", encoding="utf-8")
    a = _adapter(p)
    types = {c["name"]: c["type"] for c in _call(a, "sales_describe")["sheets"][0]["columns"]}
    assert types == {"name": "string", "zip": "string", "account": "string"}
    assert _call(a, "sales_customers_rows")["rows"] == [
        {"name": "Ann", "zip": "02134", "account": "000123"},
        {"name": "Bob", "zip": "10001", "account": "4567"},  # one padded value makes the column text
    ]
    found = _call(a, "sales_customers_rows", {"filters": [{"column": "zip", "op": "contains", "value": "021"}]})
    assert [r["name"] for r in found["rows"]] == ["Ann"]


@pytest.mark.parametrize(
    ("op", "value", "found"),
    [
        ("gt", 100, ["1200", "250"]),  # a number compares as a number
        ("lte", 99.0, ["99", "007"]),
        ("eq", 7, ["007"]),
        ("ne", 7, ["1200", "99", "250"]),
        ("eq", "007", ["007"]),  # text compares as text
        ("eq", "7", []),
        ("contains", 0, ["1200", "250", "007"]),
        ("eq", True, []),
    ],
)
def test_number_filters_still_work_on_a_padded_column(tmp_path, op, value, found):
    p = tmp_path / "stock.csv"
    p.write_text("qty\n1200\n99\n250\n007\n", encoding="utf-8")
    out = _call(_adapter(p), "sales_stock_rows", {"filters": [{"column": "qty", "op": op, "value": value}]})
    assert [r["qty"] for r in out["rows"]] == found


def test_a_number_filter_doesnt_round_a_long_id(tmp_path):
    p = tmp_path / "ids.csv"
    p.write_text("id\n09007199254740992\n09007199254740993\n" + "0" + "9" * 5000 + "\n", encoding="utf-8")
    out = _call(_adapter(p), "sales_ids_rows", {"filters": [{"column": "id", "op": "eq", "value": 9007199254740993}]})
    assert [r["id"] for r in out["rows"]] == ["09007199254740993"]


@pytest.mark.parametrize("digits", ["9" * 5000, "0" + "9" * 5000])  # more than int() reads
@pytest.mark.parametrize(
    ("sign", "op", "value", "expected"),
    [
        ("", "gt", 5, True),
        ("", "lt", 5, False),
        ("", "gte", 1e308, True),
        ("", "eq", 5, False),
        ("", "ne", 5, True),
        ("", "eq", float("inf"), False),
        ("", "gt", float("nan"), False),
        ("-", "lt", -5, True),
        ("-", "gt", -5, False),
    ],
)
def test_a_number_filter_compares_a_very_long_number(digits, sign, op, value, expected):
    assert matches(sign + digits, op, value) is expected


def test_a_number_filter_reads_past_thousands_of_zeros():
    text = "0" * 5000 + "9007199254740993"
    assert matches(text, "eq", 9007199254740993)
    assert not matches(text, "eq", 9007199254740992)


def test_a_number_filter_is_fast_on_a_long_cell_that_is_almost_a_number():
    started = time.perf_counter()
    assert not matches("1" * 50_000 + "x", "eq", 5)
    assert time.perf_counter() - started < 5  # was about a minute


def test_describe_says_which_columns_keep_leading_zeros(tmp_path, orders_csv):
    p = tmp_path / "customers.csv"
    # 12A makes the code column text anyway, so the note leaves it out.
    p.write_text("name,zip,qty,code\nAnn,02134,1,05\nBob,10001,2.5,12A\n", encoding="utf-8")
    assert _call(_adapter(p), "sales_describe")["sheets"][0]["notes"] == [
        "Read as text to keep leading zeros: zip. Filter with a string to compare text, or with a number to "
        "compare numbers."
    ]
    assert "notes" not in _call(_adapter(orders_csv), "sales_describe")["sheets"][0]


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("0", "integer", 0),
        ("-0", "integer", 0),
        ("+5", "integer", 5),
        ("100", "integer", 100),
        ("0.5", "number", 0.5),
        ("-0.25", "number", -0.25),
        ("0e3", "number", 0.0),
        ("0999-01-02", "date", "0999-01-02"),
        ("00", "string", "00"),
        ("-007", "string", "-007"),
        ("007.50", "string", "007.50"),
        ("00e5", "string", "00e5"),
    ],
)
def test_only_padded_csv_numbers_are_text(tmp_path, text, kind, value):
    p = tmp_path / "one.csv"
    p.write_text(f"name,v\nx,{text}\n", encoding="utf-8")
    a = _adapter(p)
    assert _call(a, "sales_describe")["sheets"][0]["columns"][1] == {"name": "v", "type": kind}
    got = _call(a, "sales_one_rows")["rows"][0]["v"]
    assert got == value and type(got) is type(value)


def test_paging_and_column_selection(orders_csv):
    a = _adapter(orders_csv, max_rows_per_call=2)
    first = _call(a, "sales_orders_rows", {"columns": ["order_id"], "limit": 50})
    assert first["rows"] == [{"order_id": 1001}, {"order_id": 1002}]  # capped at max_rows_per_call
    assert first["next_offset"] == 2 and first["total_matching"] == 4
    second = _call(a, "sales_orders_rows", {"columns": ["order_id"], "offset": 2})
    assert second["rows"] == [{"order_id": 1003}, {"order_id": 1004}] and "next_offset" not in second


def test_semicolon_csv_is_sniffed_and_tsv_uses_tabs(tmp_path):
    semi = tmp_path / "eu.csv"
    semi.write_text("name;city\nAnna;Köln\n", encoding="utf-8")
    assert _call(_adapter(semi), "sales_eu_rows")["rows"] == [{"name": "Anna", "city": "Köln"}]
    tsv = tmp_path / "t.tsv"
    tsv.write_text("a\tb\n1\tx,y\n", encoding="utf-8")
    assert _call(_adapter(tsv), "sales_t_rows")["rows"] == [{"a": 1, "b": "x,y"}]


def test_wrong_encoding_says_how_to_fix(tmp_path):
    p = tmp_path / "latin.csv"
    p.write_bytes("name\nJos\xe9\n".encode("latin-1"))
    with pytest.raises(AdapterError, match="encoding"):
        _adapter(p).discover_tools()
    assert _call(_adapter(p, encoding="latin-1"), "sales_latin_rows")["rows"] == [{"name": "José"}]


def test_max_rows_loaded_cuts_and_says_so(tmp_path):
    p = tmp_path / "big.csv"
    p.write_text("n\n" + "\n".join(str(i) for i in range(50)), encoding="utf-8")
    a = _adapter(p, max_rows_loaded=10)
    out = _call(a, "sales_big_rows", {"limit": 100})
    assert out["total_matching"] == 10 and "max_rows_loaded" in out["note"]
    assert "max_rows_loaded" in _call(a, "sales_describe")["sheets"][0]["notes"][0]


def test_file_changes_are_picked_up(orders_csv):
    a = _adapter(orders_csv)
    assert _call(a, "sales_orders_rows")["total_matching"] == 4
    orders_csv.write_text("order_id,customer\n1,X\n", encoding="utf-8")
    os.utime(orders_csv, ns=(1, 2_000_000_000_000_000_000))
    assert _call(a, "sales_orders_rows")["rows"] == [{"order_id": 1, "customer": "X"}]


# --- Excel ----------------------------------------------------------------------


def test_xlsx_sheets_headers_and_cells(workbook):
    a = _adapter(workbook)
    names = [t.name for t in a.discover_tools()]
    # An empty sheet gets no rows tool; describe still lists it.
    assert names == ["sales_describe", "sales_orders_rows", "sales_customers_rows", "sales_secret_rows"]
    rows = _call(a, "sales_orders_rows")["rows"]
    assert rows[0]["Order ID"] == 1001 and rows[0]["Amount"] == 250.5
    assert rows[0]["Ordered"] == "2026-11-02"
    # Formulas are never evaluated: a workbook saved by openpyxl has no cached value.
    assert rows[0]["Total"] is None
    customers = _call(a, "sales_customers_rows")
    assert customers["columns"] == ["name", "name_2", "column_3", "country"]
    empty = next(s for s in _call(a, "sales_describe")["sheets"] if s["name"] == "Empty")
    assert empty["tool"] is None and empty["row_count"] == 0


def test_sheet_allowlist(workbook):
    a = _adapter(workbook, sheets=["Orders"])
    assert [t.name for t in a.discover_tools()] == ["sales_describe", "sales_orders_rows"]
    assert [s["name"] for s in _call(a, "sales_describe")["sheets"]] == ["Orders"]
    with pytest.raises(AdapterError, match="Unknown tool"):
        _call(a, "sales_secret_rows")


def test_missing_sheet_names_what_exists(workbook):
    with pytest.raises(AdapterError, match="It has: 'Orders'"):
        _adapter(workbook, sheets=["Nope"]).discover_tools()


def test_damaged_workbook_is_a_clear_error(tmp_path):
    p = tmp_path / "broken.xlsx"
    p.write_bytes(b"not a zip")
    with pytest.raises(AdapterError, match="could not be opened as an Excel workbook"):
        _adapter(p).discover_tools()


def test_a_chart_on_its_own_sheet_is_left_out(tmp_path):
    book = openpyxl.Workbook()
    sales = book.active
    sales.title = "Sales"
    for row in (["Region", "Total"], ["North", 10], ["South", 20]):
        sales.append(row)
    chart = BarChart()
    chart.add_data(Reference(sales, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    book.create_chartsheet("Sales chart", 0).add_chart(chart)  # before the data, as Excel puts it
    path = tmp_path / "book.xlsx"
    book.save(path)

    a = _adapter(path)
    assert [t.name for t in a.discover_tools()] == ["sales_describe", "sales_sales_rows"]
    assert [s["name"] for s in _call(a, "sales_describe")["sheets"]] == ["Sales"]
    assert _call(a, "sales_sales_rows")["total_matching"] == 2
    with pytest.raises(AdapterError, match=r"'Sales chart' not found in 'book.xlsx'. It has: 'Sales'\."):
        _adapter(path, sheets=["Sales chart"]).discover_tools()


@pytest.mark.parametrize("sheets", [[], ["Sales chart"]])
def test_a_workbook_with_only_a_chart_is_a_clear_error(tmp_path, sheets):
    book = openpyxl.Workbook()
    book.remove(book.active)
    book.create_chartsheet("Sales chart").add_chart(BarChart())
    path = tmp_path / "book.xlsx"
    book.save(path)
    with pytest.raises(AdapterError, match=r"^'book.xlsx' has no worksheets to read\.$"):
        _adapter(path, sheets=sheets).discover_tools()


def test_file_size_cap(orders_csv):
    with pytest.raises(AdapterError, match="max_file_bytes"):
        _adapter(orders_csv, max_file_bytes=10).discover_tools()


# --- settings and server ----------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        ({"path": "old.xls"}, ".xls"),
        ({"path": "notes.txt"}, "must end in"),
        ({"path": "a.csv", "delimiter": ";;"}, "single character"),
        ({"path": "a.csv", "encoding": "klingon"}, "unknown text encoding"),
        ({"path": "a.xlsx", "sheets": ["A", "A"]}, "unique"),
        ({"path": "a.csv", "max_rows_per_call": 0}, "greater than 0"),
        ({"path": "a.csv", "query": "x"}, "Extra inputs"),
    ],
)
def test_settings_validation(cfg, message):
    with pytest.raises(ValidationError, match=message):
        SpreadsheetAdapterSettings(**cfg)


def test_served_through_the_mcp_server_and_audited(orders_csv, tmp_path):
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig.model_validate({
        "security": {"audit": {"path": str(audit)}},
        "adapters": [{"id": "sales", "type": "spreadsheet", "config": {"path": str(orders_csv)}}],
    }))
    out = asyncio.run(app._dispatch("sales_orders_rows", {"filters": [{"column": "order_id", "op": "eq", "value": 1002}]}))
    assert json.loads(out[0].text)["rows"][0]["customer"] == "Globex"
    events = [json.loads(line)["event"] for line in audit.read_text().splitlines()]
    assert events == ["tool_call_start", "tool_call_success"]
    with pytest.raises(Exception, match="schema validation"):
        asyncio.run(app._dispatch("sales_orders_rows", {"filters": [{"column": "nope", "op": "eq", "value": 1}]}))


# --- legacy2mcp init <file> -------------------------------------------------------


def test_detect_recognises_spreadsheets(tmp_path, workbook, orders_csv):
    from legacy2mcp import detect

    assert detect.detect(str(workbook)).kind == "spreadsheet"
    assert detect.detect(str(orders_csv)).kind == "spreadsheet"
    old = tmp_path / "old.xls"
    old.write_bytes(b"\xd0\xcf\x11\xe0")
    with pytest.raises(detect.DetectError, match=r"save it as \.xlsx or \.csv"):
        detect.detect(str(old))


def test_init_writes_a_runnable_read_only_config(tmp_path, workbook, capsys):
    from legacy2mcp.cli import main
    from legacy2mcp.config import load_config

    out = tmp_path / "config.yaml"
    main(["init", str(workbook), "--out", str(out), "--no-html-report", "--no-chat"])
    err = capsys.readouterr().err
    assert "Detected: Spreadsheet (Excel workbook)" in err
    assert "spreadsheet adapter, 4 tool source(s)" in err  # 3 non-empty sheets + describe
    text = out.read_text()
    assert "_spreadsheet_sheets" not in text and "_spreadsheet_tools" not in text
    # init writes an absolute path, so there's nothing to review about it.
    assert "keep the path valid" not in text
    cfg = load_config(str(out))
    app = Legacy2McpApp(cfg)
    names = {name for name in app._tools}
    assert {"sales_describe", "sales_orders_rows", "sales_customers_rows"} <= names
    # init lists exactly the tools the server will expose, so `inspect` isn't needed to see them.
    listed = {line.split()[1] for line in err.splitlines() if line.startswith("  - ")}
    assert listed == names - {"describe_capabilities"}  # the server's own built-in tool
    assert "Next: paste the client config below" in err
    assert "Next: legacy2mcp inspect" not in err


def test_init_on_a_damaged_workbook_fails_before_writing(tmp_path, capsys):
    from legacy2mcp.cli import main

    bad = tmp_path / "bad.xlsx"
    bad.write_bytes(b"nope")
    out = tmp_path / "config.yaml"
    with pytest.raises(SystemExit):
        main(["init", str(bad), "--out", str(out), "--no-html-report", "--no-chat"])
    assert "could not be opened as an Excel workbook" in capsys.readouterr().err
    assert not out.exists()

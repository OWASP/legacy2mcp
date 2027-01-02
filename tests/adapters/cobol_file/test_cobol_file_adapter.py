"""The read-only COBOL data file adapter (#586). Every data file is built here, from made-up values."""

from __future__ import annotations

import asyncio
import json
import os
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.cobol_file.adapter import CobolFileAdapter
from legacy2mcp.config import CobolFileAdapterSettings, Legacy2McpConfig, load_config
from legacy2mcp.copybook import encode_record, parse_copybook
from legacy2mcp.server import Legacy2McpApp

COPYBOOK = """\
       01  CUSTOMER-REC.
           05  CUST-ID             PIC 9(4).
           05  CUST-NAME           PIC X(10).
           05  CUST-ADDR.
               10  CITY            PIC X(8).
               10  FILLER          PIC X(2).
           05  BALANCE             PIC S9(15)V99 COMP-3.
           05  POINTS              PIC S9(18) COMP.
           05  MONTHLY             PIC S9(3)V99 OCCURS 2 TIMES.
"""
BALANCE = slice(24, 33)
BOOK = parse_copybook(COPYBOOK)


def record(cust_id: int, name: str, city: str, balance: str, points: int = 0, encoding: str = "cp037") -> bytes:
    values = {"CUST-ID": cust_id, "CUST-NAME": name, "CUST-ADDR.CITY": city, "BALANCE": balance, "POINTS": points,
              "MONTHLY": ["1.5", "-2"]}
    return encode_record(BOOK, values, encoding)


RECORDS = [
    record(1, "Asha", "Pune", "100.10", 999999999999999999),
    record(2, "Bruno", "Porto", "-0.05", 999999999999999998),
    record(3, "Chen", "Taipei", "100000000000000.01"),
    record(4, "Divya", "Pune", "100000000000000.02"),
]


@pytest.fixture
def files(tmp_path) -> Path:
    (tmp_path / "CUSTOMER.cpy").write_text(COPYBOOK, encoding="utf-8")
    (tmp_path / "CUST.dat").write_bytes(b"".join(RECORDS))
    return tmp_path


def adapter(folder: Path, **config) -> CobolFileAdapter:
    config = {"copybook": str(folder / "CUSTOMER.cpy"), "data": str(folder / "CUST.dat"), **config}
    return CobolFileAdapter("customers", CobolFileAdapterSettings(**config))


def call(target: CobolFileAdapter, tool: str, **arguments):
    return asyncio.run(target.invoke(f"customers_{tool}", arguments))


def ids(result) -> list[int]:
    return [row["CUST-ID"] for row in result["rows"]]


def broken_balance(raw: bytes) -> bytes:
    return raw[:BALANCE.start] + b"\x40" * 9 + raw[BALANCE.stop:]


# --- tools ----------------------------------------------------------------------


def test_tools_and_schema(files):
    describe, rows = adapter(files).discover_tools()
    assert (describe.name, rows.name) == ("customers_describe", "customers_rows")
    assert all(t.input_schema["additionalProperties"] is False for t in (describe, rows))
    assert all(t.metadata["side_effect"] == "read" for t in (describe, rows))
    properties = rows.input_schema["properties"]
    assert properties["fields"]["items"]["enum"] == [
        "CUST-ID", "CUST-NAME", "CUST-ADDR.CITY", "BALANCE", "POINTS", "MONTHLY"]
    assert "MONTHLY" not in properties["filters"]["items"]["properties"]["column"]["enum"]
    assert properties["limit"]["maximum"] == 200


def test_describe(files):
    out = call(adapter(files), "describe")
    assert (out["record_length"], out["record_count"], out["invalid_record_count"]) == (51, 4, 0)
    assert out["fields"][3] == {"name": "BALANCE", "type": "string", "pic": "S9(15)V99", "usage": "COMP-3",
                                "format": "decimal", "offset": 24, "length": 9}
    assert out["fields"][5] == {"name": "MONTHLY", "type": "array", "item_type": "string", "occurs": 2,
                                "pic": "S9(3)V99", "usage": "DISPLAY", "format": "decimal", "offset": 41, "length": 10}


def test_rows_are_typed_and_decimals_are_exact_strings(files):
    out = call(adapter(files), "rows", limit=1)
    assert out["rows"] == [{
        "CUST-ID": 1, "CUST-NAME": "Asha", "CUST-ADDR.CITY": "Pune", "BALANCE": "100.10",
        "POINTS": 999999999999999999, "MONTHLY": ["1.50", "-2.00"],
    }]
    assert (out["total_matching"], out["returned"], out["next_offset"]) == (4, 1, 1)


def test_repeated_groups_and_small_decimals(tmp_path):
    (tmp_path / "CUSTOMER.cpy").write_text(
        "01 R.\n 05 LINES OCCURS 2.\n  10 SKU PIC X(2).\n  10 RATE PIC SV9(8) COMP-3.\n", encoding="utf-8")
    book = parse_copybook((tmp_path / "CUSTOMER.cpy").read_text(encoding="utf-8"))
    lines = [{"SKU": "A", "RATE": Decimal("0.00000001")}, {"SKU": "B", "RATE": Decimal("-0.5")}]
    (tmp_path / "CUST.dat").write_bytes(encode_record(book, {"LINES": lines}, "cp037"))
    target = adapter(tmp_path)
    # Not "1E-8", and nothing in this record can be filtered.
    assert call(target, "rows")["rows"] == [{"LINES": [{"SKU": "A", "RATE": "0.00000001"},
                                                       {"SKU": "B", "RATE": "-0.50000000"}]}]
    assert "filters" not in target.discover_tools()[1].input_schema["properties"]
    (described,) = call(target, "describe")["fields"]
    assert (described["item_type"], described["item_length"], described["length"]) == ("object", 7, 14)
    assert [f["offset"] for f in described["fields"]] == [0, 2]


@pytest.mark.parametrize(("field", "op", "value", "expected"), [
    ("CUST-NAME", "eq", "asha", [1]),
    ("CUST-NAME", "contains", "n", [2, 3]),
    ("CUST-ADDR.CITY", "ne", "Pune", [2, 3]),
    ("CUST-ID", "gte", 3, [3, 4]),
    ("CUST-ID", "eq", "0002", [2]),
    ("BALANCE", "lt", 0, [2]),
    ("BALANCE", "eq", 100.1, [1]),
    ("BALANCE", "eq", "100.1", [1]),
    ("BALANCE", "ne", "100.100", [2, 3, 4]),
    ("BALANCE", "contains", ".0", [2, 3, 4]),
    ("BALANCE", "eq", None, []),
    ("BALANCE", "ne", None, [1, 2, 3, 4]),
    # As floats, each of these pairs is one and the same number.
    ("BALANCE", "gt", "100000000000000.01", [4]),
    ("BALANCE", "eq", "100000000000000.01", [3]),
    ("POINTS", "eq", 999999999999999998, [2]),
    ("POINTS", "gt", "999999999999999998", [1]),
])
def test_filters(files, field, op, value, expected):
    assert ids(call(adapter(files), "rows", filters=[{"column": field, "op": op, "value": value}])) == expected


@pytest.mark.parametrize("value", ["ten", "", "NaN", "Infinity", True])
def test_a_number_field_needs_a_number(files, value):
    with pytest.raises(AdapterError, match="'BALANCE' needs a number"):
        call(adapter(files), "rows", filters=[{"column": "BALANCE", "op": "gt", "value": value}])


def test_paging_and_field_selection(files):
    out = call(adapter(files, max_rows_per_call=2), "rows", fields=["CUST-ID"], limit=100, offset=1)
    assert out["rows"] == [{"CUST-ID": 2}, {"CUST-ID": 3}]
    assert out["next_offset"] == 3
    last = call(adapter(files), "rows", filters=[{"column": "CUST-ADDR.CITY", "op": "eq", "value": "Pune"}], offset=1)
    assert ids(last) == [4] and last["total_matching"] == 2 and "next_offset" not in last


def test_unknown_names_are_clear_errors(files):
    target = adapter(files)
    with pytest.raises(AdapterError, match="Unknown field 'NOPE'"):
        call(target, "rows", fields=["NOPE"])
    with pytest.raises(AdapterError, match="is an array"):
        call(target, "rows", filters=[{"column": "MONTHLY", "op": "eq", "value": 1}])
    with pytest.raises(AdapterError, match="Unknown tool"):
        call(target, "delete")


# --- data that doesn't fit --------------------------------------------------------


def test_an_invalid_value_is_null_with_a_note_and_is_counted(files):
    (files / "CUST.dat").write_bytes(RECORDS[0] + broken_balance(RECORDS[1]) + RECORDS[2])
    target = adapter(files)
    good, bad, _ = call(target, "rows")["rows"]
    assert "_notes" not in good
    assert bad["BALANCE"] is None and bad["CUST-NAME"] == "Bruno"
    assert bad["_notes"] == ["BALANCE isn't a valid packed decimal (COMP-3)"]
    assert call(target, "describe")["invalid_record_count"] == 1
    assert ids(call(target, "rows", filters=[{"column": "BALANCE", "op": "eq", "value": None}])) == [2]
    assert ids(call(target, "rows", filters=[{"column": "BALANCE", "op": "lt", "value": 5}])) == []


def test_a_record_length_mismatch_is_an_error_not_shifted_rows(files):
    (files / "CUST.dat").write_bytes(b"".join(RECORDS)[:-1])
    with pytest.raises(AdapterError, match="203 bytes isn't a whole number of 51-byte records"):
        adapter(files).discover_tools()


def rdw(data: bytes) -> bytes:
    return (len(data) + 4).to_bytes(2, "big") + b"\0\0" + data


def test_variable_records(files):
    (files / "CUST.dat").write_bytes(b"".join(map(rdw, RECORDS)))
    target = adapter(files, record_format="variable")
    assert ids(call(target, "rows")) == [1, 2, 3, 4]
    assert call(target, "describe")["record_count"] == 4


@pytest.mark.parametrize(("data", "message"), [
    (rdw(RECORDS[0]) + rdw(RECORDS[1][:-3]), "record 2 has 48 bytes of data, but the copybook describes 51"),
    (rdw(RECORDS[0]) + b"\0", r"Record 2 of 'CUST.dat' \(byte 55\)"),
    (rdw(RECORDS[0])[:-1], "Record 1"),
    (b"\0\0\0\0" + RECORDS[0], "Record 1"),
    (b"\0\x37\x01\0" + RECORDS[0], "spanned records aren't supported"),
])
def test_bad_variable_records(files, data, message):
    (files / "CUST.dat").write_bytes(data)
    with pytest.raises(AdapterError, match=message):
        adapter(files, record_format="variable").discover_tools()


def test_an_ascii_file_and_an_empty_file(files):
    (files / "CUST.dat").write_bytes(record(7, "Eve", "Rome", "-1.25", encoding="ascii"))
    (row,) = call(adapter(files, encoding="ascii"), "rows")["rows"]
    assert (row["CUST-ID"], row["CUST-NAME"], row["BALANCE"], row["MONTHLY"]) == (7, "Eve", "-1.25", ["1.50", "-2.00"])
    (files / "CUST.dat").write_bytes(b"")
    assert call(adapter(files), "rows")["rows"] == []


def test_an_unsupported_copybook_names_the_file_and_line(files):
    (files / "CUSTOMER.cpy").write_text("01 R.\n 05 A PIC X.\n 05 B REDEFINES A PIC 9.\n", encoding="utf-8")
    with pytest.raises(AdapterError, match="'CUSTOMER.cpy': Copybook line 3: REDEFINES"):
        adapter(files).discover_tools()


# --- files ------------------------------------------------------------------------


def test_changes_to_either_file_are_picked_up(files):
    target = adapter(files)
    assert call(target, "describe")["record_count"] == 4
    (files / "CUST.dat").write_bytes(RECORDS[0])
    assert call(target, "describe")["record_count"] == 1
    (files / "CUSTOMER.cpy").write_text(COPYBOOK.replace("CUST-NAME", "FULL-NAME"), encoding="utf-8")
    os.utime(files / "CUSTOMER.cpy", ns=(1, 1))
    assert call(target, "rows")["rows"][0]["FULL-NAME"] == "Asha"


def test_size_limits_are_checked_before_reading(files, monkeypatch):
    target = adapter(files, max_file_bytes=100)
    monkeypatch.setattr("legacy2mcp.adapters.cobol_file.adapter._read", lambda *_: pytest.fail("the file was read"))
    with pytest.raises(AdapterError, match=r"204 bytes, over max_file_bytes \(100\)"):
        target.discover_tools()
    (files / "CUSTOMER.cpy").write_text(" " * (1024 * 1024 + 1), encoding="utf-8")
    with pytest.raises(AdapterError, match="over the limit for a copybook"):
        adapter(files).discover_tools()


@pytest.mark.parametrize("key", ["copybook", "data"])
def test_a_missing_file_or_a_folder_is_a_clear_error(files, key):
    with pytest.raises(AdapterError, match="'nope' could not be found"):
        adapter(files, **{key: str(files / "nope")}).discover_tools()
    (files / "folder").mkdir()
    with pytest.raises(AdapterError, match="'folder' is not a file"):
        adapter(files, **{key: str(files / "folder")}).discover_tools()


def symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:  # Windows without the right to create links
        pytest.skip("this account can't create symlinks")


@pytest.mark.parametrize(("key", "name"), [("copybook", "CUSTOMER.cpy"), ("data", "CUST.dat")])
def test_a_symlink_cannot_leave_the_folder(files, tmp_path_factory, key, name):
    outside = tmp_path_factory.mktemp("outside") / name
    outside.write_bytes((files / name).read_bytes())
    symlink(files / "link", outside)
    with pytest.raises(AdapterError, match="'link' is a link to a file outside its folder") as caught:
        adapter(files, **{key: str(files / "link")}).discover_tools()
    assert str(outside.parent) not in str(caught.value)


def test_a_file_swapped_for_a_symlink_while_running_is_refused(files, tmp_path_factory):
    target = adapter(files)
    assert len(call(target, "rows")["rows"]) == 4
    outside = tmp_path_factory.mktemp("outside") / "other.dat"
    outside.write_bytes(RECORDS[0])
    (files / "CUST.dat").unlink()
    symlink(files / "CUST.dat", outside)
    with pytest.raises(AdapterError, match="outside its folder"):
        call(target, "rows")


def test_a_symlink_inside_the_folder_works(files):
    symlink(files / "latest.dat", files / "CUST.dat")
    assert len(call(adapter(files, data=str(files / "latest.dat")), "rows")["rows"]) == 4


@pytest.mark.parametrize(("config", "message"), [
    ({"copybook": " "}, "must not be blank"),
    ({"encoding": "utf-8"}, "more than one byte"),
    ({"encoding": "ebcdic"}, "unknown text encoding"),
    ({"record_format": "blocked"}, "'fixed' or 'variable'"),
    ({"max_rows_per_call": 0}, "greater than 0"),
    ({"allow_write_operations": True}, "Extra inputs"),
])
def test_settings_validation(config, message):
    with pytest.raises(ValidationError, match=message):
        CobolFileAdapterSettings(**{"copybook": "a.cpy", "data": "a.dat", **config})


def test_served_through_the_mcp_server_and_audited(files, tmp_path):
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(Legacy2McpConfig.model_validate({
        "security": {"audit": {"path": str(audit)}},
        "adapters": [{"id": "customers", "type": "cobol_file",
                      "config": {"copybook": str(files / "CUSTOMER.cpy"), "data": str(files / "CUST.dat")}}],
    }))
    wanted = {"filters": [{"column": "BALANCE", "op": "eq", "value": "100.10"}]}
    out = asyncio.run(app._dispatch("customers_rows", wanted))
    assert json.loads(out[0].text)["rows"][0]["BALANCE"] == "100.10"
    assert [json.loads(line)["event"] for line in audit.read_text().splitlines()] == [
        "tool_call_start", "tool_call_success"]
    with pytest.raises(Exception, match="schema validation"):
        asyncio.run(app._dispatch("customers_rows", {"fields": ["NOPE"]}))


# --- legacy2mcp init <copybook> --data <file> ---------------------------------------


def init(files: Path, *extra: str) -> Path:
    from legacy2mcp.cli import main

    out = files / "config.yaml"
    main(["init", str(files / "CUSTOMER.cpy"), *extra, "--out", str(out), "--no-html-report", "--no-chat"])
    return out


@pytest.mark.parametrize("record_format", ["fixed", "variable"])
def test_init_writes_a_runnable_read_only_config(files, capsys, record_format):
    if record_format == "variable":
        (files / "CUST.dat").write_bytes(b"".join(map(rdw, RECORDS)))
    out = init(files, "--data", str(files / "CUST.dat"))
    err = capsys.readouterr().err
    assert "Detected: COBOL copybook" in err
    assert "Read-only tools:" in err and "Next: paste the client config below" in err
    listed = {line.split()[1] for line in err.splitlines() if line.startswith("  - ")}
    assert listed == {"customer_describe", "customer_rows"}
    config = load_config(str(out))
    assert config.adapters[0].config["record_format"] == record_format
    assert listed <= set(Legacy2McpApp(config)._tools)
    assert "encoding: cp037 (EBCDIC" in out.read_text(encoding="utf-8")
    assert "isn't valid" not in out.read_text(encoding="utf-8")


def test_init_says_when_values_are_not_valid(files):
    (files / "CUST.dat").write_bytes(RECORDS[0] + broken_balance(RECORDS[1]))
    text = init(files, "--data", str(files / "CUST.dat")).read_text(encoding="utf-8")
    assert "1 of 2 records have a value" in text


def test_init_fails_before_writing(files, capsys):
    with pytest.raises(SystemExit):
        init(files)
    assert "add the data file" in capsys.readouterr().err
    (files / "CUST.dat").write_bytes(b"short")
    with pytest.raises(SystemExit):
        init(files, "--data", str(files / "CUST.dat"))
    assert "doesn't match its copybook" in capsys.readouterr().err
    assert not (files / "config.yaml").exists()


def test_init_refuses_data_with_another_target(files, capsys):
    from legacy2mcp.cli import main

    (files / "orders.csv").write_text("id\n1\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["init", str(files / "orders.csv"), "--data", str(files / "CUST.dat"), "--no-chat"])
    assert "--data needs a COBOL copybook" in capsys.readouterr().err

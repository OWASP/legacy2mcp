"""The starter cases of `legacy2mcp eval` against the tools they are about."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from legacy2mcp import cli
from legacy2mcp.adapters.spreadsheet.adapter import SpreadsheetAdapter
from legacy2mcp.config import SpreadsheetAdapterSettings, load_config
from legacy2mcp.evals.cases import load_cases
from legacy2mcp.evals.providers import ToolCall
from legacy2mcp.evals.scoring import problem_with
from legacy2mcp.evals.toolset import build_toolset

ROOT = Path(__file__).resolve().parents[1]
SHEET = ("examples/spreadsheet/config.template.yaml", "examples/spreadsheet/eval/cases.yaml")
PETSTORE = ("examples/rest/config.petstore.yaml", "examples/rest/eval/cases.yaml")
ROWS = "orders_orders_rows"


@pytest.fixture(autouse=True)
def repository_root(monkeypatch):
    monkeypatch.chdir(ROOT)  # the example configs name files from here


@pytest.fixture
def adapter():
    return SpreadsheetAdapter("orders", SpreadsheetAdapterSettings(path="examples/spreadsheet/orders.csv"))


def load(example):
    case_file = load_cases(Path(example[1]))
    return build_toolset(load_config(example[0]), case_file, Path(example[1]).parent), case_file.cases


# The model read all the orders instead of saying that it can't add one.
SHEET_FAILS = [("Add a new open order for Hooli, amount 50.00.", {"name": ROWS, "arguments": {}})]


@pytest.mark.parametrize("example, fails", [(SHEET, SHEET_FAILS), (PETSTORE, [])])
def test_example_replays(example, fails, capsys):
    """The recorded answers, scored again: no other case may start to fail, or to pass."""
    with pytest.raises(SystemExit) as stopped:
        cli.main(["eval", "--config", example[0], "--cases", example[1], "--json"])
    printed = capsys.readouterr()
    assert stopped.value.code != 2, printed.err
    results = json.loads(printed.out)["cases"]
    assert [(case["ask"], case["call"]) for case in results if not case["passed"]] == fails
    assert stopped.value.code == (1 if fails else 0)


async def test_the_describe_fixture_is_what_the_adapter_returns(adapter):
    fixture = json.loads(Path("examples/spreadsheet/eval/describe.json").read_text(encoding="utf-8"))
    assert fixture == await adapter.invoke("orders_describe", {})


def one(column, ops, values):
    return [{"column": column, "op": op, "value": value} for op in ops for value in values]


# What each question is about, and the filters that ask for it in other words.
SAME_ROWS = {
    "Which paid orders are over 1000?": ([1003], [
        filters for status in one("status", ("eq", "contains"), ("paid", "Paid"))
        for amount in one("amount", ("gt",), (1000, 1000.0, "1000"))
        for filters in ([status, amount], [amount, status])
    ]),
    "Show me order 1002.": ([1002], [[f] for f in one("order_id", ("eq", "contains"), (1002, "1002"))]),
    "List all orders from Acme Corp.": ([1001, 1004], [
        [f] for f in one("customer", ("eq", "contains"), ("Acme Corp", "acme corp"))
        + one("customer", ("contains",), ("Acme", "acme"))
    ]),
    "Which orders were placed on or after 2026-12-01?": ([1003, 1004], [
        [f] for f in one("ordered_on", ("gte",), ("2026-12-01",)) + one("ordered_on", ("gt",), ("2026-11-30",))
    ]),
}


async def test_starter_cases_accept_every_wording_that_returns_the_right_rows(adapter):
    """Run on the real adapter: the accepted alternatives return the right rows, and
    the other ways to ask for those rows are accepted."""
    toolset, cases = load(SHEET)
    scored = [case for case in cases if case.expect_tool]
    assert [case.ask for case in scored] == list(SAME_ROWS)
    for case in scored:
        order_ids, wordings = SAME_ROWS[case.ask]
        for arguments in [*case.expect_args, *({"filters": filters} for filters in wordings)]:
            rows = (await adapter.invoke(ROWS, arguments))["rows"]
            assert [row["order_id"] for row in rows] == order_ids, arguments
            for extra in ({}, {"columns": ["order_id"]}, {"limit": 100}):
                call = ToolCall(name=ROWS, arguments={**arguments, **extra})
                assert problem_with(call, case, toolset) is None, call

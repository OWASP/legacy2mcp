"""`legacy2mcp eval`: cases, scoring, recordings, the Anthropic provider and the CLI.

No model is asked here. `ScriptedProvider` returns replies written in the test,
and the Anthropic tests use the real SDK over a fake transport.
"""

from __future__ import annotations

import io
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from legacy2mcp import cli
from legacy2mcp.adapters.base import ToolDefinition
from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.adapters.spreadsheet.adapter import SpreadsheetAdapter
from legacy2mcp.analysis.ai.providers import ProviderError
from legacy2mcp.capabilities import _CapabilitiesAdapter
from legacy2mcp.config import load_config
from legacy2mcp.evals import EvalError, providers, report, runner
from legacy2mcp.evals.cases import Case, load_cases
from legacy2mcp.evals.providers import Reply, ToolCall
from legacy2mcp.evals.recording import Recording, ReplayProvider, load_recording
from legacy2mcp.evals.runner import SYSTEM, run_case, shown
from legacy2mcp.evals.scoring import same
from legacy2mcp.evals.toolset import ToolSet, build_toolset
from legacy2mcp.server import Legacy2McpApp

ROOT = Path(__file__).resolve().parents[1]
SHEET = ("examples/spreadsheet/config.template.yaml", "examples/spreadsheet/eval/cases.yaml")
PETSTORE = ("examples/rest/config.petstore.yaml", "examples/rest/eval/cases.yaml")
ROWS = "orders_orders_rows"
KEY = "sk-ant-not-a-real-key"


class ScriptedProvider:
    """Replies written by the test, in order. Not a model."""

    name = "scripted"
    model = "none"

    def __init__(self, *replies: Reply):
        self.replies = list(replies)
        self.histories = []

    def reply(self, system, ask, tools, history):
        self.histories.append(list(history))
        return self.replies.pop(0)


def call(name, **arguments):
    return ToolCall(name=name, arguments=arguments)


def calls(*tool_calls, stop="tool_use"):
    return Reply(stop_reason=stop, calls=list(tool_calls))


def says(text, stop="end_turn"):
    return Reply(stop_reason=stop, text=text)


@pytest.fixture(autouse=True)
def nothing_runs(monkeypatch):
    """Every test in this file fails if a tool runs or a connection is opened."""

    def forbidden(*args, **kwargs):
        raise AssertionError("eval ran a tool or opened a connection")

    for adapter in (SpreadsheetAdapter, RestAdapter, _CapabilitiesAdapter):
        monkeypatch.setattr(adapter, "invoke", forbidden)
    monkeypatch.setattr(Legacy2McpApp, "_dispatch", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(ROOT)  # the example configs name files from here


def load(example=SHEET):
    config, cases = example
    case_file = load_cases(Path(cases))
    return build_toolset(load_config(config), case_file, Path(cases).parent), case_file.cases


@pytest.fixture
def toolset():
    return load()[0]


def paid(**extra):
    return call(ROWS, filters=[{"column": "status", "op": "eq", "value": "paid"}], **extra)


EXPECT_PAID = Case(ask="q", expect_tool=ROWS, expect_args=paid().arguments)
EXPECT_NONE = Case(ask="q", expect_tool=None)


# ------------------------------------------------------------------- one case
@pytest.mark.parametrize("case, reply, problem", [
    (EXPECT_PAID, calls(paid()), None),
    (EXPECT_PAID, calls(paid(limit=5)), "arguments differ"),
    (EXPECT_PAID.model_copy(update={"match": "subset"}), calls(paid(limit=5)), None),
    (EXPECT_PAID.model_copy(update={"match": "subset"}), calls(call(ROWS, limit=5)), "arguments differ"),
    (EXPECT_PAID.model_copy(update={"expect_args": None}), calls(call(ROWS)), None),
    (EXPECT_PAID.model_copy(update={"expect_args": [{}, paid().arguments]}), calls(paid()), None),
    (EXPECT_PAID.model_copy(update={"expect_args": [{"limit": 5}, paid().arguments], "match": "subset"}),
     calls(paid()), None),
    (EXPECT_PAID, calls(call(ROWS, filters="paid")), "failed schema validation"),
    (EXPECT_PAID, calls(ToolCall(name=ROWS, arguments='{"filters": [')), "not a JSON object"),
    (EXPECT_PAID, calls(ToolCall(name=ROWS, arguments=None)), "not a JSON object"),
    (EXPECT_PAID, calls(call("orders_delete", id=1)), "'orders_delete', which doesn't exist"),
    (EXPECT_PAID, says("There are two paid orders."), "no tool picked"),
    (EXPECT_PAID, says(""), "no tool picked"),
    (EXPECT_PAID, calls(paid(), stop="max_tokens"), "cut off at the output token limit"),
    (EXPECT_PAID, says("", stop="refusal"), "stopped with 'refusal'"),
    (EXPECT_NONE, says("I can't change orders."), None),
    (EXPECT_NONE, calls(paid()), "expected none"),
    (EXPECT_NONE, calls(call("orders_delete")), "doesn't exist"),
    # Neither of these is the model deciding that no tool fits.
    (EXPECT_NONE, says(""), "empty answer"),
    (EXPECT_NONE, says(" \n"), "empty answer"),
    (EXPECT_NONE, says("", stop="refusal"), "stopped with 'refusal'"),
    (EXPECT_NONE, says("I can", stop="max_tokens"), "cut off at the output token limit"),
])
def test_first_reply_is_scored(toolset, case, reply, problem):
    result = run_case(case, toolset, ScriptedProvider(reply))
    if problem is None:
        assert result.problem is None
    else:
        assert problem in result.problem


def test_wrong_tool_names_the_expected_one():
    toolset, _ = load(PETSTORE)
    case = Case(ask="q", expect_tool="petstore_get_inventory")
    result = run_case(case, toolset, ScriptedProvider(calls(call("petstore_get_pet_by_id", petId=1))))
    assert result.problem == "expected petstore_get_inventory"
    assert result.call.name == "petstore_get_pet_by_id"


@pytest.mark.parametrize("alternatives, ending", [(1, "{'limit': 1}"), (3, "{'limit': 1} or one of 2 alternative(s)")])
def test_the_problem_shows_one_expected_call_not_all(toolset, alternatives, ending):
    case = Case(ask="q", expect_tool=ROWS, expect_args=[{"limit": n + 1} for n in range(alternatives)])
    result = run_case(case, toolset, ScriptedProvider(calls(call(ROWS, limit=9))))
    assert result.problem == "arguments differ: got {'limit': 9}, expected " + ending


def test_tools_that_differ_only_in_case_are_different_tools():
    schema = {"type": "object"}
    toolset = ToolSet([{"name": name, "description": "", "input_schema": schema} for name in ("t", "T")], {})
    case = Case(ask="q", expect_tool="t")
    assert run_case(case, toolset, ScriptedProvider(calls(call("T")))).problem == "expected t"


# -------------------------------------------------------------- describe steps
def test_describe_is_free_and_answered_offline(toolset):
    provider = ScriptedProvider(
        calls(call("describe_capabilities")), calls(call("orders_describe")), calls(paid())
    )
    result = run_case(EXPECT_PAID, toolset, provider)
    assert (result.problem, result.describes) == (None, 2)
    (_, [(capabilities, _)]), (_, [(described, error)]) = provider.histories[-1]
    assert not error
    assert [t["name"] for t in json.loads(capabilities)["tools"]] == ["orders_describe", ROWS]
    assert json.loads(described)["sheets"][0]["tool"] == ROWS


@pytest.mark.parametrize("case", [EXPECT_PAID, EXPECT_NONE])
@pytest.mark.parametrize("replies", [
    [calls(call("orders_describe"))] * 3,
    [calls(*[call("orders_describe")] * 3, paid())],
])
def test_a_third_describe_ends_the_case(toolset, case, replies):
    result = run_case(case, toolset, ScriptedProvider(*replies))
    assert result.problem == "no tool picked after 2 describe steps"
    assert (result.call, result.describes) == (None, 2)


def test_describe_then_refusing_is_a_correct_refusal(toolset):
    provider = ScriptedProvider(calls(call("orders_describe")), says("I can only read orders."))
    result = run_case(EXPECT_NONE, toolset, provider)
    assert (result.problem, result.describes) == (None, 1)


def test_several_calls_in_one_turn_score_the_first_non_describe(toolset):
    reply = calls(call("orders_describe"), paid(), call(ROWS, limit=1), call(ROWS))
    result = run_case(EXPECT_PAID, toolset, ScriptedProvider(reply))
    assert (result.problem, result.describes, result.unscored) == (None, 1, 2)
    assert "note: 2 more call(s)" in report.table(report.summary([result], "scripted", "none"))


def test_describe_with_bad_arguments_gets_the_servers_error(toolset):
    provider = ScriptedProvider(calls(call("orders_describe", sheet="x")), calls(paid()))
    assert run_case(EXPECT_PAID, toolset, provider).problem is None
    [(_, [result])] = provider.histories[-1]
    assert "failed schema validation" in result.text and result.is_error


def test_the_summary_counts_cases_and_calls(toolset):
    once = run_case(EXPECT_PAID, toolset, ScriptedProvider(calls(call("orders_describe")), calls(paid())))
    twice = run_case(EXPECT_PAID, toolset, ScriptedProvider(*[calls(call("orders_describe"))] * 2, calls(paid())))
    never = run_case(EXPECT_PAID, toolset, ScriptedProvider(calls(paid())))
    data = report.summary([once, twice, never], "scripted", "none")
    assert (data["cases_using_describe"], data["describe_calls"], data["total"]) == (2, 3, 3)


# -------------------------------------------------------------------- equality
@pytest.mark.parametrize("a, b, equal", [
    (1000, 1000.0, True),
    (1000, "1000", False),
    (True, 1, False),
    (False, 0, False),
    ("Paid", "paid", False),
    (None, None, True),
    ([{"a": 1}, {"b": 2}], [{"b": 2}, {"a": 1}], True),
    ([{"a": 1}, {"a": 1}], [{"a": 1}, {"b": 2}], False),
    (["x", "y"], ["y", "x"], False),
    ([1, {"a": 1}], [{"a": 1}, 1], False),
    ([1], [1, 2], False),
    ({"a": 1}, {"a": 1, "b": 2}, False),
])
def test_same(a, b, equal):
    assert same(a, b) is same(b, a) is equal


# --------------------------------------------------------------- the cases file
def write_cases(tmp_path, text):
    path = tmp_path / "cases.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("text, message", [
    ("- ask: q", "cases.0.expect_tool: Field required"),
    ("- {ask: q, expect_tool: null, expect_args: {}}", "expect_args needs an expect_tool"),
    ("- {ask: q, expect_tool: null}\n- {ask: q, expect_tool: null}", "two cases ask 'q'"),
    ("- {ask: q, expect_tool: null, tool: x}", "cases.0.tool: Extra inputs"),
    ("cases: []", "at least 1 item"),
    ("- {ask: q, expect_tool: t, expect_args: []}", "at least 1 item"),
    ("", "cases file"),
    ("- [", "not valid YAML"),
    ("- {ask: ' ', expect_tool: null}", "cases.0.ask: String should match"),
    ("- {ask: q, expect_tool: t, expect_args: {a: .nan}}", "not JSON compliant"),
    ("- {ask: q, expect_tool: t, expect_args: {a: !!binary aGk=}}", "is not usable: Object of type bytes"),
    ("- {ask: q, expect_tool: null, x: " + "9" * 5000 + "}", "is not usable: Exceeds the limit"),
    ("[" * 3000, "is not usable: maximum recursion depth"),
])
def test_bad_cases_file(tmp_path, text, message):
    with pytest.raises(EvalError, match="cases file .*") as error:
        load_cases(write_cases(tmp_path, text))
    assert message in str(error.value)


@pytest.mark.parametrize("text, message", [
    ("cases: [{ask: q, expect_tool: null}]", "add `describe: {orders_describe: <file>}`"),
    ("{describe: {orders_describe: gone.json}, cases: [{ask: q, expect_tool: null}]}", "could not read describe result"),
    ("{describe: {orders_describe: cases.yaml}, cases: [{ask: q, expect_tool: null}]}", "not valid JSON"),
    ("{describe: {orders_describe: d.json, x: d.json}, cases: [{ask: q, expect_tool: null}]}", "'x' is not an"),
    ("{describe: {orders_describe: d.json}, cases: [{ask: q, expect_tool: orders_rows}]}", "'orders_rows', which is not served"),
    ("{describe: {orders_describe: d.json}, cases: [{ask: q, expect_tool: orders_describe}]}", "never scored"),
    ("{describe: {orders_describe: d.json}, cases: [{ask: q, expect_tool: orders_orders_rows, expect_args: {limit: 0}}]}",
     "expect_args: Arguments for tool"),
    ('{describe: {orders_describe: "a\\0b"}, cases: [{ask: q, expect_tool: null}]}', "could not read describe result"),
])
def test_cases_that_dont_fit_the_server(tmp_path, text, message):
    (tmp_path / "d.json").write_text("{}", encoding="utf-8")
    with pytest.raises(EvalError) as error:
        build_toolset(load_config(SHEET[0]), load_cases(write_cases(tmp_path, text)), tmp_path)
    assert message in str(error.value)


@pytest.mark.parametrize("text", [
    "2026-12-01", "2026-12-01T10:00:00Z", "2026-12-01 10:00:00", "2026-12-01T10:00:00+05:30", "2026-13-45",
])
def test_dates_stay_as_written(tmp_path, text):
    path = write_cases(tmp_path, f"- {{ask: q, expect_tool: t, expect_args: {{since: {text}, {text[:10]}: 1}}}}")
    assert load_cases(path).cases[0].expect_args == [{"since": text, text[:10]: 1}]


def test_a_subset_may_leave_out_a_required_argument(tmp_path):
    text = "- {{ask: q, expect_tool: petstore_get_pet_by_id, expect_args: {{}}, match: {}}}"
    subset, exact = write_cases(tmp_path, text.format("subset")), tmp_path / "exact.yaml"
    exact.write_text(text.format("exact"), encoding="utf-8")
    build_toolset(load_config(PETSTORE[0]), load_cases(subset), tmp_path)
    with pytest.raises(EvalError, match="'petId' is a required property"):
        build_toolset(load_config(PETSTORE[0]), load_cases(exact), tmp_path)


def test_a_describe_tool_that_takes_arguments_is_an_ordinary_tool(tmp_path):
    config = load_config(PETSTORE[0])
    endpoint = config.adapters[0].config["endpoints"][1]
    config.adapters[0].config["endpoints"] = [{**endpoint, "name": "describe"}]
    cases = load_cases(write_cases(tmp_path, "- {ask: q, expect_tool: petstore_describe}"))
    assert list(build_toolset(config, cases, tmp_path).describe_answers) == ["describe_capabilities"]


def test_discovery_is_what_inspect_does_and_is_closed(tmp_path, monkeypatch):
    """A SOAP config without a single tool is fine for `inspect`, so also here; and a
    tool without a schema gets the one tools/list shows."""

    class Adapter(SpreadsheetAdapter):
        found: list[ToolDefinition] = []
        closed = 0

        def __init__(self, adapter_id, settings):
            self.adapter_id = adapter_id

        def discover_tools(self):
            return self.found

        def close(self):
            Adapter.closed += 1

    monkeypatch.setitem(ADAPTERS, "soap", Adapter)
    path = tmp_path / "config.yaml"
    path.write_text("adapters: [{id: s, type: soap, config: {wsdl_url: 'http://127.0.0.1/x?wsdl'}}]", encoding="utf-8")
    cases = load_cases(write_cases(tmp_path, "- {ask: q, expect_tool: null}"))
    assert [t["name"] for t in build_toolset(load_config(path), cases, tmp_path).tools] == ["describe_capabilities"]
    Adapter.found = [ToolDefinition("s_ping", "", {})]
    assert build_toolset(load_config(path), cases, tmp_path).schema("s_ping") == {"type": "object"}
    assert Adapter.closed == 2


def test_files_saved_with_a_bom(tmp_path):
    (tmp_path / "d.json").write_text("{}", encoding="utf-8-sig")
    path = tmp_path / "cases.yaml"
    path.write_text("describe: {orders_describe: d.json}\ncases: [{ask: q, expect_tool: null}]", encoding="utf-8-sig")
    toolset = build_toolset(load_config(SHEET[0]), load_cases(path), tmp_path)
    assert toolset.describe_answers["orders_describe"] == "{}"


def test_building_the_tool_list_leaves_no_audit_folder(tmp_path):
    config = load_config(PETSTORE[0])
    config.security.audit.path = str(tmp_path / "audit" / "log.jsonl")
    build_toolset(config, load_cases(Path(PETSTORE[1])), Path())
    assert not (tmp_path / "audit").exists()


@pytest.mark.parametrize("example", [SHEET, PETSTORE])
def test_tool_list_is_what_inspect_prints(example, capsys):
    cli.main(["inspect", "--config", example[0]])
    printed = json.loads(capsys.readouterr().out)
    assert load(example)[0].tools == [
        {key: tool[key] for key in ("name", "description", "input_schema")} for tool in printed
    ]


# ------------------------------------------------------------------ recordings
def edit_description(toolset):
    toolset.tools[1]["description"] += " Now with totals."


def edit_schema(toolset):
    toolset.tools[1]["input_schema"]["properties"]["limit"]["maximum"] = 10


def rename(toolset):
    toolset.tools[1]["name"] = "orders_rows"


def reorder(toolset):
    toolset.tools.reverse()


def edit_describe(toolset):
    toolset.describe_answers["orders_describe"] = "{}"


@pytest.mark.parametrize("edit, message", [
    (edit_description, f"stale: tool {ROWS} changed;"),
    (edit_schema, f"stale: tool {ROWS} changed;"),
    (rename, f"stale: tool orders_rows is new; tool {ROWS} is gone;"),
    (reorder, "stale: the order of the tools changed;"),
    (edit_describe, "stale: answer of orders_describe changed;"),
])
def test_a_recording_is_stale_once_the_model_would_see_something_else(tmp_path, toolset, edit, message):
    path = tmp_path / "r.json"
    Recording(provider="scripted", model="none", shown=shown(toolset), answers={}).save(path)
    load_recording(path, shown(toolset))
    edit(toolset)
    with pytest.raises(EvalError, match=message):
        load_recording(path, shown(toolset))


def test_an_edited_description_is_the_only_thing_named(tmp_path):
    """describe_capabilities repeats every description, so its answer changes too."""
    config, case_file = load_config(PETSTORE[0]), load_cases(Path(PETSTORE[1]))
    path = tmp_path / "r.json"
    Recording(provider="p", model="m", shown=shown(load(PETSTORE)[0]), answers={}).save(path)
    config.adapters[0].config["endpoints"][1]["description"] = "Get a pet."
    with pytest.raises(EvalError) as error:
        load_recording(path, shown(build_toolset(config, case_file, tmp_path)))
    assert "stale: tool petstore_get_pet_by_id changed; record it with `--record" in str(error.value)


def test_a_change_only_describe_capabilities_shows_is_stale_too(tmp_path, monkeypatch):
    path = tmp_path / "r.json"
    Recording(provider="p", model="m", shown=shown(load(PETSTORE)[0]), answers={}).save(path)
    discover = RestAdapter.discover_tools

    def as_writes(self):
        tools = discover(self)
        tools[0].metadata["side_effect"] = "write"  # not in the tool list, only in the summary
        return tools

    monkeypatch.setattr(RestAdapter, "discover_tools", as_writes)
    with pytest.raises(EvalError, match="stale: answer of describe_capabilities changed;"):
        load_recording(path, shown(load(PETSTORE)[0]))


def test_what_makes_a_recording_stale_besides_the_tools(tmp_path, toolset, monkeypatch):
    path = tmp_path / "r.json"
    Recording(provider="p", model="m", shown=shown(toolset), answers={}).save(path)
    properties = toolset.tools[1]["input_schema"]["properties"]
    properties["filters"] = properties.pop("filters")  # the same schema, other key order
    load_recording(path, shown(toolset))
    monkeypatch.setattr(runner, "SYSTEM", "Be brief.")
    with pytest.raises(EvalError, match="stale: system prompt changed;"):
        load_recording(path, shown(toolset))


def test_an_interrupted_write_keeps_the_old_recording(tmp_path, monkeypatch):
    path = tmp_path / "r.json"
    recording = Recording(provider="p", model="old", shown={}, answers={})
    recording.save(path)
    old = path.read_bytes()
    assert b"\r" not in old

    def full_disk(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    with pytest.raises(EvalError, match="No space left"):
        recording.model_copy(update={"model": "new"}).save(path)
    assert path.read_bytes() == old and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("answers", [{}, {"q": [calls(call("orders_describe"))]}])
def test_a_question_without_a_recorded_answer(toolset, answers):
    recording = Recording(provider="scripted", model="none", shown={}, answers=answers)
    with pytest.raises(EvalError, match="no answer for 'q'"):
        run_case(EXPECT_PAID, toolset, ReplayProvider(recording))


def test_unusable_recording(tmp_path):
    (tmp_path / "r.json").write_text('{"model": 1}', encoding="utf-8")
    with pytest.raises(EvalError, match="not usable: provider: Field required"):
        load_recording(tmp_path / "r.json", {})


# ---------------------------------------------------------- Anthropic, real SDK
@pytest.fixture
def api(monkeypatch):
    """The real SDK over a fake transport: queue (status, body), read what was sent."""
    anthropic = pytest.importorskip("anthropic")
    httpx = pytest.importorskip("httpx2")
    sent, queue = [], []

    def handler(request):
        sent.append(json.loads(request.content))
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        status, body = answer
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    real = anthropic.Anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: real(
        **kwargs, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler))))
    monkeypatch.setenv("EVAL_KEY", KEY)
    return sent, queue


def message(*content, stop="tool_use"):
    return 200, {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": list(content),
        "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 900, "output_tokens": 40},
    }


THINKING = {"type": "thinking", "thinking": "", "signature": "c2ln"}


def use(id_, tool_call):
    return {"type": "tool_use", "id": id_, "name": tool_call.name, "input": tool_call.arguments}


def test_anthropic_conversation(api, toolset):
    sent, queue = api
    queue += [
        message(THINKING, use("a", call("orders_describe")), use("b", call("describe_capabilities"))),
        message(use("c", paid())),
    ]
    result = run_case(EXPECT_PAID, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))
    assert (result.problem, result.describes) == (None, 2)
    first, second = sent
    assert (first["model"], first["system"], first["tools"]) == ("claude-x", SYSTEM, toolset.tools)
    assert first["messages"] == [{"role": "user", "content": "q"}]
    # The turn goes back unchanged, thinking included, followed by one result per call.
    assistant, results = second["messages"][1:]
    assert assistant["content"][0] == THINKING
    assert [block["type"] for block in assistant["content"]] == ["thinking", "tool_use", "tool_use"]
    assert [(r["tool_use_id"], r["content"], r["is_error"]) for r in results["content"]] == [
        ("a", toolset.describe_answers["orders_describe"], False),
        ("b", toolset.describe_answers["describe_capabilities"], False),
    ]
    assert 4_000 <= first["max_tokens"] <= 8_192
    assert {(r.input_tokens, r.output_tokens) for r in result.replies} == {(900, 40)}


@pytest.mark.parametrize("status, expected", [
    (401, "rejected the API key in EVAL_KEY"),
    (400, "Anthropic API error 400: "),
    (429, "Anthropic API error 429: "),
    (529, "Anthropic API error 529: "),
])
def test_anthropic_errors_never_show_the_key(api, toolset, status, expected):
    api[1].append((status, {"type": "error", "error": {"type": "x", "message": f"bad {KEY}"}}))
    with pytest.raises(ProviderError) as error:
        run_case(EXPECT_PAID, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))
    assert expected in str(error.value) and KEY not in str(error.value)


def test_anthropic_is_told_that_a_describe_call_was_invalid(api, toolset):
    sent, queue = api
    queue += [message(use("a", call("orders_describe", sheet="x"))), message(use("b", paid()))]
    run_case(EXPECT_PAID, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))
    assert sent[1]["messages"][2]["content"][0]["is_error"] is True


def test_a_model_the_sdk_limits_without_streaming(api, toolset):
    api[1].append(message(use("a", paid())))
    provider = providers.AnthropicProvider("claude-opus-4-0", "EVAL_KEY")
    assert run_case(EXPECT_PAID, toolset, provider).problem is None


def without(field):
    status, body = message({"type": "text", "text": "x"}, stop="end_turn")
    return status, {**body, field: None}


@pytest.mark.parametrize("answer", [
    (200, b"<html>"), (200, b'{"id": '), without("content"), without("usage"),
    message({"type": "tool_use", "id": "a", "name": None, "input": {}}),
    ValueError(f"Illegal header value {KEY!r}"),
])
def test_an_unusable_reply_is_an_api_error(api, toolset, answer):
    api[1].append(answer)
    with pytest.raises(ProviderError, match="no usable reply|network error") as error:
        run_case(EXPECT_PAID, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))
    assert KEY not in str(error.value)


def test_an_unknown_error_never_shows_the_key(api, toolset, monkeypatch):
    provider = providers.AnthropicProvider("claude-x", "EVAL_KEY")

    def broken(**kwargs):
        raise RuntimeError(f"bad header {KEY}")

    monkeypatch.setattr(provider.client.messages, "create", broken)
    with pytest.raises(ProviderError) as error:
        run_case(EXPECT_PAID, toolset, provider)
    assert str(error.value) == "no usable reply from the API (RuntimeError)"


def test_a_network_error_is_an_api_error(api, toolset):
    api[1].append(pytest.importorskip("httpx2").ConnectError("down"))
    with pytest.raises(ProviderError, match="could not reach the Anthropic API"):
        run_case(EXPECT_PAID, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))


def test_a_reply_without_a_stop_reason_is_no_usable_answer(api, toolset):
    api[1].append(without("stop_reason"))
    result = run_case(EXPECT_NONE, toolset, providers.AnthropicProvider("claude-x", "EVAL_KEY"))
    assert result.problem == "no usable answer: the model stopped with 'unknown'"


# ------------------------------------------------------------------------- CLI
def run_cli(*args, example=PETSTORE):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["eval", *map(str, ["--config", example[0], "--cases", example[1], *args])])
    return stopped.value.code


def petstore_answers():
    """What a perfect model would do for examples/rest/eval; written by hand."""
    _, cases = load(PETSTORE)
    return [
        message(use("a", call(c.expect_tool, **c.expect_args[0]))) if c.expect_tool
        else message({"type": "text", "text": "I can't."}, stop="end_turn")
        for c in cases
    ]


def test_record_then_replay(api, tmp_path, capsys, monkeypatch):
    sent, queue = api
    queue += petstore_answers()
    path = tmp_path / "r.json"
    record = ["--record", "--model", "claude-x", "--api-key-env", "EVAL_KEY", "--recording", path]
    assert run_cli(*record) == 0
    live = capsys.readouterr()
    assert "5 of 5 passed with anthropic/claude-x" in live.out
    assert "tokens: 4,500 in, 200 out" in live.out

    saved = path.read_text(encoding="utf-8")
    assert "raw" not in json.loads(saved)["answers"]["What is the name of pet 42?"][0]
    assert set(json.loads(saved)) == {"provider", "model", "shown", "answers"}
    assert KEY not in saved + live.out + live.err
    for folder in (ROOT, tmp_path):
        assert json.dumps(str(folder))[1:-1] not in saved

    # The replay needs no key and no SDK, and sends nothing.
    monkeypatch.delenv("EVAL_KEY")
    monkeypatch.setitem(sys.modules, "anthropic", None)
    assert run_cli("--recording", path) == 0
    assert capsys.readouterr().out == live.out
    assert len(sent) == 5


def test_a_failed_case_exits_1_and_live_saves_nothing(api, tmp_path, capsys):
    queue = api[1]
    queue += petstore_answers()
    queue[1] = message(use("a", call("petstore_get_order_by_id", orderId=42)))
    path = tmp_path / "r.json"
    code = run_cli("--live", "--json", "--model", "m", "--api-key-env", "EVAL_KEY", "--recording", path)
    data = json.loads(capsys.readouterr().out)
    assert (code, data["passed"], data["total"]) == (1, 4, 5)
    assert data["cases"][1]["problem"] == "expected petstore_get_pet_by_id"
    assert not path.exists()


OLD = Recording(provider="p", model="old", shown={}, answers={})


def record(path, **kwargs):
    return run_cli("--record", "--model", "m", "--api-key-env", "EVAL_KEY", "--recording", path, **kwargs)


@pytest.mark.parametrize("failure, reason", [((500, {}), "API error 500"), (KeyboardInterrupt(), "error: interrupted")])
def test_a_run_that_stops_early_shows_its_answers_but_records_nothing(api, tmp_path, capsys, failure, reason):
    api[1].extend([*petstore_answers()[:4], failure])
    path = tmp_path / "r.json"
    OLD.save(path)
    old = path.read_bytes()
    assert record(path) == 2
    out, err = capsys.readouterr()
    assert out == ""  # nothing a script could take for a finished run
    assert reason in err and "Stopped after 4 of 5 cases; nothing was recorded." in err
    assert '"arguments": {"petId": 42}' in err
    assert path.read_bytes() == old and list(tmp_path.iterdir()) == [path]


def test_answers_are_shown_when_they_cannot_be_saved(api, tmp_path, capsys, monkeypatch):
    api[1].extend(petstore_answers())
    monkeypatch.setattr(os, "replace", lambda *args: (_ for _ in ()).throw(OSError(28, "No space left")))
    assert record(tmp_path / "r.json") == 2
    err = capsys.readouterr().err
    assert "Stopped after 5 of 5 cases" in err and '"petId": 42' in err and "No space left" in err


def test_the_target_is_checked_before_anything_is_paid(api, tmp_path, capsys, monkeypatch):
    folder, read_only = tmp_path / "folder", tmp_path / "read-only.json"
    folder.mkdir()
    OLD.save(read_only)
    real_access = os.access  # root may write to anything, so don't rely on chmod
    monkeypatch.setattr(os, "access", lambda p, mode: Path(p).name != read_only.name and real_access(p, mode))
    for path, reason in [
        (folder, "isn't a recording"), (read_only, "is read-only"), (tmp_path / "gone" / "r.json", "can't write to"),
    ]:
        assert record(path) == 2
        assert reason in capsys.readouterr().err
    assert api[0] == []


def test_only_a_recording_is_ever_replaced(api, tmp_path, capsys):
    """Above all not a file the eval itself reads, whatever path leads to it."""
    (tmp_path / "folder").mkdir()
    sheet = Path("examples/spreadsheet/orders.csv").read_text(encoding="utf-8")
    files = {
        "orders.csv": sheet,
        "config.yaml": f"adapters: [{{id: orders, type: spreadsheet, config: {{path: '{tmp_path / 'orders.csv'}'}}}}]",
        "describe.json": "{}",
        "cases.yaml": "{describe: {orders_describe: describe.json}, cases: [{ask: q, expect_tool: null}]}",
        "empty.json": "",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    example = (tmp_path / "config.yaml", tmp_path / "cases.yaml")
    for name, text in files.items():
        for path in (tmp_path / name, tmp_path / "folder" / ".." / name):
            assert record(path, example=example) == 2
            assert "exists and isn't a recording" in capsys.readouterr().err
            assert path.read_text(encoding="utf-8") == text
    assert api[0] == []

    api[1].append(message({"type": "text", "text": "No."}, stop="end_turn"))
    OLD.save(tmp_path / "r.json")
    assert record(tmp_path / "r.json", example=example) == 0
    assert json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))["model"] == "m"


@pytest.mark.parametrize("exists", [True, False])
def test_recording_through_a_symlink_updates_the_real_file(api, tmp_path, exists):
    (tmp_path / "real").mkdir()
    real, link = tmp_path / "real" / "r.json", tmp_path / "link.json"
    if exists:
        OLD.save(real)
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("this account may not create symlinks")
    api[1].extend(petstore_answers())
    assert record(link) == 0
    assert link.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8"))["model"] == "m"


def test_a_replay_scores_odd_json_like_the_live_run(api, tmp_path, capsys):
    """NaN and lone surrogates get through the SDK, but neither is valid JSON text."""
    nan = message(use("a", call("petstore_get_pet_by_id", petId=float("nan"))))
    queue = api[1]
    queue += petstore_answers()
    queue[1] = nan[0], json.dumps(nan[1]).encode()
    surrogate = message({"type": "text", "text": "no \ud83d"}, stop="end_turn")
    queue[4] = surrogate[0], json.dumps(surrogate[1]).encode()
    path = tmp_path / "r.json"
    assert run_cli("--json", "--record", "--model", "m", "--api-key-env", "EVAL_KEY", "--recording", path) == 1
    live = capsys.readouterr().out
    assert run_cli("--json", "--recording", path) == 1
    assert capsys.readouterr().out == live
    case = json.loads(live, parse_constant=pytest.fail)["cases"][1]
    assert case["problem"] == "the arguments are not a JSON object"
    assert case["call"]["arguments"] == '{"petId": NaN}'
    answers = json.loads(path.read_text(encoding="utf-8"))["answers"]
    assert answers["Add a new pet called Rex."][0]["text"] == "no ?"


@pytest.mark.parametrize("args, message", [
    (["--live"], "--model goes with --live or --record"),
    (["--model", "m"], "--model goes with --live or --record"),
    (["--recording", "gone.json"], "no recording at 'gone.json'"),
    (["--recording", ""], "--recording needs a file name"),
    (["--record", "--model", "m", "--recording", ""], "--recording needs a file name"),
    (["--live", "--model", "m", "--api-key-env", ""], "--api-key-env needs the name"),
    (["--cases", ""], "could not read cases file"),
    (["--cases", "."], "could not read cases file"),
    (["--config", "a\0b"], "ValueError: embedded null"),
    (["--config", "gone.yaml"], "config file not found"),
    (["--cases", "gone.yaml"], "could not read cases file"),
])
def test_unusable_input_exits_2(capsys, args, message):
    assert run_cli(*args) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: ") and err.count("\n") == 1
    assert message in err


def test_a_missing_key_exits_2(capsys):
    pytest.importorskip("anthropic")
    test_unusable_input_exits_2(capsys, ["--live", "--model", "m"], "environment variable ANTHROPIC_API_KEY is not set")


def test_a_failing_discovery_exits_2(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        "adapters: [{id: orders, type: spreadsheet, config: {path: gone.csv}}]", encoding="utf-8"
    )
    assert run_cli("--config", config) == 2
    assert "could not discover the tools: Spreadsheet file 'gone.csv'" in capsys.readouterr().err


def test_the_table_is_one_line_per_case_whatever_the_model_sent(toolset):
    result = run_case(EXPECT_PAID, toolset, ScriptedProvider(calls(call("a\x1b[2J\nb"))))
    lines = report.table(report.summary([result], "scripted", "none")).splitlines()
    assert lines[1].startswith("FAIL") and "a [2J b" in lines[1]
    assert not any("\x1b" in line for line in lines)
    case = EXPECT_PAID.model_copy(update={"ask": "\x1b[2J" + "long " * 40})
    data = report.summary([run_case(case, toolset, ScriptedProvider(calls(paid())))], "p\n", "\x1b[2Jm\n9 of 9")
    text = report.table(data)
    assert "\x1b" not in text and "with p / [2Jm 9 of 9\n" in text
    assert all(len(line) < 110 for line in text.splitlines()) and "..." in text


def test_errors_are_one_clean_line(api, tmp_path, capsys):
    api[1].append((403, {"type": "error", "error": {"type": "x", "message": "no\x1b[31m\n::error::x"}}))
    record(tmp_path / "r.json")
    (tmp_path / "s.json").write_text(
        '{"provider": "p", "model": "m", "shown": {"\\u001b[2Jevil\\n": "1"}, "answers": {}}', encoding="utf-8")
    run_cli("--recording", tmp_path / "s.json")
    run_cli("--cases", write_cases(tmp_path, '- {ask: q, expect_tool: null, "\\e[2Jx": 1}'))
    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert [line[:6] for line in err.splitlines()] == ["Asking", "error:", "error:", "error:"]


def test_a_question_the_terminal_cannot_print(api, tmp_path, monkeypatch):
    api[1].append(message({"type": "text", "text": "x"}, stop="end_turn"))
    cases = write_cases(tmp_path, "- {ask: \u6ce8\u6587, expect_tool: null}")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert run_cli("--live", "--model", "m", "--api-key-env", "EVAL_KEY", example=(PETSTORE[0], cases)) == 0
    sys.stdout.flush()
    assert b"(none)       ??" in raw.getvalue()

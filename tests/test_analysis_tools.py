from __future__ import annotations

import itertools
import random
import textwrap
import time
from dataclasses import replace
from pathlib import Path

import pytest

from legacy2mcp.analysis.model import Param
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.tools.propose import (
    _PLACEHOLDER_MARKER_RE,
    _strip_placeholder_markers,
    input_schema,
    json_type,
    propose_tools,
    tool_name,
)

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


def test_tool_names():
    used: set[str] = set()
    assert tool_name("GET", "/api/orders", used) == "list_orders"
    assert tool_name("GET", "/api/orders/{id}", used) == "get_orders_by_id"
    assert tool_name("POST", "/api/v1/invoices/{invoiceId}/refund", used) == "refund_invoices_by_invoice_id"
    assert tool_name("GET", "/health", used) == "get_health"
    assert tool_name("POST", "/api/auth/login", used) == "login_auth"
    assert tool_name("POST", "/api/checkout", used) == "checkout"
    assert tool_name("GET", "/api/orders", used) == "list_orders_2"
    # A server action has no URL, so the exported function names the tool.
    used = set()
    assert tool_name("POST", None, used, "addItem") == "add_item"
    assert tool_name("POST", None, used, "listItems") == "list_items"
    assert tool_name("POST", None, used, "checkout") == "checkout"


def test_server_action_tool_proposals_keep_the_action_identity(tmp_path):
    """A server action's exported function is its only identity.

    Without the handler fallback every action in a module came out as `create`,
    `create_2`, ... described `POST None.`, which the report can't tell apart.
    """
    actions = tmp_path / "app" / "actions"
    actions.mkdir(parents=True)
    (actions / "cart.ts").write_text(
        textwrap.dedent("""\
        "use server";

        export async function addItem(sku: string) {
          await db.insert(sku);
        }

        export async function listItems() {
          return db.select();
        }
        """),
        encoding="utf-8",
    )
    # An anonymous default export is named after its file, not `default`.
    (actions / "checkout.ts").write_text(
        textwrap.dedent("""\
        "use server";

        export default async function () {
          return true;
        }
        """),
        encoding="utf-8",
    )

    tools = {t.name: t for t in run_analysis(tmp_path).tools}
    assert sorted(tools) == ["add_item", "checkout", "list_items"]
    assert tools["add_item"].description == "POST server action addItem. Changes database."
    assert tools["list_items"].description == "POST server action listItems. Reads database."
    for tool in tools.values():
        assert not tool.include, "a server action has no URL to wire"
        assert not tool.exposable
        assert any("server action has no URL" in note for note in tool.notes), tool.notes


@pytest.mark.parametrize(("annotation", "expected"), [
    ("UUID", "string"), ("uuid.UUID", "string"),
    *[(name, "string") for version in range(1, 9)
      for name in (f"UUID{version}", f"pydantic.UUID{version}", f"pydantic.types.UUID{version}")],
    ("Optional[UUID4]", "string"),
    *[(name, "integer") for name in ("Long", "long", "short", "bigint", "BigInteger")],
    ("double", "number"), ("BigDecimal", "number"),
])
def test_scalar_annotation_types(annotation, expected):
    assert json_type(annotation) == {"type": expected}


@pytest.mark.parametrize("annotation", [
    "UUID4 | str", "Optional[ItemKind]", "Annotated[UUID4, Path()]", "ItemKind", "list[str]",
])
@pytest.mark.parametrize("location", ["path", None])
def test_path_schema_uses_text_for_unrecognised_annotations(annotation, location):
    schema = input_schema([Param("id", annotation, True, location)], "/items/{id}")
    assert schema["properties"]["id"] == {
        "type": "string", "description": f"{annotation}; URL path parameter",
    }
    assert schema["required"] == ["id"]


def test_json_types_and_schema():
    assert json_type("int") == {"type": "integer"}
    assert json_type("int | None") == {"type": "integer"}
    assert json_type("Optional[str]") == {"type": "string"}
    assert json_type("list[str]") == {"type": "array"}
    assert json_type("string[]") == {"type": "array"}
    assert json_type("InvoiceIn")["type"] == "object"
    schema = input_schema([Param("id", "int", True, "path"), Param("q", None, False, "query"), Param("{ params }")])
    assert schema == {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "description": "URL path parameter"},
            "q": {"type": "string", "description": "query-string parameter"},
        },
        "additionalProperties": False,
        "required": ["id"],
    }
    header_cookie = input_schema([Param("token", "str", True, "header"), Param("sid", "str", True, "cookie")])
    assert header_cookie["properties"]["token"]["description"] == "HTTP header"
    assert header_cookie["properties"]["sid"]["description"] == "HTTP cookie"


def test_writes_start_excluded_and_reads_included():
    tools = {t.name: t for t in run_analysis(FIXTURES / "flask_shop").tools}
    assert tools["get_orders_by_order_id"].include and tools["get_orders_by_order_id"].safe
    checkout = tools["checkout_orders_by_order_id"]
    assert checkout.risk == "high_risk" and not checkout.include and not checkout.safe
    assert "no authentication detected on this write" in checkout.notes
    assert checkout.input_schema["required"] == ["order_id", "card_token"]


def _flask_route(tmp_path, handler_body: list[str], functions: str):
    """The one flow and one tool of a Flask app with a single `GET /orders`."""
    (tmp_path / "app.py").write_text(
        "import sqlite3\n"
        "from flask import Flask\n\n"
        "app = Flask(__name__)\n"
        "conn = sqlite3.connect('shop.db')\n\n"
        f"{functions}\n"
        "@app.route('/orders')\n"
        "def orders():\n" + "".join(f"    {line}\n" for line in handler_body),
        encoding="utf-8",
    )
    analysis = run_analysis(tmp_path)
    (flow,), (tool,) = analysis.flows, analysis.tools
    return flow, tool


def _helper_chain(length: int, sql: str) -> str:
    """step1() calls step2() and so on; only the last helper runs `sql`."""
    calls = "".join(f"def step{n}():\n    step{n + 1}()\n\n" for n in range(1, length))
    return calls + f"def step{length}():\n    conn.execute('{sql}')\n\n"


def _assert_unverified(flow, tool):
    assert flow.truncated
    assert flow.risk != "read_only"
    assert any(r.level == flow.risk and "unverified" in r.text for r in flow.reasons)
    assert not tool.safe
    assert not tool.include
    # `generate` sets needs_review from the notes if a user selects it anyway.
    assert any("flow was cut" in n for n in tool.notes)


def test_flow_cut_at_the_depth_limit_is_not_offered_as_read_only(tmp_path):
    # The handler is depth 0, so the 8th helper is the first one not opened.
    flow, tool = _flask_route(tmp_path, ["step1()"], _helper_chain(8, "DELETE FROM orders"))
    _assert_unverified(flow, tool)


def test_flow_cut_at_the_step_limit_is_not_offered_as_read_only(tmp_path):
    # Entering the handler is step 1, so the 150th call no longer fits and
    # the DELETE after it is never reached. Each call needs its own helper:
    # repeated calls to one function are a single edge in the call graph.
    helpers = "".join(f"def noop{n}():\n    pass\n\n" for n in range(150))
    body = [f"noop{n}()" for n in range(150)] + ["conn.execute('DELETE FROM orders')"]
    flow, tool = _flask_route(tmp_path, body, helpers)
    _assert_unverified(flow, tool)


def test_cut_flow_that_is_already_high_risk_keeps_its_level_and_gets_the_note(tmp_path):
    body = ["conn.execute('DELETE FROM carts')", "step1()"]
    flow, tool = _flask_route(tmp_path, body, _helper_chain(8, "SELECT * FROM orders"))
    assert flow.truncated
    assert flow.risk == "high_risk"
    assert [r.level for r in flow.reasons if "unverified" in r.text] == ["info"]
    assert any("flow was cut" in n for n in tool.notes)


def test_function_cut_on_one_path_but_read_on_another_does_not_cut_the_flow(tmp_path):
    # step8 is too deep through step1, but the handler also calls it directly.
    flow, tool = _flask_route(tmp_path, ["step1()", "step8()"], _helper_chain(8, "SELECT * FROM orders"))
    assert not flow.truncated
    assert flow.risk == "read_only"
    assert tool.safe and tool.include


def test_read_only_flow_just_inside_the_depth_limit_stays_included(tmp_path):
    flow, tool = _flask_route(tmp_path, ["step1()"], _helper_chain(7, "SELECT * FROM orders"))
    assert not flow.truncated
    assert flow.risk == "read_only"
    assert tool.safe and tool.include


def test_non_http_flows_get_no_tools_and_any_method_is_not_exposable(tmp_path):
    a = run_analysis(FIXTURES / "express_store")
    assert {t.flow_id for t in a.tools} <= {f.id for f in a.flows if f.entry_kind == "http_route"}
    (tmp_path / "urls.py").write_text("from django.urls import path\nfrom ext import v\nurlpatterns = [path('x/', v.view)]\n")
    (tool,) = run_analysis(tmp_path).tools
    assert not tool.exposable and not tool.include


def test_placeholder_marker_strip_matches_the_regex():
    # The linear strip removes exactly what `<[^>]*>` removes -- every
    # string of length 0-5 over a 9-character alphabet (66,430 strings) and
    # 2,000 pseudo-random longer ones agree -- and a long `<` run without
    # `>` (which made the regex x4-per-doubling quadratic) is linear and
    # kept unchanged.
    alphabet = "<>{}?./ a"
    strings = [
        "".join(chars)
        for length in range(6)
        for chars in itertools.product(alphabet, repeat=length)
    ]
    assert len(strings) == 66_430
    for s in strings:
        assert _strip_placeholder_markers(s) == _PLACEHOLDER_MARKER_RE.sub("", s)
    rng = random.Random(1234)
    for _ in range(2_000):
        s = "".join(rng.choice(alphabet) for _ in range(30))
        assert _strip_placeholder_markers(s) == _PLACEHOLDER_MARKER_RE.sub("", s)
    long = "/" + "<" * 200_000
    start = time.perf_counter()
    assert _strip_placeholder_markers(long) == long
    assert time.perf_counter() - start < 1.0


def _unresolved_tools(tmp_path, extra="", rule="/missing"):
    (tmp_path / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n"
        f'app.add_url_rule("{rule}", view_func=missing_view{extra})\n'
        'app.add_url_rule("/ok", view_func=ok_view)\n\n'
        'def ok_view():\n    """Fine."""\n    return "fine"\n'
    )
    return run_analysis(tmp_path)


def _unresolved_tool(analysis, method, path="/missing"):
    return next(t for t in analysis.tools if t.method == method and t.path == path)


def test_concrete_unresolved_get_is_not_safe_or_included(tmp_path):
    (tool,) = [t for t in _unresolved_tools(tmp_path).tools if t.path == "/missing"]
    assert (tool.risk, tool.safe, tool.include, tool.exposable) == ("low_risk_write", False, False, True)
    assert tool.method == "GET" and tool.path == "/missing" and tool.flow_id == "get-missing"
    assert tool.notes == [
        "handler not resolved; inputs may be incomplete",
        "route risk is unverified because its handler could not be resolved",
    ]


@pytest.mark.parametrize(
    "extra, rule, method, first_note",
    [
        pytest.param(', methods=["HEAD"]', "/hid", "HEAD",
                     "method HEAD isn't concrete; `generate` can't wire it without review", id="head"),
        pytest.param("", "/files/{rest...}", "GET",
                     "path contains optional or tailcard parameter; set a concrete path before exposing",
                     id="tailcard"),
    ],
)
def test_non_exposable_unresolved_get_keeps_its_method_and_path_notes(tmp_path, extra, rule, method, first_note):
    tool = _unresolved_tool(_unresolved_tools(tmp_path, extra=extra, rule=rule), method, path=rule)
    assert (tool.risk, tool.safe, tool.include, tool.exposable) == ("low_risk_write", False, False, False)
    assert tool.notes == [
        first_note,
        "handler not resolved; inputs may be incomplete",
        "route risk is unverified because its handler could not be resolved",
    ]
    assert not any("no authentication detected on this write" in note for note in tool.notes)


@pytest.mark.parametrize("extra, risk", [
    pytest.param(', methods=["POST"]', "low_risk_write", id="post"),
    pytest.param(', methods=["DELETE"]', "high_risk", id="delete"),
])
def test_unresolved_write_controls_keep_their_notes(tmp_path, extra, risk):
    a = _unresolved_tools(tmp_path, extra=extra)
    tool = next(t for t in a.tools if t.method in ("POST", "DELETE"))
    assert tool.risk == risk
    assert tool.safe is False and tool.include is False and tool.exposable is True
    assert tool.notes == [
        "no authentication detected on this write",
        "handler not resolved; inputs may be incomplete",
        "write route risk is unverified because its handler could not be resolved",
    ]


def test_resolved_get_control_stays_safe_and_included(tmp_path):
    a = _unresolved_tools(tmp_path)
    (tool,) = [t for t in a.tools if t.path == "/ok"]
    assert tool.safe is True and tool.include is True and tool.exposable is True
    assert tool.notes == []


def test_resolved_handler_calling_a_missing_function_gets_no_unresolved_note(tmp_path):
    (tmp_path / "app.py").write_text(textwrap.dedent('''
        from flask import Flask
        app = Flask(__name__)

        @app.get("/ghosted")
        def ghosted():
            """Ghosted."""
            ghost()
    '''))
    (tool,) = run_analysis(tmp_path).tools
    assert tool.safe is True and tool.include is True
    assert not any("not resolved" in note or "unresolved" in note for note in tool.notes)


def test_resolved_get_with_a_write_effect_keeps_the_unauthenticated_write_note(tmp_path):
    (tmp_path / "app.py").write_text(textwrap.dedent('''
        import requests
        from flask import Flask
        app = Flask(__name__)

        @app.get("/charge")
        def charge_card():
            """Charges an order."""
            requests.post("https://payments.example.com/charge", json={"order": 7})
    '''))
    a = run_analysis(tmp_path)
    (flow,) = [f for f in a.flows if f.path == "/charge"]
    assert flow.steps
    assert flow.risk != "read_only"
    assert flow.authenticated is False
    (tool,) = [t for t in a.tools if t.flow_id == flow.id]
    assert (tool.safe, tool.include, tool.exposable) == (False, False, True)
    assert tool.notes == ["no authentication detected on this write"]
    # The auth note is withheld only for an empty trace: re-propose with a
    # traceless copy of the flow and the unresolved notes come back instead.
    traceless = replace(flow, steps=[])
    assert flow.steps
    a.flows = [traceless if f.id == flow.id else f for f in a.flows]
    (traceless_tool,) = [t for t in propose_tools(a) if t.flow_id == flow.id]
    assert traceless_tool.notes == [
        "handler not resolved; inputs may be incomplete",
        "route risk is unverified because its handler could not be resolved",
    ]

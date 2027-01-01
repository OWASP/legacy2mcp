from __future__ import annotations

import json
import re
from html.parser import HTMLParser
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from legacy2mcp import cli
from legacy2mcp.analysis.model import Analysis
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.report import render_html

FIXTURES = Path(__file__).parent / "fixtures" / "analyze"


@pytest.fixture(scope="module")
def html() -> str:
    return render_html(run_analysis(FIXTURES / "express_store"))


class _Scripts(HTMLParser):
    """Collect every <script> element (any case) with its attributes and text."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts: list[tuple[dict, str]] = []
        self.links = 0
        self._attrs: dict | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._attrs, self._buf = dict(attrs), []
        elif tag == "link":
            self.links += 1

    def handle_data(self, data):
        if self._attrs is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._attrs is not None:
            self.scripts.append((self._attrs, "".join(self._buf)))
            self._attrs = None


def _parse(html: str) -> _Scripts:
    parser = _Scripts()
    parser.feed(html)
    return parser


def _embedded(html: str) -> dict:
    (data,) = [text for attrs, text in _parse(html).scripts if attrs.get("id") == "analysis-data"]
    return json.loads(data)


def test_report_is_self_contained(html):
    # No external scripts, styles, fonts, images or fetches.
    parsed = _parse(html)
    assert all("src" not in attrs for attrs, _ in parsed.scripts)
    assert parsed.links == 0
    assert "@import" not in html
    assert not re.search(r"url\(\s*['\"]?https?:", html)
    assert "connect-src 'none'" in html
    assert re.search(r"fetch\(|XMLHttpRequest", _app_js(html)) is None


def _inline_js(html: str) -> list[str]:
    return [text for attrs, text in _parse(html).scripts if not attrs]


def _app_js(html: str) -> str:
    return _inline_js(html)[-1]


def test_embedded_analysis_round_trips(html):
    data = _embedded(html)
    assert Analysis.from_dict(data).project == "express_store"
    assert len(data["flows"]) == 10 and data["tools"]


def _embedded_raw(html: str) -> str:
    (data,) = [text for attrs, text in _parse(html).scripts if attrs.get("id") == "analysis-data"]
    return data


def test_hostile_strings_cannot_break_out_of_script(tmp_path):
    (tmp_path / "app.py").write_text(
        'from flask import Flask\napp = Flask(__name__)\n\n@app.get("/x")\n'
        'def x():\n    """</script><script>alert(1)</script> <!-- & \u2028"""\n',
        encoding="utf-8",
    )
    out = render_html(run_analysis(tmp_path))
    assert "<script>alert(1)" not in out
    assert "</script>" not in _embedded_raw(out)
    assert _embedded(out)["flows"][0]["name"].startswith("</script><script>alert(1)</script>")


def test_report_has_every_section_hook(html):
    js = _app_js(html)
    for title in ("Executive summary", "Codebase map", "Call graph and data flow", "Business flows",
                  "Proposed MCP tools", "Appendix: methodology and scope"):
        assert title in js
    assert "legacy2mcp-selections/1" in js


def test_report_has_copy_as_markdown(html):
    js = _app_js(html)
    assert "Copy as Markdown" in js
    assert "function flowMarkdown" in js
    assert "navigator.clipboard.writeText" in js


def test_report_has_flow_keyboard_navigation(html):
    js = _app_js(html)
    assert "function initFlowKeyboard" in js
    assert 'document.addEventListener("keydown"' in js
    assert "event.ctrlKey || event.altKey || event.metaKey" in js
    assert "target.isContentEditable" in js
    assert '"#flows .flow:not(.hidden)"' in js
    assert "summary.focus()" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_codebase_map_table_view_renders_and_filters(html, tmp_path):
    js = _app_js(html)
    data = _embedded(html)
    harness = tmp_path / "map_table_test.js"
    harness.write_text(
        """
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class FakeClassList {
  constructor(el) { this.el = el; this._set = new Set(); }
  _sync() { this.el._attrs.class = Array.from(this._set).join(" "); }
  add(...names) { for (const n of names) if (n) this._set.add(n); this._sync(); }
  remove(...names) { for (const n of names) this._set.delete(n); this._sync(); }
  toggle(name, force) {
    const on = force === undefined ? !this._set.has(name) : Boolean(force);
    if (on) this._set.add(name); else this._set.delete(name);
    this._sync();
    return on;
  }
  contains(name) { return this._set.has(name); }
}

class FakeNode {
  constructor(tag) {
    this.tagName = tag ? tag.toUpperCase() : "";
    this.children = [];
    this.parentNode = null;
    this._attrs = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.classList = new FakeClassList(this);
  }
  set hidden(v) { if (v) this._attrs.hidden = ""; else delete this._attrs.hidden; }
  get hidden() { return "hidden" in this._attrs; }
  set className(v) {
    this.classList._set = new Set(String(v || "").split(/\\s+/).filter(Boolean));
    this.classList._sync();
  }
  get className() { return this._attrs.class || ""; }
  set id(v) { this._attrs.id = String(v); }
  get id() { return this._attrs.id || ""; }
  set textContent(v) { this.children = [new FakeText(String(v))]; }
  get textContent() { return this.children.map((c) => c.textContent).join(""); }
  setAttribute(k, v) {
    if (k === "class") this.className = v;
    else this._attrs[k] = String(v);
  }
  getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; }
  removeAttribute(k) { delete this._attrs[k]; }
  append(...nodes) {
    for (const n of nodes.flat(Infinity)) {
      if (n === null || n === undefined || n === false) continue;
      const node = typeof n === "string" ? new FakeText(n) : n;
      node.parentNode = this;
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() {
    if (this.parentNode) {
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    }
  }
  addEventListener(evt, fn) { (this.listeners[evt] ||= []).push(fn); }
  click() { for (const fn of this.listeners.click || []) fn({ target: this }); }
}

class FakeText {
  constructor(t) { this.textContent = t; this.parentNode = null; }
}

function walk(node, out = []) {
  if (!(node instanceof FakeNode)) return out;
  out.push(node);
  for (const c of node.children) walk(c, out);
  return out;
}

function findAll(root, pred) { return walk(root).filter(pred); }

const body = new FakeNode("body");
const app = new FakeNode("div"); app.id = "app";
const toc = new FakeNode("ol"); toc.id = "toc";
const search = new FakeNode("input"); search.id = "search"; search.value = "";
const themeToggle = new FakeNode("button"); themeToggle.id = "theme-toggle";
const printBtn = new FakeNode("button"); printBtn.id = "print";
const tooltip = new FakeNode("div"); tooltip.id = "tooltip";
const dataEl = new FakeNode("script"); dataEl.id = "analysis-data";
dataEl.textContent = fs.readFileSync(process.argv[2], "utf8");
body.append(app, toc, search, themeToggle, printBtn, tooltip, dataEl);

const docEl = new FakeNode("html");
const document = {
  documentElement: docEl,
  body,
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (t) => new FakeText(t),
  getElementById: (id) => findAll(body, (n) => n.id === id)[0] || null,
  // the flow list's keyboard shortcuts (#370) listen on the document
  addEventListener: () => {},
  querySelector: (sel) => document.querySelectorAll(sel)[0] || null,
  querySelectorAll: (sel) => {
    if (sel === "#flows .flow") return [];
    if (sel === "#flows tbody tr" || sel === "#tools tbody tr") return [];
    if (sel === "#toc a") return findAll(toc, (n) => n.tagName === "A");
    if (sel === "section.card") return findAll(app, (n) => n.tagName === "SECTION" && n.classList.contains("card"));
    return findAll(body, (n) => "#" + n.id === sel);
  },
};

const ctx = {
  document,
  Node: FakeNode,
  window: {
    innerWidth: 1280,
    localStorage: { getItem: () => null, setItem: () => {} },
    addEventListener: () => {},
  },
  location: { hash: "" },
  navigator: { clipboard: { writeText: async () => {} } },
  getComputedStyle: () => ({ getPropertyValue: () => "#ffffff" }),
  matchMedia: () => ({ addEventListener: () => {} }),
  IntersectionObserver: class { observe() {} },
  requestAnimationFrame: () => {},
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  CSS: { escape: (s) => s },
};
ctx.window.window = ctx.window;
vm.runInNewContext(fs.readFileSync(process.argv[3], "utf8"), ctx);
assert.equal(ctx.window.__legacy2mcpReady, true);

const map = document.getElementById("map");
assert.ok(map);
const buttons = findAll(map, (n) => n.tagName === "BUTTON");
const graphBtn = buttons.find((b) => b.textContent === "Graph");
const tableBtn = buttons.find((b) => b.textContent === "Table");
const graphWrap = findAll(map, (n) => n.classList.contains("graph-wrap"))[0];
const tableWrap = findAll(map, (n) => n.classList.contains("table-wrap"))[0];
const panel = findAll(map, (n) => n.classList.contains("panel"))[0];

assert.equal(graphBtn.getAttribute("aria-pressed"), "true");
assert.equal(tableBtn.getAttribute("aria-pressed"), "false");
assert.equal(graphWrap.hidden, false);
assert.equal(tableWrap.hidden, true);

tableBtn.click();
assert.equal(graphBtn.getAttribute("aria-pressed"), "false");
assert.equal(tableBtn.getAttribute("aria-pressed"), "true");
assert.equal(graphWrap.hidden, true);
assert.equal(tableWrap.hidden, false);

const headers = findAll(tableWrap, (n) => n.tagName === "TH").map((n) => n.textContent);
assert.deepEqual(headers, ["Module", "Language", "Lines", "Functions", "Side effects"]);

const dataRows = findAll(tableWrap, (n) => n.tagName === "TR" && n.dataset.path);
const analysis = JSON.parse(dataEl.textContent);
assert.equal(dataRows.length, analysis.modules.length);
assert.ok(dataRows.every((r) => !r.classList.contains("hidden")));

const firstMod = dataRows[0].dataset.path;
const firstBtn = findAll(dataRows[0], (n) => n.tagName === "BUTTON")[0];
firstBtn.click();
assert.ok(panel.textContent.includes(firstMod));
assert.equal(firstBtn.getAttribute("aria-current"), "true");

// Filtering by query narrows table rows synchronously (setTimeout runs immediately in stub).
const targetMod = analysis.modules[0];
search.value = targetMod.path;
for (const fn of search.listeners.input || []) fn({ target: search });
const visibleRows = dataRows.filter((r) => !r.classList.contains("hidden"));
assert.ok(visibleRows.some((r) => r.dataset.path === targetMod.path));

// Filtering out everything reveals the empty-state row.
search.value = "__no_such_module__";
for (const fn of search.listeners.input || []) fn({ target: search });
const emptyRow = findAll(tableWrap, (n) => n.tagName === "TR" && !n.dataset.path && n.parentNode.tagName === "TBODY")[0];
assert.equal(emptyRow.classList.contains("hidden"), false);

graphBtn.click();
assert.equal(graphWrap.hidden, false);
assert.equal(tableWrap.hidden, true);
""",
        encoding="utf-8",
    )
    data_path = tmp_path / "data.json"
    data_path.write_text(json.dumps(data), encoding="utf-8")
    js_path = tmp_path / "app.js"
    js_path.write_text(js, encoding="utf-8")
    result = subprocess.run(
        ["node", str(harness), str(data_path), str(js_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_inline_scripts_parse(html, tmp_path):
    scripts = _inline_js(html)
    assert len(scripts) == 2  # cytoscape + app
    for i, js in enumerate(scripts):
        path = tmp_path / f"s{i}.js"
        path.write_text(js, encoding="utf-8")
        result = subprocess.run(
            ["node", "--check", str(path)], capture_output=True, text=True, encoding="utf-8"
        )
        assert result.returncode == 0, result.stderr


def test_cli_analyze_writes_html_and_report_regenerates(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", "analyze", str(FIXTURES / "flask_shop"), "--no-ai", "--out", str(tmp_path)])
    cli.main()
    assert (tmp_path / "report.html").is_file() and (tmp_path / "analysis.json").is_file()
    (tmp_path / "report.html").unlink()
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", "report", str(tmp_path)])
    cli.main()
    assert "flask_shop" in (tmp_path / "report.html").read_text(encoding="utf-8")
    assert "Wrote" in capsys.readouterr().out


def test_cli_analyze_counts_an_unresolved_get_as_low_risk_write(monkeypatch, tmp_path, capsys):
    src = tmp_path / "app"
    src.mkdir()
    (src / "app.py").write_text(
        "from flask import Flask\napp = Flask(__name__)\n"
        'app.add_url_rule("/missing", view_func=missing_view)\n'
        'app.add_url_rule("/ok", view_func=ok_view)\n\n'
        'def ok_view():\n    """Fine."""\n    return "fine"\n'
    )
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", "analyze", str(src), "--no-ai", "--out", str(out)])
    cli.main()
    assert "Flows: 2  (read-only 1, low-risk write 1, high-risk 0)" in capsys.readouterr().out.splitlines()
    payloads = [
        json.loads((out / "analysis.json").read_text(encoding="utf-8")),
        _embedded((out / "report.html").read_text(encoding="utf-8")),
    ]
    for data in payloads:
        flow = next(f for f in data["flows"] if f["id"] == "get-missing")
        assert flow["risk"] == "low_risk_write"
        assert [(r["level"], r["text"]) for r in flow["reasons"]] == [
            ("info", "handler could not be resolved to a function in this repo"),
            ("low_risk_write", "route handler is unresolved; effects and risk are unverified"),
        ]
        tool = next(t for t in data["tools"] if t["flow_id"] == "get-missing")
        assert tool["risk"] == "low_risk_write"
        assert tool["safe"] is False and tool["include"] is False
        assert tool["notes"] == [
            "handler not resolved; inputs may be incomplete",
            "route risk is unverified because its handler could not be resolved",
        ]
        resolved = next(f for f in data["flows"] if f["id"] == "get-ok")
        assert resolved["risk"] == "read_only"
        resolved_tool = next(t for t in data["tools"] if t["flow_id"] == "get-ok")
        assert resolved_tool["safe"] is True and resolved_tool["include"] is True


def test_cli_report_missing_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", "report", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert "run `legacy2mcp analyze` first" in capsys.readouterr().err


# A Ktor handler whose outbound URL literal carries userinfo credentials must
# still be analyzed and reported, but neither the raw detail nor any string
# derived from it (graph resource, risk reason, step label, tool description,
# approval reason) may keep those credentials in the saved artifacts.

KTOR_APP_WITH_CREDENTIAL_URL = """\
package app

import io.ktor.client.HttpClient
import io.ktor.client.engine.cio.CIO
import io.ktor.client.request.*
import io.ktor.server.application.Application
import io.ktor.server.application.routing
import io.ktor.server.routing.get
import io.ktor.server.routing.post

fun Application.module() {
    val http = HttpClient(CIO)
    routing {
        post("/charge") {
            http.patch("https://example-user:FAKE_PASSWORD@example.test/charge")
        }
        get("/control") {
            http.patch("https://control.example.test/status")
        }
    }
}
"""


def _analyze_ktor_app(monkeypatch, tmp_path):
    """Analyze the Ktor source with the real CLI and return the output directory."""
    source = tmp_path / "src"
    out = tmp_path / "out"
    source.mkdir()
    out.mkdir()
    (source / "App.kt").write_text(KTOR_APP_WITH_CREDENTIAL_URL, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["legacy2mcp", "analyze", str(source), "--no-ai", "--out", str(out)]
    )
    cli.main()
    return out


def _json_module(data, path):
    return next(m for m in data["modules"] if m["path"] == path)


def _effects_of(data, path, qualname):
    fn = next(f for f in _json_module(data, path)["functions"] if f["qualname"] == qualname)
    return [(e["kind"], e["op"], e["call"], e["detail"], e["verb"]) for e in fn["side_effects"]]


def _check_saved_analysis_omits_outbound_url_userinfo(data):
    """The saved analysis keeps the host but loses the userinfo credentials.

    Positive fields are checked first (entry points, the flows, their effect
    steps, the graph resources, the proposals and the approvals must all be
    present and populated), then every credential-bearing value is pinned to
    its exact clean form.
    """
    entries = {e["name"] for e in data["entry_points"]}
    assert {"POST /charge", "GET /control"} <= entries
    flow = next(f for f in data["flows"] if f["id"] == "post-charge")
    control_flow = next(f for f in data["flows"] if f["id"] == "get-control")
    proposal = next(t for t in data["tools"] if t["flow_id"] == "post-charge")
    control_proposal = next(t for t in data["tools"] if t["flow_id"] == "get-control")
    approval = next(a for a in data["orchestration"]["approvals"] if a["flow_id"] == "post-charge")
    control_approval = next(a for a in data["orchestration"]["approvals"] if a["flow_id"] == "get-control")
    assert flow["steps"] and control_flow["steps"]

    resources = {r["id"]: r for r in data["graph"]["resources"]}
    assert "http:example.test" in resources, f"resource ids: {sorted(resources)}"
    assert "http:control.example.test" in resources, f"resource ids: {sorted(resources)}"
    assert resources["http:example.test"] == {
        "id": "http:example.test", "kind": "http_out", "label": "example.test"
    }

    assert _effects_of(data, "App.kt", "<POST /charge>") == [
        ("http_out", "write", "http.patch", "https://example.test/charge", "PATCH")
    ]
    assert _effects_of(data, "App.kt", "<GET /control>") == [
        ("http_out", "write", "http.patch", "https://control.example.test/status", "PATCH")
    ]

    data_edges = {(d["function"], d["resource"], d["op"]) for d in data["graph"]["data_edges"]}
    assert ("App.kt::<POST /charge>", "http:example.test", "write") in data_edges, sorted(data_edges)
    assert ("App.kt::<GET /control>", "http:control.example.test", "write") in data_edges, sorted(data_edges)

    assert flow["risk"] == "high_risk"
    assert ("high_risk", "sends data to an external service (example.test)") in [
        (r["level"], r["text"]) for r in flow["reasons"]
    ], [(r["level"], r["text"]) for r in flow["reasons"]]
    effect_steps = [s for s in flow["steps"] if s["kind"] == "effect"]
    assert [(s["label"], s["resource"], s["op"]) for s in effect_steps] == [
        ("sends to example.test", "http:example.test", "write")
    ]
    assert [(fr["resource"], fr["op"]) for fr in flow["resources"]] == [("http:example.test", "write")]

    assert control_flow["risk"] == "high_risk"
    assert ("high_risk", "sends data to an external service (control.example.test)") in [
        (r["level"], r["text"]) for r in control_flow["reasons"]
    ], [(r["level"], r["text"]) for r in control_flow["reasons"]]

    assert proposal["description"] == "POST /charge. Changes example.test."
    assert control_proposal["description"] == "GET /control. Changes control.example.test."
    assert (approval["level"], approval["reason"]) == (
        "human", "sends data to an external service (example.test)")
    assert (control_approval["level"], control_approval["reason"]) == (
        "human", "sends data to an external service (control.example.test)")


def _assert_no_credentials_or_marker(text):
    assert "example-user" not in text
    assert "FAKE_PASSWORD" not in text
    # Nothing replaces the removed userinfo either: the artifact must not
    # carry a masking marker where the credentials used to be.
    assert "[REDACTED]" not in text


def test_analysis_json_omits_outbound_url_userinfo(monkeypatch, tmp_path):
    out = _analyze_ktor_app(monkeypatch, tmp_path)
    path = out / "analysis.json"
    assert path.is_file() and path.stat().st_size > 0
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    _check_saved_analysis_omits_outbound_url_userinfo(data)
    _assert_no_credentials_or_marker(raw)


def test_report_html_omits_outbound_url_userinfo(monkeypatch, tmp_path):
    out = _analyze_ktor_app(monkeypatch, tmp_path)
    path = out / "report.html"
    assert path.is_file() and path.stat().st_size > 0
    html = path.read_text(encoding="utf-8")
    _check_saved_analysis_omits_outbound_url_userinfo(_embedded(html))
    _assert_no_credentials_or_marker(html)

    # The saved JSON alone must rebuild the same clean report.
    path.unlink()
    monkeypatch.setattr(sys, "argv", ["legacy2mcp", "report", str(out)])
    cli.main()
    assert path.is_file() and path.stat().st_size > 0
    html = path.read_text(encoding="utf-8")
    _check_saved_analysis_omits_outbound_url_userinfo(_embedded(html))
    _assert_no_credentials_or_marker(html)

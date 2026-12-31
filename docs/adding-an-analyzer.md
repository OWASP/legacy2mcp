# Adding a language or framework to `legacy2mcp analyze`

`legacy2mcp analyze` already understands many languages (the "What it finds"
table in [analyze.md](analyze.md) lists them). Many legacy systems are written
in something else: COBOL, RPG, Delphi, PowerBuilder, Progress ABL. Each new
language analyzer lets those teams map their business flows and generate a safe
MCP server the same way.

> **Using Claude Code?** This repo ships a contributor skill,
> [`legacy2mcp-add-analyzer`](../.claude/skills/legacy2mcp-add-analyzer/SKILL.md),
> that walks you through this guide step by step: the claim and design note,
> the files to touch, the rules reviewers check, tests and the PR. Open Claude
> Code in your clone and ask it to add an analyzer, or run
> `/legacy2mcp-add-analyzer`. Other coding agents can read the same file.

Before you start, open a
[New language or framework](https://github.com/OWASP/legacy2mcp/issues/new?template=new-analyzer.yml)
issue (or comment on an existing one) so the work isn't duplicated.
Wait to be assigned, and for a new language agree a short design note on the
issue (parser, first-PR scope, entry points, side effects, what stays
unresolved, offline tests) before writing code. Each contributor has one open
claim, plus one more once their PR is green and only waiting on a maintainer.

## Smaller first: a new framework in an existing language

Most contributions start here, and they're a good way to learn the pipeline.

| You want to... | Edit | Test with |
|---|---|---|
| Detect a framework's routes, jobs or handlers | `analyzers/python/analyzer.py` (`_decorator_entry_points`, `_call_entry_points`), `analyzers/javascript/analyzer.py` (`_call_entry_points`) or `analyzers/java/analyzer.py` | a snippet test in `tests/analyzers/python/test_analysis_python.py` / `test_analysis_javascript.py` / `test_analysis_java.py` |
| Recognise a new side effect (an SDK call that writes, sends or pays) | `classify_call` (Python) / `classify_js_call` (JS) / `classify_ruby_call` (Ruby) / `classify_perl_call` (Perl) | same files, `test_side_effects` |
| Change a risk rule | `risk/rules.py` | `tests/test_analysis_flows.py` |

## A new language

The pipeline is language-neutral after parsing. A language analyzer only has to
turn one source file into a `FileResult`; call graphs, flows, risk, tools, the
report and `generate` then work unchanged.

### 1. Map file extensions

Add the extensions to `LANGUAGE_BY_EXT` in
[`analysis/walk.py`](../src/legacy2mcp/analysis/walk.py), e.g. `".cs": "csharp"`.

### 2. Implement the `Analyzer` protocol

Create a folder `src/legacy2mcp/analysis/analyzers/<language>/` with the code in
`analyzer.py`, an `__init__.py` and a `README.md` (copy both from another
language's folder; the README links the analyzer's tests and sample apps).
Each language has its own folder; only shared code (`base.py`, `common.py`,
`jvm.py`) sits at the top level, and `tests/test_analyzer_layout.py` checks this.
[`analyzers/java/analyzer.py`](../src/legacy2mcp/analysis/analyzers/java/analyzer.py) is a
complete tree-sitter example to follow. The protocol is in
[`analyzers/base.py`](../src/legacy2mcp/analysis/analyzers/base.py):

```python
class CSharpAnalyzer:
    languages = ("csharp",)

    def analyze(self, source: SourceFile, text: str) -> FileResult:
        ...
```

`FileResult` carries, for that one file:

- a `Module` ([`model.py`](../src/legacy2mcp/analysis/model.py)): its functions,
  each with `calls` (callee names as written), `side_effects` (kind
  `db`/`http_out`/`email`/`payment`/`queue`/`file`/`auth`/`process`, op `read`/`write`/`unknown`) and
  `decorators` (or annotations / attributes);
- `entry_points`: HTTP routes, CLI commands, scheduled jobs and message
  handlers, each with method, path, params and wrapping middleware;
- `mounts`: route tables mounted under a prefix elsewhere (resolved later);
- `frameworks` detected.

Rules:

- **Parse, never execute.** Use a real parser (the stdlib `ast` for Python,
  tree-sitter grammars for JS/TS). Never import, compile or run the scanned code.
- If the parser is a third-party package, import it lazily and add it to the
  `analyze` extra, with an `available()` check like
  [`analyzers/javascript/analyzer.py`](../src/legacy2mcp/analysis/analyzers/javascript/analyzer.py).
- A file that fails to parse sets `Module.parse_error`; it must not crash the run.
- Anything that can't be resolved (a handler, a callee, an include, an SQL
  string) is recorded as an `unresolved` effect or an `unknown` op, never
  dropped, so the flow can't come out `read_only`.
- SQL text goes through `sql_effect()` in
  [`analyzers/common.py`](../src/legacy2mcp/analysis/analyzers/common.py), and
  running another program is the shared `process` kind (`verb="dynamic"` unless
  the command is only string literals).

### 3. Register it

Add it to `default_analyzers()` in
[`analyzers/__init__.py`](../src/legacy2mcp/analysis/analyzers/__init__.py),
importing it from `legacy2mcp.analysis.analyzers.<language>.analyzer`.

### 4. Add a fixture app and golden file

Create a small but realistic app under `tests/fixtures/analyze/<name>/` with a
read-only route, a write, a high-risk flow (a payment, a delete or an outbound
send) and one unauthenticated write. Then generate and **review** its golden file:

```bash
UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py
git diff tests/golden
```

Add snippet tests for each framework pattern you detect.

### 5. Document it

Update the "What it finds" table in [`docs/analyze.md`](analyze.md), the
"Supported frameworks" list in the README, and [`CHANGELOG.md`](../CHANGELOG.md).

## Checklist

- [ ] Nothing in the scanned repo is imported, compiled or executed.
- [ ] Every side effect and risk reason points at a real `file:line`.
- [ ] Parse failures are recorded, not fatal.
- [ ] Fixture app and golden file added and reviewed.
- [ ] `pytest tests/ -q` passes offline.

## Getting help

Ask in the issue for your language, in
[GitHub Discussions](https://github.com/OWASP/legacy2mcp/discussions), or on OWASP
Slack in [`#project-legacy2mcp`](https://owasp.org/slack/invite).

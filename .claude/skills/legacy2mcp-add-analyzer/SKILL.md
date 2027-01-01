---
name: legacy2mcp-add-analyzer
description: Walks a contributor through adding a new language or framework analyzer to legacy2mcp's `analyze` command, from the issue claim and design note to a reviewed golden file and a PR that passes the maintainers' usual review points. Use it when someone in this repo wants to add support for a new language (COBOL, RPG, Delphi, PowerBuilder, ...), a new framework in an existing analyzer (Litestar, Koa, ...) or a new side-effect rule (a payment, email or queue SDK).
---

# Add a language or framework to `legacy2mcp analyze`

You are helping a contributor extend `legacy2mcp analyze`. The full guide is
[docs/adding-an-analyzer.md](../../../docs/adding-an-analyzer.md). This skill is
the working checklist, with the points that most often come back in review.

Work through the steps in order. Don't skip step 0, and don't write analyzer
code before it's done.

## 0. Claim and design note (before any code)

Each contributor has one open claim. A second is allowed only while their other PR
is green and just waiting on a maintainer. New analyzers also need a design note
the maintainer has agreed to. Check this first:

1. Find the issue for the language or framework (`gh issue list --search "Analyzer: <language>"`).
   If none exists, the contributor opens one with the `new-analyzer.yml` template.
2. Check what the contributor already holds
   (`gh issue list --assignee <login> --state open`, and `gh pr list --author <login>`).
   If they hold one claim, a second is fine only when its PR is green and just
   waiting on a maintainer (no changes requested). Two claims, or one still in
   progress: stop. That one has to be finished or released first.
3. Help them draft a design note as a comment on the issue, covering:
   - **Parser:** a real parser, never executing the code. A tree-sitter grammar
     on PyPI (check its licence and Python 3.10 support) or a small hand-written
     scanner (as in the `plsql`, `tsql` and `vbnet` analyzers). Avoid AGPL parsers.
   - **First-PR scope:** which file types, syntax forms and frameworks.
   - **Entry points:** what becomes an `http_route`, `cli_command`,
     `scheduled_job`, `message_handler` or `stored_procedure`, and how the path
     and method are found.
   - **Side effects:** which calls map to which kind (`db`, `http_out`,
     `email`, `payment`, `queue`, `file`, `auth`, `process`) and `op`
     (`read`/`write`/`unknown`).
   - **What stays unresolved:** what can't be read statically, and confirmation
     it is never reported `read_only`.
   - **Offline tests:** the fixture app and snippet tests.
4. Wait until the maintainer assigns the issue and agrees the note. Then start.

A new framework or side-effect rule in an existing analyzer is smaller. It still
needs an assigned issue, but a short plan in the issue is enough.

## 1. Orient

Read these before writing anything:

- `src/legacy2mcp/analysis/analyzers/base.py`: the `Analyzer` protocol and `FileResult`.
- `src/legacy2mcp/analysis/model.py`: `Module`, `Function`, `SideEffect`, `EntryPoint`,
  and `SIDE_EFFECT_KINDS` / `ENTRY_POINT_KINDS`.
- `src/legacy2mcp/analysis/risk/rules.py`: `classify_effect` shows how each
  kind, op and verb becomes a risk level and reason. Emit effects that land on
  the right rule. Don't add a new rule unless the design note agreed one.
- The closest existing analyzer, as a model:
  - tree-sitter, web framework: `src/legacy2mcp/analysis/analyzers/go/analyzer.py`,
    `src/legacy2mcp/analysis/analyzers/php/analyzer.py`, `src/legacy2mcp/analysis/analyzers/java/analyzer.py`
  - hand-written scanner: `src/legacy2mcp/analysis/analyzers/plsql/analyzer.py`,
    `src/legacy2mcp/analysis/analyzers/vbnet/analyzer.py`
  - batch or legacy programs without HTTP: `src/legacy2mcp/analysis/analyzers/fortran/analyzer.py`
- `src/legacy2mcp/analysis/analyzers/common.py`: shared helpers. Reuse them
  rather than writing your own (see step 3).

For a framework in an existing language, read that language's analyzer and its
`tests/analyzers/<language>/test_analysis_<language>.py`, and add to them.

## 2. Wire up the language

1. Add the file extensions to `LANGUAGE_BY_EXT` in `src/legacy2mcp/analysis/walk.py`.
2. Create the folder `src/legacy2mcp/analysis/analyzers/<language>/` with:
   - `analyzer.py`: a class with `languages = ("<language>",)` and
     `analyze(self, source, text) -> FileResult`;
   - `__init__.py` and `README.md`, copied from another language's folder and
     adapted (the README links the tests and sample apps).
   `tests/test_analyzer_layout.py` checks this shape.
3. With a third-party parser:
   - import it lazily inside `try`/`except ImportError`;
   - add an `available()` function, as `go/analyzer.py` does;
   - add the grammar to the `analyze` extra in `pyproject.toml`, with an upper
     bound like its neighbours.
4. Register the analyzer in `default_analyzers()` in
   `src/legacy2mcp/analysis/analyzers/__init__.py` (behind `available()` when
   it needs a grammar), importing it from
   `legacy2mcp.analysis.analyzers.<language>.analyzer`, and add it to `__all__`.

## 3. Implement: the rules reviewers check

These come up in almost every analyzer review. Get them right first time.

- **Parse, never execute.** Never import, compile, `eval` or run the scanned
  code or its build tools.
- **Parse errors aren't fatal.** Set `Module.parse_error` and keep whatever was
  parsed. A file must never crash the run.
- **Unresolved is never read-only.** When a handler, a callee, an included
  file, an SQL string or a route can't be resolved, record a `SideEffect` with
  kind `unresolved` (or op `unknown`). Don't silently drop it, or the flow comes
  out `read_only` and its tool is selected by default.
- **SQL text goes through `sql_effect()`** from `common.py`. It handles
  verbs, tables, CTEs, `SELECT INTO`, stored procedure calls and several
  statements in one string. Don't write your own SQL regex.
- **Running another program is the shared `process` kind** with op `write`.
  Set `verb="dynamic"` when the command isn't made only of string literals
  (request input, a variable, a concatenation, interpolation). Escaping such as
  `escapeshellarg()` doesn't make it fixed. See `tests/test_analysis_process.py`.
- **Keyed business records are `db`, not `file`.** For example VSAM or CICS
  FILE records, or DB2 for i files. A record delete then counts as high-risk.
- **Every effect and risk reason points at a real `file:line`.** Use the line
  of the call, not of the function.
- **Prose isn't code.** Log messages, comments and strings like
  "Call the support team" or "Execute order 66" must not become effects. Add
  negative tests for them.
- **Names don't decide reads and writes.** Don't guess from names like
  `getOrders` or `updateCache`. Use the call and its arguments.
- **Keep regexes linear.** Long or hostile input must not hang the scan. Add a
  timing test with a 20,000+ character input, like
  `test_a_long_text_after_a_call_keyword_is_read_quickly` in
  `tests/test_analysis_sql_effect.py`.

## 4. Tests

1. **Snippet tests** in `tests/analyzers/<language>/test_analysis_<language>.py`
   (with an empty `__init__.py` in that folder):
   - one per entry-point form and side-effect rule;
   - negatives (prose, look-alike names, the repo's own function with the same
     name as a built-in);
   - a parse-error test;
   - at least one test that a flow with an unresolved call isn't `read_only`.
   Use `pytest.importorskip("<grammar module>")` when a grammar is needed.
2. **A fixture app** under `tests/fixtures/analyze/<name>/`, small but
   realistic: a read-only route or entry point, a low-risk write, a high-risk
   flow (a delete, a payment or an outbound send, reached through a helper
   function) and one unauthenticated write.
3. **Golden file.** Generate it, then read the whole diff as if reviewing
   someone else's code. Every flow's risk and reason should make sense.
   ```bash
   UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py -k <name>
   git diff tests/golden
   ```
4. Run it for real and open the report:
   ```bash
   legacy2mcp analyze tests/fixtures/analyze/<name> --no-ai --out /tmp/<name>-analysis
   ```

## 5. Docs

- `docs/analyze.md`: add the language's column to the "What it finds" table,
  and any limits.
- `README.md`: the "Supported frameworks" section.
- `CHANGELOG.md`: an entry under `## [Unreleased]` → `### Added` (a framework
  or rule fixing wrong output goes under `### Fixed`). Use the heading that's
  already there instead of adding a second one.

## 6. Before opening the PR

```bash
ruff check .
pytest tests/ -q
```

Both must pass offline. If some tests fail on an unmodified `main` on your
machine too (for example a grammar that won't build there), say which ones in
the PR.

The PR description should have:
- `Closes #<issue>` (or `Part of #<issue>` for a partial slice);
- what's detected, as a short list, and what's deliberately not covered yet;
- how it was tested, and that nothing was run against a live system if that's
  the case.

Keep the PR to the agreed scope. Unrelated reformatting makes it harder to
review and slower to merge.

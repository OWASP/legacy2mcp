# SQL Server T-SQL analyzer

Part of `legacy2mcp analyze`. Reads SQL Server T-SQL source with hand-written scanner, never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/tsql/test_analysis_tsql.py`](../../../../../tests/analyzers/tsql/test_analysis_tsql.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/tsql_payroll/`](../../../../../tests/fixtures/analyze/tsql_payroll/) → [golden](../../../../../tests/golden/analyze/tsql_payroll.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

# Progress 4GL / OpenEdge ABL analyzer

Part of `legacy2mcp analyze`. Reads Progress 4GL / OpenEdge ABL source with a hand-written dependency-free scanner, never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls, side effects and cross-file include/`RUN` linking |

## Tests

- [`tests/analyzers/abl/test_analysis_abl.py`](../../../../../tests/analyzers/abl/test_analysis_abl.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/abl_distribution/`](../../../../../tests/fixtures/analyze/abl_distribution/) → [golden](../../../../../tests/golden/analyze/abl_distribution.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

# IBM i RPG / RPGLE & CL analyzer

Part of `legacy2mcp analyze`. Reads IBM i RPG, RPGLE, SQLRPGLE and CL source with a hand-written scanner, never compiling or running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/rpg/test_analysis_rpg.py`](../../../../../tests/analyzers/rpg/test_analysis_rpg.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/rpg_orders/`](../../../../../tests/fixtures/analyze/rpg_orders/) → [golden](../../../../../tests/golden/analyze/rpg_orders.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

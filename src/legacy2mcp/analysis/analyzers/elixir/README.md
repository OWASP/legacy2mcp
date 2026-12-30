# Elixir / Phoenix analyzer

Part of `legacy2mcp analyze`. Reads Elixir / Phoenix source with tree-sitter (`tree-sitter-elixir`), never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/elixir/test_analysis_elixir.py`](../../../../../tests/analyzers/elixir/test_analysis_elixir.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/phoenix_shop/`](../../../../../tests/fixtures/analyze/phoenix_shop/) → [golden](../../../../../tests/golden/analyze/phoenix_shop.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

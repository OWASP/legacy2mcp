# Scala analyzer

Part of `legacy2mcp analyze`. Reads Scala source with tree-sitter (`tree-sitter-scala`), never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/scala/test_analysis_scala.py`](../../../../../tests/analyzers/scala/test_analysis_scala.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/akka_shop/`](../../../../../tests/fixtures/analyze/akka_shop/) → [golden](../../../../../tests/golden/analyze/akka_shop.json)
- [`tests/fixtures/analyze/play_shop/`](../../../../../tests/fixtures/analyze/play_shop/) → [golden](../../../../../tests/golden/analyze/play_shop.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

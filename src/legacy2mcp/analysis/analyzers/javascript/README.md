# JavaScript / TypeScript analyzer

Part of `legacy2mcp analyze`. Reads JavaScript / TypeScript source with tree-sitter (`tree-sitter-javascript`, `tree-sitter-typescript`), never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/javascript/test_analysis_javascript.py`](../../../../../tests/analyzers/javascript/test_analysis_javascript.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/express_store/`](../../../../../tests/fixtures/analyze/express_store/) → [golden](../../../../../tests/golden/analyze/express_store.json)
- [`tests/fixtures/analyze/fastify_shop/`](../../../../../tests/fixtures/analyze/fastify_shop/) → [golden](../../../../../tests/golden/analyze/fastify_shop.json)
- [`tests/fixtures/analyze/nextjs_shop/`](../../../../../tests/fixtures/analyze/nextjs_shop/) → [golden](../../../../../tests/golden/analyze/nextjs_shop.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

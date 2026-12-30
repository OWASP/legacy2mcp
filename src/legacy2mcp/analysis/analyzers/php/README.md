# PHP analyzer

Part of `legacy2mcp analyze`. Reads PHP source with tree-sitter (`tree-sitter-php`), never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |
| [`tables.py`](tables.py) | the PHP function and library tables it classifies calls with |

## Tests

- [`tests/analyzers/php/test_analysis_php.py`](../../../../../tests/analyzers/php/test_analysis_php.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/laravel_shop/`](../../../../../tests/fixtures/analyze/laravel_shop/) → [golden](../../../../../tests/golden/analyze/laravel_shop.json)
- [`tests/fixtures/analyze/plain_php_admin/`](../../../../../tests/fixtures/analyze/plain_php_admin/) → [golden](../../../../../tests/golden/analyze/plain_php_admin.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

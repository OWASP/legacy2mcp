# Kotlin analyzer

Part of `legacy2mcp analyze`. Reads Kotlin source with tree-sitter (`tree-sitter-kotlin`), sharing `../jvm.py` with Java, never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/kotlin/test_analysis_kotlin.py`](../../../../../tests/analyzers/kotlin/test_analysis_kotlin.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/kotlin_shop/`](../../../../../tests/fixtures/analyze/kotlin_shop/) → [golden](../../../../../tests/golden/analyze/kotlin_shop.json)
- [`tests/fixtures/analyze/ktor_shop/`](../../../../../tests/fixtures/analyze/ktor_shop/) → [golden](../../../../../tests/golden/analyze/ktor_shop.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

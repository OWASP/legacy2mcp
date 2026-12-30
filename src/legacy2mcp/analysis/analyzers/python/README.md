# Python analyzer

Part of `legacy2mcp analyze`. Reads Python source with the standard library `ast` module, never running it, and reports entry points, calls and side effects for each file. The shared pipeline then builds flows, risk and proposed MCP tools.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer: entry points, calls and side effects for one file |

## Tests

- [`tests/analyzers/python/test_analysis_python.py`](../../../../../tests/analyzers/python/test_analysis_python.py)

## Sample apps and golden files

Small realistic apps the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/django_clinic/`](../../../../../tests/fixtures/analyze/django_clinic/) → [golden](../../../../../tests/golden/analyze/django_clinic.json)
- [`tests/fixtures/analyze/fastapi_billing/`](../../../../../tests/fixtures/analyze/fastapi_billing/) → [golden](../../../../../tests/golden/analyze/fastapi_billing.json)
- [`tests/fixtures/analyze/flask_shop/`](../../../../../tests/fixtures/analyze/flask_shop/) → [golden](../../../../../tests/golden/analyze/flask_shop.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

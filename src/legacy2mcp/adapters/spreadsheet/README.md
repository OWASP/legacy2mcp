# Spreadsheet adapter (`type: spreadsheet`)

Reads Excel workbooks (`.xlsx`, `.xlsm`) and CSV/TSV files: one rows tool per sheet, with column filters and paging, plus a `describe` tool.

Read-only: there is no write tool, formula cells are read as their last saved value and never evaluated, and macros never run. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/spreadsheet/`](../../../../tests/adapters/spreadsheet/):

- [`test_spreadsheet_adapter.py`](../../../../tests/adapters/spreadsheet/test_spreadsheet_adapter.py)

## Example configs

- [`examples/spreadsheet/`](../../../../examples/spreadsheet/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/spreadsheet.md](../../../../docs/adapters/spreadsheet.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

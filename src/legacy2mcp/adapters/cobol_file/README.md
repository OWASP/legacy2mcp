# COBOL data file adapter (`type: cobol_file`)

Reads a fixed-length EBCDIC (or ASCII) data file through its COBOL copybook: a rows tool with filters and paging, plus a `describe` tool.

Read-only: there is no write tool, and no COBOL is ever run. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: reads the two files, discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`../../copybook.py`](../../copybook.py) | the copybook parser and the field codecs, shared so other mainframe adapters can use them |

## Tests

- [`tests/adapters/cobol_file/test_cobol_file_adapter.py`](../../../../tests/adapters/cobol_file/test_cobol_file_adapter.py)
- [`tests/test_copybook.py`](../../../../tests/test_copybook.py) for the shared module

## Example configs

- [`examples/cobol_file/`](../../../../examples/cobol_file/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/cobol_file.md](../../../../docs/adapters/cobol_file.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

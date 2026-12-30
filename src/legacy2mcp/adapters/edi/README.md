# EDI (X12 / EDIFACT) adapter (`type: edi`)

Lists and reads X12 and UN/EDIFACT documents from folders.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/edi/`](../../../../tests/adapters/edi/):

- [`test_edi_adapter.py`](../../../../tests/adapters/edi/test_edi_adapter.py)
- [`test_edi_properties.py`](../../../../tests/adapters/edi/test_edi_properties.py)

## Example configs

- [`examples/edi/`](../../../../examples/edi/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/edi.md](../../../../docs/adapters/edi.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

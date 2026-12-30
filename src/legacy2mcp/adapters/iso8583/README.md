# ISO 8583 adapter (`type: iso8583`)

Decodes captured card-payment messages, masking card data.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/iso8583/`](../../../../tests/adapters/iso8583/):

- [`test_iso8583_adapter.py`](../../../../tests/adapters/iso8583/test_iso8583_adapter.py)

## Example configs

- [`examples/iso8583/`](../../../../examples/iso8583/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/iso8583.md](../../../../docs/adapters/iso8583.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

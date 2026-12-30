# SWIFT MT adapter (`type: swift_mt`)

Reads SWIFT MT message files from folders.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`parser.py`](parser.py) | the SWIFT MT message parser |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/swift_mt/`](../../../../tests/adapters/swift_mt/):

- [`test_swift_mt_adapter.py`](../../../../tests/adapters/swift_mt/test_swift_mt_adapter.py)

## Example configs

- [`examples/swift_mt/`](../../../../examples/swift_mt/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/swift_mt.md](../../../../docs/adapters/swift_mt.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

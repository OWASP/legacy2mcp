# OPC UA adapter (`type: opcua`)

Reads allowlisted OPC UA variables.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/opcua/`](../../../../tests/adapters/opcua/):

- [`test_opcua_adapter.py`](../../../../tests/adapters/opcua/test_opcua_adapter.py)

## Example configs

- [`examples/opcua/`](../../../../examples/opcua/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/opcua.md](../../../../docs/adapters/opcua.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

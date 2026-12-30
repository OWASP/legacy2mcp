# ONC RPC (Sun RPC) adapter (`type: oncrpc`)

Calls allowlisted ONC RPC procedures described by an XDR spec.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`xdr.py`](xdr.py) | the XDR spec reader and encoder |

## Tests

In [`tests/adapters/oncrpc/`](../../../../tests/adapters/oncrpc/):

- [`test_oncrpc_adapter.py`](../../../../tests/adapters/oncrpc/test_oncrpc_adapter.py)

## Example configs

- [`examples/oncrpc/`](../../../../examples/oncrpc/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/oncrpc.md](../../../../docs/adapters/oncrpc.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

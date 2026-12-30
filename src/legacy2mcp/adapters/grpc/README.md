# gRPC adapter (`type: grpc`)

Calls allowlisted gRPC methods, typed from reflection or a descriptor set.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/grpc/`](../../../../tests/adapters/grpc/):

- [`test_grpc_adapter.py`](../../../../tests/adapters/grpc/test_grpc_adapter.py)

## Example configs

- [`examples/grpc/`](../../../../examples/grpc/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/grpc.md](../../../../docs/adapters/grpc.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

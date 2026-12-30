# GraphQL adapter (`type: graphql`)

Runs fixed GraphQL operations from config; the model only fills their variables.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/graphql/`](../../../../tests/adapters/graphql/):

- [`test_graphql_adapter.py`](../../../../tests/adapters/graphql/test_graphql_adapter.py)

## Example configs

- [`examples/graphql/`](../../../../examples/graphql/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/graphql.md](../../../../docs/adapters/graphql.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

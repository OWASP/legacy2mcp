# Apache Cassandra / ScyllaDB adapter (`type: cassandra`)

Selects from allowlisted tables, as prepared statements; the model never writes CQL.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/cassandra/`](../../../../tests/adapters/cassandra/):

- [`test_cassandra_adapter.py`](../../../../tests/adapters/cassandra/test_cassandra_adapter.py)

## Example configs

- [`examples/cassandra/`](../../../../examples/cassandra/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/cassandra.md](../../../../docs/adapters/cassandra.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

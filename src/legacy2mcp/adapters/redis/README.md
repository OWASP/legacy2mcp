# Redis adapter (`type: redis`)

Reads allowlisted Redis keys; the model only fills a key pattern's placeholders.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/redis/`](../../../../tests/adapters/redis/):

- [`test_redis_adapter.py`](../../../../tests/adapters/redis/test_redis_adapter.py)

## Example configs

- [`examples/redis/`](../../../../examples/redis/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/redis.md](../../../../docs/adapters/redis.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

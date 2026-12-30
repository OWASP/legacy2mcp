# Elasticsearch / OpenSearch adapter (`type: elasticsearch`)

Searches allowlisted indexes with typed filters.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/elasticsearch/`](../../../../tests/adapters/elasticsearch/):

- [`test_elasticsearch_adapter.py`](../../../../tests/adapters/elasticsearch/test_elasticsearch_adapter.py)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/elasticsearch.md](../../../../docs/adapters/elasticsearch.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

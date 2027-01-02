# Notion adapter

Read-only connector for explicitly allowlisted Notion pages and databases
(`type: notion` in `config.yaml`), using plain `requests` and Notion REST API
data sources.

## Files

- [`adapter.py`](adapter.py) — `NotionAdapter` (`search`, `read_page`, and per-data-source query tools)
- [`client.py`](client.py) — HTTP client with `Notion-Version` pinning, `filter_properties`, and `429`/`529` backoff
- [`schema.py`](schema.py) — data-source resolution, parent-chain allowlist checker, and closed JSON Schema filter compiler
- [`settings.py`](settings.py) — `NotionAdapterSettings` Pydantic config model
- [`../../../../tests/adapters/notion/`](../../../../tests/adapters/notion/) — offline tests served by an in-process Flask fake Notion server
- [`../../../../examples/notion/config.template.yaml`](../../../../examples/notion/config.template.yaml) — commented template config
- [`../../../../docs/adapters/notion.md`](../../../../docs/adapters/notion.md) — setup, config keys, and security notes

# JSON Lines adapter (`type: jsonl`)

Reads one `.jsonl` or `.ndjson` file, or a `.json` file holding an array of objects: a rows tool with field filters and paging, plus a `describe` tool.

Read-only: there is no write tool. Lines that are not a JSON object are skipped and counted. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/jsonl/`](../../../../tests/adapters/jsonl/):

- [`test_jsonl_adapter.py`](../../../../tests/adapters/jsonl/test_jsonl_adapter.py)

## Example configs

- [`examples/jsonl/`](../../../../examples/jsonl/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/jsonl.md](../../../../docs/adapters/jsonl.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

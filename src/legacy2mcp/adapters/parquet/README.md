# Parquet adapter (`type: parquet`)

Reads Parquet (`.parquet`), Arrow, and Feather (`.arrow`, `.feather`, `.ipc`) files — either a single file or a directory of files sharing one schema — as read-only tools backed by `pyarrow.dataset`.

Read-only: there is no write tool, symlinks escaping the configured directory are refused/skipped, directories are capped at `max_files`, and scanning is bounded by `max_rows_scanned`, `timeout_seconds`, `max_rows_per_call`, and `max_bytes_per_call`. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers `<id>_describe` and `<id>_rows` and pushes filters/projections into `pyarrow.dataset` |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/parquet/`](../../../../tests/adapters/parquet/):

- [`test_parquet_adapter.py`](../../../../tests/adapters/parquet/test_parquet_adapter.py)

## Example configs

- [`examples/parquet/`](../../../../examples/parquet/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/parquet.md](../../../../docs/adapters/parquet.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

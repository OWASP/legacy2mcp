# Parquet, Arrow and Feather (`type: parquet`)

Everything about the `parquet` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/parquet/`](../../src/legacy2mcp/adapters/parquet/), and an example config in [`examples/parquet/`](../../examples/parquet/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

Install the optional extra:

```bash
pip install "legacy2mcp[parquet]"
```

### One command

```bash
legacy2mcp init events.parquet
```

`init` detects `.parquet`, `.arrow`, `.feather`, and `.ipc` files (and folders holding only those files), validates the dataset schema, and writes `config.yaml` with the dataset's absolute path.

### By hand

```yaml
# config.yaml
adapters:
  - id: events
    type: parquet
    config:
      path: ./data/events.parquet   # a file, or a folder of matching files with the same schema
      max_rows_per_call: 200
```

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_describe` | Lists the dataset's columns with Arrow types, total row count from fragment metadata, relative file names, and notes about binary or nested columns. |
| `<id>_rows` | Returns rows as JSON objects with optional `filters` (AND), `columns` selection, `limit`, and `offset`. Filters and column selection are pushed down into `pyarrow.dataset`. |

Supported filter operators match `spreadsheet`: `eq`, `ne`, `contains` (string columns only, case-insensitive), `gt`, `gte`, `lt`, and `lte`.

### How values are returned

- **Decimals (`decimal128` / `decimal256`)** are returned as exact strings (never floats).
- **Timestamps** are returned as ISO 8601 strings preserving timezone information when present.
- **Binary columns** are replaced with a short note (`<binary: N bytes omitted>`) instead of raw bytes.
- **Nested columns (`list` / `struct` / `map`)** are returned as JSON values and cannot be filtered on.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `path` | required | A `.parquet`, `.arrow`, `.feather`, or `.ipc` file, or a directory containing files with the same schema. |
| `format` | inferred | Optional explicit format: `parquet`, `ipc`, or `feather`. |
| `max_files` | `100` | Maximum number of matching files allowed in a directory (`1`–`10000`). |
| `max_rows_per_call` | `200` | Maximum rows returned per call (`1`–`5000`). |
| `max_rows_scanned` | `100000` | Maximum rows scanned per call before stopping with a clear truncation message. |
| `timeout_seconds` | `10.0` | Maximum scan duration per call (`0 < t <= 120`) before stopping with a clear truncation message. |
| `max_bytes_per_call` | `1000000` | Maximum serialized JSON bytes returned per call (`1`–`10000000`). |

## Security

- **Read-only:** the adapter has no write tool. `allow_write_operations` is rejected as an unknown config key.
- **Confined paths:** symlinks escaping the configured directory (or parent directory for a single file) are never followed or exposed. Directories are never walked through directory symlinks and are capped at `max_files`.
- **Bounded scans and output:** batch-by-batch scanning enforces `max_rows_scanned`, `timeout_seconds`, `max_rows_per_call`, and `max_bytes_per_call`, returning `truncated: true` with a clear `note` whenever a limit is reached.
- **No arbitrary queries:** only structured `column`/`op`/`value` filters over non-nested, non-binary columns are accepted; filtering on nested or binary columns is refused.
- **Safe serialization:** decimals stay exact strings, timestamps preserve timezone, and raw binary bytes are never returned.
- **Audit-logged:** every call goes through the standard server audit log.

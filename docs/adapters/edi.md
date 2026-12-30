# EDI (X12 / EDIFACT) (`type: edi`)

Everything about the `edi` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/edi/`](../../src/legacy2mcp/adapters/edi/), and example configs in [`examples/`](../../examples/).

[Config keys](#config-keys)

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

The EDI adapter uses a built-in X12 / UN/EDIFACT parser with no extra package dependencies. `list_documents` scans newest files first (by modification time), capped by `max_scan_files`. Files with a damaged or incomplete envelope (for example no `IEA`/`UNZ` trailer, or control numbers that don't match) are skipped by `list_documents` and are an error in `get_document`.

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.max_file_bytes` | `1048576` | per-file size limit enforced before reading |
| `adapters[].config.max_list_results` | `100` | maximum matching documents returned by `list_documents` |
| `adapters[].config.max_scan_files` | `500` | maximum candidate files read and parsed per `list_documents` call |
| `adapters[].config.folders[].name` | — | logical folder name shown in the tool schema `enum` |
| `adapters[].config.folders[].path` | — | allowlisted inbound directory on disk; symlink and traversal escapes are rejected |
| `adapters[].config.folders[].format` | `auto` | `auto`, `x12`, or `edifact` |
| `adapters[].config.folders[].encoding` | `auto` (`utf-8` -> `latin-1`) | optional explicit text encoding for files in the folder; by default tries UTF-8 and falls back to `latin-1` |
| `adapters[].config.folders[].transaction_sets` | `[]` (all) | optional allowlist of X12 transaction sets (`850`, `810`, `856`) or EDIFACT messages (`ORDERS`, `INVOIC`) |
| `adapters[].config.folders[].file_extensions` | `[".edi", ".x12", ".edifact", ".txt"]` | allowed file extensions inside the folder |

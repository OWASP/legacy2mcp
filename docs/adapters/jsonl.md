# JSON Lines and JSON arrays (`type: jsonl`)

Everything about the `jsonl` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/jsonl/`](../../src/legacy2mcp/adapters/jsonl/), and an example config in [`examples/jsonl/`](../../examples/jsonl/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

Use it for app exports, event logs and AI datasets (fine-tuning data, eval sets, chat transcripts). There's no extra to install.

## Setup

### One command

```bash
legacy2mcp init tickets.jsonl       # or a .ndjson file
```

`init` lists the tools it made and prints the client config to paste. A `.json` file isn't set up by `init`, because it's more often an OpenAPI spec or a Postman collection; write the config by hand.

### By hand

```yaml
# config.yaml
adapters:
  - id: tickets
    type: jsonl
    config:
      path: ./exports/tickets.jsonl   # .jsonl, .ndjson, or a .json file holding an array of objects
```

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_describe` | Lists the fields with inferred types, the row count, and how many lines were skipped. |
| `<id>_rows` | Rows as the original objects. Optional `filters` (all must match), `fields` to return, `limit` and `offset`. |

A filter is `{"column": ..., "op": ..., "value": ...}`, the same as in the [spreadsheet adapter](spreadsheet.md#tools), with `op` one of `eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`. For example, open tickets from the US:

```json
{"filters": [{"column": "status", "op": "eq", "value": "open"},
             {"column": "customer.country", "op": "eq", "value": "US"}]}
```

- **Nested fields** use a dotted path: `customer.country`.
- **A dot inside a key** is written `\.`. The field of `{"a.b": 1}` is `a\.b`, and the field of `{"a": {"b": 1}}` is `a.b`, so one is never taken for the other. A backslash inside a key is written `\\`. `describe` lists every name in this form (in JSON text the backslash itself appears doubled).
- **Missing and null fields** are the same to a filter: `eq` / `ne` with `null` find or skip them.
- **Arrays and whole objects** are compared as their JSON text, so use `contains`: `{"column": "tags", "op": "contains", "value": "urgent"}`. A path doesn't go into an array.
- **With `fields`**, a row has just those fields, keyed by their path, with `null` for a missing one.

A result says how many rows matched (`total_matching`), and gives a `next_offset` when there are more.

### How a file is read

- **One object at a time**, up to `max_rows_loaded` rows, which are then kept in memory.
- **Bad lines are skipped and counted.** That is any line that isn't a JSON object: broken JSON, a bare number or array, invalid UTF-8, or `NaN` / `Infinity`, which aren't JSON. Blank lines are ignored.
- **A `.json` file** must hold an array of objects, and any other shape is an error. Items that aren't objects are skipped and counted. A damaged array is an error too, since there's no next line to go on from.
- **Types** come from the first 1000 values of each field: integer, number, boolean, date, string, array, object, or mixed.
- **Up to 200 fields are listed.** If a file has more, `describe` says so, and the others can still be used by their path.
- **Edits are picked up:** the file is read again when its size or modification time changes. Restart the server to use fields that are new since it started.

### When a result is cut

- **A row over `max_bytes_per_row`** loses its largest top-level fields until it fits. `cut_rows` gives its position in `rows`, its full size, and the names of the fields left out. Ask for smaller parts with `fields`, or raise the limit.
- **A result that reaches `max_bytes_per_call`** has fewer rows than asked for, with a note and a `next_offset` to go on from.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `path` | required | A `.jsonl` or `.ndjson` file, or a `.json` file holding an array of objects. UTF-8. |
| `max_rows_per_call` | `200` | Rows returned per call (at most 5000). |
| `max_rows_loaded` | `100000` | Rows read from the file. A longer file is cut, and `describe` and every result say so. |
| `max_file_bytes` | 50 MB | Bigger files are refused. |
| `max_bytes_per_row` | 64 KB | JSON size of one returned row (at least 8 KB). |
| `max_bytes_per_call` | 256 KB | JSON size of all rows in one result (at least 8 KB). |
| `timeout_seconds` | `30` | Time allowed for reading the file, and for searching it. |
| `allow_write_operations` | `false` | Only `false` is accepted: the adapter has no write tool. |

## Security

- **Read-only:** the adapter has no write tool.
- **One file:** the config names exactly one file. No tool takes a path.
- **Every field is visible:** there's no field allowlist, so remove secrets and personal data from an export before serving it.
- **Bounded:** file size, rows read, rows and bytes returned, and time are all capped, and a cut result is labelled as cut.
- **Clear errors:** errors and skipped-line counts never include the file's text.
- **Audit-logged:** every call goes to the audit log like any other tool, including the filters used.
- **The file is the source of truth:** anyone who can write the file controls what the tools return, and text in it (a chat transcript, say) reaches the model. Keep it somewhere only trusted people can change.

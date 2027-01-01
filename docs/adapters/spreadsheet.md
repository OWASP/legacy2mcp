# Spreadsheets: Excel and CSV (`type: spreadsheet`)

Everything about the `spreadsheet` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/spreadsheet/`](../../src/legacy2mcp/adapters/spreadsheet/), and an example config in [`examples/spreadsheet/`](../../examples/spreadsheet/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

![legacy2mcp init sales-2026.xlsx, the tools it makes, an MCP tool call filtering paid orders over 1000, and the audit log line](../../demo/legacy2mcp-spreadsheet.gif)

## Setup

### One command

```bash
uvx legacy2mcp init sales-2026.xlsx       # or: pip install legacy2mcp, then legacy2mcp init sales-2026.xlsx
# Detected: Spreadsheet (Excel workbook) -- each sheet becomes a read-only rows tool.
# Wrote config.yaml (spreadsheet adapter, 3 tool source(s) detected).
# Read-only tools:
#   - sales_2026_describe  (sheets, columns and row counts)
#   - sales_2026_orders_rows  (12 rows of 'Orders')
#   - sales_2026_customers_rows  (5 rows of 'Customers')
```

Then paste the client config it prints (Claude Desktop, Cursor, VS Code or Claude Code) and ask
about the data. `init` writes the file's absolute path into `config.yaml`, so the client can start
the server from anywhere. Excel and CSV support are both built in: there's no extra to install.

### By hand

```yaml
# config.yaml
adapters:
  - id: sales
    type: spreadsheet
    config:
      path: ./sales-2026.xlsx
      sheets: [Orders, Customers]   # optional; default every sheet
```

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_describe` | Lists the sheets, their columns with inferred types (integer, number, boolean, date, string) and row counts. |
| `<id>_<sheet>_rows` | Rows as objects. Optional `filters` (all must match), `columns` to return, `limit` and `offset`. |

A filter is `{"column": ..., "op": ..., "value": ...}` with `op` one of `eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`:

- **Text** comparisons ignore case, and `contains` is a substring match.
- **Numbers** compare as numbers, even when the value is sent as a string (`"99"`). A number in a text column, such as `007`, compares as a number when the value is sent as a number.
- **Dates** are ISO strings (`2026-12-01`), so `gte`/`lt` work on them.
- **Empty cells:** `eq` / `ne` with `null` find (or skip) them; an empty cell is never greater or smaller than anything.

A result also says how many rows matched (`total_matching`), and gives a `next_offset` when there are more.

### How a sheet is read

- **Header:** the first non-empty row. A blank header cell becomes `column_N`, and a repeated name gets `_2`, `_3`, ….
- **Empty rows** are skipped. An empty sheet is listed by `describe` but gets no rows tool. A chart on its own sheet is left out.
- **Excel values:** dates become ISO strings, and whole numbers come back as integers.
- **CSV values:** typed by their column's inferred type. A column with a zero-padded number, such as the ZIP code `02134`, is text, so its zeros are kept, and `describe` says so. The delimiter is sniffed (`,` `;` tab `|`), and `.tsv` always uses tabs.
- **Formula cells** return the value Excel last saved in the file. They are **never evaluated**, so a workbook saved by a program that doesn't store results gives `null` there.
- **Edits are picked up:** the file is read again when its size or modification time changes, with no restart needed.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `path` | required | An `.xlsx`, `.xlsm`, `.csv` or `.tsv` file. Old binary `.xls` isn't supported; save it as `.xlsx` or `.csv`. |
| `sheets` | every sheet | Excel only: the sheets to expose. A missing sheet is an error that names the sheets the file has. |
| `delimiter` | sniffed | CSV only: one character. |
| `encoding` | `utf-8-sig` | CSV only. Files saved by older Excel versions are often `cp1252`. |
| `max_rows_per_call` | `200` | Rows returned per call (at most 5000). |
| `max_rows_loaded` | `100000` | Rows read per sheet. A bigger sheet is cut, and `describe` and every result say so. |
| `max_file_bytes` | 50 MB | Bigger files are refused. |

## Security

- **Read-only:** the adapter has no write tool. `allow_write_operations` doesn't apply to it.
- **Nothing in the file is executed:** formulas are never calculated (openpyxl reads the saved values with `data_only=True`), and macros in `.xlsm` files are never run.
- **One file, optional sheet allowlist:** the config names exactly one file, and for Excel you can limit which sheets are visible. Tools for other sheets don't exist.
- **Bounded:** file size, rows read and rows returned are all capped, and a cut result is labelled as cut.
- **Clear errors:** a damaged or password-protected workbook is a clear error, and the file's contents are never echoed.
- **Audit-logged:** every call goes to the audit log like any other tool, including the filters used.
- **The file is the source of truth:** anyone who can write the file controls what the tools return. Keep it somewhere only trusted people can change.

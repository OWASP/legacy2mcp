# COBOL data files (`type: cobol_file`)

Everything about the `cobol_file` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/cobol_file/`](../../src/legacy2mcp/adapters/cobol_file/), and an example config in [`examples/cobol_file/`](../../examples/cobol_file/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

You need two files: the copybook, and the data file it describes. Transfer the data file from the mainframe in **binary** mode, because a text transfer destroys `COMP` and `COMP-3` fields. Nothing else to install, and no connection to the mainframe.

### One command

```bash
legacy2mcp init CUSTOMER.cpy --data CUSTFILE.dat
# Detected: COBOL copybook -- its data file becomes a read-only rows tool.
# Read-only tools:
#   - customer_describe  (...)
#   - customer_rows  (...)
```

`init` checks that the two files fit each other, and recognises variable-length records by their record descriptor words. It assumes the code page `cp037`; change `encoding` if text comes back wrong.

### By hand

```yaml
# config.yaml
adapters:
  - id: customers
    type: cobol_file
    config:
      copybook: ./CUSTOMER.cpy
      data: ./CUSTFILE.dat
      encoding: cp037
      record_format: fixed
```

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_describe` | Lists the fields with their PIC, usage, JSON type, offset and length, plus `record_count` and `invalid_record_count`. |
| `<id>_rows` | Records as rows. Optional `filters` (all must match), `fields` to return, `limit` and `offset`. |

A filter is `{"column": ..., "op": ..., "value": ...}` (`column` is a field name, as in the other file adapters) with `op` one of `eq`, `ne`, `contains`, `gt`, `gte`, `lt`, `lte`:

- **Numbers** compare exactly, as decimals and never as floats. Send a value with many digits as a string (`"12345678901234567.89"`), because a JSON number may be rounded before it gets here.
- **Text** comparisons ignore case, and `contains` is a substring match. A filter with a number compares numbers, also in a `PIC X` field.
- **Invalid values** are `null`: `eq` / `ne` with `null` find (or skip) them.
- **Arrays** (`OCCURS`) can't be filtered.

A result also says how many records matched (`total_matching`), and gives a `next_offset` when there are more.

### What a copybook can contain

| In the copybook | In a row |
| --- | --- |
| `PIC X(n)` | Text, without the spaces and NUL bytes that pad it at the end. |
| `PIC 9(n)`, `S9(n)` | An integer. |
| `PIC 9(n)V9(m)`, `S9(n)V9(m)` | An exact string with `m` decimals, such as `"1234.50"`. Never a float. |
| `DISPLAY` (the default) | Zoned decimal, with the sign overpunched on the last digit. |
| `COMP`, `COMP-4`, `BINARY` | Big-endian binary of 2, 4 or 8 bytes. |
| `COMP-3`, `PACKED-DECIMAL` | Packed decimal. |
| A group | Dotted names, such as `CUST-ADDR.CITY`. The level 01 name is left out. |
| `OCCURS n` | An array. A repeated group is an array of objects. |
| `FILLER`, level 88, `VALUE`, `INDEXED BY` | Skipped: they hold no named data or take no space. |

Integers of more than 15 digits are exact in the JSON, but some clients round them when they read it.

**Refused, with the line number:** `REDEFINES`, `OCCURS DEPENDING ON`, `SYNCHRONIZED`, `SIGN` clauses, `COMP-1`, `COMP-2`, `COMP-5`, edited pictures (`ZZ9.99`), `COPY`, `RENAMES`, continuation lines, and a second level 01. Each could move or change the fields that follow, and a guess would give wrong data that looks right.

Both the fixed format (code in columns 8 to 72) and free format are read.

### When the data doesn't fit

- **Record length:** a file that isn't a whole number of records, or a variable record of another length than the copybook's, is an error. No rows are served.
- **Invalid values:** a packed or zoned field that holds something else (spaces, for example) is `null`, and the row gets a `_notes` list that names the field. `invalid_record_count` in `describe` counts the records with at least one.
- **A minus sign in a field without `S`**, or more digits than the PIC allows in a packed field, is invalid too.

Files are read again when their size or modification time changes, with no restart needed.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `copybook` | required | The copybook, at most 1 MB, with one record (level 01, or starting at a lower level such as 05). |
| `data` | required | The data file. |
| `encoding` | `cp037` | The data file's single-byte code page: an EBCDIC one such as `cp500` or `cp1140`, or `ascii`, `latin-1` or `cp1252` for a file that was already converted. |
| `record_format` | `fixed` | `fixed`, or `variable` when each record starts with a 4-byte record descriptor word (RDW). Block descriptors and spanned records aren't supported. |
| `max_rows_per_call` | `200` | Rows returned per call (at most 5000). |
| `max_file_bytes` | 50 MB | A bigger data file is refused, before it is read. |

## Security

- **Read-only:** the adapter has no write tool. `allow_write_operations` doesn't apply to it.
- **Nothing is executed:** the copybook is only parsed, and no COBOL is run.
- **Exactly two files:** the ones the config names. A symlink to a file outside the folder that the path names is refused, each time the file is read.
- **Bounded:** file size and rows returned are capped. `describe` and filters read the whole file, in a background thread.
- **Clear errors:** messages name the field or the position, never the data.
- **Audit-logged:** every call goes to the audit log like any other tool, including the filters used.
- **The files are the source of truth:** anyone who can write them controls what the tools return. Keep them somewhere only trusted people can change.

# Apache Cassandra / ScyllaDB (`type: cassandra`)

Everything about the `cassandra` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/cassandra/`](../../src/legacy2mcp/adapters/cassandra/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at Apache Cassandra or ScyllaDB

Cassandra gets its own adapter (`type: cassandra`) rather than a `db` dialect: its
catalog, its prepared-statement protocol and its query rules are different enough that
sharing the SQL path would have meant a second implementation inside it. Install the
optional client:

```bash
pip install "legacy2mcp[cassandra]"
```

```yaml
adapters:
  - id: events
    type: cassandra
    config:
      hosts: [cassandra.internal]
      port: 9042
      keyspace: telemetry
      username: legacy_reader
      password_env: LEGACY_CASSANDRA_PASSWORD
      tables:
        - name: device_events
          columns: [tenant, device_id, recorded_at, event_type]
          max_rows: 200
```

Each entry under `tables:` becomes one `select_<table>` tool. Its columns, partition key
and clustering columns are read from `system_schema.columns` at startup, so the tool's
JSON Schema comes from the live table rather than from config. Every partition-key
column is a required argument: a read that does not name the whole partition key would
need `ALLOW FILTERING` and a cluster-wide scan. The first clustering column also takes
an optional range, as `<column>_min` and `<column>_max`, and `limit` is capped by the
table's `max_rows` (default 200).

```text
events_select_device_events({"tenant": "acme", "recorded_at_min": "2026-12-01", "limit": 50})
-> [{"tenant": "acme", "device_id": "d-17", "recorded_at": "2026-12-01T00:02:11+00:00", "event_type": "boot"}]
```

The CQL is assembled from introspected identifiers and executed as a prepared statement
only: the model supplies bound values, never CQL text, a table name or a column name.
The adapter generates no write tools, so `allow_write_operations` has nothing to enable
here. A template lives at
[`examples/cassandra/config.template.yaml`](../../examples/cassandra/config.template.yaml).

Bound values arrive as JSON and are converted into the Python objects the driver's
serializers need before the statement runs: `uuid` and `timeuuid` to `uuid.UUID`,
`timestamp`, `date` and `time` to `datetime`, `date` and `time`, `blob` to
base64-decoded bytes, `decimal` to `decimal.Decimal`, and `inet` to a validated address
string. A value that does not parse is refused with an `AdapterError` that names the
argument, before any CQL runs.

Keyspace and table names are matched against the catalog case-insensitively, because
`system_schema` stores unquoted names in lower case: `keyspace: Shop` and
`name: Orders` find `shop.orders`, and the generated CQL uses the catalog's spelling. A
name that was created quoted (`CREATE TABLE "Orders" ...`) is a different table from
`orders`, and only its exact spelling matches it.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.hosts` | — | contact points, e.g. `[cassandra.internal]`; not a secret |
| `adapters[].config.port` | `9042` | CQL native-transport port |
| `adapters[].config.keyspace` | — | keyspace used by tables that do not name one |
| `adapters[].config.username` | unset | Cassandra role; set together with `password_env` |
| `adapters[].config.password_env` | unset | env var holding that role's password |
| `adapters[].config.allow_write_operations` | `false` | accepted for consistency; the adapter exposes read-only tools only |
| `adapters[].config.timeout_seconds` | `15` | per-request driver timeout |
| `adapters[].config.tables[].name` / `.keyspace` | — | table to allowlist, and optional keyspace override |
| `adapters[].config.tables[].columns` | all introspected | returned-column allowlist |
| `adapters[].config.tables[].max_rows` | `200` | row cap, applied as the statement's `LIMIT` |

## Security

### Cassandra / ScyllaDB adapter

1. **No arbitrary CQL from the LLM, ever.** One `select_<table>` tool per allowlisted
   table. The statement text is assembled from identifiers read out of
   `system_schema`, and it is executed as a prepared statement, so the model
   contributes bound values only -- never CQL text, a table name or a column name.
2. **The whole partition key is required.** A read that leaves out a partition-key
   column would need `ALLOW FILTERING` and a cluster-wide scan, so the tool's JSON
   Schema rejects it before the adapter runs anything. The optional range is limited to
   the first clustering column, the one shape CQL always accepts.
3. **Read-only.** The adapter generates no write tools. `allow_write_operations` is
   accepted for config consistency and has no effect: nothing in this adapter can
   change state.
4. **The password never lives in the config file.** `username` may sit in YAML; the
   password is read from the environment variable named in `password_env`, handed to
   the driver's auth provider, and never logged.
5. **Row counts are capped** by `max_rows`, as the statement's `LIMIT` and again in the
   adapter after the rows come back.

What it does not do yet: no column-level data masking (an allowlisted column is
returned as-is), no pagination state between calls, and no write support at all.

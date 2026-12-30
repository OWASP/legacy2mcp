# MongoDB (`type: mongodb`)

Everything about the `mongodb` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/mongodb/`](../../src/legacy2mcp/adapters/mongodb/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at a MongoDB database

```bash
pip install "legacy2mcp[mongodb]"   # adds pymongo
```

```yaml
# config.yaml
adapters:
  - id: shop
    type: mongodb
    config:
      dsn_env: SHOP_MONGO_DSN       # mongodb(+srv)://user:pass@host/..., never in the YAML
      database: shop
      allow_write_operations: false
      timeout_seconds: 15
      collections:
        - name: orders
          description: Customer orders.
          max_rows: 50
          fields:                   # the only fields ever filtered on or returned
            - { name: _id, type: objectid, filter: equality }
            - { name: status, type: string, filter: equality }
            - { name: total, type: number, filter: range }
            - { name: created_at, type: datetime, filter: range }
            - { name: customer_name, type: string }
```

Each collection gets one read-only tool, **`shop_find_orders`**. Its arguments are fixed by
config: a field with `filter: equality` becomes one argument (`status`), a field with
`filter: range` becomes two (`total_gte` / `total_lte`), plus an optional `limit` capped at
`max_rows`. The model never sends a query document or an operator:

```text
shop_find_orders {"status": "pending", "created_at_gte": "2024-02-01T00:00:00Z", "limit": 2}
-> {"documents": [{"status": "pending", "total": 99.5, "created_at": "2024-02-01T00:00:00",
                   "customer_name": "Ada"}],
    "count": 1, "truncated": false}
```

Only the listed fields come back (`_id` too only when it's listed). `ObjectId`, `Decimal128`
and other BSON values are returned as strings, datetimes as ISO 8601 strings, and binary data
as base64. `objectid` arguments take the 24-character hex form; `datetime` arguments take
ISO 8601. `truncated` is true when more documents matched than the limit returned.

This first release is read-only: there are no insert or update tools yet, and
`allow_write_operations` has no effect beyond keeping the safe default explicit. A template
lives at [`examples/mongodb/config.template.yaml`](../../examples/mongodb/config.template.yaml);
see [security.md](#mongodb-adapter) for how queries are bounded.

`legacy2mcp init` can draft that config for you:

```bash
export SHOP_MONGO_DSN='mongodb://readonly_user:password@mongo.internal:27017/shop'
legacy2mcp init --mongo-dsn-env SHOP_MONGO_DSN --mongo-database shop --out config.yaml
```

It samples up to `--mongo-sample-size` documents (default 100) from each collection and writes
only the field names and inferred types. Sampled values are never written. A field seen with
mixed types, or only ever null, is marked `needs_review: true` and gets no filter. Fields whose
names look like secrets, and nested objects or arrays, are left out and listed in the TODOs.
`--mongo-collections` picks the collections; without it, a database with more than
`--mongo-max-collections` (default 25) collections is refused.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.dsn_env` | — | env var holding the connection string (`mongodb(+srv)://user:pass@host/...`) |
| `adapters[].config.database` | — | database the allowlisted collections live in |
| `adapters[].config.allow_write_operations` | `false` | reserved; no write tools exist yet |
| `adapters[].config.timeout_seconds` | `15` | connect/server-selection timeout and each query's `max_time_ms` |
| `adapters[].config.collections[].name` / `.description` | — | one allowlisted collection (no `$`, no `system.*`) |
| `adapters[].config.collections[].max_rows` | `50` | most documents one find returns (1–1000) |
| `adapters[].config.collections[].fields[].name` | — | a top-level field to project; letters, digits and `_` only |
| `adapters[].config.collections[].fields[].type` | `string` | `string`, `integer`, `number`, `boolean`, `objectid`, or `datetime` |
| `adapters[].config.collections[].fields[].filter` | `none` | `none`, `equality` (one argument), or `range` (`<name>_gte` / `<name>_lte`; `integer`, `number` and `datetime` only) |
| `adapters[].config.collections[].fields[].description` | empty | shown on the filter arguments |
| `adapters[].config.collections[].fields[].needs_review` | `false` | set by `init --mongo-dsn-env` when sampled documents disagreed on the field's type |

## Security

### MongoDB adapter

1. **The LLM never sends a query document.** Each collection under
   `collections:` becomes one fixed `find_<collection>` tool. Its arguments
   are the fields marked `filter: equality` (one scalar each) and
   `filter: range` (`<name>_gte` / `<name>_lte`), plus `limit`, with
   `additionalProperties: false`. The adapter builds the filter itself and
   picks the operator (`$eq` by value, `$gte`, `$lte`); there is no way to
   pass `$where`, `$expr`, `$function`, an aggregation pipeline or any
   other operator.
2. **Operator injection is refused twice.** The schema only admits scalar
   types, and the adapter checks again before querying: a dict or list
   value (such as `{"$ne": null}`) or a `$`-prefixed key is an error, never
   part of a query. Field names in config are plain top-level identifiers
   (no `$`, no dotted paths), and unknown config keys are an error.
3. **Only allowlisted fields come back.** The projection is always the
   field allowlist (`_id` is excluded unless listed), and each returned
   document is filtered against it again, so a field missing from config
   is never returned, even if the server ignored the projection.
4. **Every query is bounded.** `limit` is capped at the collection's
   `max_rows` in the adapter as well as in the schema, and each query
   carries `max_time_ms` from `timeout_seconds`, which also bounds
   connect and server selection.
5. **Read-only.** There are no insert, update or delete tools in this
   release; `allow_write_operations` is reserved for a later,
   allowlisted write path. `system.*` collections can't be listed.
6. **The connection string never lives in the config file.** It's read
   from the environment variable named in `dsn_env` on the first call.
   Error messages name that variable and the driver's error type, never
   the URI or the driver's message, which can carry credentials.

7. **`init` sampling stores names and types only.** `legacy2mcp init
   --mongo-dsn-env` samples a small number of documents to infer field
   names and types. The sampled values are never written to the config,
   the report, or an error. Fields with mixed types are marked
   `needs_review`, and secret-looking or nested fields are left out.

What it does *not* do yet: writes, nested (dotted) fields, `$in` / list
filters, and sorting.

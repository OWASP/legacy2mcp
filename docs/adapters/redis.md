# Redis (`type: redis`)

Everything about the `redis` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/redis/`](../../src/legacy2mcp/adapters/redis/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Point it at a Redis key space

```bash
pip install "legacy2mcp[redis]"   # adds redis
```

```yaml
# config.yaml
adapters:
  - id: kv
    type: redis
    config:
      # Name of the environment variable holding the URL -- never the URL.
      url_env: REDIS_URL          # redis://user:pass@host:6379/0
      allow_write_operations: false
      timeout_seconds: 5
      max_items: 100              # per-read cap for lists, sets and hash fields
      max_value_bytes: 65536      # longer strings, hash values and list/set elements are cut, in UTF-8 bytes
      keys:
        - name: profile
          key_pattern: "user:{id}:profile"
          type: string
          description: Public profile JSON
        - name: session
          key_pattern: "sess:{sid}"
          type: hash
        - name: recent
          key_pattern: "recent:{uid}"
          type: list
          max_items: 20           # lower than the adapter's cap; cannot raise it
        - name: tags
          key_pattern: "tags:{uid}"
          type: set
          writes: true            # only matters with allow_write_operations: true
```

Each key becomes fixed tools; the model never supplies a key name:

| Tool | Operation | When it exists |
|---|---|---|
| `get_<name>` | `GET` (string), `HGETALL` (hash), `LRANGE` capped (list), `SMEMBERS` capped (set) | always |
| `ttl_<name>` | `TTL` | always |
| `set_<name>` | `SET` (+ optional `ttl_seconds`) | `string` keys, with `allow_write_operations: true` **and** the key's `writes: true` |
| `delete_<name>` | `DEL` | any key with `writes: true`, with the same two flags |

The `{placeholders}` in `key_pattern` are the only arguments a tool accepts
and the only part of the key the model controls, so `user:{id}:profile` can
read `user:42:profile` and nothing else. Each placeholder value must be
non-empty and match `[A-Za-z0-9_.@-]+`; a colon in a value is rejected because
it would move the boundary (`id: "1:admin:token"` would reach
`user:1:admin:token:profile`). Wildcards in `key_pattern` are rejected at load
time: `KEYS`, `SCAN`, `EVAL`, `CONFIG` and `FLUSH*` are not implemented at all.
Reads are bounded. A list or set read returns at most `max_items`, and a long
string value, each hash value, and each list or set element is cut at
`max_value_bytes` with `truncated: true` in the result. A hash read returns at
most `max_items` fields (alphabetically first) and reports the total in
`count`; `HGETALL` still pulls the whole hash server-side before that slice.

## Security

### Redis adapter

The `redis` adapter turns an allowlisted set of Redis keys into MCP tools. The
model never supplies a key name: a key's `key_pattern` placeholders are the only
arguments its tools accept, so `user:{id}:profile` can read `user:42:profile`
and nothing else.

- **Read-only by default.** `SET` and `DEL` exist only when the adapter has
  `allow_write_operations: true` *and* that key has `writes: true`; `set_` is
  only offered for `string` keys, `delete_` for any write-enabled key.
- **No escape hatches.** `KEYS`, `SCAN`, `EVAL`, `CONFIG` and `FLUSH*` are not
  implemented. Wildcards in a key pattern are rejected when the config loads,
  because they could only ever match a literal key name here.
- **Bounded reads.** A list or set read returns at most `max_items` (a key's own
  cap can only lower the adapter's), a hash read returns at most `max_items`
  fields, and every string, hash value, or list/set element is cut at
  `max_value_bytes` with `truncated: true`. `SMEMBERS` and `HGETALL` still read
  the whole set or hash server-side before the output is capped, so a very large
  set or hash costs Redis work; prefer `list` keys where that matters.
- **Secrets.** The URL comes from the environment variable named by `url_env`,
  never from the YAML, and connection errors never echo it.
- **Failures** surface as `AdapterError` with the Redis exception class name, not
  a stack trace, and every call is audit-logged by the server core like any other
  adapter's.

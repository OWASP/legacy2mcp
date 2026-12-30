# Elasticsearch / OpenSearch (`type: elasticsearch`)

Everything about the `elasticsearch` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/elasticsearch/`](../../src/legacy2mcp/adapters/elasticsearch/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys)

## Setup

### Search an Elasticsearch or OpenSearch index

Install the client for the selected backend:

```bash
pip install "legacy2mcp[elasticsearch]"  # Elasticsearch Python client
pip install "legacy2mcp[opensearch]"     # OpenSearch client
```

Each listed index is an explicit read-only allowlist. Mapping inspection
validates every configured search and filter field at startup. Search fields
must have supported string-like mappings (`text`, `match_only_text`, `keyword`,
or `constant_keyword`); filter fields must have mapped supported scalar types.
Object property paths such as `address.city` and multi-fields such as
`name.keyword` are resolved from mappings. Nested-object descendants are not
exposed as simple filters. The model supplies a text query, configured
equality filters, and an optional result size capped by `max_size`. It cannot
send query DSL, choose an index, run scripts, or change documents. Credentials
are read only from environment variables:

```yaml
adapters:
  - id: product-search
    type: elasticsearch
    config:
      backend: elasticsearch # or opensearch
      hosts:
        - https://search.internal:9200
      username_env: ES_USERNAME
      password_env: ES_PASSWORD
      # Alternatively, replace username_env/password_env with:
      # api_key_env: ES_API_KEY
      timeout_seconds: 15
      indices:
        - name: products
          description: Search the product catalog
          search_fields: [name, description]
          filter_fields: [category, price]
          return_fields: [name, description, category, price]
          max_size: 50
```

Supported equality filter mappings are keyword, integer, long, short, byte,
float, double, half_float, scaled_float, boolean, and date. Unsupported and
object/nested fields are rejected if configured, so a typo cannot silently
narrow the available filters. Both `search_<index>` and `get_<index>` are
generated for each successfully mapped configured index. The adapter prefixes
these tool names with the configured adapter ID. `get_<index>` retrieves one
document by ID. Search and get responses expose only source fields in
`return_fields`; if omitted, it defaults to the unique combination of
`search_fields` and `filter_fields`. Search results contain `total`,
`total_relation`, and `hits`. An
integer backend total is reported with `total_relation: "eq"`; object-form
totals preserve the backend relation (`"eq"` or `"gte"`) so a lower-bound
count is not mistaken for an exact count.

Configure concrete index names. Index aliases are not supported: mapping
discovery requires a response under the configured index name and will fail if
the target resolves to concrete backing indices instead. This avoids selecting
one mapping arbitrarily when an alias spans multiple indices.

OpenSearch uses the same shape with `backend: opensearch` and its separately
installable client:

```bash
pip install "legacy2mcp[opensearch]"
```

```yaml
adapters:
  - id: product-search
    type: elasticsearch
    config:
      backend: opensearch
      hosts:
        - https://search.example.internal:9200
        - https://search-backup.example.internal:9200
      api_key_env: OPENSEARCH_API_KEY
      timeout_seconds: 15
      indices:
        - name: products-v2
          description: Search the product catalog
          search_fields: [name, description]
          filter_fields: [category, price, available]
          return_fields: [name, description, category, price, available]
          max_size: 50
```

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.backend` | — | required backend: `elasticsearch` or `opensearch` |
| `adapters[].config.hosts` | — | one or more required HTTP(S) backend URLs |
| `adapters[].config.username_env` | unset | env var holding the username for basic authentication; configure with `password_env` |
| `adapters[].config.password_env` | unset | env var holding the password for basic authentication; configure with `username_env` |
| `adapters[].config.api_key_env` | unset | env var holding the API key; use instead of username/password authentication |
| `adapters[].config.timeout_seconds` | `15` | backend request timeout in seconds |
| `adapters[].config.indices` | — | one or more required index allowlist entries |
| `adapters[].config.indices[].name` | — | required concrete index name |
| `adapters[].config.indices[].search_fields` | — | one or more required mapped fields searched by the fixed text query |
| `adapters[].config.indices[].filter_fields` | `[]` | mapped fields available as equality filters |
| `adapters[].config.indices[].return_fields` | unique combination of `search_fields` and `filter_fields` | source fields exposed by search and get responses |
| `adapters[].config.indices[].max_size` | `50` | maximum search results per call (1–1000) |

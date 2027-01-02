# Notion (`type: notion`)

Everything about the `notion` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/notion/`](../../src/legacy2mcp/adapters/notion/), and an example config in [`examples/notion/`](../../examples/notion/). It talks to the Notion REST API using plain `requests` (no extra dependency) and pins `Notion-Version: 2026-12-01` by default.

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### 1. Create a read-only integration token

In Notion's integration settings, create an internal integration with **read content** capability only (no update or insert capabilities), and store its token in an environment variable:

```bash
export NOTION_TOKEN=...   # never in config.yaml
```

### 2. Share only allowlisted roots

In Notion, explicitly connect the integration only to the specific pages and databases you want exposed. This is the first layer of access control; the adapter also verifies parent chains in code.

### 3. Write the config

Auto-detection via `legacy2mcp init` is not included in v1, so create `config.yaml` directly (or copy [`examples/notion/config.template.yaml`](../../examples/notion/config.template.yaml)):

```yaml
# config.yaml
adapters:
  - id: wiki
    type: notion
    config:
      token_env: NOTION_TOKEN
      pages:
        - "00000000-0000-0000-0000-000000000001"
      databases:
        - "00000000-0000-0000-0000-000000000002"
      max_results: 50
      max_chars: 20000
      notion_version: "2026-12-01"
```

Then inspect the discovered tools and schemas:

```bash
legacy2mcp inspect --config config.yaml
```

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_search(query?, object_type?, limit?)` | Searches pages and data sources via `POST /v1/search`, filters out trashed items and anything not descending from the configured allowlist, and caps hits at `max_results`. |
| `<id>_read_page(page_id)` | Checks the page against the allowlist, reads `GET /v1/pages/{id}/markdown`, caps output at `max_chars`, and reports `truncated: true` if cut or if `unknown_block_ids` appear. |
| `<id>_<db_slug>_query(limit?, filters?)` | Queries one resolved data source via `POST /v1/data_sources/{id}/query` with repeated `filter_properties` query parameters and a closed JSON Schema derived from its live properties and enums. Uses `<id>_<db_slug>_<ds_slug>_query` when a database has multiple active data sources. |

## Config keys

| Key | Default | |
| --- | --- | --- |
| `token_env` | required | The **name** of an environment variable holding the Notion internal integration token. |
| `pages` | `[]` | Allowlisted root page UUIDs (with or without hyphens). At least one of `pages` or `databases` is required. |
| `databases` | `[]` | Allowlisted database UUIDs, resolved to active `data_sources` at discovery time. |
| `max_results` | `50` | Maximum items returned by search and data-source queries (`1`–`200`), enforced server-side with `start_cursor` pagination and ID deduplication. |
| `max_chars` | `20000` | Maximum characters kept from `read_page` Markdown and long text/title properties (`1`–`200000`). Cut output sets `truncated: true`. |
| `notion_version` | `"2026-12-01"` | Pinned `Notion-Version` header (`YYYY-MM-DD`, quoted in YAML). |
| `timeout_seconds` | `30.0` | Timeout per HTTP request. |
| `allow_write_operations` | `false` | Kept for consistency across adapters. No write tools exist in v1, so `true` adds nothing. |

## Security

- **Read-only in v1:** creating, updating, appending, and trashing Notion content are not implemented.
- **Two-layer allowlisting:** Notion UI sharing restricts what the token can see, and code-level parent-chain checks validate every `search` hit and `read_page` target against `pages` and resolved `data_sources` (because `/v1/search` has no root filter). Trashed and archived objects are skipped, and inaccessible (`403`/`404`) ancestors fail closed.
- **Closed filter schemas:** data-source queries expose only typed operators with live enums (`select`, `multi_select`, `status`, `date`, `number`, `checkbox`, and text types) and `additionalProperties: false` — no raw Notion filter JSON pass-through.
- **Pinned origin and no redirects:** requests go only to `https://api.notion.com` with `allow_redirects=False` and a 5 MB per-response cap. HTTP `429` and `529` responses back off honoring `Retry-After` (capped at 30 s).
- **Secrets and error hygiene:** only the env var name lives in YAML, upstream response bodies are never echoed back in `AdapterError` messages, and `audit_log_arguments` redacts free-text search queries and query filter values in the audit log while keeping `object_type`, `limit`, and `page_id`.
- **Bounded output and untrusted text:** page titles, Markdown, and database cells come from workspace content and should be treated as untrusted input. Results are capped by `max_results` and `max_chars`, and cut or incomplete responses return `truncated: true`.

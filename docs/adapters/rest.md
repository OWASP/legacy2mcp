# REST APIs (`type: rest`)

Everything about the `rest` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/rest/`](../../src/legacy2mcp/adapters/rest/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at your own REST API

There's no WSDL or live database schema to introspect a plain REST/JSON API
from, so the `rest` adapter's endpoint list is explicit config -- write it
by hand, or generate a starting point with `legacy2mcp init` (see
[cli.md](../cli.md#generate-a-config-automatically)).

```yaml
# config.yaml
adapters:
  - id: orders
    type: rest
    config:
      base_url: "https://api.example.com"
      auth:
        type: bearer
        token_env: "ORDERS_API_TOKEN"
      allow_write_operations: false
      endpoints:
        - name: get_order
          method: GET
          path: "/orders/{order_id}"
          params:
            - { name: order_id, location: path, type: integer, required: true }
        - name: create_order
          method: POST
          path: "/orders"
          write: true   # stays hidden unless allow_write_operations: true
          params:
            - { name: total, location: body, type: number, required: true }
```

A production-shaped template lives at
[`examples/rest/config.template.yaml`](../../examples/rest/config.template.yaml).

For APIs requiring a custom API-key header (for example SAP's `APIKey`
header), set `auth` under the REST adapter's `config`:

```yaml
auth:
  type: api_key
  header_name: APIKey
  key_env: SAP_API_KEY
```

Set `SAP_API_KEY` in the environment of the process running legacy2mcp.
The value is sent verbatim in the configured header on each invocation; it
is never stored in the YAML or exposed as a tool argument. Missing, empty,
or invalid keys fail before the request is sent. Use printable ASCII without
surrounding whitespace and a valid custom HTTP field name, not reserved
authentication, media-type, routing, or framing headers. Use HTTPS for the
backend. Redirects are not followed with `api_key` authentication because
a custom credential header could otherwise be forwarded to another host;
configure the final endpoint URL instead.

For APIs that use the OAuth 2.0 client credentials flow (for example
[Microsoft Dataverse](../connecting/dynamics.md)), use `oauth2`. The adapter
requests the access token itself and renews it before it expires:

```yaml
auth:
  type: oauth2
  token_url: https://login.example.com/oauth2/token
  client_id: my-client-id
  client_secret_env: ORDERS_CLIENT_SECRET
  scope: orders.read   # optional
```

This is the same block the SOAP adapter accepts. `file: auth.json` can replace
the other keys: a JSON file with `token_url`, `client_id`, `client_secret` and
an optional `scope`. A relative path is resolved from the config file's folder,
and the file holds a secret, so keep it out of git. If the API answers 401, the
adapter drops the token and repeats the call once with a new one. A write that
was redirected is not repeated, because it may have run already.

> [!NOTE]
> Both a non-`GET` method and an LLM-assisted classification are
> heuristics, not a guarantee the endpoint is actually safe to call
> unsupervised -- review `write:` flags and `allow_write_operations` before
> running against a real backend, same caveat as the SOAP adapter's
> write-verb heuristic (see [security.md](../security.md)).

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.base_url` | — | base URL the configured endpoints are relative to |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, `{type: bearer, token_env}`, `{type: oauth2, token_url, client_id, client_secret_env, scope}` (or `{type: oauth2, file: "auth.json"}`), or `{type: api_key, header_name, key_env}` |
| `adapters[].config.accept` | unset | one reviewed `Accept` media type, such as `application/fhir+json` or `application/json; charset=utf-8`; optional parameters use unquoted ASCII values; empty values, CR/LF and media-type lists are rejected |
| `adapters[].config.allow_write_operations` | `false` | expose endpoints marked `write: true` |
| `adapters[].config.timeout_seconds` | `15` | per-call HTTP timeout |
| `adapters[].config.endpoints[].name` / `.method` / `.path` / `.description` | — | one allowlisted endpoint; `path` uses `{param}` placeholders for path params |
| `adapters[].config.endpoints[].params[].name` / `.location` / `.type` / `.required` | — | `location` is `path`, `query`, or `body` |
| `adapters[].config.endpoints[].params[].enum` | unset | a closed set of allowed values, enforced by schema validation — not just descriptive |
| `adapters[].config.endpoints[].write` | `false` | gates this endpoint behind `allow_write_operations` |
| `adapters[].config.endpoints[].confidence` / `.error_codes` / `.needs_review` | unset / `[]` / `false` | only ever populated by `legacy2mcp discover` + `init --from-contract` — how much to trust the finding, known error responses, and whether a human should look at it |

`accept` applies to all endpoints in that REST adapter. It is configuration,
not a tool argument: callers cannot supply request headers. Without it, the
HTTP client's default `Accept` header is unchanged. Authentication continues
to use `auth` and environment variables, independently of this media type.

## Security

### REST adapter + `legacy2mcp init`

1. **There is no live schema for a plain REST API** the way there is a
   WSDL or a database catalog -- the `rest` adapter trusts its config's
   endpoint list, method, path, and param shapes as-is. Nothing about a
   hand-written or `legacy2mcp init`-generated `config.yaml` is verified
   against the real backend until you actually call it.
2. **`legacy2mcp init`'s read/write classification is a heuristic, not
   semantic analysis**, same caveat as the SOAP adapter's write-verb
   check: it defaults to "non-`GET` is a write", optionally refined by an
   LLM's best guess from the route name/path/params. A `GET` endpoint
   that mutates state, or a `POST` that's actually a search, would not be
   caught. Review every `write:` flag in the generated file -- it only
   ever controls what *could* be exposed; `allow_write_operations` always
   generates as `false`.
3. **Parameter types the scanner couldn't confidently infer default to
   `string`** and are left as a `# TODO` in the generated file, not
   silently guessed as something more specific.
4. **The LLM step, when enabled, sends only the already-detected
   endpoint names/paths/params it flagged as ambiguous** to the
   configured OpenAI-compatible API -- never a dump of the repo's
   source. It's still a third-party API call; use `--scan-only` if that
   repo's structure itself shouldn't leave your machine.
5. **The LLM API key and any GitHub token are read from an environment
   variable name, or typed at a hidden interactive prompt** -- never as
   a plain CLI argument, and never written to the generated config or
   to disk.
6. **`legacy2mcp init` clones the target repo and parses it with `ast`
   only** -- it never executes any code from the scanned repo.

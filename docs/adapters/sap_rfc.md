# SAP RFC / BAPI (`type: sap_rfc`)

Everything about the `sap_rfc` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/sap_rfc/`](../../src/legacy2mcp/adapters/sap_rfc/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### SAP RFC / BAPI

> [!WARNING]
> This adapter has not yet been tested against a live SAP system. Its first
> release supports reads only and is tested offline against hand-written
> metadata fixtures based on SAP's archived PyRFC documentation. Validate the
> generated tools against your system before relying on them.

SAP's NW RFC SDK is proprietary and must be downloaded and installed by the
user. The adapter also needs an importable module named `pyrfc` that exposes
the `pyrfc.Connection` API. PyRFC itself is
[archived upstream](https://github.com/SAP-archive/PyRFC), so legacy2mcp does
not install or endorse a particular build. SAP's last release, an internal
build, or a maintained fork can be used if it provides that API.

```yaml
# config.yaml
adapters:
  - id: billing
    type: graphql
    config:
      url: "https://billing.internal/graphql"
      auth:
        type: bearer
        token_env: BILLING_API_TOKEN
      allow_write_operations: false
      scalars:
        DateTime: string        # custom scalars a variable may use
      operations:
        - name: get_invoice
          query: |
            query GetInvoice($id: ID!) { invoice(id: $id) { id total status } }
        - name: cancel_invoice  # a mutation: hidden unless allow_write_operations: true
          query: |
            mutation Cancel($id: ID!) { cancelInvoice(id: $id) { id status } }
```

Each operation becomes one tool, `<adapter_id>_<name>`, whose arguments are the
document's variables. The model never sends query text:

```text
billing_get_invoice {"id": "1"}
-> {"invoice": {"id": "1", "total": 42.5, "status": "paid"}}
```

Introspection isn't used, so this works against servers that turn it off. A
template lives at
[`examples/graphql/config.template.yaml`](../../examples/graphql/config.template.yaml);
see [security.md](graphql.md#graphql-adapter) for what is and isn't checked.
  - id: sap
    type: sap_rfc
    config:
      connection:
        user_env: SAP_USER
        password_env: SAP_PASSWORD
        client_env: SAP_CLIENT
        ashost_env: SAP_ASHOST
        sysnr_env: SAP_SYSNR
        lang: EN
      timeout_seconds: 15
      allow_write_operations: false
      functions:
        - name: BAPI_USER_GET_DETAIL
          description: Read one user's details.
          write: false
        - name: BAPI_SALESORDER_CREATEFROMDAT2
          write: true  # accepted for future use, but never exposed yet
```

```bash
export SAP_USER=readonly_user
export SAP_PASSWORD='...'
export SAP_CLIENT=100
export SAP_ASHOST=sap.example.internal
export SAP_SYSNR=00

legacy2mcp inspect --config config.yaml
```

Every read entry becomes one fixed tool. The model never supplies an RFC
function name. Function metadata supplies the schema: `IMPORTING`, `CHANGING`
and `TABLES` parameters are inputs, while `EXPORTING`, `CHANGING` and `TABLES`
values are returned. Structures and table rows are closed nested objects with
`additionalProperties: false`. Decimal and NUMC values remain strings, which
preserves precision and leading zeroes.

SAP namespace slashes are changed to underscores for the MCP tool name, so
`/ABC/GET_X` becomes `sap__ABC_GET_X`. Config loading fails if two function
names map to the same tool name. A defense-in-depth blocklist also rejects
known arbitrary-code, OS-command, generic-table-read, and transaction-helper
functions. The explicit allowlist still needs human review; the blocklist is
only a backstop. See the [security model](#sap-rfc--bapi-adapter).

Discovery uses one short-lived connection for its sequential metadata lookups;
each tool call opens a separate connection and closes it afterward.
`timeout_seconds` is passed to PyRFC's per-call timeout option.
Read BAPIs that report `A`, `E`, or `X` in a `RETURN` structure or table fail
with `AdapterError`; `W`, `I`, and `S` messages stay in the returned result.

Write entries are accepted so a config can record the intended allowlist, but
this first version never exposes them, even when `allow_write_operations` is
true. BAPI commit and rollback support is deferred until it can be validated
against a live SAP system. Start from
[`examples/sap-rfc/config.template.yaml`](../../examples/sap-rfc/config.template.yaml).

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.connection.user_env` | — | env var holding the SAP user |
| `adapters[].config.connection.password_env` | — | env var holding the SAP password |
| `adapters[].config.connection.client_env` | — | env var holding the SAP client number |
| `adapters[].config.connection.ashost_env` | — | env var holding the application server host |
| `adapters[].config.connection.sysnr_env` | — | env var holding the SAP system number |
| `adapters[].config.connection.lang` | `EN` | SAP logon language |
| `adapters[].config.timeout_seconds` | `15` | per-call RFC timeout |
| `adapters[].config.allow_write_operations` | `false` | reserved for a later live-validated write implementation; writes are never exposed yet |
| `adapters[].config.functions[].name` | — | one explicitly allowlisted RFC-enabled function module or BAPI |
| `adapters[].config.functions[].description` | empty | tool description shown to MCP clients |
| `adapters[].config.functions[].write` | required | explicit safety classification; `true` entries are hidden in this read-only release |

## Security

### SAP RFC / BAPI adapter

1. **Only explicitly named function modules are reachable.** Every tool is
   bound to one `functions[].name` entry. There is no generic tool that takes
   an RFC name. A defense-in-depth blocklist refuses known arbitrary-code,
   OS-command, generic-table-read, and transaction-helper functions even when
   configured. That list is only a backstop: you still have to review every
   function in the allowlist and confirm that it is safe for agent use.
2. **The first release is read only.** Every function must declare `write`
   explicitly. A `write: true` entry is accepted but never exposed, even if
   `allow_write_operations: true`. Commit and rollback support is deferred
   until it can be tested against a live SAP system. The adapter never calls
   `BAPI_TRANSACTION_COMMIT`, so uncommitted changes from a mislabeled BAPI
   are discarded when its per-call connection closes. A custom function
   module that runs `COMMIT WORK` internally can still persist changes, so
   `write: false` remains a promise made by the config author, not something
   the adapter can verify.
3. **Schemas come from SAP metadata.** Import, changing, export, structure,
   and table metadata is turned into closed JSON schemas. Namespaced SAP
   names are made MCP safe, and config is rejected when two names would
   collide after that mapping.
4. **Connections are isolated.** Discovery and each call use a fresh PyRFC
   connection and close it afterward. Tool calls pass `timeout_seconds` to
   the RFC call timeout. A connection is never shared across concurrent
   calls.
5. **Credentials stay out of YAML and errors.** User, password, client,
   application host, and system number come from environment variables named
   in config. Backend exceptions become clean `AdapterError` messages without
   connection details.
6. **BAPI return errors are failures.** A read BAPI that reports `A`, `E`, or
   `X` in `RETURN` raises `AdapterError`. Warning, information, and success
   messages remain in the result.

The adapter has not yet been tested against a live SAP system. Its fixtures
are hand written from the function metadata shapes documented by SAP's
archived PyRFC project. PyRFC is archived and the NW RFC SDK must be installed
separately by the user; review the dependency and generated schemas before
using this adapter in production.

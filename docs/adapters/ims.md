# IBM IMS Connect (`type: ims`)

Everything about the `ims` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/ims/`](../../src/legacy2mcp/adapters/ims/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Point it at IBM IMS via IMS Connect

> **Note:** Not verified against a live IMS Connect instance. The wire codec
> (`wire.py`) is checked byte-for-byte against IBM's documented `HWSIMSCB`,
> `HWSSMPL0`/`HWSSMPL1`, `CSM`, and `RSM` layouts and tested against an
> in-process fake server.

Standard library only (no extra package required). Each allowlisted transaction
under `transactions` becomes `<adapter_id>_<name>`.

```yaml
# config.yaml
adapters:
  - id: mainframe
    type: ims
    config:
      host: imsconnect.example.internal
      port: 9999
      datastore: IMS1
      client_id: LEG2MCP
      exit_id: "*SAMPL1*"
      codepage: cp037
      tls: true
      tls_ca_file_env: IMS_CA_BUNDLE
      allow_write_operations: false
      timeout_seconds: 15
      max_response_bytes: 1048576
      max_segments: 100
      transactions:
        - name: get_balance
          code: GETBAL
          read_only: true              # required to expose without allow_write_operations
          commit_mode: CM1
          fields:
            - name: account_id
              type: string
              length: 12
          response_fields:
            - name: status
              type: string
              length: 4
            - name: balance_cents
              type: integer
              length: 10
```

| Key | Meaning |
|---|---|
| `host`, `port` | IMS Connect host (name, IPv4, or IPv6) and TCP port. |
| `datastore` | Target IMS datastore ID (`IRM_IMSDESTID`, 1–8 characters). |
| `client_id` | Client identifier in the IRM (`IRM_CLIENTID`, default `LEG2MCP`). |
| `exit_id` | IMS Connect user message exit identifier (`IRM_ID`, default `*SAMPL1*`). |
| `lterm` | Optional 1–8 character logical terminal override (`IRM_LTERM`). |
| `codepage` | Character encoding / EBCDIC code page (default `cp037`). Values that exceed a field's encoded byte length are rejected, never truncated. |
| `tls`, `tls_ca_file_env`, `tls_client_cert_env`, `tls_client_key_env` | Wrap the socket in TLS (with optional mutual TLS) using file paths from environment variables. |
| `racf_userid_env`, `racf_group_env`, `racf_password_env` | Optional RACF credential env var names (never put values in YAML). `racf_password_env` requires `tls: true` unless `allow_plaintext_racf_password: true` is set. |
| `allow_plaintext_racf_password` | `false` by default. Explicit opt-out allowing `racf_password_env` with `tls: false` (only for an isolated test LPAR or an AT-TLS tunnel; logs a startup warning). |
| `allow_write_operations` | `false` by default. Transactions without `read_only: true` stay hidden until enabled. |
| `redact_audit_arguments` | `true` by default; keeps transaction argument values out of the audit log. |
| `timeout_seconds` | One deadline covering connect, TLS, send, and full reply. Default 15, max 300. |
| `max_response_bytes` | Hard cap on reply size checked from `LLLL` before reading (default 1 MiB, max 64 MiB). |
| `max_segments` | Maximum number of `LLZZ` data segments accepted per reply (default 100). |
| `transactions` | Allowlisted transactions: `name`, `code`, `read_only`, `commit_mode` (`CM0`/`CM1`), `fields`, and optional `response_fields`. |

**Reads and writes.** Every IMS transaction is treated as a write unless its
config entry sets `read_only: true`. Transaction names are never inspected to
guess read-only safety.

A template lives at [`examples/ims/config.template.yaml`](../../examples/ims/config.template.yaml).

## Security

### IBM IMS Connect adapter

> **Status:** Not verified against a live IMS Connect instance. Tested offline
> against IBM-documented `HWSIMSCB`, `CSM`, and `RSM` byte vectors and an
> in-process fake server.

1. **Every transaction defaults to write.** Names are never used to guess read
   vs. write behaviour: a transaction is exposed when `allow_write_operations` is
   false only if its entry sets `read_only: true`.
2. **No truncation on field overflow.** Input fields and fixed header values
   are encoded in `codepage` (default `cp037`) and rejected if their encoded
   length exceeds the configured field byte width, avoiding silent truncation of
   accounts, amounts, or security identifiers.
3. **One deadline and bounded replies.** One timeout covers connecting, TLS,
   sending, and receiving. If a request times out after being sent, the error
   explicitly warns that a write may have taken effect; calls are never retried.
   Replies are bounded by both `max_response_bytes` (checked from `LLLL` before
   allocating/reading) and `max_segments` (`LLZZ` count).
4. **Transport and credentials.** Set `tls: true` (via IMS Connect AT-TLS/TLS)
   when traffic leaves a trusted network; `racf_password_env` requires
   `tls: true` by default so passwords are never sent over plain TCP unless
   `allow_plaintext_racf_password: true` is explicitly set (for an isolated
   test LPAR or an AT-TLS tunnel only, with a startup warning logged). RACF
   user ID, group, password, and TLS key paths come from environment variables
   only, never YAML or error text, and `redact_audit_arguments: true` keeps
   argument values out of audit logs.

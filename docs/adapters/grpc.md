# gRPC (`type: grpc`)

Everything about the `grpc` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/grpc/`](../../src/legacy2mcp/adapters/grpc/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at a gRPC service

```bash
pip install "legacy2mcp[grpc]"   # adds grpcio, grpcio-reflection and protobuf
```

```yaml
# config.yaml
adapters:
  - id: banking
    type: grpc
    config:
      target: "banking.example.com:443"   # host:port, no URL scheme
      # descriptor_set: ./banking.protoset   # omit to use server reflection
      token_env: BANKING_GRPC_TOKEN         # bearer token, never in the YAML
      timeout_seconds: 15
      max_response_bytes: 4194304           # 4 MiB
      allow_write_operations: false
      operations:                           # only these methods can become tools
        - service: banking.AccountService
          method: GetAccount
        - service: banking.AccountService
          method: AccountSummary
          read_only: true                   # a read without a read verb
        - service: banking.AccountService
          method: GetAndResetBalance
          write: true                       # a write despite its Get prefix
```

Each listed unary method that passes the write gate becomes one tool, such as
**`banking_GetAccount`**. Arguments use the request fields' protobuf JSON names
(lowerCamelCase or a custom `json_name`). Every object is closed with
`additionalProperties: false`.

```text
banking_GetAccount {"accountId": "A-1"}
-> {"accountId": "A-1", "balanceCents": "1250", "status": "ACTIVE"}
```

Values follow protobuf's JSON mapping: 64-bit integers are decimal strings, enums
are value names, `bytes` is base64, and map keys are strings (integer keys in
canonical decimal form). At most one member of a `oneof` may be set. Responses
use the same mapping and include default values for fields without presence.
Unset optional fields can be absent. Responses can include well-known types
such as `Timestamp`.

For **exposed methods**, startup fails if the request contains recursive
messages, groups or well-known types other than `google.protobuf.Empty`.
The error names the method. Hidden writes skip request schema generation.

**Where the message types come from.** With `descriptor_set`, they come from a
`FileDescriptorSet` built with
`protoc --include_imports --descriptor_set_out=banking.protoset banking.proto`;
a relative path is resolved against the config file's folder. Without it, they
come from the server's reflection service (`grpc.reflection.v1alpha`), fetched
once at startup within `timeout_seconds` in total. A server without reflection
gives a startup error that says to set `descriptor_set`. Either way, each listed
service and method must exist and be unary, or startup fails; streaming methods
aren't supported.

**Reads and writes.** A method is a read when its name starts with a read verb as
a whole word: `Get`, `List`, `Read`, `Fetch`, `Find`, `Search` or `Describe`,
followed by an uppercase letter, a digit, `_` or nothing (`GetAccount`,
`get_account` and `Get` are reads; `Getaway`, `Listen` and `Fetcher` are not).
Anything else is a write, and a write's tool exists only with
`allow_write_operations: true`. Two per-operation overrides change this:
`write: true` makes a read-named method a write, and `read_only: true` makes any
method a read and so **exposes it without the write gate**. Review a `read_only`
entry as you would a write; see [security.md](#grpc-adapter). Setting
both on one operation is a config error.

**Transport.** TLS is the default, verified against the system roots or the PEM
bundle whose path is in the variable named by `ca_bundle_env`. Plaintext needs
`insecure: true`, logs a warning at startup, and can't be combined with
`token_env`. The token is sent as `authorization: Bearer <token>` on reflection
and on every call. Calls are never retried, by the adapter or by gRPC itself.

A template lives at [`examples/grpc/config.template.yaml`](../../examples/grpc/config.template.yaml).
Tool names don't include the service, so two listed operations with the same
method name are a config error.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.target` | — | `host:port` with no URL scheme (DNS name, IPv4, or bracketed IPv6) |
| `adapters[].config.descriptor_set` | none (server reflection) | path to a `FileDescriptorSet` built with `protoc --include_imports`; a relative path resolves against the config file's folder |
| `adapters[].config.insecure` | `false` | use a plaintext channel (logs a warning); can't be combined with `token_env` |
| `adapters[].config.token_env` | none | env var holding a bearer token, sent on reflection and every call |
| `adapters[].config.ca_bundle_env` | none (system roots) | env var holding the path of a PEM CA bundle used to verify the server |
| `adapters[].config.timeout_seconds` | `15` | deadline for each call, and for all of reflection together; more than 0, at most 300 |
| `adapters[].config.max_response_bytes` | `4194304` (4 MiB) | largest response (or reflection answer) accepted; 1 to 67108864 (64 MiB) |
| `adapters[].config.allow_write_operations` | `false` | expose methods classified as writes |
| `adapters[].config.operations[].service` | — | fully qualified service name, e.g. `banking.AccountService` |
| `adapters[].config.operations[].method` | — | a unary method of that service; the tool is `<adapter_id>_<method>`, so method names must be unique |
| `adapters[].config.operations[].read_only` | `false` | treat as a read even without a read verb; bypasses the write gate |
| `adapters[].config.operations[].write` | `false` | treat as a write even with a read verb; can't be combined with `read_only` |

## Security

### gRPC adapter

1. **Only listed methods can become tools.** Each entry under `operations:`
   names a service and a method. An empty list exposes no tools. Without a
   `descriptor_set`, discovery calls the server's reflection service to look up
   listed methods. Every listed method must exist and be unary at startup,
   even if the write gate hides it.
2. **Writes are hidden by default.** A method whose name doesn't start with a
   read verb as a whole word (`Get`, `List`, `Read`, `Fetch`, `Find`,
   `Search`, `Describe`) is a write, and its tool exists only with
   `allow_write_operations: true`. A hidden write is never registered, so it
   can't be called through the server or by calling the adapter directly.
   `write: true` forces a read-named method like `GetAndResetBalance` to be a
   write.
3. **`read_only: true` bypasses the write gate.** It is a human assertion that
   a method changes nothing, and the adapter can't check it. Review a
   `read_only` entry the way you'd review enabling a write: the method is
   exposed even with `allow_write_operations: false`. A warning is logged when
   the method's name looks like a write.
4. **Arguments are checked against the real message type.** The input schema
   is built from the method's request descriptor, with every object closed by
   `additionalProperties: false`, at most one member per `oneof`, typed map keys
   and bounded integers. For exposed methods, recursive messages, groups and
   well-known types other than `google.protobuf.Empty` in the request cause
   startup to fail. Hidden writes skip request schema generation.
   Types are loaded into a descriptor pool of the adapter's own, so one
   adapter's types can't affect another's.
5. **TLS by default; a token needs TLS.** The channel uses TLS verified
   against the system roots or `ca_bundle_env`. Plaintext needs
   `insecure: true` and logs a warning at startup. `token_env` with
   `insecure: true` is a config error, so a bearer token is never sent in the
   clear. The token and CA bundle are read from the environment at startup;
   an error names the variable, never its value or the file's path.
6. **Every call is bounded and sent once.** Each call has a deadline of
   `timeout_seconds`, and server reflection has one deadline for all of its
   requests. Responses and reflection answers over `max_response_bytes` are
   refused. Retries are off at the channel level, so neither the adapter nor
   a service config sent by the server can repeat a write.
7. **Backend error details are never returned or logged.** A gRPC status
   error gives a fixed message with the status code name, such as
   `banking_GetAccount: backend returned PERMISSION_DENIED.`. Local conversion
   failures have no gRPC status code. The server's status details,
   `debug_error_string`, the peer address, metadata, and
   protobuf conversion errors are not put in the error, the audit log or the
   application log at any level, and the original exception isn't chained.
   `RESOURCE_EXHAUSTED` names no cause, since it can come from the server's
   own quota or from `max_response_bytes`. Under server reflection, error
   messages don't echo type or field names from the server.
8. **Arguments are audit-logged before they are validated.** As with every
   adapter, the call's arguments are written to the audit log before schema
   validation. If a request message carries sensitive business fields
   (account numbers, personal data), review the audit log's handling
   separately; the adapter doesn't redact fields.
9. **Authorization is the server's job.** `adapters[].authorization` patterns
   are applied by the server's dispatch to the tools the adapter returns.
   They can only narrow what the write gate exposes; the adapter itself does
   no per-caller checks.

What it does *not* do yet: streaming RPCs, mutual TLS, servers that offer
only `grpc.reflection.v1` (use `descriptor_set`), and `init --grpc-target`.

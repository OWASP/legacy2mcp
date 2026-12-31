# GraphQL (`type: graphql`)

Everything about the `graphql` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/graphql/`](../../src/legacy2mcp/adapters/graphql/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at a GraphQL API

```bash
pip install "legacy2mcp[graphql]"   # adds graphql-core
```

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url` | — | the GraphQL endpoint every operation is POSTed to |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, or `{type: bearer, token_env}` |
| `adapters[].config.allow_write_operations` | `false` | expose mutations |
| `adapters[].config.timeout_seconds` | `15` | per-call HTTP timeout |
| `adapters[].config.scalars` | `{}` | custom scalar name → `string`, `integer`, `number` or `boolean`; any other non-built-in variable type is a config error unless declared in `schema_sdl` |
| `adapters[].config.schema_sdl` | unset | optional inline GraphQL SDL defining `enum` and `input` types used by operation variables |
| `adapters[].config.operations[].name` / `.description` | — | one allowlisted operation; `name` is the tool-name suffix |
| `adapters[].config.operations[].query` | — | the full GraphQL document; its variables become the tool's arguments |
| `adapters[].config.operations[].operation_name` | unset | which operation to run, required when `query` holds more than one; only it and the document's fragments are sent |
## Security

### GraphQL adapter

1. **The LLM never sends query text.** Each operation under `operations:`
   stores its whole GraphQL document in config. A tool call supplies only
   values for the variables that document declares, checked against a
   schema built from its variable definitions (`additionalProperties:
   false`), so a model can't add fields, run introspection, or reach an
   operation that isn't in config.
2. **The document is parsed, not pattern-matched.** graphql-core parses
   each document once when the config is loaded. The operation type
   decides read vs write: a `mutation` is a write even if nothing in the
   config says so, and a `subscription` is rejected. A document with more
   than one operation must name the one to run in `operation_name`, and
   only that operation and the document's fragments are sent: anything
   else stored beside it, such as a mutation, never reaches the server,
   whether or not the server honours `operationName`. Unknown config keys
   are an error, so a typo or a `write:` flag can't be silently ignored.
3. **Mutations are hidden by default.** A mutation's tool only exists with
   `allow_write_operations: true` on the adapter.
4. **No free-form inputs.** Variables map from GraphQL's built-in scalars
   (`Int` keeps its 32-bit range) and lists of them. A custom scalar must
   be mapped to a JSON type under `scalars:`. Enums and input objects may
   be declared inline in `schema_sdl:` and compile to strict JSON Schema
   (`enum` values, `additionalProperties: false`); only `enum` and `input`
   definitions are accepted, and recursive input object cycles or
   undeclared types fail config validation rather than becoming an
   unchecked `object`.
5. **Any GraphQL error fails the call.** A response with an `errors` array
   is an error even when it also carries partial `data`, so a half-answer
   is never returned as a success. Error text is cut to the first few
   messages.
6. **Secrets stay in the environment.** `auth` is the REST adapter's block
   (`basic` with `password_env`, `bearer` with `token_env`).

What it does *not* do yet: recursive input objects, OAuth2,
`init --graphql-url` (drafting operations from introspection), and
subscriptions.

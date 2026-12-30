# ONC RPC (Sun RPC) (`type: oncrpc`)

Everything about the `oncrpc` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/oncrpc/`](../../src/legacy2mcp/adapters/oncrpc/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Point it at an ONC RPC (Sun RPC) service

No extra to install. The tools come from the service's `.x` file.

```yaml
# config.yaml
adapters:
  - id: billing
    type: oncrpc
    config:
      host: rpc.example.internal
      port: 20049                  # leave out to ask the host's portmapper
      definition: ./billing.x      # relative to this file
      program: BILLING_PROG
      version: BILLING_VERS
      allow_write_operations: false
      procedures:                  # only these can become tools
        - name: GET_BALANCE
        - name: LOOKUP_ACCOUNT
          read_only: true          # a read without a read verb
        - name: POST_PAYMENT       # a write: hidden until writes are allowed
```

| Key | Meaning |
|---|---|
| `host` | Host name or IP address. IPv6 works with or without brackets. |
| `port` | TCP port. It always wins. Without it, each call first asks the portmapper on `host` (port 111). |
| `definition` | The `.x` file, at most 1 MiB. |
| `program`, `version` | The names of the `program` and `version` blocks in it. |
| `allow_write_operations` | `false` by default. |
| `timeout_seconds` | One limit for a whole call, port lookup included. Default 15, at most 300. DNS lookup isn't covered. |
| `max_response_bytes` | Limit on one reply. Default 1 MiB, at most 64 MiB. |
| `procedures` | Each has a `name` and optionally `read_only: true` or `write: true`. |

Each listed procedure becomes one tool, such as **`billing_GET_BALANCE`**. A
single struct argument gives its fields as the tool's arguments. Any other single
argument is `arg`, and several arguments (`rpcgen -N`) are `arg1`, `arg2` and
so on.

| XDR | JSON |
|---|---|
| `int`, `short`, `char` and their unsigned forms | integer (`long` is 32 bits) |
| `hyper`, `unsigned hyper` | decimal string |
| `float`, `double` | number; a reply's `NaN` and infinities are strings |
| `bool` | boolean |
| `enum` | the member's name |
| `string` | string; the `<N>` limit counts UTF-8 bytes, and NUL is refused |
| `opaque` | base64 string |
| fixed and variable arrays | array |
| `struct` | object with no extra fields; `*` fields are optional or null |
| `union` | object with the discriminant and its arm's field |

**Reads and writes.** A procedure is a read when its name starts with a read verb
(`get`, `list`, `read`, `fetch`, `find`, `search`, `describe`) as a whole word.
In a name that starts in capitals the verb must be followed by `_`, a digit or
nothing: `GET_BALANCE` is a read; `LISTEN` and `GETATTRv3` are writes. `READ_AND_CLEAR`
also counts as a read, so mark anything like that `write: true`. `read_only:
true` exposes a procedure without the write gate; review it as you would a write.

**Limits.** TCP and `AUTH_NONE` only, with no encryption (see
[security.md](#onc-rpc-adapter)). Calls are never retried. Every
listed procedure's types must be usable, or startup fails and names the problem:
no recursive types (linked lists), `quadruple`, or inline `struct`/`enum`/`union`,
at most 32 levels and 5,000 type nodes. Types that only the C headers define,
such as `netobj`, are unknown unless the file defines them, and a file with a
string constant (`const X = "..."`) is rejected. A file that uses `#include` or `#ifdef` must be preprocessed first
(`cpp -P service.x > service.flat.x`). Strings must be UTF-8: a reply with other
bytes is an error.

The portmapper reports the port the server itself registered. Behind NAT or port
mapping (a container, for example) that can be wrong, so set `port`.

A template lives at [`examples/oncrpc/config.template.yaml`](../../examples/oncrpc/config.template.yaml).

## Security

### ONC RPC adapter

1. **Nothing is encrypted or authenticated.** Calls use `AUTH_NONE` over plain
   TCP, so anyone on the path can read and change them. A warning is logged at
   startup. Use it only on a trusted network or through a tunnel.
2. **Only listed procedures exist as tools**, and host, program, version and
   procedure come from the config, never from the model.
3. **Writes are hidden by default.** The read verb rule is a guess from the name;
   mark a read-named procedure that changes state `write: true`, and review every
   `read_only: true`.
4. **Replies are not trusted.** Lengths are checked before anything is built,
   all fragments together are capped by `max_response_bytes`, type nesting is
   bounded, and one deadline covers each call.
5. **The portmapper only chooses the port.** The call always goes to the
   configured `host`. Set `port` to skip the lookup.
6. **A failed write may still have happened.** When a call was sent and no good
   reply came back, the error says so. The adapter never retries.
7. **Errors quote no data**: they name the tool, the host and port, and what went
   wrong. Arguments are still written to the audit log like any adapter's.

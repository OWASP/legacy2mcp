# OPC UA (`type: opcua`)

Everything about the `opcua` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/opcua/`](../../src/legacy2mcp/adapters/opcua/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Point it at OPC UA variables

```bash
pip install "legacy2mcp[opcua]"   # adds asyncua
```

```yaml
# config.yaml
adapters:
  - id: plant
    type: opcua
    config:
      url_env: PLANT_OPCUA_URL     # opc.tcp://[user:pass@]host:port[/path], never in the YAML
      timeout_seconds: 5           # connect + session + read, end to end
      nodes:
        - name: boiler_temp
          node_id: "ns=2;s=Boiler1.Temperature"
          unit: degC
        - name: tank_level
          node_id: "ns=2;s=Tank3.LevelRaw"
          scale: 0.01              # value * scale + offset; the raw value comes back too
          offset: 0
          unit: m
```

Each node gets one fixed, read-only tool. None of them takes a node id, so the model can only
read the variables listed here:

```text
plant_read_boiler_temp {}
-> {"node_id": "ns=2;s=Boiler1.Temperature", "value": 71.5, "unit": "degC", "good": true,
    "status": "Good", "source_timestamp": "2026-12-22T06:41:07.120000",
    "server_timestamp": "2026-12-22T06:41:07.121000"}
```

A call connects, opens a session, reads the node's Value attribute and disconnects. A Bad or
Uncertain status is a result, not an error: `good` is false, `value` is null and `status` names
the code (`BadSensorFailure`, `BadNodeIdUnknown`, ...). Arrays, text, dates, byte strings
(base64) and localized text come back as plain JSON. There is no write or method-call tool in
this version.

For a secured endpoint set `security_policy` (`Basic256Sha256`, `Aes128_Sha256_RsaOaep` or
`Aes256_Sha256_RsaPss`) and `security_mode` (`SignAndEncrypt` by default, or `Sign`).
`client_cert_env` and `client_key_env` then name environment variables holding the client
certificate and key paths, and `server_cert_env` can pin the server's certificate (recommended in
production; without it the server's certificate is not pinned). With `security_policy: None` the
adapter logs a warning when it lists its tools, and refuses a username and password in the URL
unless `allow_insecure_credentials: true` is set, since they'd be sent unencrypted. A template
lives at [`examples/opcua/config.template.yaml`](../../examples/opcua/config.template.yaml); see
[security.md](#opc-ua-adapter) for what a call does on the server.

## Security

### OPC UA adapter

The `opcua` adapter reads allowlisted variables from an OPC UA server through
asyncua. The model never supplies a node id: each node in config gets one
fixed `read_<name>` tool.

1. **Allowlisted nodes only.** A node id cannot come from a tool argument,
   and tool inputs are empty objects with `additionalProperties: false`.
   Node ids are checked for the standard text form when the config loads.
   Unknown config keys are an error, so a typo can't silently change what is
   exposed.
2. **Read-only, with no switch to flip.** The adapter only reads the Value
   attribute. There is no write, method-call, browse or subscription path,
   and `allow_write_operations` is rejected as an unknown key rather than
   ignored.
3. **Reads hold nothing open.** Each call opens a session, reads one node
   and closes it, all within `timeout_seconds` (at most 60). A connection
   that fails halfway is closed too. Reading does not change anything on
   the server.
4. **Credentials stay in the environment.** The endpoint URL, including any
   username and password, is read from the variable named by `url_env` at
   call time. The credentials go to the session, not into the URL asyncua
   sees, so they don't end up in its logs. Certificate and key paths come
   from their own variables. Error messages name the variable and host,
   never the URL or password. asyncua is imported lazily and only installed
   with the `opcua` extra.
5. **No credentials over an unsecured channel.** With `security_policy:
   None`, listing the tools logs a warning that reads are neither signed nor
   encrypted, and a username and password in the URL are refused at call
   time, because they would cross the network in the clear. Setting
   `allow_insecure_credentials: true` lifts the refusal, for a lab or an
   isolated network only. Without `server_cert_env` the server's certificate
   is not pinned, so for production set it to the certificate you expect.

What it does *not* do yet: writes, method calls, browsing, subscriptions,
reading several nodes in one tool, and certificate-based user identity.

# MQTT (`type: mqtt`)

Everything about the `mqtt` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/mqtt/`](../../src/legacy2mcp/adapters/mqtt/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at MQTT telemetry

```bash
pip install "legacy2mcp[mqtt]"   # adds paho-mqtt
```

```yaml
# config.yaml
adapters:
  - id: plant
    type: mqtt
    config:
      url_env: PLANT_MQTT_URL      # mqtt(s)://user:pass@host:port, never in the YAML
      allow_write_operations: false
      wait_seconds: 2              # how long a read listens after subscribing
      topics:
        - name: boiler_temp
          topic: plant/boiler/1/temperature   # direction defaults to read
        - name: line_status
          topic: plant/line/+/status
          wildcard: true           # required for + or #; wildcard topics are read-only
          max_messages: 20
        - name: setpoint
          topic: plant/boiler/1/setpoint
          direction: write         # publish tool, only with allow_write_operations: true
          qos: 1
          fields:
            - { name: celsius, type: number, required: true }
```

Each topic gets fixed tools; none of them takes a topic, so the model can only reach the
topics listed here:

- **`plant_latest_boiler_temp`** (read-only, for `read` and `both` topics) connects with a
  clean session, subscribes to the topic, collects up to `max_messages` messages or waits
  `wait_seconds`, and disconnects:

  ```text
  plant_latest_boiler_temp {}
  -> {"messages": [{"topic": "plant/boiler/1/temperature", "payload": {"celsius": 71.5},
                    "qos": 0, "retained": true}],
      "count": 1, "timed_out": false}
  ```

  A retained value arrives right after subscribing, so the call usually returns at once.
  Without one, only what is published during the wait is seen; an empty list with
  `timed_out: true` means nothing arrived, and is not an error. A payload that is valid
  JSON comes back parsed, anything else as text; one over `max_payload_bytes` is cut short
  and flagged `"payload_truncated": true`.
- **`plant_publish_setpoint`** (a write, for `write` and `both` topics) only exists with
  `allow_write_operations: true`. Its arguments are the topic's `fields`, sent as one JSON
  payload. With `qos: 1` it succeeds only after the broker's `PUBACK`; `retain: true` asks
  the broker to keep the message as the topic's retained value.

For `mqtts://`, `tls_ca_file_env` names an environment variable holding the path of a CA
bundle to trust instead of the system's, and `tls_client_cert_env` / `tls_client_key_env`
hold a client certificate and key for mutual TLS. A template lives at
[`examples/mqtt/config.template.yaml`](../../examples/mqtt/config.template.yaml); see
[security.md](#mqtt-adapter) for what a call does on the broker.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url_env` | — | env var holding the `mqtt://` or `mqtts://` URL (default ports 1883 / 8883) |
| `adapters[].config.tls_ca_file_env` | unset | `mqtts` only: env var holding the path of a CA bundle; unset trusts the system CAs |
| `adapters[].config.tls_client_cert_env` / `.tls_client_key_env` | unset | `mqtts` only: env vars holding a client certificate and key path for mutual TLS; set both or neither |
| `adapters[].config.allow_write_operations` | `false` | expose the publish tools |
| `adapters[].config.timeout_seconds` | `5` | connecting, and waiting for `SUBACK` and a QoS 1 `PUBACK` |
| `adapters[].config.wait_seconds` | `2` | how long a latest call listens after subscribing (at most 60) |
| `adapters[].config.max_payload_bytes` | `65536` | largest payload a publish sends; longer received payloads are cut short |
| `adapters[].config.topics[].name` / `.description` | — | one allowlisted topic; `name` (letters, digits, `_`, `-`) is the tool-name suffix |
| `adapters[].config.topics[].topic` | — | the MQTT topic; `+` or `#` needs `wildcard: true` |
| `adapters[].config.topics[].direction` | `read` | `read` (latest tool), `write` (publish tool), or `both` |
| `adapters[].config.topics[].wildcard` | `false` | must be `true` for a topic with `+` or `#`; such a topic can only be read |
| `adapters[].config.topics[].qos` | `0` | `0` or `1`, for the subscription and for publishing |
| `adapters[].config.topics[].max_messages` | `1` | most messages one latest call returns (at most 100) |
| `adapters[].config.topics[].retain` | `false` | publish as the topic's retained value |
| `adapters[].config.topics[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the publish tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

## Security

### MQTT adapter

The `mqtt` adapter reads telemetry from an MQTT 3.1.1 broker through
paho-mqtt. The model never supplies a topic: each topic in config gets fixed
`latest_<name>` / `publish_<name>` tools.

1. **Allowlisted topics only.** A topic cannot come from a tool argument, and
   tool inputs use `additionalProperties: false`. Unknown config keys are an
   error, so a typo can't silently change what is exposed.
2. **No wildcard subscription by accident.** A topic containing `+` or `#` is
   rejected unless its entry sets `wildcard: true`, and the filter must be
   well formed. A wildcard topic can only be read, never published to.
3. **Publishing is a write, twice opted in.** Topics are `direction: read`
   unless they say otherwise, and a publish tool exists only for a `write` or
   `both` topic when the adapter also sets `allow_write_operations: true`. A
   control topic is therefore read-only by default. The payload is one JSON
   object checked against the topic's `fields` and capped at
   `max_payload_bytes`; with QoS 1 a publish succeeds only after `PUBACK`.
   `retain` is off unless the topic sets it.
4. **Reads hold nothing open.** Each call connects with a random client id
   and a clean session, subscribes to the one topic, collects up to
   `max_messages` messages or waits `wait_seconds` (at most 60), then
   disconnects. The broker keeps no session for the adapter and there are no
   background subscriptions. Reading does not change a retained value.
   Received payloads over `max_payload_bytes` are cut short and flagged.
5. **Credentials stay in the environment.** The broker URL, including any
   username and password, is read from the variable named by `url_env` at
   call time, and TLS CA, certificate and key paths from their own variables.
   Error messages name the variable and host, never the URL or password.
   paho-mqtt is imported lazily and only installed with the `mqtt` extra.

What it does *not* do yet: MQTT 5 properties, QoS 2, persistent sessions,
and WebSocket transport.

# JMS (`type: jms`)

Everything about the `jms` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/jms/`](../../src/legacy2mcp/adapters/jms/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at a JMS queue or topic

```bash
pip install "legacy2mcp[jms]"   # adds stomp.py
```

```yaml
# config.yaml
adapters:
  - id: orders_jms
    type: jms
    config:
      url_env: ORDERS_JMS_URL        # stomp:// or stomp+ssl:// URL, never in the YAML
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      destinations:
        - name: order-events
          kind: queue                # queue or topic; topics are send-only
          direction: both            # read -> browse, write -> send, both -> both
          max_messages: 10
          browse: true               # false: no browse tool for this queue (see below)
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
        - name: events
          kind: topic
          direction: write
          fields:
            - { name: kind, type: string, required: true }
```

`url_env` holds a `stomp://user:pass@host:port` or
`stomp+ssl://user:pass@host:port` URL, read from the environment on each call.
Default ports are 61613 for STOMP and 61614 for STOMP over TLS. The URL is
never placed in the YAML or logs.

Each destination gets fixed tools; none of them takes a destination name:

- **`orders_jms_browse_order_events`** (read-only, for queue destinations with
  `read` or `both`) subscribes with client acknowledgement, collects up to
  `max_messages` messages, then closes without acknowledging them. The broker
  requeues unacknowledged messages when the connection closes, which can mark
  them `redelivered` and count toward a broker delivery limit. The tool
  description says so. Set `browse: false` on a queue where that matters.
  `truncated` is true when the browse stopped at its limit. Bodies over
  `max_body_bytes` are cut short and flagged `body_truncated`.
- **`orders_jms_send_order_events`** (a write, for queues and topics with
  `write` or `both`) only exists with `allow_write_operations: true`. Its
  arguments are the destination's `fields`, sent as one JSON message. The
  call waits for the broker's STOMP `RECEIPT` before reporting success, and a
  broker `ERROR` or a missing receipt within `timeout_seconds` raises
  `AdapterError`. Topics are send-only because browsing a topic only sees
  messages published after subscribing unless a durable subscription exists.

Every call opens its own connection and closes it when done. A template lives
at [`examples/jms/config.template.yaml`](../../examples/jms/config.template.yaml).
See [security.md](#jms-adapter) for the safety model.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.url_env` | — | env var holding the `stomp://` or `stomp+ssl://` URL |
| `adapters[].config.allow_write_operations` | `false` | expose the send tools |
| `adapters[].config.timeout_seconds` | `5` | STOMP connect handshake, browse wait, and send receipt wait |
| `adapters[].config.max_body_bytes` | `65536` | largest body a send publishes; longer browsed bodies are cut short |
| `adapters[].config.destinations[].name` / `.description` | — | one allowlisted destination |
| `adapters[].config.destinations[].kind` | `queue` | `queue` or `topic`; topics are send-only |
| `adapters[].config.destinations[].direction` | `both` | `read` (browse tool), `write` (send tool), or `both`; topics require `write` |
| `adapters[].config.destinations[].max_messages` | `10` | most messages one browse returns |
| `adapters[].config.destinations[].browse` | `true` | `false` drops this destination's browse tool (browsing requeues unacknowledged messages) |
| `adapters[].config.destinations[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the send tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

## Security

### JMS adapter

The `jms` adapter reaches ActiveMQ and Artemis over STOMP. The model never
supplies a queue or topic name: each destination in config gets fixed
`browse_<name>` / `send_<name>` tools.

1. **Allowlisted destinations only.** A destination name cannot come from a
   tool argument, and tool inputs use `additionalProperties: false`. The
   adapter builds `/queue/<name>` or `/topic/<name>` from config.
2. **Sending is a write.** A send tool exists only when
   `allow_write_operations: true` and the destination has `direction: write`
   or `both`. Bodies are one JSON object checked against the destination's
   `fields` and capped at `max_body_bytes`.
3. **Browsing requeues.** `browse_` subscribes with `ack: client`, collects
   up to `max_messages`, and disconnects without acknowledging. The broker
   requeues unacknowledged messages, which can mark them `redelivered` and
   count toward a delivery limit. The browse tool description says this; set
   `browse: false` to drop the tool. Browsing topics is not offered because a
   plain topic subscription only sees messages published after subscribing.
4. **Bounded calls.** Each call opens its own STOMP connection, performs one
   operation, and closes it. The connect handshake, browse wait, and send
   receipt wait are each bounded by `timeout_seconds`; there are no
   background consumers. A send reports success only after the broker's
   `RECEIPT`, and surfaces a broker `ERROR` as `AdapterError`.
5. **Credentials stay in the environment.** The STOMP URL, including any
   username and password, is read from the variable named by `url_env` at
   call time. Error messages name the variable and host, never the URL or
   password. `stomp.py` is imported lazily and only installed with the `jms`
   extra.

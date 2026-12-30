# Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ) (`type: queue`)

Everything about the `queue` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/queue/`](../../src/legacy2mcp/adapters/queue/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at a RabbitMQ queue

```bash
pip install "legacy2mcp[queue]"   # adds pika
```

```yaml
# config.yaml
adapters:
  - id: orders_mq
    type: queue
    config:
      broker: rabbitmq
      url_env: ORDERS_AMQP_URL      # amqp(s)://user:pass@host/vhost, never in the YAML
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                       # same shape as discover --queue-config
        - name: order-events
          direction: both           # read -> peek, write -> publish, both -> both
          max_messages: 10
          peek: true                # false: no peek tool for this queue (see below)
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Each queue gets fixed tools; none of them takes a queue name, so the LLM can only reach
the queues listed here:

- **`orders_mq_peek_order_events`** (read-only, for `read` and `both` queues) returns up to
  `max_messages` waiting messages and puts every one back on the queue:

  ```text
  orders_mq_peek_order_events {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"}, "headers": {}, "redelivered": false},
                   {"body": {"orderId": 1002}, "headers": {}, "redelivered": false}],
      "count": 2, "truncated": true}
  ```

  `truncated` is true when the peek stopped at its limit, so more messages may be waiting. A
  body that is valid JSON comes back parsed, anything else as text; a body over
  `max_body_bytes` is cut short and flagged `"body_truncated": true`. Peeked messages come
  back marked `redelivered`, and on a quorum queue with a `delivery-limit` every peek counts
  as a delivery, so repeated peeks can dead-letter a message. The tool's own description
  says this, so the model sees it too. Set `peek: false` on a queue to drop its peek tool;
  see [security.md](#queue-adapter-rabbitmq) for what a peek does to a live queue.
- **`orders_mq_publish_order_events`** (a write, for `write` and `both` queues) only exists
  with `allow_write_operations: true`. Its arguments are the queue's `fields`, sent as one
  JSON message through the default exchange:

  ```text
  orders_mq_publish_order_events {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "429f1fc4b9b44fa598cf8b8a878440b2"}
  ```

Every call opens its own connection and closes it when done. `legacy2mcp init
--from-contract` turns a `discover --queue-config` contract into this config, with
`url_env: LEGACY_AMQP_URL` and writes off. A template lives at
[`examples/queue/config.template.yaml`](../../examples/queue/config.template.yaml).

An adapter-level `authorization` block works here as for every other adapter (see
[Authorization](../configuration.md#authorization)); a queue's tools are `peek_<queue>`, `publish_<queue>`
and, on SQS, `depth_<queue>` without the adapter prefix:

```yaml
    authorization:
      allowed_tool_patterns: ["peek_*"]   # serve only the peek tools
      denied_tool_patterns: ["peek_audit_*"]
```

### Point it at an IBM MQ queue

The same `queue` adapter speaks MQI to IBM MQ through
[`pymqi`](https://pypi.org/project/pymqi/), with `broker: ibmmq`. IBM MQ uses
its own words for the two tools, so they are `browse_<queue>` and
`put_<queue>`.

```bash
pip install "legacy2mcp[ibmmq]"   # adds pymqi; the MQ client libraries must be installed too
```

```yaml
# config.yaml
adapters:
  - id: orders_mq
    type: queue
    config:
      broker: ibmmq
      queue_manager: QM1              # the queue manager to connect to
      channel: L2M.SVRCONN            # its server-connection channel
      host: mq.internal               # the listener; host + port form the MQI connection name
      port: 1414
      user_env: MQ_USER               # optional: environment variable names, never values
      password_env: MQ_PASSWORD
      ssl_cipher_spec: ANY_TLS12_OR_HIGHER   # optional: the channel's SSLCIPH
      ssl_key_repository_env: MQ_KEY_REPO    # optional: env var naming the client key repository
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                         # same shape as discover --queue-config
        - name: ORDERS.IN
          direction: both             # read -> browse, write -> put, both -> both
          max_messages: 10
          peek: true                  # false: no browse tool for this queue
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Neither tool takes a queue name, so the model can only reach the queues listed
here:

- **`orders_mq_browse_ORDERS_IN`** (read-only, for `read` and `both` queues)
  browses up to `max_messages` messages with `MQGMO_BROWSE_FIRST` /
  `MQGMO_BROWSE_NEXT`, so every message stays on the queue in its order and none
  is marked redelivered:

  ```text
  orders_mq_browse_ORDERS_IN {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"},
                    "headers": {"msg_id": "414d5120...", "correl_id": "",
                                "put_date": "20261221", "put_time": "00112233",
                                "user_identifier": "app", "backout_count": "0"}},
                   {"body": {"orderId": 1002}, "headers": {"...": "..."}}],
      "count": 2, "truncated": true}
  ```

  Each message's MQMD metadata comes back in `headers`. A body that is valid
  JSON comes back parsed, anything else as text; a body over `max_body_bytes` is
  cut short and flagged `"body_truncated": true`. The first browse of a call
  waits up to `timeout_seconds` for a message to arrive. There is no
  `redelivered` field, because a browse never redelivers anything.
- **`orders_mq_put_ORDERS_IN`** (a write, for `write` and `both` queues) only
  exists with `allow_write_operations: true`. Its arguments are the queue's
  `fields`, put as one UTF-8 JSON message (`MQFMT_STRING`, CCSID 1208) with
  `MQPMO_NO_SYNCPOINT`, so no unit of work is left open:

  ```text
  orders_mq_put_ORDERS_IN {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "414d5120514d31202020202020202020..."}
  ```

The adapter never creates a queue or a queue manager, and it sets no MQ message
properties: the put sends the JSON body alone. `legacy2mcp init --from-contract`
still writes a RabbitMQ config, so an IBM MQ config is written by hand from
[`examples/ibmmq/config.template.yaml`](../../examples/ibmmq/config.template.yaml).
For `authorization`, its tools are `browse_<queue>` and `put_<queue>` without
the adapter prefix. See
[security.md](#queue-adapter-ibm-mq) for what a browse and a put do
to a live queue.

### Point it at a Kafka topic

The same `queue` adapter reads and writes Kafka topics through
[`confluent-kafka`](https://pypi.org/project/confluent-kafka/), with
`broker: kafka`. Each queue `name` is a topic, and the tools are
`peek_<topic>` and `publish_<topic>`.

```bash
pip install "legacy2mcp[kafka]"   # adds confluent-kafka; its wheels bundle librdkafka
export ORDERS_KAFKA_BOOTSTRAP=kafka-1.internal:9093,kafka-2.internal:9093
```

```yaml
# config.yaml
adapters:
  - id: orders_kafka
    type: queue
    config:
      broker: kafka
      url_env: ORDERS_KAFKA_BOOTSTRAP   # env var holding the bootstrap servers, never the value
      security_protocol: SASL_SSL       # optional: PLAINTEXT (default), SSL, SASL_PLAINTEXT, SASL_SSL
      sasl_mechanism: SCRAM-SHA-512     # with SASL_*: PLAIN, SCRAM-SHA-256 or SCRAM-SHA-512
      user_env: KAFKA_USER              # with SASL_*: env var names, never values
      password_env: KAFKA_PASSWORD
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                           # same shape as discover --queue-config
        - name: orders.events           # the topic
          direction: both               # read -> peek, write -> publish, both -> both
          max_messages: 10
          peek: true                    # false: no peek tool for this topic
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Neither tool takes a topic name, so the model can only reach the topics listed
here:

- **`orders_kafka_peek_orders_events`** (read-only, for `read` and `both`
  topics) returns the newest `max_messages` messages across all partitions,
  oldest first:

  ```text
  orders_kafka_peek_orders_events {"max_messages": 2}
  -> {"messages": [{"body": {"orderId": 1001, "status": "paid"},
                    "headers": {"trace-id": "abc", "partition": "2", "offset": "41",
                                "timestamp": "2026-12-21T10:15:30.123Z", "key": "1001"}},
                   {"body": {"orderId": 1002}, "headers": {"...": "..."}}],
      "count": 2, "truncated": true}
  ```

  What a peek touches: it reads each partition's watermarks, is assigned each
  partition at `max(low, high - max_messages)`, and reads up to the high
  watermark it started from (or until `timeout_seconds`). What it does not
  touch: it never joins a consumer group (it uses `assign`, not `subscribe`,
  so no group rebalances), never commits an offset (its throwaway `group.id`
  has auto commit off), and removes nothing. Real consumer groups keep their
  positions, and every message stays on the topic.

  `headers` holds the message's own headers as text, plus its `partition`,
  `offset`, `timestamp` (UTC, when the message has one) and `key` (when it
  has one). Kafka's values win over a message header with the same name. A
  body that is valid JSON comes back parsed, anything else as text, and a body
  over `max_body_bytes` is cut short and flagged `"body_truncated": true`.
  There is no `redelivered` field: Kafka has no such thing.
- **`orders_kafka_publish_orders_events`** (a write, for `write` and `both`
  topics) only exists with `allow_write_operations: true`. Its arguments are the
  topic's `fields`, sent as one UTF-8 JSON message with `acks=all`. It waits up
  to `timeout_seconds` for the brokers to acknowledge it, and returns
  `<partition>:<offset>` as the message id:

  ```text
  orders_kafka_publish_orders_events {"orderId": 1001, "status": "paid"}
  -> {"published": true, "message_id": "2:42"}
  ```

The adapter never creates a topic, even on a cluster with
`auto.create.topics.enable`: a topic that isn't there is an error
(`Topic 'orders.events' does not exist on the broker.`) for both tools. The
publish sets no key and no headers, so the partitioner picks the partition.
`legacy2mcp init --from-contract` still writes a RabbitMQ config, so a Kafka
config is written by hand from
[`examples/kafka/config.template.yaml`](../../examples/kafka/config.template.yaml).
For `authorization`, its tools are `peek_<topic>` and `publish_<topic>` without
the adapter prefix. See [security.md](#queue-adapter-kafka) for what
a peek and a publish do to a live cluster.

### Point it at an Amazon SQS queue

The same `queue` adapter reads and writes Amazon SQS through `boto3`, with
`broker: sqs`. Each queue `name` carries its own allowlisted `url`, and the
tools are `depth_<queue>`, `peek_<queue>` and `publish_<queue>`.

```bash
pip install "legacy2mcp[queue-sqs]"   # adds boto3
```

```yaml
# config.yaml
adapters:
  - id: orders_sqs
    type: queue
    config:
      broker: sqs
      region: us-east-1               # optional; otherwise AWS_REGION / the AWS chain
      # Optional explicit credentials; omit to use the standard AWS chain.
      access_key_id_env: ORDERS_AWS_ACCESS_KEY_ID
      secret_access_key_env: ORDERS_AWS_SECRET_ACCESS_KEY
      # session_token_env: ORDERS_AWS_SESSION_TOKEN
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                         # same queue fields as RabbitMQ, plus url
        - name: order-events
          url: https://sqs.us-east-1.amazonaws.com/123456789012/order-events
          direction: both             # read -> depth + peek, write -> publish, both -> all
          max_messages: 10            # SQS ReceiveMessage returns at most 10
          peek: true                  # false: no peek tool for this queue
          allow_redrive_peek: false   # true: allow peeking even with a redrive policy
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Each queue gets fixed tools; no tool takes a queue name or URL, and queue URLs
are allowlisted individually (the adapter never calls `ListQueues`):

- **`orders_sqs_depth_order_events`** (read-only, for `read` and `both` queues)
  returns approximate counts from `GetQueueAttributes`: `visible`, `in_flight`
  (not visible), `delayed`, and `"approximate": true`. No message is read or
  removed.
- **`orders_sqs_peek_order_events`** (read-only, for `read` and `both` queues)
  calls `ReceiveMessage` with `VisibilityTimeout=0` and `MaxNumberOfMessages`
  up to 10, and never calls `DeleteMessage`. Messages stay on the queue, but SQS
  counts the receive toward the queue's redrive `maxReceiveCount`, so peeking a
  queue with a redrive policy can move messages to its dead-letter queue. Such
  queues refuse peeks unless `allow_redrive_peek: true`; messages received
  before come back marked `redelivered`. Message attributes come back in
  `headers`, a body over `max_body_bytes` is cut short and flagged
  `"body_truncated": true`, and `max_messages` cannot exceed 10 for SQS.
- **`orders_sqs_publish_order_events`** (a write, for `write` and `both` queues)
  only exists with `allow_write_operations: true`. Its arguments are the
  queue's `fields`, sent as one UTF-8 JSON message with `SendMessage`, and it
  returns the SQS `MessageId`.

Credentials come from the standard AWS chain (environment, profile,
instance/task role) unless `access_key_id_env` / `secret_access_key_env` (and
optionally `session_token_env`) name environment variables; values are read at
call time and never logged or written to config. `region` can be set in config,
otherwise the AWS chain / `AWS_REGION` decides. The queue `url` must be
`https://` (or `http://` only for `localhost`) without embedded credentials,
query or fragment. `legacy2mcp init --from-contract` still writes a RabbitMQ
config, so an SQS config is written by hand from
[`examples/sqs/config.template.yaml`](../../examples/sqs/config.template.yaml).
For `authorization`, its tools are `depth_<queue>`, `peek_<queue>` and
`publish_<queue>` without the adapter prefix. See
[security.md](#queue-adapter-amazon-sqs) for what a peek and a
publish do to a live queue.

### Point it at a Microsoft Message Queuing (MSMQ) queue

The same `queue` adapter reads and writes Microsoft Message Queuing (MSMQ)
on Windows through COM (`pywin32` / `win32com.client`), with `broker: msmq`.
Each queue `name` carries its own allowlisted `format_name` or `path_name`,
and the tools are `peek_<queue>` and `send_<queue>`.

```bash
pip install "legacy2mcp[msmq]"   # Windows only; adds pywin32
```

```yaml
# config.yaml
adapters:
  - id: orders_msmq
    type: queue
    config:
      broker: msmq
      allow_write_operations: false
      timeout_seconds: 5
      max_body_bytes: 65536
      queues:                         # same queue fields as RabbitMQ, plus format_name or path_name
        - name: order-events
          format_name: DIRECT=OS:queuehost.internal\private$\order-events
          direction: both             # read -> peek, write -> send, both -> both
          max_messages: 10
          peek: true                  # false: no peek tool for this queue
          fields:
            - { name: orderId, type: integer, required: true }
            - { name: status, type: string }
```

Each queue gets fixed tools; no tool takes a queue format name or path, and
queues are allowlisted individually with either `format_name` or `path_name`:

- **`orders_msmq_peek_order_events`** (read-only, for `read` and `both` queues)
  opens the queue with `MQ_PEEK_ACCESS` and walks `PeekCurrent` / `PeekNext`.
  It never opens the queue for receive or calls `Receive` / `ReceiveCurrent`,
  so every message stays in place and nothing is removed. Message `id`,
  `label`, `correlation_id`, `sent_time` and `app_specific` come back in
  `headers`, and a body over `max_body_bytes` is cut short and flagged
  `"body_truncated": true`.
- **`orders_msmq_send_order_events`** (a write, for `write` and `both` queues)
  only exists with `allow_write_operations: true`. Its arguments are the
  queue's `fields`, sent as one UTF-8 JSON message outside a transaction
  (`MQ_NO_TRANSACTION`).

An MSMQ config is written by hand from
[`examples/msmq/config.template.yaml`](../../examples/msmq/config.template.yaml).
For `authorization`, its tools are `peek_<queue>` and `send_<queue>` without
the adapter prefix. See
[security.md](#queue-adapter-msmq) for the safety rules.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.broker` | `rabbitmq` | `rabbitmq` (AMQP, through pika), `ibmmq` (MQI, through pymqi), `kafka` (through confluent-kafka; each queue `name` is a topic), `sqs` (through boto3; each queue `name` carries its own allowlisted `url`) or `msmq` (MSMQ through pywin32 COM on Windows; each queue `name` carries its own allowlisted `format_name` or `path_name`). Each reads only its own connection keys below |
| `adapters[].config.url_env` | — | RabbitMQ and Kafka, required: env var holding the broker URL (`amqp(s)://user:pass@host/vhost`) or the Kafka bootstrap servers (`host:9092[,host2:9092]`) |
| `adapters[].config.region` | unset | SQS only: region; when unset, `AWS_REGION` / the AWS chain decides |
| `adapters[].config.access_key_id_env` / `.secret_access_key_env` | unset | SQS only: env vars for explicit credentials; must be set together. Omit to use the standard AWS chain |
| `adapters[].config.session_token_env` | unset | SQS only: env var for a session token, with the key pair |
| `adapters[].config.queue_manager` | — | IBM MQ only, required: the queue manager to connect to |
| `adapters[].config.channel` | — | IBM MQ only, required: the server-connection channel |
| `adapters[].config.host` | — | IBM MQ only, required: the listener host; `host` + `port` is the MQI connection name `host(port)` |
| `adapters[].config.port` | `1414` | IBM MQ only: the listener port |
| `adapters[].config.user_env` / `.password_env` | unset | IBM MQ and Kafka: env vars holding the user and password, read at call time. Optional on IBM MQ; on Kafka required with a `SASL_*` `security_protocol` and refused without one |
| `adapters[].config.ssl_cipher_spec` | unset | IBM MQ only: the channel's `SSLCIPH`, set on the MQCD; without it the connection is plain TCP |
| `adapters[].config.ssl_key_repository_env` | unset | IBM MQ only: env var naming the client key repository directory |
| `adapters[].config.security_protocol` | `PLAINTEXT` | Kafka only: `PLAINTEXT`, `SSL`, `SASL_PLAINTEXT` or `SASL_SSL` |
| `adapters[].config.sasl_mechanism` | unset | Kafka only, required with `SASL_*`: `PLAIN`, `SCRAM-SHA-256` or `SCRAM-SHA-512` |
| `adapters[].config.allow_write_operations` | `false` | expose the publish (RabbitMQ, Kafka, SQS) or put (IBM MQ) tools |
| `adapters[].config.timeout_seconds` | `5` | connect/socket timeout, the longest a peek or browse runs, how long a Kafka publish waits for its acknowledgement, and the SQS client connect/read timeout |
| `adapters[].config.max_body_bytes` | `65536` | largest body a write sends; longer read bodies are cut short |
| `adapters[].config.queues[].name` / `.description` | — | one allowlisted queue (on Kafka, a topic) |
| `adapters[].config.queues[].url` | — | SQS only, required: the queue URL (`https://`; `http://` only for localhost; no credentials). No `ListQueues` |
| `adapters[].config.queues[].format_name` / `.path_name` | — | MSMQ only, set one: allowlisted COM `FormatName` (e.g. `DIRECT=OS:host\private$\q`) or `PathName` (e.g. `.\private$\q`) |
| `adapters[].config.queues[].direction` | `both` | `read` (depth/peek/browse tools), `write` (publish/put tool), or `both` |
| `adapters[].config.queues[].max_messages` | `10` | most messages one peek or browse returns; at most 10 for SQS |
| `adapters[].config.queues[].peek` | `true` | `false` drops this queue's read tool (on RabbitMQ a peek requeues, which sets `redelivered` and counts toward a quorum queue's `delivery-limit`; an IBM MQ browse and a Kafka peek change nothing; SQS counts the receive toward `maxReceiveCount`) |
| `adapters[].config.queues[].allow_redrive_peek` | `false` | SQS only: allow peeking a queue with a redrive policy, which can move messages to its dead-letter queue |
| `adapters[].config.queues[].fields[].name` / `.type` / `.required` / `.description` | — / `string` / `false` | the publish tool's arguments; `type` is `string`, `integer`, `number`, `boolean`, `object`, or `array` |

## Security

### Queue adapter (RabbitMQ)

1. **The LLM never names a queue.** Each queue listed under `queues:`
   gets fixed `peek_<queue>` / `publish_<queue>` tools, and no tool takes
   a queue, exchange or routing key as an argument, so a queue that isn't
   in config can't be reached. Tool inputs use `additionalProperties:
   false`.
2. **Publishing is a write.** A publish tool only exists when the
   adapter sets `allow_write_operations: true`, and only for queues with
   `direction: write` or `both`. The body is the tool's arguments as one
   JSON object, checked against the queue's `fields` and capped at
   `max_body_bytes`. It goes through the default exchange with the queue
   name as the routing key, using publisher confirms and `mandatory`, so
   a message for a queue that doesn't exist on the broker is reported as
   an error rather than dropped. The adapter never declares (creates) a
   queue.
3. **Peek doesn't consume, but it isn't invisible.** A peek takes up to
   `max_messages` messages with `basic_get(auto_ack=False)` and then
   returns all of them with `basic_nack(multiple=True, requeue=True)`
   (closing the connection would requeue them too, if the call fails
   partway). The queue keeps the same messages in the same order, but:
   - while a peek runs (at most `timeout_seconds`), those messages are
     hidden from live consumers;
   - every peeked message is marked `redelivered`, which a consumer may
     read as "this may have been processed before";
   - on a quorum queue with a `delivery-limit`, a requeue can count as
     a delivery, so repeated peeks could dead-letter a message.

   The peek tool's own description says it requeues, sets `redelivered`
   and can count toward a `delivery-limit`, so the model and whoever
   reviews `tools/list` see it, not only readers of this page. Set
   `peek: false` on a queue where any of this matters: it keeps the
   publish tool (if any) and drops the peek tool. An adapter's
   `authorization` patterns can also hide peek tools
   (`denied_tool_patterns: ["peek_*"]`).
   Consuming for real (acking a message off the queue) is not offered.
4. **Every call is bounded.** It opens its own connection, does one
   operation, and closes it. Connect, socket and peek time are limited
   by `timeout_seconds`; there are no background consumers.
5. **The broker URL never lives in the config file.** It's read from the
   environment variable named in `url_env` when a call is made, and error
   messages name that variable, never the URL (which carries the
   password).

What it does *not* do yet: named exchanges, message
properties beyond `content_type`, `message_id` and persistence, and TLS
options beyond what an `amqps://` URL gives pika by default. IBM MQ, Kafka,
Amazon SQS and MSMQ are the other brokers the adapter speaks: see
[Queue adapter (IBM MQ)](#queue-adapter-ibm-mq),
[Queue adapter (Kafka)](#queue-adapter-kafka),
[Queue adapter (Amazon SQS)](#queue-adapter-amazon-sqs) and
[Queue adapter (MSMQ)](#queue-adapter-msmq).

### Queue adapter (IBM MQ)

The same `queue` adapter speaks MQI to IBM MQ through `pymqi`
(`broker: ibmmq`, `pip install "legacy2mcp[ibmmq]"`, plus IBM's MQ client
libraries). The rules have the same shape as the RabbitMQ ones:

1. **The model never names a queue or a queue manager.** Each queue listed
   under `queues:` gets fixed `browse_<queue>` / `put_<queue>` tools, and the
   queue manager, channel and listener come from config only, so no tool call
   can reach anything else. Tool inputs use `additionalProperties: false`.
2. **Putting is a write.** A put tool only exists when the adapter sets
   `allow_write_operations: true`, and only for queues with `direction: write`
   or `both`. The body is the tool's arguments as one JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`. It goes out with
   `MQPMO_NO_SYNCPOINT` and `MQFMT_STRING` at CCSID 1208 (UTF-8), so nothing is
   left in an uncommitted unit of work. The adapter never creates a queue or a
   queue manager.
3. **Browse neither consumes nor redelivers.** The read tool opens the queue
   with `MQOO_BROWSE` and reads with `MQGMO_BROWSE_FIRST` / `MQGMO_BROWSE_NEXT`.
   No `MQGET` removes a message, no `MQGMO_SYNCPOINT` is set so no unit of work
   starts, and no message is marked redelivered or has its backout count
   changed. The messages come back as a snapshot: a live consumer can still take
   one the instant after the browse reads it.
4. **Credentials come from the environment.** `user_env` and `password_env`
   name the variables; the values are read when a call is made and never appear
   in config, logs or error messages. An error names the queue manager, the
   listener and the channel, never the password.
5. **TLS is per channel, not a URL.** `ssl_cipher_spec` sets the channel's
   `SSLCIPH` on the MQCD; `ssl_key_repository_env` names the environment
   variable holding the client key repository directory. The key repository's
   own password, if it has one, stays MQ's to hold (its stash file or
   `mqclient.ini`), not this adapter's. Certificate subject checking (`SSLPEER`)
   is not exposed yet: the client validates the queue manager's certificate
   against the key repository and nothing more.
6. **Every call is bounded and closes what it opened.** One connection, one
   operation, then the queue is closed and the connection disconnected, in a
   worker thread so the event loop is never blocked. The first browse of a call
   waits at most `timeout_seconds`; the TCP connect timeout is the MQ client's
   own (`mqclient.ini`), not this adapter's.
7. **Bodies are decoded as UTF-8.** The adapter does not ask for
   `MQGMO_CONVERT`, so a message another application put in a different CCSID
   comes back with replacement characters rather than being converted. Put JSON
   as UTF-8 (which this adapter does) and this doesn't arise. Consuming for real
   (a destructive get) is not offered.

### Queue adapter (Kafka)

The same `queue` adapter reads and writes Kafka topics through
`confluent-kafka` (`broker: kafka`, `pip install "legacy2mcp[kafka]"`). Each
queue `name` is a topic. The rules have the same shape as the RabbitMQ ones:

1. **The model never names a topic.** Each topic listed under `queues:` gets
   fixed `peek_<topic>` / `publish_<topic>` tools, and the brokers come from
   config only, so no tool call can reach anything else. Tool inputs use
   `additionalProperties: false`.
2. **Publishing is a write.** A publish tool only exists when the adapter sets
   `allow_write_operations: true`, and only for topics with `direction: write`
   or `both`. The body is the tool's arguments as one JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`. It is sent with
   `acks=all` and waits at most `timeout_seconds` for the acknowledgement; a
   delivery error or a timeout is an error, and on a timeout the unsent message
   is purged so it doesn't go out after the call returns. The adapter checks the
   topic exists first and sets `allow.auto.create.topics=false`, so it never
   creates a topic.
3. **Peek commits nothing and moves no consumer group.** The peek consumer gets
   a fresh random `group.id` (`legacy2mcp-peek-<random>`), with auto commit and
   offset storing off. It never calls `subscribe`, so it never joins a group and
   no rebalance happens; it is `assign`ed each partition at
   `max(low, high - max_messages)` and never calls `commit`. No group offsets are
   stored, so real consumer groups keep their positions and their lag. A peek
   removes nothing: Kafka messages stay until retention deletes them.
4. **Every call is bounded.** It creates one client, does one operation, and
   closes it, in a worker thread. Metadata, watermark reads and polling share
   one `timeout_seconds` deadline, and a peek stops at the high watermarks it
   read at the start, so a busy topic can't keep it reading.
5. **Bootstrap servers and SASL secrets come from the environment.** `url_env`
   names the variable holding the bootstrap servers; with a `SASL_*`
   `security_protocol`, `user_env` and `password_env` name the variables
   holding the user and password. The values are read when a call is made and
   never appear in config. Error messages name the variable and the Kafka error
   code, never the servers or the password, and librdkafka's own log lines go to
   the `legacy2mcp.queue` logger at debug level with the bootstrap servers
   replaced by `<bootstrap>`, not to stderr.

What it does not do yet: keys or headers on a publish, a chosen partition,
OAUTHBEARER or GSSAPI (Kerberos) login, custom CA or client certificate paths
for `SSL` (librdkafka's defaults apply), and consuming for real (a committing
consumer group).

### Queue adapter (Amazon SQS)

The same `queue` adapter reads and writes Amazon SQS through `boto3`
(`broker: sqs`, `pip install "legacy2mcp[queue-sqs]"`). Each queue `name` is an
allowlisted SQS queue with its own `url`. The rules have the same shape as the
RabbitMQ ones:

1. **Queue URLs are allowlisted in config.** Each queue entry carries its
   `url` (`https://`; `http://` only for localhost), required and without
   embedded credentials, query or fragment. `ListQueues` is never called, and
   no tool takes a queue name or URL, so no call can reach a queue that isn't
   listed. Tool inputs use `additionalProperties: false`.
2. **`depth_<queue>` only reads counts.** It calls `GetQueueAttributes` for
   the approximate visible, in-flight and delayed counts; no message is read
   or removed, and the result is marked `"approximate": true`.
3. **Peek doesn't delete, but SQS still counts the receive.** A peek calls
   `ReceiveMessage` with `VisibilityTimeout=0` and never calls
   `DeleteMessage`, so messages return to the queue immediately. However, SQS
   counts every receive toward a redrive policy's `maxReceiveCount`, so
   peeking a queue with a redrive policy can eventually move messages to its
   dead-letter queue. Such a queue refuses peeks unless its config sets
   `allow_redrive_peek: true`; the tool's description says so too, and
   `peek: false` drops the tool entirely. `ReceiveMessage` returns at most 10
   messages, so `max_messages` is capped at 10. Message bodies are decoded as
   UTF-8, cut at `max_body_bytes` and flagged `body_truncated`; message
   attributes come back in `headers`, and a message already received before
   comes back marked `redelivered`.
4. **Publishing is the same write opt-in.** `publish_<queue>` exists only when
   `allow_write_operations: true` and the queue's direction is `write` or
   `both`. The body is the tool's arguments as one UTF-8 JSON object, checked
   against the queue's `fields` and capped at `max_body_bytes`, sent with
   `SendMessage`.
5. **Credentials never live in the config file.** `region` and optional
   credential env var names (`access_key_id_env`, `secret_access_key_env`,
   `session_token_env`) are config; the values come from the standard AWS
   chain or those env vars at call time, and error messages name the variable
   or AWS error code, never a credential value. `boto3` is imported lazily from
   the optional `queue-sqs` extra.
6. **Every call is bounded.** One client per call, with connect/read timeouts
   from `timeout_seconds` and no retries beyond one attempt. Consuming for
   real (deleting a message off the queue) is not offered.

### Queue adapter (MSMQ)

The same `queue` adapter reads and writes Microsoft Message Queuing (MSMQ) on
Windows through `win32com.client` (`broker: msmq`,
`pip install "legacy2mcp[msmq]"`). Each queue `name` is an allowlisted queue
carrying either its `format_name` or `path_name`:

1. **Queue addresses are allowlisted in config.** Each queue entry requires
   either `format_name` or `path_name` (not both), without control
   characters. No tool takes a queue address or enumerates queues, and all
   tool inputs use `additionalProperties: false`.
2. **Peek never receives or consumes.** `peek_<queue>` opens the queue with
   `MQ_PEEK_ACCESS` (`32`, never `MQ_RECEIVE_ACCESS`) and walks `PeekCurrent`
   / `PeekNext`. Nothing is deleted, dequeued or marked redelivered. Bodies
   are decoded as UTF-8, cut at `max_body_bytes` and flagged `body_truncated`.
3. **Sending is opt-in and non-transactional.** `send_<queue>` exists only
   when `allow_write_operations: true` and the queue's direction is `write`
   or `both`. Arguments are serialized as one UTF-8 JSON object bounded by
   `max_body_bytes` and sent with `MQ_NO_TRANSACTION`.
4. **Windows-only lazy import.** `win32com.client` (from the optional `msmq`
   extra) is imported only when a tool runs; non-Windows hosts raise a clean
   `AdapterError`, while `inspect` and tool listing work anywhere. Consuming
   for real (`Receive` / `ReceiveCurrent`) is not offered.

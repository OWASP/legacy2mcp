# Message queues adapter (`type: queue`)

Peeks at and, when allowed, publishes to configured RabbitMQ, IBM MQ, Kafka, Amazon SQS and MSMQ queues.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/queue/`](../../../../tests/adapters/queue/):

- [`test_queue_adapter.py`](../../../../tests/adapters/queue/test_queue_adapter.py)
- [`test_queue_adapter_ibmmq.py`](../../../../tests/adapters/queue/test_queue_adapter_ibmmq.py)
- [`test_queue_adapter_ibmmq_live.py`](../../../../tests/adapters/queue/test_queue_adapter_ibmmq_live.py)
- [`test_queue_adapter_kafka.py`](../../../../tests/adapters/queue/test_queue_adapter_kafka.py)
- [`test_queue_adapter_kafka_live.py`](../../../../tests/adapters/queue/test_queue_adapter_kafka_live.py)
- [`test_queue_adapter_live.py`](../../../../tests/adapters/queue/test_queue_adapter_live.py)
- [`test_queue_adapter_msmq.py`](../../../../tests/adapters/queue/test_queue_adapter_msmq.py)
- [`test_queue_adapter_msmq_live.py`](../../../../tests/adapters/queue/test_queue_adapter_msmq_live.py)
- [`test_queue_adapter_sqs.py`](../../../../tests/adapters/queue/test_queue_adapter_sqs.py)

## Example configs

- [`examples/queue/`](../../../../examples/queue/)
- [`examples/ibmmq/`](../../../../examples/ibmmq/)
- [`examples/kafka/`](../../../../examples/kafka/)
- [`examples/sqs/`](../../../../examples/sqs/)
- [`examples/msmq/`](../../../../examples/msmq/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/queue.md](../../../../docs/adapters/queue.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

# JMS adapter (`type: jms`)

Browses and, when allowed, sends to configured ActiveMQ / Artemis queues and topics over STOMP.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/jms/`](../../../../tests/adapters/jms/):

- [`test_jms_adapter.py`](../../../../tests/adapters/jms/test_jms_adapter.py)

## Example configs

- [`examples/jms/`](../../../../examples/jms/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/jms.md](../../../../docs/adapters/jms.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

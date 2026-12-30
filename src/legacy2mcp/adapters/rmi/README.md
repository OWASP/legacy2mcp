# Java RMI adapter (`type: rmi`)

Calls allowlisted Java RMI methods through a JVM helper.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`RmiBridge.java`](RmiBridge.java) | the JVM helper the adapter starts for each call |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/rmi/`](../../../../tests/adapters/rmi/):

- [`test_rmi_adapter.py`](../../../../tests/adapters/rmi/test_rmi_adapter.py)
- [`test_rmi_integration.py`](../../../../tests/adapters/rmi/test_rmi_integration.py)

## Example configs

- [`examples/rmi/`](../../../../examples/rmi/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/rmi.md](../../../../docs/adapters/rmi.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

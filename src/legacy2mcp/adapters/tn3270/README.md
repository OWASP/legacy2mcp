# TN3270 (IBM mainframe terminal) adapter (`type: tn3270`)

Runs screen flows defined in the config on a mainframe, over TN3270, one tool per flow.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs flows |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`session.py`](session.py) | one terminal session: the only file that uses the `tnz` library |

## Tests

In [`tests/adapters/tn3270/`](../../../../tests/adapters/tn3270/):

- [`test_tn3270_adapter.py`](../../../../tests/adapters/tn3270/test_tn3270_adapter.py)
- [`fake_host.py`](../../../../tests/adapters/tn3270/fake_host.py), the in-process TN3270 host they run against

## Example configs

- [`examples/tn3270/`](../../../../examples/tn3270/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/tn3270.md](../../../../docs/adapters/tn3270.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

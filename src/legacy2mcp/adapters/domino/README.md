# HCL Notes / Domino adapter (`type: domino`)

Lists allowlisted views and reads allowlisted forms of a Domino database through the HCL Domino REST API, as one service user.

Read-only: this version has no write tools, even with `allow_write_operations: true`, and every call is audit-logged. Not yet tested against a live Domino server.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: signs in, checks who it is, discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/domino/`](../../../../tests/adapters/domino/), against a fake server that follows HCL's `openapi.basis.json` 1.3.7:

- [`test_domino_adapter.py`](../../../../tests/adapters/domino/test_domino_adapter.py)
- [`mock_domino_service.py`](../../../../tests/mock_domino_service.py)

## Example configs

- [`examples/domino/`](../../../../examples/domino/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/domino.md](../../../../docs/adapters/domino.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

# IBM IMS Connect adapter (`type: ims`)

Exposes allowlisted IBM IMS transactions over IMS Connect TCP/IP (`HWSSMPL0`/`HWSSMPL1` `HWSIMSCB` IRM, `LLZZ`, `CSM`, and `RSM` framing). Not verified against a live IMS Connect instance.

Every transaction defaults to write unless `read_only: true` is set, writes stay hidden unless `allow_write_operations: true`, field overflow is rejected rather than truncated, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`wire.py`](wire.py) | pure stdlib `HWSIMSCB` / `LLZZ` / `CSM` / `RSM` encoder and decoder |

## Tests

In [`tests/adapters/ims/`](../../../../tests/adapters/ims/):

- [`test_ims_wire.py`](../../../../tests/adapters/ims/test_ims_wire.py)
- [`test_ims_adapter.py`](../../../../tests/adapters/ims/test_ims_adapter.py)

## Example configs

- [`examples/ims/`](../../../../examples/ims/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/ims.md](../../../../docs/adapters/ims.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

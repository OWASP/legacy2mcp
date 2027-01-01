# Photoshop adapter (`type: psd`)

Reads a folder of Photoshop files (`.psd`, `.psb`): the layer tree, the text
layers and the file metadata. No tool renders or composites anything, and no
channel data is decoded, so a large canvas stays cheap to list.

Read-only: there is no write tool. Only paths returned by the list tool are
readable. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/psd/`](../../../../tests/adapters/psd/):

- [`test_psd_adapter.py`](../../../../tests/adapters/psd/test_psd_adapter.py)
- [`test_psd_detect_init.py`](../../../../tests/adapters/psd/test_psd_detect_init.py)

## Docs

- Full docs (setup, every config key, limits): [docs/adapters/psd.md](../../../../docs/adapters/psd.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

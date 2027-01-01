# DICOMweb adapter (`type: dicomweb`)

Reads one DICOMweb PACS / VNA: searches studies, series and instances with QIDO-RS and reads instance metadata with WADO-RS, filtered to an allowlist of DICOM tags.

Read-only: only HTTP GET is sent, there is no STOW-RS upload or delete tool, pixel data is never returned, every request goes to the base URL in the config, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/dicomweb/`](../../../../tests/adapters/dicomweb/):

- [`test_dicomweb_adapter.py`](../../../../tests/adapters/dicomweb/test_dicomweb_adapter.py)
- [`test_orthanc_live.py`](../../../../tests/adapters/dicomweb/test_orthanc_live.py) (skipped unless `LEGACY2MCP_ORTHANC_URL` is set)

## Example configs

- [`examples/dicomweb/`](../../../../examples/dicomweb/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/dicomweb.md](../../../../docs/adapters/dicomweb.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

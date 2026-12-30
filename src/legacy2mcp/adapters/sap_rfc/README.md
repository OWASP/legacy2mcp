# SAP RFC / BAPI adapter (`type: sap_rfc`)

Calls explicitly named SAP function modules.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/sap_rfc/`](../../../../tests/adapters/sap_rfc/):

- [`test_sap_rfc_adapter.py`](../../../../tests/adapters/sap_rfc/test_sap_rfc_adapter.py)

## Example configs

- [`examples/sap-rfc/`](../../../../examples/sap-rfc/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/sap_rfc.md](../../../../docs/adapters/sap_rfc.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

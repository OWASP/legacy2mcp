# HL7 v2 (MLLP) adapter (`type: hl7`)

Runs reviewed HL7 v2 queries over MLLP, redacting patient data.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/hl7/`](../../../../tests/adapters/hl7/):

- [`test_hl7_adapter.py`](../../../../tests/adapters/hl7/test_hl7_adapter.py)
- [`test_hl7_properties.py`](../../../../tests/adapters/hl7/test_hl7_properties.py)

## Example configs

- [`examples/hl7/`](../../../../examples/hl7/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/hl7.md](../../../../docs/adapters/hl7.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

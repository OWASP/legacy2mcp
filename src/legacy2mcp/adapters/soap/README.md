# SOAP / WSDL adapter (`type: soap`)

Calls operations of a SOAP service described by a WSDL, with WS-Security, mTLS and OAuth2 options.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`oauth2.py`](../../oauth2.py) | the OAuth 2.0 token fetching and caching |

## Tests

In [`tests/adapters/soap/`](../../../../tests/adapters/soap/):

- [`test_soap_adapter_dual_binding.py`](../../../../tests/adapters/soap/test_soap_adapter_dual_binding.py)
- [`test_soap_oauth2.py`](../../../../tests/adapters/soap/test_soap_oauth2.py)
- [`test_soap_operation_policy.py`](../../../../tests/adapters/soap/test_soap_operation_policy.py)
- [`test_soap_service_address.py`](../../../../tests/adapters/soap/test_soap_service_address.py)
- [`test_soap_simple_types.py`](../../../../tests/adapters/soap/test_soap_simple_types.py)
- [`test_soap_wsse_mtls.py`](../../../../tests/adapters/soap/test_soap_wsse_mtls.py)
- [`test_soap_wsse_signature.py`](../../../../tests/adapters/soap/test_soap_wsse_signature.py)

## Example configs

- [`examples/soap/`](../../../../examples/soap/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/soap.md](../../../../docs/adapters/soap.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

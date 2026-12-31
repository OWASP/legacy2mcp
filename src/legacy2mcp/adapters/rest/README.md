# REST APIs adapter (`type: rest`)

Calls reviewed endpoints of a REST API, generated from OpenAPI/Swagger, Postman, HAR or a repo scan.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |
| [`oauth2.py`](../../oauth2.py) | the OAuth 2.0 token fetching and caching, shared with SOAP |

## Tests

In [`tests/adapters/rest/`](../../../../tests/adapters/rest/):

- [`test_rest_adapter.py`](../../../../tests/adapters/rest/test_rest_adapter.py)
- [`test_rest_api_key_auth.py`](../../../../tests/adapters/rest/test_rest_api_key_auth.py)
- [`test_rest_oauth2.py`](../../../../tests/adapters/rest/test_rest_oauth2.py)

## Example configs

- [`examples/rest/`](../../../../examples/rest/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/rest.md](../../../../docs/adapters/rest.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

# Documents adapter (`type: documents`)

Reads a folder of Word (`.docx`), Markdown (`.md`) and text (`.txt`) files:
a list tool (format, size, headings), a read tool (headings, tables and
lists kept, in document order) and a phrase search tool
(whitespace-flexible) over the extracted text.

Read-only: there is no write tool. Only document names returned by the list
tool are readable. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/documents/`](../../../../tests/adapters/documents/):

- [`test_documents_adapter.py`](../../../../tests/adapters/documents/test_documents_adapter.py)
- [`test_documents_detect_init.py`](../../../../tests/adapters/documents/test_documents_detect_init.py)
- [`test_documents_settings.py`](../../../../tests/adapters/documents/test_documents_settings.py)

## Example

- [`examples/documents/config.template.yaml`](../../../../examples/documents/config.template.yaml)

## Docs

- Full docs (setup, every config key, limits): [docs/adapters/documents.md](../../../../docs/adapters/documents.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

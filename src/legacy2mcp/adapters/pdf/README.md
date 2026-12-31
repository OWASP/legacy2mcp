# PDF adapter (`type: pdf`)

Reads a folder of PDF files: a list tool (page count, title, text layer), a
read-pages tool and a phrase search tool (whitespace-flexible) over the extracted text.

Read-only: there is no write tool and no OCR. Only document names returned by
the list tool are readable. Every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/pdf/`](../../../../tests/adapters/pdf/):

- [`test_pdf_adapter.py`](../../../../tests/adapters/pdf/test_pdf_adapter.py)
- [`test_pdf_detect_init.py`](../../../../tests/adapters/pdf/test_pdf_detect_init.py)
- [`test_pdf_settings.py`](../../../../tests/adapters/pdf/test_pdf_settings.py)

## Docs

- Full docs (setup, every config key, limits): [docs/adapters/pdf.md](../../../../docs/adapters/pdf.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

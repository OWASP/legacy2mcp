# Notebook adapter (`type: notebook`)

Reads Jupyter notebooks: a list tool (title, cell count, language), a read
tool and a search tool. Read-only: notebooks are never executed.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`settings.py`](settings.py) | its config model, re-exported from `legacy2mcp.config` |

## Tests

- [`test_notebook_adapter.py`](../../../../tests/adapters/notebook/test_notebook_adapter.py)

## Example

- [`examples/notebook/config.template.yaml`](../../../../examples/notebook/config.template.yaml)

## Docs

- Full docs: [docs/adapters/notebook.md](../../../../docs/adapters/notebook.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

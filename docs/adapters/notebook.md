# Jupyter notebooks (`type: notebook`)

Read-only tools over `.ipynb` notebooks (nbformat 4). Code in
[`src/legacy2mcp/adapters/notebook/`](../../src/legacy2mcp/adapters/notebook/).

## Setup

```bash
legacy2mcp init analysis.ipynb --out config.yaml
legacy2mcp init notebooks/ --out config.yaml
```

A folder is detected as notebooks when its top level holds one and it contains
no source files. By hand:

```yaml
adapters:
  - id: research
    type: notebook
    config:
      root: ./notebooks
      include: ["**/*.ipynb"]
```

## Tools

| Tool | What it does |
| --- | --- |
| `<id>_list` | Notebooks with title (first heading), cell count and language. Optional `path_prefix`. |
| `<id>_read` | Cells of one notebook in order, 1-based (`path`, `from_cell`, `to_cell`). |
| `<id>_search` | Case-insensitive phrase search; returns notebook, cell and snippet. |

## Config keys

| Key | Default | |
| --- | --- | --- |
| `root` | none | Folder of notebooks. Set `root` or `path`, not both. |
| `path` | none | One notebook file. |
| `include` | `["**/*.ipynb"]` | Globs under `root`. Not used with `path`. |
| `include_outputs` | `false` | Show and search saved text outputs. |
| `allow_write_operations` | `false` | No effect: there is no write tool. |
| `max_file_bytes` | 20 MB | Bigger files are refused (at most 200 MB). |
| `max_bytes_per_call` | `200000` | Byte limit for cell text in one call (at most 2000000). |
| `max_search_results` | `20` | Matches per search (at most 200). |

## Security

- Nothing is executed and nothing is written.
- Only names returned by the list tool are readable. Symlinks leaving the
  folder, hidden files and checkpoint copies are not listed.
- Images, HTML and other rich outputs become a short note; colour codes are
  removed.
- Obvious secrets are redacted by pattern. This is best effort: an unusual or
  unquoted secret can still appear, so keep `include_outputs` off unless needed.
- A damaged or non-nbformat-4 file gets its own error and does not break the list.

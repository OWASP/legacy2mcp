# Word, Markdown and text documents (`type: documents`)

Read-only tools over a folder of `.docx`, `.md` and `.txt` files: list them,
read one as text, and search that text. Code in
[`src/legacy2mcp/adapters/documents/`](../../src/legacy2mcp/adapters/documents/).

## Setup

```bash
pip install "legacy2mcp[documents]"
legacy2mcp init runbooks/ --out config.yaml
legacy2mcp init runbook.docx --out config.yaml
```

The extra is only needed for `.docx` files; Markdown and text files are read
with the standard library. A single file writes `root` as its folder and
`include` as its (escaped) file name. A folder is detected as documents only
when its top level holds a `.docx`, `.md` or `.txt` file and it contains no
source files; a code repo that merely carries `docs/guide.md` stays a source
folder, and a folder with a top-level PDF is detected as PDFs first. Folder
init uses the default `include` below.

By hand:

```yaml
adapters:
  - id: runbooks
    type: documents
    config:
      root: ./runbooks
      include: ["**/*.[dD][oO][cC][xX]", "**/*.[mM][dD]", "**/*.[tT][xX][tT]"]
```

## Tools

| Tool | What it does |
| --- | --- |
| `<id>_list` | Lists the documents matching `include`, each with `format`, `size_bytes`, `headings` and a `note`. Optional `path_prefix` lists only names under that prefix. Call this first. |
| `<id>_read` | Reads one document as text. Optional `from_heading` starts at that heading title; `offset` continues a cut result. |
| `<id>_search` | Case-insensitive phrase search over the document text (any whitespace in the query matches any whitespace in the text, including line breaks), returning `document`, nearest `heading` and `snippet` per match. |

Word headings become Markdown headings, tables come row by row with `|`
between cells, and lists keep their bullets/numbers, all in document order.
Markdown and text files are returned as they are; in Markdown, a `#` inside
a code fence is not a heading.

The `path` argument of read, and the `document` argument of search, must be
a name returned by `<id>_list` — nothing else under `root` is readable, and
a symlink that escapes `root` is never listed. Hidden files, Word lock files
(`~$...`) and unsupported formats matched by `include` are reported in
`skipped`, not listed. Omit `document` in search to search every listed
document. A blank query is rejected.

Search returns `{results, cut, note, skipped}`. Binary, non-UTF-8 or corrupt
files found during a folder search are listed in `skipped` with the reason
instead of failing the search. Reading, or searching, one such document
directly is an error.

Cut results say they are cut, in `cut` and `note`. A cut read gives
`next_offset`; pass it as `offset` to continue from there (`offset` counts
characters, after any `from_heading`). A folder search scans only the first
`max_documents_per_call` documents; to search one of the others, pass it as
`document`. Files are re-read when their size or modification time changes,
and one parse is cached and shared by listing, reading and searching, so
the same file is not parsed twice.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `root` | required | Folder the documents live under. |
| `include` | `["**/*.[dD][oO][cC][xX]", "**/*.[mM][dD]", "**/*.[tT][xX][tT]"]` | Globs under `root` naming the exposed documents. They must stay under `root`. |
| `timeout_seconds` | `10` | Per-file parse limit (at most 120). |
| `max_file_bytes` | 50 MB | Bigger files are refused (at most 200 MB). A `.docx` whose unzipped size is over this is refused before parsing. |
| `max_bytes_per_call` | `200000` | Bytes of text returned by one read (at most 2000000). |
| `max_search_results` | `20` | Matches returned by one search (at most 200). |
| `max_documents_per_call` | `20` | Documents one folder search scans, and uncached documents one list parses (at most 200). |

There is no `allow_write_operations`: the adapter has no write tool.

## Security

- Read-only: there is no write tool, and no way to name a file that
  `<id>_list` did not return. Paths and symlinks that escape `root` are
  refused.
- Only the formats above are read; a file matched by `include` in any other
  format is skipped with a note, never decoded as text.
- Every call is audit-logged by the server, like every other adapter.

## Limits

- **Listing is bounded.** At most `max_documents_per_call` uncached documents
  are parsed per list call; entries not checked yet have `headings` as
  `null` and say so in their note, and calling again checks more. Metadata
  (format, size, up to 50 headings, or the reason a file failed) is cached
  separately from the extracted text, for up to 1000 documents, so a folder
  with more documents than the text cache holds still ends up fully listed
  without re-parsing. A bad file is reported in its own entry instead of
  breaking the list.
- **Search is bounded** by `max_documents_per_call` and
  `max_search_results`, and says when either cap was hit.
- **Parsing is bounded.** At most 2 parses run at once; further calls wait
  up to `timeout_seconds` for a free slot (one shared wait per folder scan),
  the cache holds at most 20 documents / 5 MB of extracted text, and a parse
  that times out returns an error; its thread may keep using CPU until it
  exits, but it does not block shutdown, and an unchanged timed-out file is
  not retried.
- **Word formatting is flattened.** Only heading styles, tables and lists
  keep their shape; bold/italic, images, headers/footers, footnotes and
  comments are not returned. Numbered lists are renumbered from 1 in each
  run, which can differ from Word's own numbering.

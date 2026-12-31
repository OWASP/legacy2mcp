# PDFs (`type: pdf`)

Read-only tools over a folder of PDF files: list them, read pages as extracted
text, and search that text. Code in
[`src/legacy2mcp/adapters/pdf/`](../../src/legacy2mcp/adapters/pdf/).

## Setup

```bash
pip install "legacy2mcp[pdf]"
legacy2mcp init manuals/ --out config.yaml
legacy2mcp init manual.pdf --out config.yaml
```

A single file writes `root` as its folder and `include` as its (escaped) file
name. A folder is detected as PDFs only when its top level holds a PDF and it
contains no source files; a code repo that merely carries `docs/manual.pdf`
stays a source folder. Folder init uses `include: ["**/*.[pP][dD][fF]"]`.

By hand:

```yaml
adapters:
  - id: manuals
    type: pdf
    config:
      root: ./manuals
      include: ["**/*.[pP][dD][fF]"]
```

## Tools

| Tool | What it does |
| --- | --- |
| `<id>_list_documents` | Lists the documents matching `include`, each with `page_count`, `title`, `has_text_layer` and a `note`. Call this first. |
| `<id>_read_pages` | Reads pages of one document as extracted text, 1-based (`from_page`, `to_page`). |
| `<id>_search` | Case-insensitive phrase search over extracted text (any whitespace in the query matches any whitespace on the page, including line breaks), returning `document`, `page` and `snippet` per match. |

The `document` argument of read and search must be a name returned by
`<id>_list_documents` — nothing else under `root` is readable, and a symlink
that escapes `root` is never listed. Omit `document` in search to search every
listed document. A blank query is rejected.

Search returns `{results, cut, note, skipped, has_text_layer}`. Only documents
with a text layer are searchable: image-only PDFs are named in the note, and
encrypted or corrupt files found during a folder search are listed in
`skipped` with the reason instead of failing the search. Reading, or searching,
one encrypted or corrupt document directly is an error.

Cut results say they are cut, in `cut` and `note`. A folder search scans
only the first `max_documents_per_call` documents; to search one of the
others, pass it as `document`. Files are re-read when their size or
modification time changes, and one parse is cached and shared by listing,
reading and searching, so the same file is not parsed twice.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `root` | required | Folder the PDFs live under. |
| `include` | `["**/*.[pP][dD][fF]"]` | Globs under `root` naming the exposed documents. They must stay under `root`. |
| `timeout_seconds` | `10` | Per-file parse limit (at most 120). |
| `max_pages_per_call` | `20` | Pages returned by one read (at most 200). |
| `max_file_bytes` | 50 MB | Bigger files are refused (at most 200 MB). |
| `max_bytes_per_call` | `200000` | Bytes of text returned by one read (at most 2000000). |
| `max_search_results` | `20` | Matches returned by one search (at most 200). |
| `max_documents_per_call` | `20` | Documents one folder search scans, and uncached documents one list parses (at most 200). |

There is no `allow_write_operations`: the adapter has no write tool.

## Limits

- **No OCR.** An image-only PDF keeps its real page count, returns empty text
  with `has_text_layer: false` and a note, and cannot be searched.
- **Listing is bounded.** At most `max_documents_per_call` uncached documents
  are parsed per list call; entries not checked yet have `page_count`,
  `title` and `has_text_layer` as `null` and say so in their note, and calling
  again checks more. Metadata (page count, title, text layer, or the reason a
  file failed) is cached separately from the extracted text, for up to 1000
  documents, so a folder with more documents than the text cache holds still
  ends up fully listed without re-parsing. A bad file is reported in its own
  entry instead of breaking the list.
- **Search is bounded** by `max_documents_per_call` and
  `max_search_results`, and says when either cap was hit. Extracted-text
  whitespace in the query matches any whitespace on the page, so a phrase
  that wraps to a new line still matches.
- **Parsing is bounded.** At most 2 parses run at once; further calls wait
  up to `timeout_seconds` for a free slot (one shared wait per folder scan), the cache holds at
  most 20 documents / 5 MB of extracted text, and a parse that times out
  returns an error; its thread may keep using CPU until it exits, but it does
  not block shutdown, and an unchanged timed-out file is not retried.
- **Compressed PDFs** can use more memory than their file size suggests; the
  size limit applies to file size, not decoded size.

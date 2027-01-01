# Photoshop files (`type: psd`)

Read-only tools over a folder of Photoshop files (`.psd`, `.psb`): list them,
read one file's layer tree, read its text layers, and search the folder's text.
Code in [`src/legacy2mcp/adapters/psd/`](../../src/legacy2mcp/adapters/psd/).

No tool renders or composites anything, and no channel data is decoded: a tool
reads the header and the layer records, which is what keeps a large canvas
cheap. Ask for an image and there is nothing to return, by design.

## Setup

```bash
pip install "legacy2mcp[psd]"
legacy2mcp init campaign-assets/ --out config.yaml
legacy2mcp init campaign-assets/banner.psd --out config.yaml
```

A single file writes `root` as its folder and `include` as its (escaped) file
name. A folder is detected as Photoshop files only when its top level holds a
`.psd`/`.psb` and it contains no source files; a code repo that merely carries
`designs/banner.psd` stays a source folder. A file is also recognised by its
`8BPS` magic bytes when the name says nothing.

By hand:

```yaml
adapters:
  - id: assets
    type: psd
    config:
      root: ./campaign-assets
      include: ["**/*.[pP][sS][dD]", "**/*.[pP][sS][bB]"]
```

## Tools

| Tool | What it does |
| --- | --- |
| `<id>_list` | Lists the files matching `include`, each with `width`, `height`, `color_mode`, `depth` and `layer_count`. Call this first. |
| `<id>_layers` | The layer tree of one file: `name`, `kind`, `depth`, `visible`, `bounds`, `opacity`, groups before their children. |
| `<id>_text` | Every text layer of one file with `text`, `font` and `font_size`, where the file records them. |
| `<id>_search_text` | Case-insensitive phrase search over the folder's text layers, returning `path`, `layer` and a `snippet` per match. |

The `path` argument of the other tools must be a path returned by `<id>_list`:
nothing else under `root` is readable, and a symlink that escapes `root` is
never listed. A blank query is rejected. A file over `max_file_bytes` is
refused with its size and the cap, and a file that is not a Photoshop file is
reported as a clean error rather than a stack trace.

## Config keys

| Key | Default | What it does |
| --- | --- | --- |
| `root` | required | The only folder that can be read. Every path is resolved under it. |
| `include` | `["**/*.[pP][sS][dD]", "**/*.[pP][sS][bB]"]` | Which files under `root` are exposed. Globs must stay under `root`. |
| `max_file_bytes` | 209715200 | A file over this size is refused rather than opened. |
| `max_layers_per_call` | 500 | Most layers one call returns; a cut tree sets `truncated` and says so. |
| `max_bytes_per_call` | 200000 | Most bytes of text one call returns; a cut result sets `truncated`. |
| `max_documents_per_call` | 20 | Files one list or search call covers; a cut list says so. |
| `max_search_results` | 20 | Most matches one search returns. |
| `timeout_seconds` | 10 | A file that takes longer to parse is reported as timed out. |

## Security

- **Read-only.** No tool changes a file, and there is no write switch to turn on.
- **Allowlist, not open access.** Only files under `root` matching `include` are
  exposed, and only paths the list tool returned are accepted.
- **No rendering.** No tool decodes pixel data, so a hostile file cannot make a
  call allocate a canvas-sized buffer. The parse is size-capped and timed.
- **Not covered:** text inside a flattened image is invisible (there is no OCR),
  and the adapter reports structure, not visual appearance.

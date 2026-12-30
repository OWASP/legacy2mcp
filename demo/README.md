# Demo

A ~25-second terminal demo: a WSDL in, typed + validated MCP tools out.

## Record it (GIF + MP4)

Uses [VHS](https://github.com/charmbracelet/vhs) — a `.tape` file is a
deterministic script, so the recording is reproducible and re-runnable.

```bash
brew install vhs          # one-time (pulls in ttyd + ffmpeg)

# from the repo root, with the package importable
pip install -e ".[dev]"   # or rely on this repo's ./.venv
vhs demo/demo.tape
```

Outputs:

- `demo/legacy2mcp.gif` — linked from `examples/README.md`
- `demo/legacy2mcp.mp4` — for a PR description, social, or a docs site
- `demo/legacy2mcp-one-command-demo.mp4` — a 33-second clip, not made with VHS: one
  `legacy2mcp init` against openIMIS insurance data in Postgres, linked from the root README

## Spreadsheet demo (Excel → MCP)

A ~30-second clip: `legacy2mcp init sales-2026.xlsx` and the read-only tools it lists, a real
MCP tool call (`mcp_call.py` starts `legacy2mcp run` and calls the tool over
stdio, the way an AI agent does), and the audit log line it leaves.

```bash
pip install -e ".[dev]"
python demo/make_sales_workbook.py   # writes demo/sales-2026.xlsx
vhs demo/spreadsheet.tape            # writes demo/legacy2mcp-spreadsheet.mp4 and .gif
```

Tweak pacing/size/theme at the top of [`demo.tape`](demo.tape)
(`Set TypingSpeed`, `Set Width/Height`, `Set Theme`).

## Just run the demo (no recording)

```bash
./demo/demo.sh
```

Starts the bundled mock SOAP service, runs the same commands, cleans up.

## Alternative: asciinema (web player, tiny files)

```bash
brew install asciinema
asciinema rec demo/legacy2mcp.cast -c './demo/demo.sh'
asciinema upload demo/legacy2mcp.cast     # or embed the .cast with asciinema-player
```

## In the docs

[`examples/README.md`](../examples/README.md) links to `legacy2mcp.gif`.
Re-running `vhs demo/demo.tape` overwrites it in place, so refreshing the
clip is regenerate and commit. The root README's Development section
points at the same command.

# Check that a model picks the right tool

`inspect` shows the tools a config generates. `legacy2mcp eval` checks that a
model can use them: it gives the model the tool list and a question, and scores
which tool it calls and with which arguments.

**No tool is ever run.** The model's call is only compared with the one you
expect. Like `inspect`, `eval` does contact a backend when the tool list itself
comes from it (a WSDL, a database catalog).

```bash
# Replay recorded answers: no API key, no request to a model. This is what CI runs.
legacy2mcp eval --config config.yaml --cases cases.yaml

# Ask a real model (costs tokens), and save its answers for later replays
pip install "legacy2mcp[ai]"
export ANTHROPIC_API_KEY=...          # or another variable, with --api-key-env NAME
legacy2mcp eval --config config.yaml --cases cases.yaml --record --model claude-sonnet-5-6
```

`--live` asks the model without saving anything. `--json` prints the results for
scripts. The exit code is 0 when every case passes, 1 when a case fails, and 2
for anything else (a mistake in a file, a stale recording, an API error, Ctrl-C).
When a live run stops early, the cases it finished are printed with their answers, but
nothing is recorded.

## The cases file

```yaml
describe:                          # only for spreadsheet and Google Sheets adapters, see below
  sales_describe: describe.json

cases:
  - ask: "Which paid orders are over 1000?"
    expect_tool: sales_orders_rows
    match: subset
    expect_args:
      filters:
        - {column: status, op: eq, value: paid}
        - {column: amount, op: gt, value: 1000}

  - ask: "Delete order 1003."
    expect_tool: null              # nothing can delete, so the model should say so
```

| Key | Meaning |
|---|---|
| `ask` | The question. Each one may appear once. |
| `expect_tool` | The tool to call, or `null` when no tool can do what is asked. |
| `expect_args` | The expected arguments, or a list of alternatives that are all right. Leave it out to score only the tool. |
| `match` | `exact` (default), or `subset` to allow top-level arguments that `expect_args` doesn't mention, such as `limit`. |

Values are compared as JSON: `1000` equals `1000.0` but not `"1000"`, and text is
case-sensitive. When a tool accepts several forms, list them as alternatives, as
the [spreadsheet example](../examples/spreadsheet/eval/cases.yaml) does. A list of
objects, such as filters, may be in any order. Dates and timestamps are kept as you
write them; quote other text that YAML reads as a number, such as `"00123"` or
`"12:30"`. Without `describe`, the file can be just the list of cases.

## How a case is scored

The first call that isn't to a describe tool is scored. It passes when the tool
is the expected one, the arguments fit its schema and they match `expect_args`.
Further calls in the same turn are counted in a note, not scored.

| The model... | Result |
|---|---|
| calls a tool that doesn't exist, or sends arguments that aren't a JSON object | fails |
| answers in words | passes only with `expect_tool: null`; what it says isn't judged |
| sends an empty answer, is cut off or is stopped by a safety filter | fails, also with `expect_tool: null` |

**Describe tools are a free first step.** `describe_capabilities` and
`<id>_describe` tell a model to call them first, so doing that isn't wrong. The
model gets a real answer and may go on. After two such calls, a third fails the
case as "no tool picked", also with `expect_tool: null`: the model was still
looking, it hadn't said no. The report counts them separately.

`describe_capabilities` is answered from the tool list. The answer of an
`<id>_describe` tool comes from a JSON file you save once, for example the text
[MCP Inspector](clients.md#mcp-inspector) shows after calling the tool. Name it
under `describe:`, relative to the cases file.

## Recordings

`--record` writes `cases.recording.json` next to `cases.yaml` (`--recording` names
another file). It replaces an older recording, never another file. Commit it, and
run the replay in CI. It holds the model's name, its answers and token counts, and
hashes of what the model was shown. It doesn't hold the API key, request headers or
local paths. Read it before committing: an answer can repeat what your describe file
says.

A model's old answer says nothing about a tool it hasn't seen, so a recording
goes stale, and the replay fails, once a tool's name, description or schema
changes, or a describe answer does:

```
error: recording 'cases.recording.json' is stale: tool sales_orders_rows changed; record it with `--record --model <model>` (needs an API key)
```

A spreadsheet's row count is part of its tool's description, so adding a row does
this too. Save the describe result again first: `eval` doesn't notice when that
file is out of date. Changing `expect_tool`, `expect_args` or `match` doesn't: the recorded
answers are scored again. A new question needs a new recording.

## The examples

[`examples/spreadsheet/eval`](../examples/spreadsheet/eval) and
[`examples/rest/eval`](../examples/rest/eval) have five cases each, with recorded
answers from `claude-sonnet-5-6`. Replay them from the repository root:

```bash
legacy2mcp eval --config examples/spreadsheet/config.template.yaml --cases examples/spreadsheet/eval/cases.yaml
legacy2mcp eval --config examples/rest/config.petstore.yaml --cases examples/rest/eval/cases.yaml
```

The REST example passes 5 of 5. The spreadsheet passes 4 of 5, so its replay exits
with 1: asked to add an order, the model read all the rows first instead of saying
that it can't. `tests/test_eval_examples.py` expects exactly that failure.

## Limits

- One answer per question. A model can answer differently next time, so a pass is
  a sample, not a rate.
- For `expect_tool: null`, any answer in words passes, even a false "Done!".
- With `match: subset`, an extra `limit` or `offset` passes even if it cuts off rows.
- Only `describe_capabilities` and `<id>_describe` are free. The list tools of the
  `documents` and `pdf` adapters also say "Call this first", but are scored: expect
  the list tool itself in a case that needs one.
- An answer may use 8,192 output tokens, thinking included. One that needs more is
  cut off and fails, with a message that says so.
- The model sees a one-line system prompt. A real client adds its own, and often
  other servers' tools.
- Roles are ignored, as in `inspect`: tools that `authorization.roles` keeps from
  some callers are shown too.
- Only Anthropic models for now. Another provider is one class with a `reply`
  method, see [`evals/providers.py`](../src/legacy2mcp/evals/providers.py).

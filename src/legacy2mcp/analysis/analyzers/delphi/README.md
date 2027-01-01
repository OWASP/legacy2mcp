# Delphi / Object Pascal analyzer

Part of `legacy2mcp analyze`. Reads Delphi and Free Pascal/Lazarus source (`.pas`, `.pp`, `.dpr`, `.lpr`) and form files (`.dfm`, `.lfm`, `.fmx`, as text or binary) with its own parser, never compiling or running anything, and reports entry points, calls and side effects. The shared pipeline then builds flows, risk and proposed MCP tools.

The form file says which method a click runs and which SQL a query has, so files are first read one by one and then linked: `link_delphi` goes through every routine with the whole project at hand.

## Files

| File | What it is |
| --- | --- |
| [`analyzer.py`](analyzer.py) | the analyzer for one file, `link_delphi` for all of them, the entry points, captions and notes |
| [`lexer.py`](lexer.py) | tokens, and both sides of `{$IFDEF}` |
| [`syntax.py`](syntax.py) | units, classes, routines and statements of one file |
| [`forms.py`](forms.py) | the components and properties of a form file, text or binary |
| [`project.py`](project.py) | which unit, class, member or routine a name means, and which form belongs to which class |
| [`state.py`](state.py) | what the routines tell each other: the SQL a query holds, the events that are set, WebBroker actions |
| [`body.py`](body.py) | what one routine does: calls and side effects |
| [`values.py`](values.py) | which SQL texts a variable or query can hold at each point of a routine |
| [`api.py`](api.py) | what the types and functions of Delphi, Free Pascal and common database libraries do |

Files of other languages with the same extensions are told apart in [`delphi_detection.py`](../../delphi_detection.py).

`link_delphi` reads every routine three times. A routine can use what another one stores (`Query1.SQL.Text`), so the first two readings collect that, and only the last one records effects. What isn't known stays unknown in every reading.

## Tests

- [`test_delphi_syntax.py`](../../../../../tests/analyzers/delphi/test_delphi_syntax.py) and [`test_delphi_forms.py`](../../../../../tests/analyzers/delphi/test_delphi_forms.py): the two parsers
- [`test_delphi_effects.py`](../../../../../tests/analyzers/delphi/test_delphi_effects.py): what each library type and function does, one row per case
- [`test_delphi_code.py`](../../../../../tests/analyzers/delphi/test_delphi_code.py): following SQL and objects over branches, routines, classes and units
- [`test_delphi_entry_points.py`](../../../../../tests/analyzers/delphi/test_delphi_entry_points.py): events, messages, programs and WebBroker routes
- [`test_delphi_report.py`](../../../../../tests/analyzers/delphi/test_delphi_report.py): captions, passwords, notes and which files are read
- [`test_delphi_damage.py`](../../../../../tests/analyzers/delphi/test_delphi_damage.py): cut, damaged and very large files
- [`test_delphi_reviews.py`](../../../../../tests/analyzers/delphi/test_delphi_reviews.py): what reviews found

## Sample apps and golden files

A small app the golden test analyzes; review the golden diff when output changes (`UPDATE_GOLDEN=1 pytest tests/test_analysis_golden.py`).

- [`tests/fixtures/analyze/delphi_orders/`](../../../../../tests/fixtures/analyze/delphi_orders/) → [golden](../../../../../tests/golden/analyze/delphi_orders.json)

## Docs

- What it detects: [docs/analyze.md](../../../../../docs/analyze.md#what-it-finds)
- Changing or adding an analyzer: [docs/adding-an-analyzer.md](../../../../../docs/adding-an-analyzer.md), or `/legacy2mcp-add-analyzer` in Claude Code

"""`legacy2mcp eval`: does a model pick the right generated tool and arguments?

Nothing here ever runs a tool. A model is shown the tool list `inspect` prints,
and only its choice is scored. `runner.run_case` is the whole conversation:

  cases.py      the questions and the expected answers (`cases.yaml`)
  toolset.py    the tool list, and the offline answers of the describe tools
  providers.py  who is asked: a real model behind one small interface
  recording.py  saved answers, replayed through that same interface in CI
  runner.py     one case: at most two describe steps, then the scored call
  scoring.py    whether that call is the expected one
  report.py     the table and the JSON
"""


class EvalError(Exception):
    """The eval could not be scored: bad cases, a missing or stale recording."""

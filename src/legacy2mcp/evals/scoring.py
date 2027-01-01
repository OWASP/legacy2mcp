"""Whether a tool call is the one a case expects."""

from __future__ import annotations

from typing import Any

from legacy2mcp.evals.cases import Case
from legacy2mcp.evals.providers import ToolCall
from legacy2mcp.evals.toolset import ToolSet
from legacy2mcp.security.validation import ValidationError, validate_arguments


def problem_with(call: ToolCall, case: Case, toolset: ToolSet) -> str | None:
    """Why `call` is wrong for `case`, or None when it is right."""
    schema = toolset.schema(call.name)
    if schema is None:
        return f"called {call.name!r}, which doesn't exist"
    if case.expect_tool is None:
        return "called a tool, expected none"
    if call.name != case.expect_tool:
        return f"expected {case.expect_tool}"
    if not isinstance(call.arguments, dict):
        return "the arguments are not a JSON object"
    try:
        validate_arguments(call.arguments, schema, call.name)
    except ValidationError as exc:
        return str(exc)
    if case.expect_args is None:
        return None
    given = call.arguments
    for expected in case.expect_args:
        if case.match == "subset":
            given = {k: v for k, v in call.arguments.items() if k in expected}
        if same(given, expected):
            return None
    others = len(case.expect_args) - 1
    return f"arguments differ: got {call.arguments}, expected {case.expect_args[0]}" + (
        f" or one of {others} alternative(s)" if others else ""
    )


def same(a: Any, b: Any) -> bool:
    """JSON equality, except that a list of objects (filters, order lines) may be
    in any order. 1000 equals 1000.0, but true doesn't equal 1 as in Python."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        if not all(isinstance(item, dict) for item in a + b):
            return all(map(same, a, b))
        left = list(b)
        for item in a:
            match = next((i for i, other in enumerate(left) if same(item, other)), None)
            if match is None:
                return False
            del left[match]
        return True
    return a == b

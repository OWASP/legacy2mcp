"""Asks one question and scores the first call that isn't to a describe tool."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from legacy2mcp.evals.cases import Case
from legacy2mcp.evals.providers import History, Provider, Reply, ToolCall
from legacy2mcp.evals.scoring import problem_with
from legacy2mcp.evals.toolset import ToolSet

# Doesn't mention refusing: that would give away the `expect_tool: null` cases.
SYSTEM = "You are connected to an MCP server. Use its tools to answer the user."
MAX_DESCRIBES = 2
NORMAL_STOPS = {"end_turn", "tool_use"}


@dataclass
class Result:
    case: Case
    problem: str | None = None  # why the case failed; None: it passed
    call: ToolCall | None = None  # the scored call
    unscored: int = 0  # calls made alongside it, in the same turn
    describes: int = 0
    replies: list[Reply] = field(default_factory=list)


def shown(toolset: ToolSet) -> dict[str, str]:
    """Hashes of everything a model is shown besides the question."""
    return {"system prompt": hashlib.sha256(SYSTEM.encode()).hexdigest(), **toolset.fingerprint()}


def run_case(case: Case, toolset: ToolSet, provider: Provider) -> Result:
    """At most MAX_DESCRIBES + 1 requests: every further turn follows a describe call."""
    result = Result(case)
    history: History = []
    while True:
        reply = provider.reply(SYSTEM, case.ask, toolset.tools, history)
        result.replies.append(reply)
        if reply.stop_reason not in NORMAL_STOPS:
            # A refusal by a safety filter, or an answer that was cut off: its
            # calls may be incomplete, and having none isn't a decision.
            result.problem = f"no usable answer: the model stopped with {reply.stop_reason!r}"
            if reply.stop_reason == "max_tokens":
                result.problem = (
                    "no usable answer: it was cut off at the output token limit, which includes "
                    "the model's thinking, so a tool call in it may be incomplete"
                )
            return result
        for position, call in enumerate(reply.calls, start=1):
            if call.name not in toolset.describe_answers:
                result.call = call
                result.unscored = len(reply.calls) - position
                result.problem = problem_with(call, case, toolset)
                return result
            if result.describes == MAX_DESCRIBES:
                result.problem = f"no tool picked after {MAX_DESCRIBES} describe steps"
                return result
            result.describes += 1
        if not reply.calls:
            if case.expect_tool is not None:
                result.problem = "no tool picked"
            elif not reply.text.strip():
                result.problem = "empty answer, expected the model to say it can't do this"
            return result
        history.append((reply, [toolset.describe(c.name, c.arguments) for c in reply.calls]))

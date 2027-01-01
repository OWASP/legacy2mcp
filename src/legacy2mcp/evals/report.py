"""The results as a table for people and as JSON for scripts."""

from __future__ import annotations

from typing import Any

from legacy2mcp.evals.runner import Result


def plain(text: str, width: int | None = None) -> str:
    """One printable line, whatever a model, a file or the API put in the text."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if width is None or len(text) <= width else text[: width - 3] + "..."


def summary(results: list[Result], provider: str, model: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "passed": sum(r.problem is None for r in results),
        "total": len(results),
        "cases_using_describe": sum(r.describes > 0 for r in results),
        "describe_calls": sum(r.describes for r in results),
        "input_tokens": sum(reply.input_tokens for r in results for reply in r.replies),
        "output_tokens": sum(reply.output_tokens for r in results for reply in r.replies),
        "cases": [
            {
                "ask": r.case.ask,
                "passed": r.problem is None,
                "problem": r.problem,
                "expect_tool": r.case.expect_tool,
                "call": r.call.model_dump() if r.call else None,
                "unscored_calls": r.unscored,
                "describe_calls": r.describes,
            }
            for r in results
        ],
    }


def table(data: dict[str, Any]) -> str:
    picks = [plain(c["call"]["name"], 64) if c["call"] else "(none)" for c in data["cases"]]
    width = max(map(len, ["TOOL PICKED", *picks]))
    lines = [f"RESULT  DESCRIBE  {'TOOL PICKED':<{width}}  QUESTION"]
    for case, pick in zip(data["cases"], picks):
        verdict = "pass" if case["passed"] else "FAIL"
        lines.append(
            f"{verdict:<6}  {case['describe_calls']:>8}  {pick:<{width}}  {plain(case['ask'], 60)}"
        )
        if case["problem"]:
            lines.append(f"        {plain(case['problem'])}")
        if case["unscored_calls"]:
            lines.append(f"        note: {case['unscored_calls']} more call(s) in the same turn, not scored")
    lines += [
        "",
        f"{data['passed']} of {data['total']} passed with "
        + plain(f"{data['provider']}/{data['model']}"),
        f"describe tools: used in {data['cases_using_describe']} of {data['total']} cases, "
        f"{data['describe_calls']} calls",
        f"tokens: {data['input_tokens']:,} in, {data['output_tokens']:,} out",
    ]
    return "\n".join(lines)

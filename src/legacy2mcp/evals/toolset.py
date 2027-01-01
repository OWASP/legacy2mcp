"""What the model is shown: the tool list, and offline answers for the describe tools."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from legacy2mcp.capabilities import META_TOOL_NAME, summarize_capabilities
from legacy2mcp.config import Legacy2McpConfig
from legacy2mcp.evals import EvalError
from legacy2mcp.evals.cases import Case, CaseFile, read_text
from legacy2mcp.evals.providers import ToolResult
from legacy2mcp.security.validation import ValidationError, validate_arguments
from legacy2mcp.server import Legacy2McpApp


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class ToolSet:
    """Plain data only: no adapter is reachable from here, so nothing can be run."""

    tools: list[dict[str, Any]]  # name, description, input_schema, in tools/list order
    describe_answers: dict[str, str]  # describe tool -> the text it answers with

    def schema(self, name: str) -> dict[str, Any] | None:
        return next((t["input_schema"] for t in self.tools if t["name"] == name), None)

    def describe(self, name: str, arguments: Any) -> ToolResult:
        """A describe tool's answer, or the error the server gives for bad arguments."""
        try:
            validate_arguments(arguments, self.schema(name) or {}, name)
        except ValidationError as exc:
            return ToolResult(str(exc), is_error=True)
        return ToolResult(self.describe_answers[name])

    def fingerprint(self) -> dict[str, str]:
        """A hash per tool (name, description, schema) and per describe answer:
        everything the server contributes to a conversation. Hashing them one by
        one lets a stale recording say what changed."""
        return {
            **{f"tool {tool['name']}": _sha256(tool) for tool in self.tools},
            **{f"answer of {name}": _sha256(text) for name, text in self.describe_answers.items()},
        }


def build_toolset(config: Legacy2McpConfig, case_file: CaseFile, folder: Path) -> ToolSet:
    """Discovers the tools the way `inspect` does, copies them to plain data and
    closes the adapters. Like `inspect`, discovery may contact a backend whose
    tools come from it (a WSDL, a database catalog); no tool is called."""
    config.security.audit.enabled = False  # no call to log, so don't create its folder
    try:
        app = Legacy2McpApp(config, require_tools=False)
    except Exception as exc:  # whatever an adapter's backend or driver raises
        raise EvalError(f"could not discover the tools: {exc}") from exc
    try:
        tools = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema or {"type": "object"},
            }
            for _, tool in app._tools.values()
        ]
        # `<id>_describe` takes no arguments; one that does is an ordinary tool.
        describes = [
            tool.name
            for adapter, tool in app._tools.values()
            if tool.name == f"{adapter.adapter_id}_describe"
            and not (tool.input_schema or {}).get("properties")
        ]
        capabilities = json.dumps(summarize_capabilities(app._tools), default=str)
    finally:
        app.close()

    for name in describes:
        if name not in case_file.describe:
            raise EvalError(
                f"'{name}' is served, and a model may call it first: save its result as JSON "
                f"and add `describe: {{{name}: <file>}}` to the cases file"
            )
    for name in case_file.describe:
        if name not in describes:
            raise EvalError(f"describe: '{name}' is not an `<id>_describe` tool of this config")
    answers = {name: _fixture(folder / case_file.describe[name]) for name in describes}
    toolset = ToolSet(json.loads(json.dumps(tools)), {**answers, META_TOOL_NAME: capabilities})
    for case in case_file.cases:
        _check_expected(case, toolset)
    return toolset


def _fixture(path: Path) -> str:
    try:
        return json.dumps(json.loads(read_text(path, "describe result")))
    except (ValueError, RecursionError) as exc:
        raise EvalError(f"describe result '{path}' is not valid JSON: {exc}") from exc


def _check_expected(case: Case, toolset: ToolSet) -> None:
    """A case that no answer could pass is a mistake in the case, not in the model."""
    if case.expect_tool is None:
        return
    schema = toolset.schema(case.expect_tool)
    if schema is None:
        names = ", ".join(tool["name"] for tool in toolset.tools)
        raise EvalError(
            f"case {case.ask!r} expects '{case.expect_tool}', which is not served (tools: {names})"
        )
    if case.expect_tool in toolset.describe_answers:
        raise EvalError(
            f"case {case.ask!r} expects '{case.expect_tool}', but describe calls are never scored"
        )
    if case.match == "subset":
        schema = {**schema, "required": []}
    for arguments in case.expect_args or []:
        try:
            validate_arguments(arguments, schema, case.expect_tool)
        except ValidationError as exc:
            raise EvalError(f"case {case.ask!r}, expect_args: {exc}") from exc

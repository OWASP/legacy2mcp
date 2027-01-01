"""The cases file: questions, and the tool call each one should lead to."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from legacy2mcp.evals import EvalError


class _Loader(yaml.SafeLoader):
    """SafeLoader, but 2026-12-01T10:00:00Z stays the text it is: a model can only
    send JSON, which has no dates."""

    yaml_implicit_resolvers = {
        first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


class Case(BaseModel):
    model_config = {"extra": "forbid"}

    ask: str = Field(pattern=r"\S")
    # Required, so that a forgotten key isn't read as "no tool should be called".
    expect_tool: str | None
    # The expected arguments; with several entries, any one of them is right.
    # None: only the tool is scored (and that the arguments fit its schema).
    expect_args: list[dict[str, Any]] | None = Field(default=None, min_length=1)
    # `subset` also accepts top-level arguments that expect_args doesn't mention.
    match: Literal["exact", "subset"] = "exact"

    @field_validator("expect_args", mode="before")
    @classmethod
    def _as_json(cls, value: Any) -> Any:
        """As a model would send it, with JSON's text keys. One mapping is a list of one."""
        value = json.loads(json.dumps(value, allow_nan=False))
        return [value] if isinstance(value, dict) else value

    @model_validator(mode="after")
    def _no_args_without_tool(self) -> Case:
        if self.expect_tool is None and self.expect_args is not None:
            raise ValueError("expect_args needs an expect_tool")
        return self


class CaseFile(BaseModel):
    model_config = {"extra": "forbid"}

    # `<id>_describe` tool -> JSON file with its result, relative to the cases file.
    describe: dict[str, str] = Field(default_factory=dict)
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_asks(self) -> CaseFile:
        seen: set[str] = set()
        for case in self.cases:
            if case.ask in seen:
                raise ValueError(f"two cases ask {case.ask!r}; recorded answers are looked up by `ask`")
            seen.add(case.ask)
        return self


def read_text(path: Path, what: str) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")  # Windows editors may add a BOM
    except (OSError, ValueError) as exc:
        reason = "not UTF-8 text" if isinstance(exc, UnicodeDecodeError) else exc
        reason = getattr(exc, "strerror", None) or reason  # without the path again
        raise EvalError(f"could not read {what} '{path}': {reason}") from exc


def problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, error['loc'])) or 'file'}: {error['msg']}" for error in exc.errors()
    )


def load_cases(path: Path) -> CaseFile:
    try:
        data = yaml.load(read_text(path, "cases file"), Loader=_Loader)
        # A file with no `describe` answers can be just the list of cases.
        return CaseFile.model_validate({"cases": data} if isinstance(data, list) else data)
    except yaml.YAMLError as exc:
        raise EvalError(f"cases file '{path}' is not valid YAML: {exc}") from exc
    except ValidationError as exc:
        raise EvalError(f"cases file '{path}': {problems(exc)}") from exc
    except (ValueError, TypeError, RecursionError) as exc:  # a value Python or JSON can't hold
        raise EvalError(f"cases file '{path}' is not usable: {exc}") from exc

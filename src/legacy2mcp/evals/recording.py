"""Recorded answers: what a model really said, replayed without a key or a network.

A recording holds the model's name, its answers and hashes of what it was shown.
The tool list, the questions' expected answers, the key and local paths are not
in it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from legacy2mcp.capabilities import META_TOOL_NAME
from legacy2mcp.evals import EvalError
from legacy2mcp.evals.cases import problems, read_text
from legacy2mcp.evals.providers import History, Reply

RECORD_HINT = "record it with `--record --model <model>` (needs an API key)"


class Recording(BaseModel):
    model_config = {"extra": "forbid"}

    provider: str
    model: str
    shown: dict[str, str]  # what the model was shown -> its hash, see runner.shown()
    answers: dict[str, list[Reply]]  # ask -> the model's turns

    def save(self, path: Path) -> None:
        """All or nothing: an interrupted write leaves the old recording as it was."""
        path = path.resolve()  # through a symlink, replace the file and not the link
        temporary = _temporary(path)
        try:
            text = self.model_dump_json(indent=2) + "\n"
            temporary.write_text(text, encoding="utf-8", newline="\n")
            os.replace(temporary, path)
        except OSError as exc:
            raise EvalError(f"could not write recording '{path}': {exc}") from exc
        finally:
            temporary.unlink(missing_ok=True)


def _temporary(path: Path) -> Path:
    return path.with_name(f"{path.name}.{os.getpid()}.tmp")


def check_target(path: Path) -> None:
    """Whether `save` will work and replace nothing but a recording, before any
    answer is paid for."""
    path = path.resolve()
    if path.exists():
        try:
            _read(path)
        except EvalError as exc:
            raise EvalError(
                f"--recording '{path}' exists and isn't a recording; delete it or name another file"
            ) from exc
        if not os.access(path, os.W_OK):
            raise EvalError(f"--recording '{path}' is read-only")
    try:
        _temporary(path).touch()
        _temporary(path).unlink()
    except OSError as exc:
        raise EvalError(f"--recording: can't write to '{path.parent}': {exc.strerror}") from exc


def _read(path: Path) -> Recording:
    try:
        return Recording.model_validate_json(read_text(path, "recording"))
    except ValidationError as exc:
        raise EvalError(f"recording '{path}' is not usable: {problems(exc)}") from exc


def load_recording(path: Path, shown: dict[str, str]) -> Recording:
    """The recording, unless the model was shown something else than it would be now."""
    if not path.exists():
        raise EvalError(f"no recording at '{path}'; {RECORD_HINT}")
    recording = _read(path)
    old = recording.shown
    changes = [f"{name} changed" for name in shown if name in old and old[name] != shown[name]]
    changes += [f"{name} is new" for name in shown if name not in old]
    changes += [f"{name} is gone" for name in old if name not in shown]
    if len(changes) > 1:  # it repeats every tool's description, so it adds nothing
        changes = [c for c in changes if c != f"answer of {META_TOOL_NAME} changed"]
    if not changes and list(old) != list(shown):
        changes = ["the order of the tools changed"]
    if changes:
        raise EvalError(f"recording '{path}' is stale: {'; '.join(changes)}; {RECORD_HINT}")
    return recording


class ReplayProvider:
    """Answers from a recording, so a replay runs exactly the code a live run does."""

    def __init__(self, recording: Recording):
        self.name = recording.provider
        self.model = recording.model
        self._answers = recording.answers

    def reply(
        self, system: str, ask: str, tools: list[dict[str, Any]], history: History
    ) -> Reply:
        turns = self._answers.get(ask, [])
        if len(history) >= len(turns):
            raise EvalError(f"the recording has no answer for {ask!r}; {RECORD_HINT}")
        return turns[len(history)]

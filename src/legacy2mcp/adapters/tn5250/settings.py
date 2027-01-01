"""Config model for the `tn5250` IBM i screen adapter."""

from __future__ import annotations

import codecs
import re
import unicodedata

from pydantic import BaseModel, Field, field_validator, model_validator

from legacy2mcp.config_base import PositiveFiniteFloat

ROWS, COLS = 24, 80
_NAME = r"^[A-Za-z][A-Za-z0-9_]*$"
_KEY = r"^(enter|clear|pf([1-9]|1[0-9]|2[0-4])|pa[1-3])$"


class Tn5250ParamSettings(BaseModel):
    """One value supplied by the model."""

    model_config = {"extra": "forbid"}

    name: str = Field(pattern=_NAME)
    description: str | None = None
    max_length: int = Field(ge=1, le=COLS)
    pattern: str | None = None

    @field_validator("pattern")
    @classmethod
    def _valid_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
                re.compile(f"^(?:{value})$")
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
        return value


class Tn5250TypeSettings(BaseModel):
    """Text entered from a parameter, environment variable or fixed value."""

    model_config = {"extra": "forbid"}

    row: int
    col: int
    param: str | None = None
    env: str | None = Field(default=None, min_length=1)
    text: str | None = Field(default=None, min_length=1)


class Tn5250StepSettings(BaseModel):
    """Exactly one wait, text entry or approved AID key."""

    model_config = {"extra": "forbid"}

    wait: str | None = Field(default=None, min_length=1)
    type: Tn5250TypeSettings | None = None
    press: str | None = Field(default=None, pattern=_KEY)


class Tn5250OutputSettings(BaseModel):
    """One named region of the final screen."""

    model_config = {"extra": "forbid"}

    name: str = Field(pattern=_NAME)
    row: int
    col: int
    length: int


class Tn5250FlowSettings(BaseModel):
    """One fixed screen flow, considered a write unless explicitly read only."""

    model_config = {"extra": "forbid"}

    name: str = Field(pattern=_NAME)
    description: str | None = None
    read_only: bool = False
    params: list[Tn5250ParamSettings] = Field(default_factory=list)
    steps: list[Tn5250StepSettings] = Field(min_length=1)
    outputs: list[Tn5250OutputSettings] = Field(default_factory=list)
    logoff: list[Tn5250StepSettings] = Field(default_factory=list)

    def steps_and_logoff(self) -> list[tuple[str, Tn5250StepSettings]]:
        return [(f"step {i}", step) for i, step in enumerate(self.steps, 1)] + [
            (f"logoff step {i}", step) for i, step in enumerate(self.logoff, 1)
        ]

    @model_validator(mode="after")
    def _check(self) -> Tn5250FlowSettings:
        def fail(where: str, problem: str) -> None:
            raise ValueError(f"flow '{self.name}', {where}: {problem}")

        def on_screen(where: str, row: int, col: int, length: int = 1) -> None:
            if not 1 <= row <= ROWS or not 1 <= col <= COLS:
                fail(where, f"row {row}, col {col} is outside the {ROWS}x{COLS} screen")
            if length < 1 or col + length - 1 > COLS:
                fail(where, f"{length} characters from col {col} don't fit in the row")

        for label, items in (("param", self.params), ("output", self.outputs)):
            names = [item.name for item in items]
            for name in names:
                if names.count(name) > 1:
                    fail(f"{label} '{name}'", "is listed twice")

        max_lengths = {param.name: param.max_length for param in self.params}
        for where, step in self.steps_and_logoff():
            if sum(value is not None for value in (step.wait, step.type, step.press)) != 1:
                fail(where, "needs exactly one of wait, type or press")
            typed = step.type
            if typed is None:
                continue
            if sum(value is not None for value in (typed.param, typed.env, typed.text)) != 1:
                fail(where, "type needs exactly one of param, env or text")
            if typed.param is not None and typed.param not in max_lengths:
                fail(where, f"param '{typed.param}' is not declared in params")
            length = max_lengths.get(typed.param, len(typed.text or "") or 1)
            on_screen(where, typed.row, typed.col, length)

        used = {step.type.param for step in self.steps if step.type is not None}
        for name in max_lengths:
            if name not in used:
                fail(f"param '{name}'", "is not used in steps")
        for output in self.outputs:
            on_screen(f"output '{output.name}'", output.row, output.col, output.length)

        if self.steps[0].wait is None:
            fail("step 1", "steps must start with a wait")
        for i, step in enumerate(self.steps):
            if step.press and (i + 1 == len(self.steps) or self.steps[i + 1].wait is None):
                fail(f"step {i + 1}", "a press must be followed by a wait")
        waited = False
        for i, step in enumerate(self.logoff):
            waited = waited or step.wait is not None
            if step.press and i + 1 < len(self.logoff) and self.logoff[i + 1].wait is None:
                fail(f"logoff step {i + 1}", "a press must be followed by a wait")
            if step.press == "enter" and not waited:
                fail(f"logoff step {i + 1}", "press: enter needs an earlier wait in logoff")

        last_press = max((i for i, step in enumerate(self.steps) if step.press), default=-1)
        for number, step in enumerate(self.steps[last_press + 1 :], last_press + 2):
            typed = step.type
            if typed is None or typed.env is None:
                continue
            for output in self.outputs:
                if output.row == typed.row and 0 <= typed.col - output.col < output.length:
                    fail(
                        f"output '{output.name}'",
                        f"covers the value typed from env in step {number}",
                    )
        return self


class Tn5250AdapterSettings(BaseModel):
    """`type: tn5250`: fixed 24 by 80 IBM i screen flows over Telnet."""

    model_config = {"extra": "forbid"}

    host: str
    port: int = Field(ge=1, le=65535)
    tls: bool = True
    ca_file_env: str | None = Field(default=None, min_length=1)
    code_page: str = "cp037"
    timeout_seconds: PositiveFiniteFloat = Field(default=30.0, le=300)
    settle_ms: int = Field(default=300, ge=50, le=5000)
    allow_write_operations: bool = False
    allow_insecure_credentials: bool = False
    flows: list[Tn5250FlowSettings] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        if not value or "://" in value or any(unicodedata.category(c) == "Cc" for c in value):
            raise ValueError(
                f"host {value!r} must be a host name or IP address, without a URL scheme"
            )
        return value

    @field_validator("code_page")
    @classmethod
    def _ebcdic_code_page(cls, value: str) -> str:
        try:
            name = codecs.lookup(value).name
            chars = bytes(range(256)).decode(name)
            usable = "A".encode(name) == b"\xc1" and len(chars) == len(chars.encode(name)) == 256
        except (LookupError, ValueError, TypeError):
            usable = False
        if not usable or name != "cp037":
            raise ValueError(
                f"code_page {value!r} is not supported; the initial TN5250 subset uses "
                "IBM CCSID 37 (cp037) only"
            )
        return name

    @model_validator(mode="after")
    def _check(self) -> Tn5250AdapterSettings:
        if self.ca_file_env is not None and not self.tls:
            raise ValueError("ca_file_env only applies with tls: true.")
        names = [flow.name for flow in self.flows]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"flows: '{name}' is listed twice.")
        for flow in self.flows:
            for where, step in flow.steps_and_logoff():
                typed = step.type
                if typed and typed.env and not self.tls and not self.allow_insecure_credentials:
                    raise ValueError(
                        f"flow '{flow.name}', {where}: typing {typed.env} without TLS would send it "
                        "unencrypted. Use tls: true, or allow_insecure_credentials: true for a lab "
                        "or isolated network."
                    )
                for value in (step.wait, typed.text if typed else None):
                    if value is not None and not _typable(value, self.code_page):
                        raise ValueError(
                            f"flow '{flow.name}', {where}: {value!r} has a character that isn't "
                            f"printable in {self.code_page}."
                        )
        return self


def _typable(value: str, code_page: str) -> bool:
    try:
        value.encode(code_page)
    except UnicodeEncodeError:
        return False
    return value.isprintable()

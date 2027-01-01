"""COM objects to expose, by ProgID, and the members allowed on each."""

from __future__ import annotations

import sys
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ComType = Literal["string", "integer", "number", "boolean", "date", "any"]
_IDENTIFIER = r"^[A-Za-z][A-Za-z0-9_]*$"


class ComParameterSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_IDENTIFIER)
    type: ComType = "string"
    required: bool = Field(default=True, strict=True)


class ComMemberSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_IDENTIFIER)
    description: str | None = None
    # A type library can't say whether a call changes anything, so a method, or a
    # property with parameters, is a write unless this is true. Reading a plain
    # property is a read unless this is false.
    read_only: bool | None = Field(default=None, strict=True)
    # Only for objects without a type library. Give both, or neither.
    kind: Literal["method", "property"] | None = None
    parameters: list[ComParameterSettings] | None = None

    @model_validator(mode="after")
    def _check_signature(self) -> ComMemberSettings:
        if (self.kind is None) != (self.parameters is None):
            raise ValueError(f"COM member '{self.name}': give both kind and parameters, or neither.")
        names = [p.name.lower() for p in self.parameters or []]
        if len(set(names)) != len(names):
            raise ValueError(f"COM member '{self.name}' has two parameters with the same name.")
        return self


class ComObjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    prog_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$")
    members: list[ComMemberSettings] = Field(min_length=1)


class ComAdapterSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objects: list[ComObjectSettings] = Field(min_length=1)
    allow_write_operations: bool = Field(default=False, strict=True)
    timeout_seconds: float = Field(default=30, gt=0, le=300)
    # A 64-bit process can't load a 32-bit in-process server (most VB6 DLLs), so
    # this can point at a 32-bit Python that has pywin32.
    python: str = Field(default_factory=lambda: sys.executable, min_length=1)

    @model_validator(mode="after")
    def _check_tool_names(self) -> ComAdapterSettings:
        tools = [f"{o.name}_{m.name}".lower() for o in self.objects for m in o.members]
        if len(set(tools)) != len(tools):
            raise ValueError("Two COM members would get the same tool name (names ignore case).")
        return self

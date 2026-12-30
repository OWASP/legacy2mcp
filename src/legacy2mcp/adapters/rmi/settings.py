"""Config model for the `rmi` adapter (`type: rmi` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)


class RmiMethod(BaseModel):
    model_config = {"extra": "forbid"}

    tool: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    binding: str = Field(min_length=1)
    interface: str = Field(min_length=1)
    method: str = Field(min_length=1)
    parameter_types: list[Annotated[str, Field(pattern=r"^[A-Za-z_$][A-Za-z0-9_$.]*(\[\])*$")]]
    write: bool = Field(strict=True)


class RmiAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    host: str = Field(pattern=r"^[A-Za-z0-9.:-]+$")
    registry_port: int = Field(default=1099, ge=1, le=65535)
    service_port: int = Field(ge=1, le=65535)
    java: str = Field(default="java", min_length=1)
    classpath: list[str] = Field(min_length=1)
    dto_classes: list[str] = Field(default_factory=list)
    methods: list[RmiMethod] = Field(min_length=1)
    timeout_seconds: int = Field(default=15, ge=1, le=300)
    allow_write_operations: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _validate_methods(self) -> RmiAdapterSettings:
        names = set()
        signatures = set()
        for entry in self.methods:
            signature = (entry.binding, entry.interface, entry.method, tuple(entry.parameter_types))
            if entry.tool in names or signature in signatures:
                raise ValueError("Duplicate RMI tool name or method signature.")
            names.add(entry.tool)
            signatures.add(signature)
        if any(not Path(path).is_absolute() or os.pathsep in path or "*" in path for path in self.classpath):
            raise ValueError("Use explicit absolute paths for RMI client classes and Gson.")
        return self

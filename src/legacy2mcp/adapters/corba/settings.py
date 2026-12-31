"""Operator supplied IDL, target and operation allowlist."""

from __future__ import annotations

import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CorbaOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    operation: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    write: bool = Field(strict=True)


class CorbaAdapterSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idl_file: Path
    include_dirs: list[Path] = Field(default_factory=list)
    interface_id: str = Field(pattern=r"^IDL:[A-Za-z0-9_./-]+:[0-9]+\.[0-9]+$")
    ior_env: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    naming_endpoint: str | None = Field(default=None, pattern=r"^corbaloc:iiop:[a-zA-Z0-9._-]+:[0-9]{1,5}/NameService$")
    name_path: list[str] = Field(default_factory=list)
    operations: list[CorbaOperation] = Field(min_length=1)
    allow_write_operations: bool = Field(default=False, strict=True)
    max_sequence_items: int | None = Field(default=None, ge=1, le=100000)
    timeout_seconds: float = Field(default=15, gt=0, le=300)
    python: str = Field(default_factory=lambda: sys.executable, min_length=1)

    @model_validator(mode="after")
    def _check_targets(self) -> CorbaAdapterSettings:
        if bool(self.ior_env) == bool(self.naming_endpoint):
            raise ValueError("Choose exactly one of ior_env or naming_endpoint.")
        if bool(self.naming_endpoint) != bool(self.name_path) or any(not n for n in self.name_path):
            raise ValueError("Only Naming Service resolution requires a nonempty name_path.")
        if self.naming_endpoint:
            port = int(self.naming_endpoint.rsplit(":", 1)[1].split("/")[0])
            if not 1 <= port <= 65535:
                raise ValueError("Invalid Naming Service port.")
        if not self.idl_file.is_absolute() or self.idl_file.suffix != ".idl":
            raise ValueError("Provide an absolute path to a local .idl file.")
        if any(not path.is_absolute() for path in self.include_dirs):
            raise ValueError("IDL include directories must be absolute.")
        for field in ("tool", "operation"):
            if len({getattr(op, field) for op in self.operations}) != len(self.operations):
                raise ValueError(f"Duplicate CORBA {field}.")
        return self

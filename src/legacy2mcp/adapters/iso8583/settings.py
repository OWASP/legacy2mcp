"""Config model for the `iso8583` adapter (`type: iso8583` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)

_ISO8583_SPEC_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


_ISO8583_FIELD_ID_RE = re.compile(r"^[1-9][0-9]{0,2}$")


class Iso8583SpecSettings(BaseModel):
    """One allowlisted local ISO 8583 spec file.

    The spec name is what the model supplies in the ``decode_message`` tool;
    the path never comes from a tool call. The file itself carries the
    pyiso8583 field table plus optional length-prefix and sensitive-field
    metadata, and is read and validated when the adapter is built.
    """

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    description: str = ""

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        stripped = value.strip()
        if not _ISO8583_SPEC_NAME_RE.fullmatch(stripped):
            raise ValueError(
                "spec name must start with a letter or digit and use only "
                "letters, digits, '_', '.' and '-'"
            )
        return stripped

    @field_validator("path")
    @classmethod
    def _local_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or "://" in stripped:
            raise ValueError("spec path must be a local file path, not a URL")
        if "\x00" in stripped:
            raise ValueError("spec path must not contain a NUL character")
        try:
            Path(stripped).expanduser()
        except RuntimeError as exc:
            raise ValueError("spec path home directory could not be resolved") from exc
        return stripped


class Iso8583AdapterSettings(BaseModel):
    """Configuration for the read-only ISO 8583 capture decoder."""

    model_config = {"extra": "forbid"}

    # Kept for the adapter convention; no write tools are implemented.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0)
    # Bound the raw message bytes accepted from a caller.
    max_message_bytes: int = Field(default=4096, ge=1, le=1_048_576)
    # Bound spec files read from disk.
    max_spec_bytes: int = Field(default=1_048_576, ge=1, le=16_777_216)
    # Extra field numbers to mask; only extends the built-in + spec lists.
    sensitive_fields: list[str] = Field(default_factory=list)
    specs: list[Iso8583SpecSettings] = Field(min_length=1)

    @field_validator("sensitive_fields", mode="before")
    @classmethod
    def _normalize_sensitive_fields(cls, values: Any) -> list[str]:
        if values is None:
            return []
        if not isinstance(values, (list, tuple, set)):
            raise ValueError("sensitive_fields must be a list of ISO 8583 field numbers")
        normalized: list[str] = []
        for value in values:
            field = str(value).strip()
            if not _ISO8583_FIELD_ID_RE.fullmatch(field):
                raise ValueError(
                    f"sensitive_fields entry '{value}' must be an ISO 8583 field number"
                )
            normalized.append(field)
        return list(dict.fromkeys(normalized))

    @model_validator(mode="after")
    def _distinct_specs(self) -> Iso8583AdapterSettings:
        seen: set[str] = set()
        for spec in self.specs:
            if spec.name in seen:
                raise ValueError(f"specs: duplicate spec name '{spec.name}'.")
            seen.add(spec.name)
        return self

"""Config model for the `edi` adapter (`type: edi` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import codecs
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)


class EdiFolderSettings(BaseModel):
    """One explicitly allowlisted inbound directory holding EDI files."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    format: Literal["auto", "x12", "edifact"] = "auto"
    transaction_sets: list[str] = Field(default_factory=list)
    file_extensions: list[str] = Field(
        default_factory=lambda: [".edi", ".x12", ".edifact", ".txt"]
    )
    description: str = ""
    encoding: str | None = None

    @field_validator("encoding")
    @classmethod
    def _valid_encoding(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("encoding must not be blank.")
        try:
            codecs.lookup(stripped)
        except LookupError as exc:
            raise ValueError(f"unknown text encoding '{stripped}'.") from exc
        return stripped

    @field_validator("name", "path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank.")
        return stripped

    @field_validator("transaction_sets")
    @classmethod
    def _normalize_transaction_sets(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for item in values:
            code = item.strip().upper()
            if not code:
                raise ValueError("transaction_sets entries must not be blank.")
            normalized.append(code)
        return normalized

    @field_validator("file_extensions")
    @classmethod
    def _normalize_extensions(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("file_extensions must include at least one extension.")
        normalized: list[str] = []
        for ext in values:
            cleaned = ext.strip().lower()
            if not cleaned:
                raise ValueError("file_extensions entries must not be blank.")
            if not cleaned.startswith("."):
                cleaned = f".{cleaned}"
            normalized.append(cleaned)
        return normalized


class EdiAdapterSettings(BaseModel):
    """Configuration for the read-only EDI X12 / UN/EDIFACT document adapter."""

    model_config = {"extra": "forbid"}

    folders: list[EdiFolderSettings] = Field(min_length=1)
    max_file_bytes: int = Field(default=1_048_576, gt=0)
    max_list_results: int = Field(default=100, gt=0)
    max_scan_files: int = Field(default=500, gt=0)

    @model_validator(mode="after")
    def _distinct_folders(self) -> EdiAdapterSettings:
        seen: set[str] = set()
        for folder in self.folders:
            if folder.name in seen:
                raise ValueError(f"folders: duplicate folder name '{folder.name}'.")
            seen.add(folder.name)
        return self

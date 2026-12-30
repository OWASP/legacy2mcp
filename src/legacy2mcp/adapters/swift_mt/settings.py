"""Config model for the `swift_mt` adapter (`type: swift_mt` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)


class SwiftMtFolderSettings(BaseModel):
    """One explicitly allowlisted folder holding SWIFT MT files."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)
    # Other files in a shared drop folder are never opened.
    extensions: list[str] = Field(default_factory=lambda: [".fin", ".mt", ".sta", ".txt"], min_length=1)
    encoding: str | None = None  # None: UTF-8, else latin-1
    description: str = ""

    @field_validator("name", "path")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank.")
        return value.strip()

    @field_validator("extensions")
    @classmethod
    def _normalize_extensions(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip().lower().removeprefix(".") for value in values]
        if not all(cleaned):
            raise ValueError("extensions entries must not be blank.")
        return [f".{value}" for value in cleaned]

    @field_validator("encoding")
    @classmethod
    def _valid_encoding(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                "a".encode(value)
            except (LookupError, ValueError) as exc:
                raise ValueError(f"unknown text encoding '{value}'.") from exc
        return value


class SwiftMtAdapterSettings(BaseModel):
    """Configuration for the read-only SWIFT MT adapter."""

    model_config = {"extra": "forbid"}

    folders: list[SwiftMtFolderSettings] = Field(min_length=1)
    # The adapter has nothing that writes or sends, so turning this on is a mistake.
    allow_write_operations: Literal[False] = False
    mask_accounts: bool = True
    max_file_bytes: int = Field(default=1_048_576, gt=0)
    max_list_results: int = Field(default=100, gt=0)
    max_scan_files: int = Field(default=500, gt=0)
    max_entries: int = Field(default=500, gt=0)

    @model_validator(mode="after")
    def _distinct_folders(self) -> SwiftMtAdapterSettings:
        names = [folder.name for folder in self.folders]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"folders: duplicate folder name '{name}'.")
        return self

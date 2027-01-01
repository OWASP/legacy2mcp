"""Config model for the `jsonl` adapter (`type: jsonl` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

JSONL_SUFFIXES = (".jsonl", ".ndjson", ".json")


class JsonlAdapterSettings(BaseModel):
    """One JSON Lines file, or one `.json` file holding an array of objects, read-only."""

    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1)
    allow_write_operations: Literal[False] = False
    max_rows_per_call: int = Field(default=200, gt=0, le=5000)
    # Objects read from the file; a longer file is cut here and `describe` says so.
    max_rows_loaded: int = Field(default=100_000, gt=0)
    max_file_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    # One JSON object can be huge, so rows are capped by size as well as by number.
    max_bytes_per_row: int = Field(default=64 * 1024, ge=8192)
    max_bytes_per_call: int = Field(default=256 * 1024, ge=8192)
    timeout_seconds: PositiveFiniteFloat = 30.0

    @field_validator("path")
    @classmethod
    def _supported_file(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped.lower().endswith(JSONL_SUFFIXES):
            raise ValueError(f"path must end in one of {', '.join(JSONL_SUFFIXES)}.")
        return stripped

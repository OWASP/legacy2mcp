"""Config model for the `parquet` adapter (`type: parquet` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

PARQUET_SUFFIXES = (".parquet", ".arrow", ".feather", ".ipc")
IPC_SUFFIXES = (".arrow", ".feather", ".ipc")


class ParquetAdapterSettings(BaseModel):
    """One Parquet/Arrow/Feather file or a directory of files sharing one schema.

    Read-only: exposes `<id>_describe` and `<id>_rows`. There is no write tool.
    """

    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1)
    # Optional explicit format; None infers from file extension(s).
    format: Literal["parquet", "ipc", "feather"] | None = None
    max_files: int = Field(default=100, gt=0, le=10_000)
    max_rows_per_call: int = Field(default=200, gt=0, le=5000)
    max_rows_scanned: int = Field(default=100_000, gt=0)
    timeout_seconds: PositiveFiniteFloat = Field(default=10.0, le=120)
    max_bytes_per_call: int = Field(default=1_000_000, gt=0, le=10_000_000)

    @field_validator("path")
    @classmethod
    def _non_blank_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("path must not be blank.")
        return stripped

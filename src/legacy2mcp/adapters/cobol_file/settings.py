"""Config model for the `cobol_file` adapter (`type: cobol_file` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.copybook import check_encoding


class CobolFileAdapterSettings(BaseModel):
    """One COBOL data file and the copybook that describes its records, read-only.

    `<id>_describe` lists the fields and `<id>_rows` returns records as rows."""

    model_config = {"extra": "forbid"}

    copybook: str = Field(min_length=1)
    data: str = Field(min_length=1)
    # The data file's code page: EBCDIC, or ascii for a file that was already converted.
    encoding: str = "cp037"
    # variable: every record starts with a 4-byte record descriptor word (RDW).
    record_format: Literal["fixed", "variable"] = "fixed"
    max_rows_per_call: int = Field(default=200, gt=0, le=5000)
    max_file_bytes: int = Field(default=50 * 1024 * 1024, gt=0)

    @field_validator("copybook", "data")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank.")
        return value.strip()

    @field_validator("encoding")
    @classmethod
    def _single_byte(cls, value: str) -> str:
        return check_encoding(value)

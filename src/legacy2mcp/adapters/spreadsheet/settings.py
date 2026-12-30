"""Config model for the `spreadsheet` adapter (`type: spreadsheet` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import codecs

from pydantic import BaseModel, Field, field_validator

SPREADSHEET_SUFFIXES = (".xlsx", ".xlsm", ".csv", ".tsv")


class SpreadsheetAdapterSettings(BaseModel):
    """One Excel workbook (.xlsx/.xlsm) or CSV/TSV file, read-only.

    Each allowlisted sheet becomes a `<id>_<sheet>_rows` tool; `<id>_describe`
    lists the sheets and their columns. A CSV/TSV file is one sheet named
    after the file."""

    model_config = {"extra": "forbid"}

    path: str = Field(min_length=1)
    # Excel only: the sheets to expose. Empty means every sheet.
    sheets: list[str] = Field(default_factory=list)
    # CSV/TSV only. None sniffs the delimiter from the first lines (`,` `;` tab `|`).
    delimiter: str | None = None
    encoding: str = "utf-8-sig"
    max_rows_per_call: int = Field(default=200, gt=0, le=5000)
    # Rows read per sheet; a bigger sheet is cut here and `describe` says so.
    max_rows_loaded: int = Field(default=100_000, gt=0)
    max_file_bytes: int = Field(default=50 * 1024 * 1024, gt=0)

    @field_validator("path")
    @classmethod
    def _supported_file(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped.lower().endswith(SPREADSHEET_SUFFIXES):
            if stripped.lower().endswith(".xls"):
                raise ValueError(
                    "old binary .xls workbooks aren't supported; save the file as .xlsx or .csv."
                )
            raise ValueError(f"path must end in one of {', '.join(SPREADSHEET_SUFFIXES)}.")
        return stripped

    @field_validator("sheets")
    @classmethod
    def _non_blank_sheets(cls, values: list[str]) -> list[str]:
        if any(not v.strip() for v in values):
            raise ValueError("sheets entries must not be blank.")
        if len(set(values)) != len(values):
            raise ValueError("sheets entries must be unique.")
        return values

    @field_validator("delimiter")
    @classmethod
    def _one_char(cls, value: str | None) -> str | None:
        if value is not None and len(value) != 1:
            raise ValueError("delimiter must be a single character.")
        return value

    @field_validator("encoding")
    @classmethod
    def _known_encoding(cls, value: str) -> str:
        try:
            codecs.lookup(value)
        except LookupError as exc:
            raise ValueError(f"unknown text encoding '{value}'.") from exc
        return value

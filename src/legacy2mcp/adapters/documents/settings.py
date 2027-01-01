"""Config model for the `documents` adapter."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

DEFAULT_INCLUDE = [
    "**/*.[dD][oO][cC][xX]",
    "**/*.[mM][dD]",
    "**/*.[tT][xX][tT]",
]


class DocumentsAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}
    root: str = Field(min_length=1)
    include: list[str] = Field(default_factory=lambda: list(DEFAULT_INCLUDE))
    timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    max_file_bytes: int = Field(default=50 * 1024 * 1024, gt=0, le=200 * 1024 * 1024)
    max_bytes_per_call: int = Field(default=200_000, gt=0, le=2_000_000)
    max_search_results: int = Field(default=20, gt=0, le=200)
    # Documents one call may parse: folder search scans at most this many,
    # and list parses at most this many it has not cached yet.
    max_documents_per_call: int = Field(default=20, gt=0, le=200)

    @field_validator("root")
    @classmethod
    def _root(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("root must not be blank.")
        return v

    @field_validator("include")
    @classmethod
    def _include(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("include must not be empty.")
        if any(not v.strip() for v in values):
            raise ValueError("include entries must not be blank.")
        if any(v.strip().startswith("/") or ".." in v.split("/") for v in values):
            raise ValueError("include globs must stay under root.")
        if len(set(values)) != len(values):
            raise ValueError("include entries must be unique.")
        return values

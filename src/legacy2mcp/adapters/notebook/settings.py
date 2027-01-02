"""Config model for the `notebook` adapter."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


class NotebookAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}
    root: str | None = None
    path: str | None = None
    include: list[str] = Field(default_factory=lambda: ["**/*.ipynb"])
    include_outputs: bool = False
    allow_write_operations: bool = False
    max_file_bytes: int = Field(default=20 * 1024 * 1024, gt=0, le=200 * 1024 * 1024)
    max_bytes_per_call: int = Field(default=200_000, gt=0, le=2_000_000)
    max_search_results: int = Field(default=20, gt=0, le=200)

    @field_validator("root", "path")
    @classmethod
    def _not_blank(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("root/path must not be blank.")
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

    @model_validator(mode="after")
    def _one_source(self) -> NotebookAdapterSettings:
        if (self.root is None) == (self.path is None):
            raise ValueError("set exactly one of root or path.")
        return self
    
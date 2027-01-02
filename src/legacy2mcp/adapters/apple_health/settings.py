"""Config model for the `apple_health` adapter."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class AppleHealthAdapterSettings(BaseModel):
    """A local Apple Health export: `export.zip` from the Health app, or the
    `export.xml` inside it. Nothing here reaches the network."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1)
    # Empty means every record type in the export is exposed.
    types: list[str] = Field(default_factory=list)
    max_records_per_call: int = Field(default=200, gt=0, le=5000)

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("path must not be blank.")
        return value

    @field_validator("types")
    @classmethod
    def _types(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("types entries must not be blank.")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("types entries must be unique.")
        return cleaned

from __future__ import annotations

import os
import re

from pydantic import BaseModel, Field, field_validator, model_validator

from legacy2mcp.config_base import PositiveFiniteFloat

DEFAULT_NOTION_VERSION= "2026-12-01"

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NOTION_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}")
_NOTION_HEX_ID = re.compile(r"[0-9a-fA-F]{32}")


def normalize_notion_id(value: str) -> str:
    """Validate a Notion UUID (with or without hyphens) and return lowercase 8-4-4-4-12 form."""
    compact = value.strip().replace("-", "")
    if not _NOTION_HEX_ID.fullmatch(compact):
        raise ValueError(
            "Notion IDs must be 32-character hex UUIDs (with or without hyphens), "
            "not URLs or names."
        )
    lower = compact.lower()
    return f"{lower[:8]}-{lower[8:12]}-{lower[12:16]}-{lower[16:20]}-{lower[20:]}"


def _normalize_id_list(values: list[str], field_name: str) -> list[str]:
    normalized = [normalize_notion_id(v) for v in values]
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{field_name} entries must be unique (hyphens are ignored when comparing).")
    return normalized


class NotionAdapterSettings(BaseModel):
    """Explicitly allowlisted Notion pages and databases, read-only.

    Exposes `<id>_search`, `<id>_read_page`, and one query tool per allowlisted
    database data source. There are no write tools in v1: creating, updating,
    appending, and trashing content are not implemented, so
    `allow_write_operations: true` adds nothing.
    """

    model_config = {"extra": "forbid", "hide_input_in_errors": True}
    token_env: str
    pages: list[str] = Field(default_factory=list)
    databases: list[str] = Field(default_factory=list)
    max_results: int = Field(default=50, gt=0, le=200)
    max_chars: int = Field(default=20_000, gt=0, le=200_000)
    notion_version: str = DEFAULT_NOTION_VERSION
    timeout_seconds: PositiveFiniteFloat = 30.0
    allow_write_operations: bool = False

    @field_validator("token_env")
    @classmethod
    def _an_env_var_name(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value) or value.startswith(("ntn_", "secret_")):
            raise ValueError(
                "token_env must be the name of an environment variable that holds the "
                "Notion token, not the token itself."
            )
        return value

    @field_validator("pages")
    @classmethod
    def _valid_pages(cls, values: list[str]) -> list[str]:
        return _normalize_id_list(values, "pages")

    @field_validator("databases")
    @classmethod
    def _valid_databases(cls, values: list[str]) -> list[str]:
        return _normalize_id_list(values, "databases")

    @field_validator("notion_version")
    @classmethod
    def _valid_notion_version(cls, value: str) -> str:
        value = value.strip()
        if not _NOTION_VERSION.fullmatch(value):
            raise ValueError("notion_version must be a YYYY-MM-DD date string (e.g. '2026-12-01').")
        return value

    @model_validator(mode="after")
    def _at_least_one_target(self) -> NotionAdapterSettings:
        if not self.pages and not self.databases:
            raise ValueError("Configure at least one page ID in 'pages' or database ID in 'databases'.")
        return self

    def resolve_token(self) -> str:
        """Read and lightly validate the Notion integration token from the environment."""
        value = os.environ.get(self.token_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.token_env}' (token_env) is not set or empty."
            )
        if not value.isascii() or re.search(r"[\x00-\x1f\x7f]", value) or value != value.strip():
            raise ValueError(
                f"Environment variable '{self.token_env}' must contain a printable ASCII "
                "token without surrounding whitespace."
            )
        return value

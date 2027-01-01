"""Config model for the `mastodon` adapter (`type: mastodon` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

MastodonToolName = Literal[
    "search",
    "account",
    "account_statuses",
    "status_context",
    "public_timeline",
    "tag_timeline",
]
MASTODON_TOOLS: tuple[str, ...] = (
    "search",
    "account",
    "account_statuses",
    "status_context",
    "public_timeline",
    "tag_timeline",
)


class MastodonAdapterSettings(BaseModel):
    """One Mastodon (or Mastodon-API compatible) server, read-only.

    Each name in `tools` becomes a `<id>_<name>` tool. There are no write
    tools: posting, boosting, following and DMs are not implemented, so
    `allow_write_operations` has nothing to turn on."""

    # Pydantic repeats a rejected value by default; here it could be a pasted token.
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    # The server's address, e.g. https://mastodon.social. Set here, never by the model.
    instance: str
    # The name of an environment variable holding an access token. Optional:
    # many public reads need none, but some servers refuse them without one.
    token_env: str | None = None
    # Results returned per call. Mastodon's own page size is 40; above that,
    # `Link: rel="next"` pages are followed until this many are collected.
    max_results: int = Field(default=40, gt=0, le=200)
    # Characters kept from one post or account bio; a cut one says so.
    max_chars: int = Field(default=2000, gt=0, le=50_000)
    # Characters of JSON one call may return in total; whole items are dropped
    # from the end to fit, and the result says so.
    max_output_chars: int = Field(default=100_000, ge=1000, le=2_000_000)
    # Bytes read from one HTTP response before giving up.
    max_response_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    # The tools to expose. All of them by default.
    tools: list[MastodonToolName] = Field(default_factory=lambda: list(MASTODON_TOOLS), min_length=1)
    timeout_seconds: PositiveFiniteFloat = 15.0
    # Kept for the same shape as every other adapter. No write tool exists yet,
    # so true adds nothing.
    allow_write_operations: bool = False

    @field_validator("instance")
    @classmethod
    def _an_https_origin(cls, value: str) -> str:
        value = value.strip()
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("instance must be an https:// address, e.g. https://mastodon.social.")
        if parts.username is not None or parts.password is not None:
            raise ValueError("instance must not contain a user name or password; use token_env for a token.")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("instance must be the server's address alone, without a path, e.g. https://mastodon.social.")
        return f"https://{parts.netloc.lower()}"

    @field_validator("token_env")
    @classmethod
    def _an_env_var_name(cls, value: str | None) -> str | None:
        if value is not None and not _ENV_NAME.fullmatch(value):
            raise ValueError(
                "token_env must be the name of an environment variable that holds the token, not the token itself."
            )
        return value

    @field_validator("tools")
    @classmethod
    def _unique_tools(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("tools entries must be unique.")
        return values

    def resolve_token(self) -> str | None:
        """The access token, or None when no `token_env` is set."""
        if self.token_env is None:
            return None
        value = os.environ.get(self.token_env)
        if not value:
            raise ValueError(f"Environment variable '{self.token_env}' (token_env) is not set.")
        return value

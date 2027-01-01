"""Config model for the `domino` adapter (`type: domino` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

from legacy2mcp.config_base import BearerAuthConfig, PositiveFiniteFloat


class DominoLoginAuthConfig(BaseModel):
    """`POST /auth` with a user name and a password from the environment."""

    model_config = {"extra": "forbid"}

    type: Literal["login"]
    username: str = Field(min_length=1)
    password_env: str = Field(min_length=1)

    def resolve_password(self) -> str:
        value = os.environ.get(self.password_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set (required for the Domino login)."
            )
        return value


class _DominoDesignElement(BaseModel):
    """A view or form, and the part of the tool name it becomes."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    tool_name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_]+$")

    @model_validator(mode="after")
    def _has_a_usable_tool_name(self) -> _DominoDesignElement:
        if self.tool_name is None and not re.fullmatch(r"[A-Za-z0-9_]+", self.name):
            raise ValueError(
                f"'{self.name}' needs a tool_name: its name has characters other than letters, digits and '_'."
            )
        return self

    @property
    def tool_part(self) -> str:
        return (self.tool_name or self.name).lower()


class DominoViewSettings(_DominoDesignElement):
    # Most entries one call may ask for, and how many it gets when it doesn't say.
    max_count: int = Field(default=50, ge=1, le=1000)


class DominoFormSettings(_DominoDesignElement):
    # The form mode in the Domino REST API schema: it decides which fields come back.
    mode: str = Field(default="default", min_length=1)


class DominoScopeSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # Sent as `dataSource`. No spaces: a login asks for its scopes as a space-separated list.
    name: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    views: list[DominoViewSettings] = Field(default_factory=list)
    forms: list[DominoFormSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _lists_something(self) -> DominoScopeSettings:
        if not self.views and not self.forms:
            raise ValueError(f"scope '{self.name}' lists no views and no forms.")
        return self

    def view_tool(self, view: DominoViewSettings) -> str:
        """The tool name without its `<adapter_id>_` prefix."""
        return f"{self.name.lower()}_list_{view.tool_part}"

    def form_tool(self, form: DominoFormSettings) -> str:
        return f"{self.name.lower()}_get_{form.tool_part}"


class DominoAdapterSettings(BaseModel):
    """Read-only access to allowlisted views and forms through the HCL Domino REST API."""

    model_config = {"extra": "forbid"}

    base_url: str
    auth: Annotated[DominoLoginAuthConfig | BearerAuthConfig, Field(discriminator="type")]
    # Who the token must belong to, as `/userinfo` reports it: CN=MCP Reader/O=Example.
    expected_user: str = Field(min_length=1)
    # No write tools exist; kept so the safe default is explicit in config.
    allow_write_operations: bool = False
    # Allow http://, which sends the password and token unencrypted (tests and labs only).
    allow_insecure_credentials: bool = False
    timeout_seconds: PositiveFiniteFloat = 30.0
    scopes: list[DominoScopeSettings] = Field(min_length=1)

    @field_validator("base_url")
    @classmethod
    def _is_a_plain_http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("base_url must be an https:// URL such as https://domino.example.com:8880/api/v1")
        if "@" in parts.netloc:
            raise ValueError("base_url must not contain a user name or password; use auth.")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not have a query string or a fragment.")
        return value.rstrip("/")

    @model_validator(mode="after")
    def _check(self) -> DominoAdapterSettings:
        if urlsplit(self.base_url).scheme != "https" and not self.allow_insecure_credentials:
            raise ValueError(
                "base_url must be https://, or the password and token are sent unencrypted. "
                "Set allow_insecure_credentials: true for a test or an isolated lab only."
            )
        names = [s.view_tool(v) for s in self.scopes for v in s.views]
        names += [s.form_tool(f) for s in self.scopes for f in s.forms]
        collisions = sorted({n for n in names if names.count(n) > 1})
        if collisions:
            raise ValueError(
                f"more than one view or form becomes the tool '{', '.join(collisions)}'; set a different tool_name."
            )
        return self

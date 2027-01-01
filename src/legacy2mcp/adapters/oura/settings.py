"""Configuration model for the read-only Oura adapter."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class OuraAdapterSettings(BaseModel):
    """Settings for reading Oura data through the official API v2."""

    model_config = {
        "extra": "forbid",
        "hide_input_in_errors": True,
    }

    # Name of the environment variable containing the OAuth access token.
    # The token itself must never be placed in the YAML configuration.
    token_env: str

    # HTTP request timeout.
    timeout_seconds: PositiveFiniteFloat = 30.0

    # Maximum number of pages to retrieve from a paginated endpoint.
    max_pages: int = Field(default=10, gt=0, le=100)

    # Maximum number of records returned by a single tool call.
    max_records: int = Field(default=1000, gt=0, le=10000)

    @field_validator("token_env")
    @classmethod
    def _valid_environment_variable_name(cls, value: str) -> str:
        if not _ENV_NAME.fullmatch(value):
            raise ValueError(
                "token_env must be an environment variable name, "
                "not an access token or a file path."
            )
        return value

    def resolve_token(self) -> str:
        """Read the OAuth access token from the configured environment variable."""
        import os

        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ValueError(
                f"Environment variable '{self.token_env}' is not set (Oura OAuth access token)."
            )
        return token

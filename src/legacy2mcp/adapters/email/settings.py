"""Configuration model for the read-only IMAP email adapter."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

from legacy2mcp.config_base import PositiveFiniteFloat


class EmailAdapterSettings(BaseModel):
    """Settings for connecting to an IMAP mailbox."""

    model_config = {"extra": "forbid"}

    # Environment-variable names, never actual credentials.
    imap_url_env: str = Field(min_length=1)
    username_env: str = Field(min_length=1)
    password_env: str = Field(min_length=1)

    # Only folders listed here can be accessed.
    folders: list[str] = Field(default_factory=lambda: ["INBOX"], min_length=1)

    # Resource limits.
    max_messages_per_call: int = Field(default=25, ge=1, le=100)
    max_body_bytes: int = Field(default=102400, ge=1, le=102400)
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0, le=120)

    # Plain IMAP is disabled unless explicitly enabled.
    allow_insecure: bool = False

    # The adapter exposes no write operations.
    allow_write_operations: bool = False

    @field_validator("folders")
    @classmethod
    def validate_folders(cls, folders: list[str]) -> list[str]:
        cleaned = [folder.strip() for folder in folders]

        if any(not folder or "\r" in folder or "\n" in folder or "\x00" in folder
               for folder in cleaned):
            raise ValueError("Folder names must be non-empty and contain no control characters.")

        if len(cleaned) != len(set(cleaned)):
            raise ValueError("Folder names must not contain duplicates.")

        return cleaned

    @model_validator(mode="after")
    def validate_read_only(self) -> EmailAdapterSettings:
        if self.allow_write_operations:
            raise ValueError("The email adapter is read-only and does not support write operations.")
        return self

    def resolve_connection(self) -> tuple[str, str, str]:
        """Resolve the IMAP URL, username and password from environment variables."""

        values = []
        for env_name in (
            self.imap_url_env,
            self.username_env,
            self.password_env,
        ):
            value = os.environ.get(env_name)
            if not value:
                raise ValueError(
                    f"Environment variable '{env_name}' is not set."
                )
            values.append(value)

        imap_url, username, password = values

        try:
            parsed = urlsplit(imap_url)
            parsed.port
        except ValueError as exc:
            raise ValueError("Invalid IMAP server URL.") from exc

        if parsed.scheme not in {"imaps", "imap"} or not parsed.hostname:
            raise ValueError("IMAP URL must use imaps:// or imap:// and include a hostname.")

        if parsed.username or parsed.password:
            raise ValueError("Credentials must be supplied through environment variables, not the URL.")

        if parsed.query or parsed.fragment:
            raise ValueError("IMAP URL must not contain a query or fragment.")

        if parsed.scheme == "imap" and not self.allow_insecure:
            raise ValueError(
                "Plain IMAP is disabled. Use imaps:// or explicitly set allow_insecure: true."
            )

        return imap_url, username, password

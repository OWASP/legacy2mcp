"""Config model for the `file_drop` adapter (`type: file_drop` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    _resolve_file_from_env,
    has_control_characters,
    queue_tool_suffix,
)


class FileDropColumnSettings(BaseModel):
    """One column of a drop's layout."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    # Fixed-width only: the column's first character, counted from 1 as record
    # layouts do, and its width. Both count characters after decoding.
    start: int | None = Field(default=None, ge=1)
    width: int | None = Field(default=None, ge=1)


class FileDropSettings(BaseModel):
    """One allowlisted folder on the file server and the layout of its files."""

    model_config = {"extra": "forbid"}

    # The tool-name suffix (`daily-orders` -> `list_daily_orders`).
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    # Remote folder, absolute or relative to the login folder.
    folder: str = Field(min_length=1)
    description: str = ""
    # Shell-style, case-sensitive file name patterns. Other files are neither
    # listed, read nor written.
    patterns: list[str] = Field(default_factory=lambda: ["*"], min_length=1)
    format: Literal["csv", "fixed_width"]
    encoding: str = "utf-8"
    # CSV only. Without a header line, `columns` names the values in order.
    delimiter: str = ","
    has_header: bool = True
    columns: list[FileDropColumnSettings] = Field(default_factory=list)
    # Largest file a read accepts or a put sends.
    max_file_bytes: int = Field(default=1_048_576, ge=1, le=52_428_800)
    # Most rows one call returns or sends.
    max_rows: int = Field(default=200, ge=1, le=10_000)
    # Adds a put tool, if the adapter also sets allow_write_operations.
    write: bool = False
    # Used by put. Reads accept either.
    line_ending: Literal["lf", "crlf"] = "lf"

    @field_validator("folder")
    @classmethod
    def _plain_folder(cls, value: str) -> str:
        if value != value.strip() or has_control_characters(value) or "\\" in value:
            raise ValueError(
                "folder must be a plain path with '/' separators, without control "
                "characters or surrounding spaces."
            )
        if ".." in value.split("/"):
            raise ValueError("folder must not contain '..'.")
        return value.rstrip("/") or "/"

    @field_validator("patterns")
    @classmethod
    def _name_patterns(cls, values: list[str]) -> list[str]:
        for value in values:
            if not value or "/" in value or "\\" in value:
                raise ValueError("patterns match file names, so they can't be empty or contain a slash.")
        return values

    @field_validator("encoding")
    @classmethod
    def _text_encoding(cls, value: str) -> str:
        try:
            "".encode(value)
        except LookupError as exc:  # unknown, or not a text encoding (`hex`)
            raise ValueError(f"unknown text encoding '{value}'.") from exc
        return value

    @field_validator("delimiter")
    @classmethod
    def _one_character(cls, value: str) -> str:
        if len(value) != 1 or value in '"\r\n':
            raise ValueError("delimiter must be a single character other than a quote or line break.")
        return value

    @model_validator(mode="after")
    def _check_layout(self) -> FileDropSettings:
        names = [column.name for column in self.columns]
        if len(set(names)) != len(names):
            raise ValueError(f"drop '{self.name}': column names must be unique.")
        if self.format == "csv":
            if any(c.start is not None or c.width is not None for c in self.columns):
                raise ValueError(f"drop '{self.name}': start and width are for fixed_width columns.")
            if not self.columns and not self.has_header:
                raise ValueError(f"drop '{self.name}': has_header: false needs columns.")
            if not self.columns and self.write:
                raise ValueError(f"drop '{self.name}': write: true needs columns.")
            return self
        if {"delimiter", "has_header"} & self.model_fields_set:
            raise ValueError(f"drop '{self.name}': delimiter and has_header are for csv.")
        if not self.columns or any(c.start is None or c.width is None for c in self.columns):
            raise ValueError(f"drop '{self.name}': fixed_width needs columns, each with start and width.")
        end = 0
        for column in sorted(self.columns, key=lambda c: c.start):
            if column.start <= end:
                raise ValueError(f"drop '{self.name}': column '{column.name}' overlaps the one before it.")
            end = column.start + column.width - 1
        return self


class FileDropAdapterSettings(BaseModel):
    """Files dropped in folders on an SFTP or FTP server."""

    model_config = {"extra": "forbid"}

    protocol: Literal["sftp", "ftps", "ftp"] = "sftp"
    # Names the environment variable holding the server URL
    # (sftp://user[:pass]@host[:port]) -- never the URL itself. Its scheme
    # must be the protocol above.
    url_env: str = Field(min_length=1)
    # SFTP: the server's key is always checked, so one of these is required.
    # known_hosts_env names a variable holding the path of a known_hosts file;
    # host_key_env one holding the key itself (`ssh-ed25519 AAAA...`).
    known_hosts_env: str | None = None
    host_key_env: str | None = None
    # SFTP: log in with a private key file instead of a password in the URL.
    private_key_env: str | None = None
    private_key_passphrase_env: str | None = None
    # FTPS: a CA bundle to trust instead of the system's.
    tls_ca_file_env: str | None = None
    # Plain FTP sends the username and password in the clear, so they are
    # refused there. Set this only for a lab or an isolated network.
    allow_insecure_credentials: bool = False
    # Putting a file is a write: no put tool exists unless this is true and
    # the drop sets `write: true`.
    allow_write_operations: bool = False
    # Covers a whole call: connect, log in, transfer.
    timeout_seconds: PositiveFiniteFloat = Field(default=30.0, le=300)
    max_list_results: int = Field(default=100, ge=1, le=1000)
    drops: list[FileDropSettings] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> FileDropAdapterSettings:
        if self.protocol == "sftp":
            if (self.known_hosts_env is None) == (self.host_key_env is None):
                raise ValueError(
                    "protocol 'sftp' needs exactly one of known_hosts_env and host_key_env, "
                    "to check the server's key against."
                )
        else:
            for key in ("known_hosts_env", "host_key_env", "private_key_env"):
                if getattr(self, key) is not None:
                    raise ValueError(f"{key} is for protocol 'sftp'.")
        if self.private_key_passphrase_env is not None and self.private_key_env is None:
            raise ValueError("private_key_passphrase_env needs private_key_env.")
        if self.tls_ca_file_env is not None and self.protocol != "ftps":
            raise ValueError("tls_ca_file_env is for protocol 'ftps'.")
        if self.allow_insecure_credentials and self.protocol != "ftp":
            raise ValueError("allow_insecure_credentials is for protocol 'ftp'.")
        seen: dict[str, str] = {}
        for drop in self.drops:
            suffix = queue_tool_suffix(drop.name)
            if suffix in seen:
                raise ValueError(
                    f"drops: '{seen[suffix]}' and '{drop.name}' would get the same tool name ('{suffix}')."
                )
            seen[suffix] = drop.name
        return self

    def resolve_env(self, env_name: str, purpose: str) -> str:
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"Environment variable '{env_name}' is not set (required for {purpose}).")
        return value

    def resolve_file(self, env_name: str, purpose: str) -> str:
        return _resolve_file_from_env(env_name, purpose)


ISO8583_DEFAULT_SENSITIVE_FIELDS = frozenset({"2", "35", "36", "45", "52", "55"})

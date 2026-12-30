"""Config model for the `elasticsearch` adapter (`type: elasticsearch` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)


class SearchIndexSettings(BaseModel):
    """One explicitly allowlisted search index."""

    model_config = {"extra": "forbid"}

    name: str
    description: str = ""
    search_fields: list[str] = Field(min_length=1)
    filter_fields: list[str] = Field(default_factory=list)
    return_fields: list[str] | None = None
    max_size: int = Field(default=50, ge=1, le=1000)

    @field_validator("name")
    @classmethod
    def _valid_index_name(cls, name: str) -> str:
        # Elasticsearch/OpenSearch index names are lowercase, at most 255
        # UTF-8 bytes, and exclude these characters and leading markers.
        try:
            name_bytes = name.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("index name must be valid UTF-8") from exc
        if (
            not name
            or len(name_bytes) > 255
            or name in {".", ".."}
            or name[0] in "_+-"
            or name != name.lower()
            or any(char in name for char in '\\/*?"<>| ,#:')
            or any(unicodedata.category(char) == "Cc" for char in name)
        ):
            raise ValueError("index name violates Elasticsearch/OpenSearch naming rules")
        return name

    @field_validator("search_fields", "filter_fields", "return_fields")
    @classmethod
    def _unique_fields(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return values
        if any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", value)
            or any(not part for part in value.split("."))
            for value in values
        ):
            raise ValueError("field names must be simple mapping paths")
        if len(values) != len(set(values)):
            raise ValueError("field names must be unique")
        return values

    @model_validator(mode="after")
    def _default_return_fields(self) -> SearchIndexSettings:
        if self.return_fields is None:
            self.return_fields = list(dict.fromkeys(self.search_fields + self.filter_fields))
        return self


class ElasticsearchAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    backend: Literal["elasticsearch", "opensearch"]
    hosts: list[str] = Field(min_length=1)
    username_env: str | None = Field(default=None, min_length=1)
    password_env: str | None = Field(default=None, min_length=1)
    api_key_env: str | None = Field(default=None, min_length=1)
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0)
    indices: list[SearchIndexSettings] = Field(min_length=1)


    @field_validator("username_env", "password_env", "api_key_env")
    @classmethod
    def _valid_environment_variable_name(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError(
                "credential environment variable names must start with a letter or '_' "
                "and contain only letters, digits, and '_'"
            )
        return value

    @field_validator("hosts")
    @classmethod
    def _valid_hosts(cls, hosts: list[str]) -> list[str]:
        from urllib.parse import urlparse

        normalized: set[tuple[str, str, int | None, str]] = set()
        for host in hosts:
            try:
                parsed = urlparse(host)
                hostname = parsed.hostname
                port = parsed.port
            except ValueError as exc:
                raise ValueError("hosts must be valid HTTP(S) URLs") from exc
            if (
                not host
                or any(char.isspace() for char in host)
                or parsed.scheme not in {"http", "https"}
                or not hostname
                or (port is not None and port == 0)
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or "?" in host
                or "#" in host
            ):
                raise ValueError("hosts must be HTTP(S) URLs without embedded credentials")
            try:
                if ":" in hostname:
                    ipaddress.ip_address(hostname)
                elif any(not label for label in hostname.rstrip(".").split(".")):
                    raise ValueError("empty hostname label")
                else:
                    ascii_hostname = hostname.encode("idna").decode("ascii")
                    if any(
                        not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                        for label in ascii_hostname.rstrip(".").split(".")
                    ):
                        raise ValueError("invalid hostname label")
            except (UnicodeError, ValueError) as exc:
                raise ValueError("hosts must contain a valid hostname or IP address") from exc
            effective_port = port or (443 if parsed.scheme.lower() == "https" else 80)
            key = (parsed.scheme.lower(), hostname.lower(), effective_port, parsed.path.rstrip("/"))
            if key in normalized:
                raise ValueError("hosts must not contain duplicates")
            normalized.add(key)
        return hosts

    @model_validator(mode="after")
    def _auth_and_indices(self) -> ElasticsearchAdapterSettings:
        if (self.username_env is None) != (self.password_env is None):
            raise ValueError("username_env and password_env must be configured together")
        if self.api_key_env and self.username_env:
            raise ValueError("configure either api_key_env or username_env/password_env")
        if self.api_key_env or self.username_env:
            from urllib.parse import urlparse

            for host in self.hosts:
                parsed = urlparse(host)
                if parsed.scheme.lower() == "http" and parsed.hostname not in {
                    "localhost",
                    "127.0.0.1",
                    "::1",
                }:
                    raise ValueError("credentials cannot be sent to a remote HTTP host; use HTTPS")
        reserved = {"query", "size"}
        for index in self.indices:
            if reserved.intersection(index.filter_fields):
                raise ValueError(
                    "filter_fields must not use reserved tool argument names: query, size"
                )
        names = [item.name for item in self.indices]
        if len(names) != len(set(names)):
            raise ValueError("indices must not contain duplicate names")
        return self

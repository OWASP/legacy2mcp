"""Configuration for the strictly read-only Roku ECP adapter."""

from __future__ import annotations

import ipaddress
import re

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

_DNS_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class RokuAdapterSettings(BaseModel):
    """One Roku device address and bounded HTTP client settings."""

    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    host: str
    port: int = Field(default=8060, ge=1, le=65535)
    timeout_seconds: PositiveFiniteFloat = 5.0
    max_response_bytes: int = Field(default=65536, ge=1, le=1_048_576)

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        host = value.strip()
        if not host:
            raise ValueError("host must not be empty")
        if any(char in host for char in "/?#@") or "://" in host:
            raise ValueError("host must be an IP address or hostname, not a URL")
        # Bracketed IPv6 is URL notation, not a host value in this setting.
        if host.startswith("[") or host.endswith("]"):
            raise ValueError("host must not include IPv6 URL brackets")
        try:
            return str(ipaddress.ip_address(host))
        except ValueError:
            pass
        if len(host) > 253 or host.endswith("."):
            raise ValueError("host must be a valid IPv4, IPv6 or DNS hostname")
        labels = host.split(".")
        if not labels or any(not _DNS_LABEL.fullmatch(label) for label in labels):
            raise ValueError("host must be a valid IPv4, IPv6 or DNS hostname")
        return host.lower()

"""Config model for the `jms` adapter (`type: jms` in config.yaml).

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
    queue_tool_suffix,
)


class JmsFieldSettings(BaseModel):
    """One field of a JMS destination's JSON message body."""

    name: str = Field(min_length=1)
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


class JmsDestinationSettings(BaseModel):
    """One allowlisted JMS destination. The LLM never names a destination:
    each entry becomes a fixed `browse_<name>` or `send_<name>` tool."""

    name: str = Field(min_length=1)
    kind: Literal["queue", "topic"] = "queue"
    direction: Literal["read", "write", "both"] = "both"
    description: str = ""
    # Upper bound for one browse call; the tool's max_messages can only lower it.
    max_messages: int = Field(default=10, ge=1, le=1000)
    # Browsing a queue hands back unacknowledged messages, which a broker can
    # mark redelivered. False drops the browse tool for this destination.
    browse: bool = True
    fields: list[JmsFieldSettings] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if value.startswith("/") or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value
        ):
            raise ValueError(
                "name must not start with '/' or contain whitespace or control characters"
            )
        return value

    @model_validator(mode="after")
    def _topics_are_send_only(self) -> JmsDestinationSettings:
        if self.kind == "topic" and self.direction in ("read", "both"):
            raise ValueError(
                "topic destinations support only direction: write; "
                "browsing a topic is not offered"
            )
        return self


class JmsAdapterSettings(BaseModel):
    # Names the environment variable holding the STOMP URL
    # (stomp(s)://user:pass@host:port) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # Sending is a write: no send tool exists unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0)
    # Largest body a send may publish; a longer browsed body is cut short.
    max_body_bytes: int = Field(default=65536, ge=1)
    destinations: list[JmsDestinationSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> JmsAdapterSettings:
        seen: dict[str, str] = {}
        for destination in self.destinations:
            suffix = queue_tool_suffix(destination.name)
            if suffix in seen:
                raise ValueError(
                    f"destinations: '{seen[suffix]}' and '{destination.name}' would get "
                    f"the same tool name ('{suffix}')."
                )
            seen[suffix] = destination.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the JMS URL)."
            )
        return value

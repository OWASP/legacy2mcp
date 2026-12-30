"""Config model for the `mqtt` adapter (`type: mqtt` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    queue_tool_suffix,
)


class MqttFieldSettings(BaseModel):
    """One field of the JSON payload a `publish_<topic>` tool sends."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


def _mqtt_topic_problem(topic: str) -> str | None:
    """Why `topic` isn't a well-formed MQTT topic filter, or None. `+` must
    fill a whole level and `#` must be the whole last level."""
    if "\x00" in topic:
        return "must not contain a NUL character"
    levels = topic.split("/")
    for i, level in enumerate(levels):
        if "#" in level and (level != "#" or i != len(levels) - 1):
            return "'#' must be a whole level and the last one"
        if "+" in level and level != "+":
            return "'+' must be a whole level"
    return None


class MqttTopicSettings(BaseModel):
    """One allowlisted MQTT topic. The LLM never names a topic: each entry
    becomes fixed `latest_<name>` / `publish_<name>` tools bound to it."""

    model_config = {"extra": "forbid"}

    # The tool-name suffix (`boiler-temp` -> `latest_boiler_temp`).
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    topic: str = Field(min_length=1)
    # read -> latest tool, write -> publish tool, both -> both. Read by
    # default, so no topic can be published to unless it says so.
    direction: Literal["read", "write", "both"] = "read"
    # A topic with `+` or `#` subscribes to many topics at once, so it must
    # be marked here; it can only be read, never published to.
    wildcard: bool = False
    description: str = ""
    # QoS 2 isn't offered: its extra handshake buys nothing for one bounded read.
    qos: Literal[0, 1] = 0
    # Most messages one latest call returns; it stops as soon as it has this many.
    max_messages: int = Field(default=1, ge=1, le=100)
    # Publish only: ask the broker to keep the message as the topic's retained value.
    retain: bool = False
    fields: list[MqttFieldSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_topic(self) -> MqttTopicSettings:
        problem = _mqtt_topic_problem(self.topic)
        if problem:
            raise ValueError(f"topic '{self.topic}': {problem}")
        has_wildcard = "+" in self.topic or "#" in self.topic
        if has_wildcard and not self.wildcard:
            raise ValueError(
                f"topic '{self.topic}' has a wildcard; set wildcard: true to subscribe to it on purpose."
            )
        if self.wildcard and not has_wildcard:
            raise ValueError(f"topic '{self.topic}' has no '+' or '#' but wildcard is true.")
        if has_wildcard and self.direction != "read":
            raise ValueError(f"topic '{self.topic}': a wildcard topic can only be read, not published to.")
        return self


class MqttAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # Names the environment variable holding the broker URL
    # (mqtt(s)://user:pass@host:port) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # mqtts:// only. Each names an environment variable holding a file path:
    # a CA bundle to trust instead of the system's, and a client certificate
    # and key for mutual TLS.
    tls_ca_file_env: str | None = None
    tls_client_cert_env: str | None = None
    tls_client_key_env: str | None = None
    # Publishing is a write: no publish tool exists unless this is true.
    allow_write_operations: bool = False
    # Connecting, and waiting for the broker to confirm a subscribe or a QoS 1 publish.
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0)
    # How long a latest call waits for messages after subscribing. A retained
    # message arrives at once; without one, only what's published meanwhile is seen.
    wait_seconds: float = Field(default=2.0, gt=0, le=60)
    # Largest payload a publish sends; a longer received payload is cut short.
    max_payload_bytes: int = Field(default=65536, ge=1)
    topics: list[MqttTopicSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> MqttAdapterSettings:
        if (self.tls_client_cert_env is None) != (self.tls_client_key_env is None):
            raise ValueError("tls_client_cert_env and tls_client_key_env must be set together.")
        seen: dict[str, str] = {}
        for topic in self.topics:
            suffix = queue_tool_suffix(topic.name)
            if suffix in seen:
                raise ValueError(
                    f"topics: '{seen[suffix]}' and '{topic.name}' would get the same tool name ('{suffix}')."
                )
            seen[suffix] = topic.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the MQTT broker URL)."
            )
        return value

    def resolve_file(self, env_name: str | None) -> str | None:
        """The path held by `env_name`, or None when it isn't configured."""
        if env_name is None:
            return None
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"Environment variable '{env_name}' is not set (required for MQTT TLS).")
        return value

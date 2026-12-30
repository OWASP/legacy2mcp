"""Config model for the `redis` adapter (`type: redis` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)

_REDIS_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


# Generated tools add these arguments themselves, so a placeholder with one of
# these names would be overwritten by the schema and the tool could never build
# its key.
_REDIS_RESERVED_PLACEHOLDERS = frozenset({"limit", "value", "ttl_seconds"})


class RedisKeySettings(BaseModel):
    """One allowlisted Redis key. The LLM never names a key: each entry becomes
    fixed `get_<name>` / `ttl_<name>` tools bound to this pattern, and the
    pattern's `{placeholders}` are the only arguments those tools accept, so a
    call can only reach keys the pattern describes."""

    name: str = Field(min_length=1)
    # e.g. "user:{id}:profile" -- placeholders become string arguments.
    key_pattern: str = Field(min_length=1)
    type: Literal["string", "hash", "list", "set"] = "string"
    description: str = ""
    # Upper bound for one list, set or hash read; the adapter's own max_items can only lower it.
    max_items: int = Field(default=100, ge=1, le=1000)
    # Deleting or overwriting this key is a write, so it needs this flag *and*
    # the adapter's allow_write_operations: true.
    writes: bool = False

    @property
    def placeholders(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(_REDIS_PLACEHOLDER_RE.findall(self.key_pattern)))

    @model_validator(mode="after")
    def _pattern_is_a_literal_template(self) -> "RedisKeySettings":
        # KEYS/SCAN are banned in this adapter, so a wildcard would silently
        # become part of a literal key name and never match anything.
        if "*" in self.key_pattern or "?" in self.key_pattern:
            raise ValueError(
                f"key_pattern: wildcards are not allowed ('{self.key_pattern}'); "
                "declare placeholders like {id} instead."
            )
        leftover = _REDIS_PLACEHOLDER_RE.sub("", self.key_pattern)
        if "{" in leftover or "}" in leftover:
            raise ValueError(
                f"key_pattern: '{self.key_pattern}' has a malformed placeholder; "
                "placeholders look like {name} with letters, digits and underscores."
            )
        if not self.placeholders and self.key_pattern.endswith(":"):
            raise ValueError(f"key_pattern: '{self.key_pattern}' ends with ':'.")
        reserved = sorted(set(self.placeholders) & _REDIS_RESERVED_PLACEHOLDERS)
        if reserved:
            raise ValueError(
                f"key_pattern: placeholder(s) {', '.join(reserved)} collide with "
                "generated tool arguments; rename them."
            )
        return self


class RedisAdapterSettings(BaseModel):
    # Names the environment variable holding the Redis URL
    # (redis://user:pass@host:port/db) -- never the URL itself.
    url_env: str
    # SET/DEL are writes: no write tool exists unless this is true, and each
    # key also needs writes: true.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0)
    # Largest list, set or hash read, whatever a key's own max_items says.
    max_items: int = Field(default=100, ge=1, le=1000)
    # Longest string, hash value, list element or set member returned; anything
    # longer is cut at this many UTF-8 bytes and flagged.
    max_value_bytes: int = Field(default=65536, ge=1)
    keys: list[RedisKeySettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> "RedisAdapterSettings":
        seen: dict[str, str] = {}
        for key in self.keys:
            suffix = redis_tool_suffix(key.name)
            if suffix in seen:
                raise ValueError(
                    f"keys: '{seen[suffix]}' and '{key.name}' would get the same tool name "
                    f"('{suffix}')."
                )
            seen[suffix] = key.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the Redis URL)."
            )
        return value


def redis_tool_suffix(key_name: str) -> str:
    """`user-profile` -> `user_profile`: the part of a tool name a key adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", key_name)

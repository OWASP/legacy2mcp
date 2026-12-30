"""Config model for the `sap_rfc` adapter (`type: sap_rfc` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)


class SapConnectionSettings(BaseModel):
    """Environment-variable names for one direct SAP application-server login."""

    model_config = {"extra": "forbid"}

    user_env: str = Field(min_length=1)
    password_env: str = Field(min_length=1)
    client_env: str = Field(min_length=1)
    ashost_env: str = Field(min_length=1)
    sysnr_env: str = Field(min_length=1)
    lang: str = Field(default="EN", min_length=1, max_length=2)

    def resolve(self) -> dict[str, str]:
        env_fields = {
            "user": self.user_env,
            "passwd": self.password_env,
            "client": self.client_env,
            "ashost": self.ashost_env,
            "sysnr": self.sysnr_env,
        }
        resolved: dict[str, str] = {}
        for connection_key, env_name in env_fields.items():
            value = os.environ.get(env_name)
            if not value:
                raise ValueError(
                    f"Environment variable '{env_name}' is not set "
                    f"(required for SAP connection field '{connection_key}')."
                )
            resolved[connection_key] = value
        resolved["lang"] = self.lang.upper()
        return resolved


def sap_tool_suffix(function_name: str) -> str:
    """Map an SAP function name, including namespace slashes, to an MCP-safe suffix."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", function_name)


# Defense in depth for functions that remain dangerous regardless of a
# configured `write` label. The explicit allowlist is still the primary control.
_SAP_BLOCKED_FUNCTIONS = frozenset(
    {
        "/BODS/RFC_READ_TABLE",
        "BAPI_TRANSACTION_COMMIT",
        "BAPI_TRANSACTION_ROLLBACK",
        "BBP_RFC_READ_TABLE",
        "RFC_ABAP_INSTALL_AND_RUN",
        "RFC_GET_TABLE_ENTRIES",
        "RFC_READ_TABLE",
        "SXPG_CALL_SYSTEM",
        "SXPG_COMMAND_EXECUTE",
        "TABLE_ENTRIES_GET_VIA_RFC",
    }
)


class SapFunctionSettings(BaseModel):
    """One explicitly allowlisted RFC-enabled function module or BAPI."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=30)
    description: str = ""
    # Required rather than inferred from the name. The first SAP adapter PR
    # accepts write entries but deliberately exposes none of them.
    write: bool

    @field_validator("name")
    @classmethod
    def _canonical_name(cls, name: str) -> str:
        canonical = name.strip().upper()
        if not canonical:
            raise ValueError("SAP function name must not be empty.")
        return canonical


class SapAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    connection: SapConnectionSettings
    functions: list[SapFunctionSettings] = Field(default_factory=list)
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0)

    @model_validator(mode="after")
    def _safe_distinct_functions(self) -> SapAdapterSettings:
        seen: dict[str, str] = {}
        for function in self.functions:
            if function.name in _SAP_BLOCKED_FUNCTIONS:
                raise ValueError(f"functions: '{function.name}' cannot be exposed as an MCP tool.")
            suffix = sap_tool_suffix(function.name)
            if suffix in seen:
                raise ValueError(
                    f"functions: '{seen[suffix]}' and '{function.name}' would get the same "
                    f"tool name ('{suffix}')."
                )
            seen[suffix] = function.name
        return self

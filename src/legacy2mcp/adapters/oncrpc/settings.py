"""Config model for the `oncrpc` adapter (`type: oncrpc` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.adapters.grpc.settings import (
    _valid_grpc_host,
)
from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)


class OncRpcProcedureSettings(BaseModel):
    """One explicitly allowlisted procedure.

    A procedure is a read when its name starts with a read verb as a whole
    word (`GET_BALANCE`, `getBalance`); anything else is a write.
    `read_only: true` is an operator's assertion that an oddly named procedure
    is a read, and so bypasses the write gate; `write: true` forces a
    read-named procedure to be a write."""

    model_config = {"extra": "forbid"}

    # As spelled in the .x definition.
    name: str = Field(min_length=1)
    read_only: bool = False
    write: bool = False

    @model_validator(mode="after")
    def _one_override(self) -> OncRpcProcedureSettings:
        if self.read_only and self.write:
            raise ValueError(f"{self.name}: read_only and write can't both be true.")
        return self


class OncRpcAdapterSettings(BaseModel):
    """`type: oncrpc`: ONC RPC (Sun RPC) over TCP, with AUTH_NONE."""

    model_config = {"extra": "forbid"}

    # A DNS name, IPv4 address, or IPv6 address with or without brackets.
    host: str
    # None asks the host's portmapper (port 111) before each call.
    port: int | None = Field(default=None, ge=1, le=65535)
    # The .x file. load_config resolves a relative path against the config
    # file's folder.
    definition: str = Field(min_length=1)
    # The names of the `program` and `version` blocks in the definition.
    program: str = Field(min_length=1)
    version: str = Field(min_length=1)
    allow_write_operations: bool = False
    # The bounds also refuse inf and NaN.
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0, le=300)
    max_response_bytes: int = Field(default=1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    procedures: list[OncRpcProcedureSettings] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        bare = value[1:-1] if value.startswith("[") and value.endswith("]") else value
        # Brackets are only for IPv6, so anything else is checked as written.
        if not _valid_grpc_host(f"[{bare}]" if ":" in bare else value):
            raise ValueError(
                f"host {value!r} must be a host name or IP address, without a port or URL scheme"
            )
        return bare  # sockets take an IPv6 address without brackets

    @field_validator("definition")
    @classmethod
    def _definition_has_no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("definition must not contain a NUL character")
        return value

    @model_validator(mode="after")
    def _distinct_procedures(self) -> OncRpcAdapterSettings:
        names = [p.name for p in self.procedures]
        for name in names:
            if names.count(name) > 1:
                raise ValueError(f"procedures: '{name}' is listed twice.")
        return self

"""Config model for the `grpc` adapter (`type: grpc` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import ipaddress
import os
import re
import ssl
from pathlib import Path

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    _resolve_file_from_env,
)

# Matched with fullmatch, so a trailing newline can't slip past `$`.
_GRPC_SERVICE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


_GRPC_METHOD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


_GRPC_TARGET = re.compile(r"(?P<host>\[[^\]]*\]|[^:\[\]]+):(?P<port>[0-9]{1,5})")


_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


_GRPC_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def _valid_grpc_host(host: str) -> bool:
    """A bracketed IPv6 address, an IPv4 address, or a DNS name."""
    if host.startswith("["):
        address = host[1:-1]
        if "%" in address:  # IPv6Address accepts zone IDs (`%eth0`); a target doesn't
            return False
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            return False
        return True
    labels = host.split(".")
    if labels[-1].isdigit():  # all-numeric last label: only a real IPv4 address
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return len(host) <= 253 and all(_DNS_LABEL.fullmatch(label) for label in labels)


class GrpcOperationSettings(BaseModel):
    """One explicitly allowlisted unary RPC.

    A method is a read when its name starts with a read verb (`Get`, `List`,
    ...); anything else is a write. `read_only: true` is an operator's
    assertion that an oddly named method is a read, and so bypasses the
    write gate; `write: true` forces a read-named method to be a write."""

    model_config = {"extra": "forbid"}

    # Fully qualified protobuf service name, e.g. `banking.AccountService`.
    service: str
    method: str
    read_only: bool = False
    write: bool = False

    @field_validator("service")
    @classmethod
    def _valid_service(cls, value: str) -> str:
        if not _GRPC_SERVICE_NAME.fullmatch(value):
            raise ValueError(
                f"service {value!r} must be a dot-separated protobuf name such as "
                f"'banking.AccountService'"
            )
        return value

    @field_validator("method")
    @classmethod
    def _valid_method(cls, value: str) -> str:
        if not _GRPC_METHOD_NAME.fullmatch(value):
            raise ValueError(f"method {value!r} must be a protobuf identifier such as 'GetAccount'")
        return value

    @model_validator(mode="after")
    def _one_override(self) -> GrpcOperationSettings:
        if self.read_only and self.write:
            raise ValueError(
                f"{self.service}/{self.method}: read_only and write can't both be true."
            )
        return self


class GrpcAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # host:port, no URL scheme.
    target: str
    # A FileDescriptorSet built with `protoc --descriptor_set_out --include_imports`.
    # load_config resolves a relative path against the config file's folder;
    # a settings object built directly resolves it against the working directory.
    # When absent, the message types come from the server's reflection service.
    descriptor_set: str | None = Field(default=None, min_length=1)
    # Plaintext needs this explicit opt-in; TLS is the default.
    insecure: bool = False
    # Names an environment variable holding a bearer token, sent on every call.
    token_env: str | None = Field(default=None, min_length=1)
    # Names an environment variable holding the path of a PEM CA bundle, used
    # instead of the default roots.
    ca_bundle_env: str | None = Field(default=None, min_length=1)
    # The bounds also refuse inf and NaN.
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0, le=300)
    max_response_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=_GRPC_MAX_RESPONSE_BYTES)
    allow_write_operations: bool = False
    operations: list[GrpcOperationSettings] = Field(default_factory=list)

    @field_validator("target")
    @classmethod
    def _valid_target(cls, value: str) -> str:
        match = _GRPC_TARGET.fullmatch(value)
        if (
            not match
            or not 1 <= int(match["port"]) <= 65535
            or not _valid_grpc_host(match["host"])
        ):
            raise ValueError(
                f"target {value!r} must be host:port with no URL scheme, e.g. "
                f"'banking.example.com:443'"
            )
        return value

    @field_validator("descriptor_set")
    @classmethod
    def _descriptor_set_has_no_nul(cls, value: str | None) -> str | None:
        # No filesystem accepts one, and pathlib raises ValueError, not OSError.
        if value is not None and "\x00" in value:
            raise ValueError("descriptor_set must not contain a NUL character")
        return value

    @model_validator(mode="after")
    def _no_token_over_plaintext(self) -> GrpcAdapterSettings:
        if self.token_env and self.insecure:
            raise ValueError("token_env can't be used with insecure: true; a token needs TLS.")
        return self

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> GrpcAdapterSettings:
        # Tools are named `<adapter_id>_<method>`, so the service isn't part of it.
        seen: dict[str, str] = {}
        for op in self.operations:
            label = f"{op.service}/{op.method}"
            if op.method in seen:
                raise ValueError(
                    f"operations: '{seen[op.method]}' and '{label}' would get the same "
                    f"tool name ('{op.method}')."
                )
            seen[op.method] = label
        return self

    def resolve_token(self) -> str | None:
        """The bearer token from token_env; None when no token_env is set."""
        if not self.token_env:
            return None
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise ValueError(
                f"Environment variable '{self.token_env}' is not set "
                f"(required for the gRPC bearer token)."
            )
        # gRPC refuses such a header value on each call, as a misleading UNAVAILABLE.
        if not (token.isascii() and token.isprintable()):
            raise ValueError(
                f"Environment variable '{self.token_env}' has a character that can't be "
                f"sent in a gRPC bearer token."
            )
        return token

    def resolve_ca_bundle(self) -> bytes | None:
        """The PEM bytes ca_bundle_env points at; None when it isn't set."""
        if not self.ca_bundle_env:
            return None
        label = f"File named by environment variable '{self.ca_bundle_env}'"
        try:
            # The lookup is in here too: is_file() can raise an OSError with the path.
            path = _resolve_file_from_env(self.ca_bundle_env, "the gRPC server CA bundle")
            data = Path(path).read_bytes()
        except OSError:
            raise ValueError(f"{label} could not be read.") from None
        try:
            # gRPC accepts any bytes here and only fails each handshake later.
            # It also fails on a NUL anywhere, which ssl accepts in a comment.
            if b"\x00" in data:
                raise ValueError("NUL byte")
            # cadata must be ASCII, but a comment in a bundle need not be.
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(
                cadata=data.decode("ascii", "backslashreplace")
            )
        except (ssl.SSLError, ValueError):  # ValueError: a NUL or an empty file
            raise ValueError(f"{label} is not a PEM CA bundle.") from None
        return data

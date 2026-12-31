"""Config model for the `ims` adapter (`type: ims` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.adapters.grpc.settings import _valid_grpc_host
from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    _resolve_file_from_env,
)

_IMS_NAME = re.compile(r"[A-Za-z0-9_-]+")
_IMS_ID = re.compile(r"[A-Za-z0-9@#$*_-]{1,8}")
_IMS_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ImsFieldSettings(BaseModel):
    """One fixed-width copybook field in an IMS transaction request or reply."""

    model_config = {"extra": "forbid"}

    name: str
    type: Literal["string", "integer"] = "string"
    length: int = Field(ge=1, le=4096)
    required: bool = True
    description: str = ""

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _IMS_FIELD_NAME.fullmatch(value) or value.startswith("__"):
            raise ValueError(
                f"field name '{value}' must be a valid identifier and not start with '__'"
            )
        return value


class ImsTransactionSettings(BaseModel):
    """One allowlisted IMS Connect transaction exposed as an MCP tool."""

    model_config = {"extra": "forbid"}

    name: str
    code: str
    description: str = ""
    # Every transaction is treated as a write unless explicitly marked read_only: true.
    read_only: bool = False
    commit_mode: Literal["CM0", "CM1"] = "CM1"
    fields: list[ImsFieldSettings] = Field(default_factory=list)
    response_fields: list[ImsFieldSettings] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _IMS_NAME.fullmatch(value):
            raise ValueError(f"transaction name '{value}' may only use letters, digits, '_' and '-'")
        return value

    @field_validator("code")
    @classmethod
    def _valid_code(cls, value: str) -> str:
        if not _IMS_ID.fullmatch(value):
            raise ValueError("transaction code must be 1 to 8 IMS characters")
        return value

    @model_validator(mode="after")
    def _check_fields(self) -> ImsTransactionSettings:
        for label, group in (("fields", self.fields), ("response_fields", self.response_fields)):
            seen: set[str] = set()
            for field in group:
                if field.name in seen:
                    raise ValueError(f"{self.name}: duplicate field '{field.name}' in {label}")
                seen.add(field.name)
        total_input = sum(f.length for f in self.fields)
        # LLZZ header (4) + 8-byte TRANCOD + payload must fit in LL (32767).
        if total_input > 32755:
            raise ValueError(f"{self.name}: total input field length exceeds 32755 bytes")
        return self


class ImsAdapterSettings(BaseModel):
    """`type: ims`: IBM IMS transactions via IMS Connect TCP/IP (HWSSMPL0/1)."""

    model_config = {"extra": "forbid"}

    host: str
    port: int = Field(ge=1, le=65535)
    datastore: str
    client_id: str = "LEG2MCP"
    exit_id: str = "*SAMPL1*"
    lterm: str = ""
    codepage: str = "cp037"
    tls: bool = False
    tls_ca_file_env: str | None = None
    tls_client_cert_env: str | None = None
    tls_client_key_env: str | None = None
    racf_userid_env: str | None = None
    racf_group_env: str | None = None
    racf_password_env: str | None = None
    allow_plaintext_racf_password: bool = False
    allow_write_operations: bool = False
    redact_audit_arguments: bool = True
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0, le=300)
    max_response_bytes: int = Field(default=1_048_576, ge=1024, le=64 * 1024 * 1024)
    max_segments: int = Field(default=100, ge=1, le=10_000)
    transactions: list[ImsTransactionSettings] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        bare = value[1:-1] if value.startswith("[") and value.endswith("]") else value
        if not _valid_grpc_host(f"[{bare}]" if ":" in bare else value):
            raise ValueError(
                f"host {value!r} must be a host name or IP address, without a port or URL scheme"
            )
        return bare

    @field_validator("datastore", "client_id", "exit_id")
    @classmethod
    def _valid_ims_id(cls, value: str) -> str:
        if not _IMS_ID.fullmatch(value):
            raise ValueError("must be 1 to 8 IMS identifier characters")
        return value

    @field_validator("lterm")
    @classmethod
    def _valid_lterm(cls, value: str) -> str:
        if value != "" and not _IMS_ID.fullmatch(value):
            raise ValueError("lterm must be empty or 1 to 8 IMS identifier characters")
        return value

    @field_validator("codepage")
    @classmethod
    def _valid_codepage(cls, value: str) -> str:
        from legacy2mcp.adapters.ims.wire import validate_codepage

        return validate_codepage(value)

    @field_validator("racf_userid_env", "racf_group_env", "racf_password_env")
    @classmethod
    def _non_empty_env_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("environment variable name must not be empty")
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def _tls_files_need_tls(self) -> ImsAdapterSettings:
        files = (self.tls_ca_file_env, self.tls_client_cert_env, self.tls_client_key_env)
        if not self.tls and any(name is not None for name in files):
            raise ValueError(
                "tls_ca_file_env, tls_client_cert_env and tls_client_key_env need tls: true."
            )
        if (self.tls_client_cert_env is None) != (self.tls_client_key_env is None):
            raise ValueError("tls_client_cert_env and tls_client_key_env must be set together.")
        if self.racf_password_env is not None and self.racf_userid_env is None:
            raise ValueError("racf_password_env requires racf_userid_env.")
        if (
            self.racf_password_env is not None
            and not self.tls
            and not self.allow_plaintext_racf_password
        ):
            raise ValueError(
                "racf_password_env requires tls: true unless allow_plaintext_racf_password: true is set."
            )
        return self

    @model_validator(mode="after")
    def _check_transactions_and_encoding(self) -> ImsAdapterSettings:
        from legacy2mcp.adapters.ims.wire import encode_fixed_text

        seen: set[str] = set()
        for label, value in (
            ("datastore", self.datastore),
            ("client_id", self.client_id),
            ("exit_id", self.exit_id),
            ("lterm", self.lterm),
        ):
            encode_fixed_text(value, 8, self.codepage, label=label)
        for tx in self.transactions:
            if tx.name in seen:
                raise ValueError(f"transactions: '{tx.name}' is listed twice.")
            seen.add(tx.name)
            encode_fixed_text(tx.code, 8, self.codepage, label=f"transaction code '{tx.code}'")
        return self

    def resolve_tls_files(self) -> tuple[str | None, str | None, str | None]:
        def path(env_name: str | None, purpose: str) -> str | None:
            return None if env_name is None else _resolve_file_from_env(env_name, purpose)

        return (
            path(self.tls_ca_file_env, "the IMS Connect server CA bundle"),
            path(self.tls_client_cert_env, "the IMS Connect client certificate"),
            path(self.tls_client_key_env, "the IMS Connect client private key"),
        )

    def resolve_racf_credentials(self) -> tuple[str, str, str]:
        """Resolve optional RACF userid/group/password from env vars (never YAML)."""
        def read_env(env_name: str | None, label: str) -> str:
            if env_name is None:
                return ""
            val = os.environ.get(env_name)
            if val is None or not val:
                raise ValueError(
                    f"Environment variable '{env_name}' is not set (required for IMS {label})."
                )
            return val

        return (
            read_env(self.racf_userid_env, "RACF user ID"),
            read_env(self.racf_group_env, "RACF group"),
            read_env(self.racf_password_env, "RACF password"),
        )

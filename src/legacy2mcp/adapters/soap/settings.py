"""Config model for the `soap` adapter (`type: soap` in config.yaml).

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
    NoAuthConfig,
    PositiveFiniteFloat,
    SoapAuthConfig,
    _resolve_file_from_env,
    has_malformed_operation_name_characters,
)


class SoapTlsSettings(BaseModel):
    """Mutual TLS files, all referenced through environment variables."""

    model_config = {"extra": "forbid"}

    client_cert_env: str = Field(min_length=1)
    client_key_env: str = Field(min_length=1)
    ca_bundle_env: str | None = None

    def resolve(self) -> tuple[tuple[str, str], bool | str]:
        cert = _resolve_file_from_env(self.client_cert_env, "the SOAP client certificate")
        key = _resolve_file_from_env(self.client_key_env, "the SOAP client private key")
        verify: bool | str = True
        if self.ca_bundle_env:
            verify = _resolve_file_from_env(self.ca_bundle_env, "the SOAP server CA bundle")
        return (cert, key), verify


class SoapUsernameTokenSettings(BaseModel):
    model_config = {"extra": "forbid"}

    username: str = Field(min_length=1)
    password_env: str = Field(min_length=1)
    digest: bool = False

    def resolve_password(self) -> str:
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set "
                "(required for the SOAP WS-Security UsernameToken)."
            )
        return value


class SoapSignatureSettings(BaseModel):
    """WS-Security XML Signature files referenced through environment variables."""

    model_config = {"extra": "forbid"}

    key_env: str = Field(min_length=1)
    cert_env: str = Field(min_length=1)
    key_password_env: str | None = None
    verify_response_signature: bool = True
    response_cert_env: str | None = None
    timestamp_ttl_seconds: int = Field(default=300, gt=0)
    require_response_timestamp: bool = False
    response_timestamp_clock_skew_seconds: int = Field(default=60, ge=0)

    @model_validator(mode="after")
    def require_response_certificate(self) -> SoapSignatureSettings:
        if self.verify_response_signature and not self.response_cert_env:
            raise ValueError(
                "SOAP WS-Security response signature verification requires 'response_cert_env'."
            )
        if self.require_response_timestamp and not self.verify_response_signature:
            raise ValueError(
                "SOAP WS-Security cannot require a response Timestamp when "
                "response signature verification is disabled."
            )
        return self

    def resolve(self) -> tuple[str, str, str | None, str | None]:
        key = _resolve_file_from_env(self.key_env, "the SOAP WS-Security signing key")
        cert = _resolve_file_from_env(self.cert_env, "the SOAP WS-Security signing certificate")
        password: str | None = None
        if self.key_password_env:
            password = os.environ.get(self.key_password_env)
            if password is None:
                raise ValueError(
                    f"Environment variable '{self.key_password_env}' is not set "
                    "(required for the SOAP WS-Security signing key password)."
                )
        response_cert: str | None = None
        if self.response_cert_env:
            response_cert = _resolve_file_from_env(
                self.response_cert_env,
                "the SOAP WS-Security service response certificate",
            )
        return key, cert, password, response_cert


class SoapWsseSettings(BaseModel):
    model_config = {"extra": "forbid"}

    username_token: SoapUsernameTokenSettings | None = None
    signature: SoapSignatureSettings | None = None


class SoapAdapterSettings(BaseModel):
    wsdl_url: str
    # Optional endpoint override for SOAP calls. Useful when the WSDL was
    # generated against another host, such as a shared login server.
    service_address: str | None = None
    auth: SoapAuthConfig = Field(default_factory=NoAuthConfig)
    tls: SoapTlsSettings | None = None
    wsse: SoapWsseSettings = Field(default_factory=SoapWsseSettings)
    # Which operations are candidates for exposure at all (#241):
    # "heuristic" (the default, and the behaviour before this setting
    # existed) considers every operation in the WSDL, narrowed by
    # include_operations when that list is non-empty; "allowlist"
    # considers only the exact, case-sensitive names in
    # include_operations. Either way the allowlist only narrows:
    # exclude_operations is a veto, and a write-looking operation still
    # needs allow_write_operations below.
    operation_policy: Literal["heuristic", "allowlist"] = "heuristic"
    include_operations: list[str] | None = None
    exclude_operations: list[str] = Field(default_factory=list)
    # Safety default: SOAP operations that look like writes (Create/Update/
    # Delete/Cancel/...) require this flag before they're exposed at all.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = 15.0

    @model_validator(mode="after")
    def _allowlist_needs_include_operations(self) -> SoapAdapterSettings:
        if self.operation_policy == "allowlist" and not self.include_operations:
            raise ValueError(
                "operation_policy: allowlist requires a non-empty include_operations "
                "list naming exactly the operations to expose; add the operation "
                "names, or use operation_policy: heuristic."
            )
        return self

    @field_validator("include_operations", "exclude_operations")
    @classmethod
    def _operation_names_are_well_formed(
        cls, value: list[str] | None
    ) -> list[str] | None:
        # Fail closed at load: a blank name matches nothing (an
        # allowlist of blanks would silently expose zero tools), and a
        # name with control/format characters is malformed -- it must
        # never be listed, let alone matched against the WSDL. The
        # offending name is not echoed: it may carry terminal escapes.
        for name in value or []:
            if not name.strip() or has_malformed_operation_name_characters(name):
                raise ValueError(
                    "include_operations/exclude_operations entries must be "
                    "non-blank operation names without control or format "
                    "characters."
                )
        return value

    @field_validator("service_address")
    @classmethod
    def validate_service_address(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ch.isspace() for ch in value)):
            raise ValueError("service_address must be a non-empty URL without whitespace")
        return value

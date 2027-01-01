"""Validated allowlist and transport settings for IBM i XMLSERVICE."""

from __future__ import annotations

import ipaddress
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

_IDENT = re.compile(r"^[A-Z][A-Z0-9_$#@]{0,9}$")
_TOOL = re.compile(r"^[a-z0-9_]+$")
_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TYPE = re.compile(r"^(char|varchar)\(([1-9][0-9]{0,3})\)$|^(packed|zoned)\(([1-9][0-9]?),((?:0|[1-9][0-9]?))\)$|^(int)$")


class IbmiParameterSettings(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    name: str
    type: str
    direction: Literal["in", "out", "both"] = "in"
    required: bool = True
    description: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.isascii() or not _IDENT.fullmatch(value.upper()):
            raise ValueError("parameter name must be a valid IBM i identifier (1-10 characters)")
        return value.upper()

    @field_validator("type")
    @classmethod
    def _type(cls, value: str) -> str:
        match = _TYPE.fullmatch(value)
        if not match:
            raise ValueError("type must be char(n), varchar(n), packed(p,s), zoned(p,s), or int")
        if match.group(3):
            precision, scale = int(match.group(4)), int(match.group(5))
            if not 1 <= precision <= 63 or scale > precision:
                raise ValueError("packed/zoned precision must be 1..63 and scale must be 0..precision")
        return value

    @property
    def kind(self) -> str:
        match = _TYPE.fullmatch(self.type)
        assert match
        return next((g for g in (match.group(1), match.group(3), match.group(6)) if g), "")


class IbmiOperationSettings(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    name: str
    description: str = ""
    library: str
    program: str | None = None
    service_program: str | None = None
    procedure: str | None = None
    read_only: bool = False
    parameters: list[IbmiParameterSettings] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _tool_name(cls, value: str) -> str:
        if not _TOOL.fullmatch(value):
            raise ValueError("tool name must match ^[a-z0-9_]+$")
        return value

    @field_validator("library", "program", "service_program", "procedure")
    @classmethod
    def _identifier(cls, value: str | None) -> str | None:
        if value is not None and (not value.isascii() or not _IDENT.fullmatch(value.upper())):
            raise ValueError("IBM i identifiers must be 1-10 letters, digits, _, $, #, or @")
        return value.upper() if value else value

    @model_validator(mode="after")
    def _shape_and_parameters(self) -> "IbmiOperationSettings":
        if (self.program is None) == (self.service_program is None):
            raise ValueError("set exactly one of program or service_program")
        if (self.service_program is None) != (self.procedure is None):
            raise ValueError("service_program and procedure must be set together")
        names = [param.name for param in self.parameters]
        if len(names) != len(set(names)):
            raise ValueError("parameter names must be unique within an operation")
        return self


class IbmiAdapterSettings(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    endpoint_url: str
    db2: str = "*LOCAL"
    username_env: str
    password_env: str
    timeout_seconds: float = Field(default=15.0, gt=0, le=300)
    max_response_bytes: int = Field(default=1_048_576, ge=1024, le=64 * 1024 * 1024)
    xmlout_bytes: int = Field(default=1_048_576, ge=1024, le=64 * 1024 * 1024)
    allow_write_operations: bool = False
    programs: list[IbmiOperationSettings] = Field(default_factory=list)
    procedures: list[IbmiOperationSettings] = Field(default_factory=list)

    @field_validator("endpoint_url")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
            raise ValueError("endpoint_url must not contain whitespace or control characters")
        if "\\" in value:
            raise ValueError("endpoint_url must not contain backslashes")
        try:
            parts = urlsplit(value)
        except ValueError as exc:
            raise ValueError("endpoint_url is malformed") from exc
        if (
            parts.scheme not in {"https", "http"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "@" in parts.netloc
        ):
            raise ValueError("endpoint_url must be an HTTP(S) URL without user-info")
        if "?" in value or "#" in value:
            raise ValueError("endpoint_url must not contain a query or fragment")
        try:
            if parts.port is not None and not 1 <= parts.port <= 65535:
                raise ValueError("endpoint_url port must be between 1 and 65535")
        except ValueError as exc:
            raise ValueError("endpoint_url has an invalid port") from exc
        hostname = parts.hostname.lower()
        if "%" in hostname:
            raise ValueError("endpoint_url hostname is malformed")
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            if ":" in hostname or "%" in hostname:
                raise ValueError("endpoint_url hostname is malformed") from None
            try:
                ascii_hostname = hostname.encode("idna").decode("ascii")
            except UnicodeError as exc:
                raise ValueError("endpoint_url hostname is malformed") from exc
            dns_name = ascii_hostname[:-1] if ascii_hostname.endswith(".") else ascii_hostname
            if (
                not dns_name
                or len(dns_name) > 253
                or any(not _DNS_LABEL.fullmatch(label) for label in dns_name.split("."))
            ):
                raise ValueError("endpoint_url hostname is malformed")
            is_ipv6 = False
        else:
            is_ipv6 = address.version == 6
        if is_ipv6 and not (parts.netloc.startswith("[") and "]" in parts.netloc):
            raise ValueError("IPv6 endpoint_url hostnames must be bracketed")
        if parts.scheme == "http":
            loopback = hostname in {"localhost", "127.0.0.1"}
            if not loopback:
                raise ValueError("plain HTTP is allowed only for localhost or 127.0.0.1 loopback endpoints")
        return value

    @field_validator("username_env", "password_env")
    @classmethod
    def _env_name(cls, value: str) -> str:
        if not _ENV.fullmatch(value):
            raise ValueError("credential environment-variable names must be valid shell identifiers")
        return value

    @field_validator("db2")
    @classmethod
    def _db2(cls, value: str) -> str:
        if value != "*LOCAL" and not _IDENT.fullmatch(value.upper()):
            raise ValueError("db2 must be *LOCAL or a valid IBM i database identifier")
        return value.upper() if value != "*LOCAL" else value

    @model_validator(mode="after")
    def _unique_tools(self) -> "IbmiAdapterSettings":
        all_operations = self.programs + self.procedures
        names = [op.name for op in all_operations]
        if len(names) != len(set(names)):
            raise ValueError("operation tool names must be unique across programs and procedures")
        if self.xmlout_bytes > self.max_response_bytes:
            raise ValueError("xmlout_bytes must not exceed max_response_bytes")
        return self

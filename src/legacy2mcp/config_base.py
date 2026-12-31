"""Config building blocks shared by `config.py` and every adapter's `settings.py`:
auth blocks, timeouts, and validators that more than one adapter uses."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
)

# A timeout passed to a socket/HTTP/database client must be usable: YAML
# can express .inf/.nan, and gt=0 alone still admits infinity.
PositiveFiniteFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]


# Unicode categories that must never appear in a SOAP operation name:
# control (Cc, incl. the YAML line breaks CR/LF/NEL), format (Cf, incl.
# bidi marks/overrides, zero-width characters and BOM), surrogates
# (Cs), and the line/paragraph separators (Zl/Zp). A WSDL is untrusted
# input and an XML attribute can smuggle e.g. a newline in as &#10;;
# no real operation name (an XML NCName) contains any of these, so a
# name carrying one is malformed and must fail closed everywhere:
# dropped from generated configs, refused in include/exclude lists,
# and never exposed as a tool. Broader than has_control_characters()
# below, which deliberately tolerates Cf in e.g. folder names.
_MALFORMED_OPERATION_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def has_malformed_operation_name_characters(text: str) -> bool:
    """True if a SOAP operation name carries a control/format character
    (see _MALFORMED_OPERATION_NAME_CATEGORIES)."""
    return any(
        unicodedata.category(char) in _MALFORMED_OPERATION_NAME_CATEGORIES
        for char in text
    )


class ConfigError(Exception):
    """Raised when a config file is missing, unreadable, not valid YAML, or
    fails schema validation -- one exception type the CLI can turn into a
    clean `error: ...` line, same idea as `ContractError` for contracts."""


class BasicAuthConfig(BaseModel):
    type: Literal["basic"] = "basic"
    username: str
    password_env: str

    def resolve_password(self) -> str:
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set (required for basic auth)."
            )
        return value


class NoAuthConfig(BaseModel):
    type: Literal["none"] = "none"


class BearerAuthConfig(BaseModel):
    type: Literal["bearer"] = "bearer"
    token_env: str

    def resolve_token(self) -> str:
        value = os.environ.get(self.token_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.token_env}' is not set (required for bearer auth)."
            )
        return value


class ApiKeyAuthConfig(BaseModel):
    """A REST API key sent verbatim in a configured HTTP header."""

    model_config = {"extra": "forbid"}

    type: Literal["api_key"] = "api_key"
    header_name: str
    key_env: str = Field(min_length=1)

    @field_validator("header_name")
    @classmethod
    def validate_header_name(cls, value: str) -> str:
        if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", value):
            raise ValueError("API key header_name must be a valid HTTP field name")
        # Do not let an API key override the configured media type, built-in
        # authentication, or headers that control HTTP routing and framing.
        if value.lower() in {
            "accept", "authorization", "proxy-authorization", "host", "content-type",
            "content-length", "transfer-encoding", "connection", "proxy-connection",
            "expect", "te", "trailer", "upgrade",
        }:
            raise ValueError("API key header_name must not be a reserved HTTP header")
        return value

    def resolve_key(self) -> str:
        value = os.environ.get(self.key_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.key_env}' is not set or empty (required for API key auth)."
            )
        if not value.isascii() or re.search(r"[\x00-\x1f\x7f]", value) or value != value.strip():
            raise ValueError(
                f"Environment variable '{self.key_env}' must contain a printable ASCII API key "
                "without surrounding whitespace."
            )
        return value


class OAuth2AuthConfig(BaseModel):
    type: Literal["oauth2"] = "oauth2"
    file: str | None = None
    token_url: str | None = None
    client_id: str | None = None
    client_secret_env: str | None = None
    scope: str | None = None

    def resolve_credentials(self) -> tuple[str, str, str, str | None]:
        if self.file:
            path = Path(self.file)
            if not path.is_file():
                raise ValueError(f"Auth file not found: '{self.file}'")
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                raise ValueError(f"Failed to read auth file '{self.file}': {exc}") from exc

            token_url = data.get("token_url") or data.get("url") or self.token_url
            client_id = data.get("client_id") or self.client_id
            client_secret = data.get("client_secret") or data.get("password")
            scope = data.get("scope") or self.scope

            if not token_url:
                raise ValueError(f"Auth file '{self.file}' is missing 'url' or 'token_url'.")
            if not client_id:
                raise ValueError(f"Auth file '{self.file}' is missing 'client_id'.")
            if not client_secret:
                raise ValueError(
                    f"Auth file '{self.file}' is missing 'password' or 'client_secret'."
                )
            return str(token_url), str(client_id), str(client_secret), scope

        if not self.token_url:
            raise ValueError("OAuth2 auth requires 'token_url' or 'file'.")
        if not self.client_id:
            raise ValueError("OAuth2 auth requires 'client_id' or 'file'.")
        if not self.client_secret_env:
            raise ValueError("OAuth2 auth requires 'client_secret_env' or 'file'.")

        secret = os.environ.get(self.client_secret_env)
        if not secret:
            raise ValueError(
                f"Environment variable '{self.client_secret_env}' is not set "
                f"(required for oauth2 auth)."
            )
        return self.token_url, self.client_id, secret, self.scope


SoapAuthConfig = BasicAuthConfig | BearerAuthConfig | OAuth2AuthConfig | NoAuthConfig


HttpAuthConfig = BasicAuthConfig | BearerAuthConfig | NoAuthConfig


RestAuthConfig = HttpAuthConfig | OAuth2AuthConfig | ApiKeyAuthConfig


AuthConfig = SoapAuthConfig


def _resolve_file_from_env(env_name: str, purpose: str) -> str:
    value = os.environ.get(env_name)
    if not value:
        raise ValueError(f"Environment variable '{env_name}' is not set (required for {purpose}).")
    if not Path(value).is_file():
        raise ValueError(
            f"File named by environment variable '{env_name}' does not exist "
            f"(required for {purpose})."
        )
    return value


def queue_tool_suffix(queue_name: str) -> str:
    """`order-events` -> `order_events`: the part of a tool name a queue adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", queue_name)


def has_control_characters(text: str) -> bool:
    """Control characters, line separators, surrogates, and the direction marks
    that make a name look like another one. Not str.isprintable(), which also
    turns down ordinary characters such as the ideographic space."""
    return any(
        unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}
        or unicodedata.bidirectional(char)
        in {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI"}
        for char in text
    )

"""Config model for the `rest` adapter (`type: rest` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
)

from legacy2mcp.config_base import (
    NoAuthConfig,
    PositiveFiniteFloat,
    RestAuthConfig,
)


class RestParamSettings(BaseModel):
    """One parameter of a REST endpoint, placed into the path, the query
    string, or a JSON request body at invoke time depending on `location`."""

    name: str
    location: Literal["path", "query", "body"] = "query"
    type: Literal["string", "integer", "number", "boolean"] = "string"
    required: bool = True
    # A closed set of values this param can take, when known (e.g. from an
    # OpenAPI spec's `enum` or a narrow set of observed values) -- enforced
    # by security/validation.py, not just descriptive. Comes from
    # `legacy2mcp discover` + `init --from-contract`; hand-written configs
    # leave it unset.
    enum: list[str] | None = None


class RestEndpointSettings(BaseModel):
    """One allowlisted REST endpoint. Unlike the SOAP/DB adapters there is no
    live schema to introspect a plain HTTP API from, so the shape here is
    whatever `legacy2mcp init` discovered from the source (or whatever you
    write by hand) -- there is nothing else to validate it against."""

    name: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    # e.g. "/orders/{id}" -- path params are matched against params[].location == "path"
    path: str
    description: str = ""
    params: list[RestParamSettings] = Field(default_factory=list)
    # Non-GET endpoints also require allow_write_operations, same posture as
    # the SOAP/DB adapters' write gating.
    write: bool = False
    # The following three are only ever populated by `legacy2mcp discover` +
    # `init --from-contract` (a Postman collection, a local OpenAPI file, a
    # HAR capture) -- how much to trust this finding, what error responses
    # are known, and whether a human should look at it before relying on it.
    # Left unset by the plain scan/OpenAPI-URL path, which has no concept of
    # "confidence" beyond its existing needs_review-per-param flagging.
    confidence: Literal["high", "medium", "low"] | None = None
    error_codes: list[str] = Field(default_factory=list)
    needs_review: bool = False

    @property
    def is_write(self) -> bool:
        # A non-GET method is a write even when `write: true` was left off.
        return self.write or self.method != "GET"


class RestAdapterSettings(BaseModel):
    base_url: str
    auth: RestAuthConfig = Field(default_factory=NoAuthConfig)
    accept: str | None = None
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = 15.0
    endpoints: list[RestEndpointSettings] = Field(default_factory=list)

    @field_validator("accept")
    @classmethod
    def validate_accept(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9_.+-]+/[A-Za-z0-9_.+-]+(?:[ \t]*;[ \t]*[A-Za-z0-9_.+-]+=[A-Za-z0-9_.+-]+)*",
            value,
        ):
            raise ValueError(
                "accept must be one media type with optional unquoted parameters and no CR/LF"
            )
        return value

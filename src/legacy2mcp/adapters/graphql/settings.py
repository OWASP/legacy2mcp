"""Config model for the `graphql` adapter (`type: graphql` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    model_validator,
)

from legacy2mcp.config_base import (
    HttpAuthConfig,
    NoAuthConfig,
    PositiveFiniteFloat,
)


class GraphQLOperationSettings(BaseModel):
    """One allowlisted GraphQL operation. The whole document lives here,
    written by whoever owns the config -- the LLM never sends query text,
    only values for the variables the document declares."""

    # A typo, or a `write:` flag someone expects to matter, is an error
    # rather than silently ignored -- read vs write comes from the document.
    model_config = {"extra": "forbid"}

    # The tool-name suffix, hence the plain-identifier rule.
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    query: str
    # Required when `query` holds more than one operation.
    operation_name: str | None = None
    description: str = ""

    # Filled by GraphQLAdapterSettings from the parsed document, so each
    # document is parsed once, at config validation.
    _parsed: Any = PrivateAttr(default=None)

    @property
    def parsed(self) -> Any:
        return self._parsed


class GraphQLAdapterSettings(BaseModel):
    # e.g. `allow_write_operation: true` (missing "s") must fail loudly.
    model_config = {"extra": "forbid"}

    url: str
    auth: HttpAuthConfig = Field(default_factory=NoAuthConfig)
    # Mutations are writes: none is exposed unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0)
    # Custom scalars a variable may use, mapped to the JSON type the server
    # accepts them as (e.g. DateTime: string). Any other non-built-in type
    # is a config error unless declared in `schema_sdl:`.
    scalars: dict[str, Literal["string", "integer", "number", "boolean"]] = Field(
        default_factory=dict
    )
    # Optional inline GraphQL SDL defining `enum` and `input` types used
    # by allowlisted operation variables.
    schema_sdl: str | None = None
    operations: list[GraphQLOperationSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _parse_operations(self) -> GraphQLAdapterSettings:
        from legacy2mcp.schema.graphql_to_jsonschema import (
            GraphQLDocumentError,
            parse_operation,
            parse_sdl_types,
        )

        names = [op.name for op in self.operations]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"operations: lists {', '.join(duplicates)} more than once.")
        scalars = dict(self.scalars)
        sdl_types = None
        if self.schema_sdl is not None:
            try:
                sdl_types = parse_sdl_types(self.schema_sdl, scalars)
            except GraphQLDocumentError as exc:
                raise ValueError(f"schema_sdl: {exc}") from exc
        for op in self.operations:
            try:
                op._parsed = parse_operation(
                    op.query, op.operation_name, scalars, sdl_types=sdl_types
                )
            except GraphQLDocumentError as exc:
                raise ValueError(f"operation '{op.name}': {exc}") from exc
        return self

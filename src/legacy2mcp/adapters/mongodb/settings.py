"""Config model for the `mongodb` adapter (`type: mongodb` in config.yaml).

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

_MONGO_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_MONGO_RANGE_TYPES = ("integer", "number", "datetime")


class MongoFieldSettings(BaseModel):
    """One allowlisted top-level document field. Every listed field is
    projected into results; `filter` decides whether the LLM can also
    filter on it (equality: `<name>`, range: `<name>_gte` / `<name>_lte`)."""

    model_config = {"extra": "forbid"}

    name: str
    type: Literal["string", "integer", "number", "boolean", "objectid", "datetime"] = "string"
    filter: Literal["none", "equality", "range"] = "none"
    description: str = ""
    # Set by `init --mongo-dsn-env` when sampled documents disagreed on this
    # field's type (or never showed a usable value). Review and clear it.
    needs_review: bool = False

    @model_validator(mode="after")
    def _check(self) -> MongoFieldSettings:
        if not _MONGO_FIELD_NAME.match(self.name):
            raise ValueError(
                f"field '{self.name}': use a plain top-level field name (letters, digits, "
                f"underscore; no '$' or '.')."
            )
        if self.filter == "range" and self.type not in _MONGO_RANGE_TYPES:
            raise ValueError(
                f"field '{self.name}': range filters need type {', '.join(_MONGO_RANGE_TYPES)}, "
                f"not '{self.type}'."
            )
        return self

    def param_names(self) -> list[str]:
        if self.filter == "equality":
            return [self.name]
        if self.filter == "range":
            return [f"{self.name}_gte", f"{self.name}_lte"]
        return []


class MongoCollectionSettings(BaseModel):
    """One allowlisted collection, exposed as a fixed `find_<collection>` tool.
    Fields not listed here are never filterable and never returned."""

    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1)
    description: str = ""
    # Upper bound for one find call; the tool's own `limit` can only lower it.
    max_rows: int = Field(default=50, ge=1, le=1000)
    fields: list[MongoFieldSettings] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> MongoCollectionSettings:
        if "$" in self.name or self.name.startswith("system."):
            raise ValueError(f"collection '{self.name}': '$' and system.* collections are not allowed.")
        names = [f.name for f in self.fields]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"collection '{self.name}': fields lists {', '.join(duplicates)} more than once.")
        params = ["limit"] + [p for f in self.fields for p in f.param_names()]
        clashes = sorted({p for p in params if params.count(p) > 1})
        if clashes:
            raise ValueError(
                f"collection '{self.name}': tool parameter(s) {', '.join(clashes)} would be "
                f"defined twice (`limit` is reserved)."
            )
        return self


def mongo_tool_suffix(collection_name: str) -> str:
    """`order.events` -> `order_events`: the part of a tool name a collection adds."""
    return re.sub(r"[^A-Za-z0-9_]", "_", collection_name)


class MongoAdapterSettings(BaseModel):
    model_config = {"extra": "forbid"}

    # Names the environment variable holding the connection string
    # (mongodb[+srv]://user:pass@host/...) -- never the URI itself.
    dsn_env: str = Field(min_length=1)
    database: str = Field(min_length=1)
    # No write tools exist yet; kept so the safety default is explicit in config.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=15.0)
    collections: list[MongoCollectionSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> MongoAdapterSettings:
        seen: dict[str, str] = {}
        for collection in self.collections:
            suffix = mongo_tool_suffix(collection.name)
            if suffix in seen:
                raise ValueError(
                    f"collections: '{seen[suffix]}' and '{collection.name}' would get the same "
                    f"tool name ('{suffix}')."
                )
            seen[suffix] = collection.name
        return self

    def resolve_dsn(self) -> str:
        value = os.environ.get(self.dsn_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.dsn_env}' is not set (required for the MongoDB "
                f"connection string)."
            )
        return value

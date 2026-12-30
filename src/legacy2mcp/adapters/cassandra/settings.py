"""Config model for the `cassandra` adapter (`type: cassandra` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)


class CassandraTableSettings(BaseModel):
    """One allowlisted Cassandra/ScyllaDB table."""

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Keyspace override; defaults to the adapter-level keyspace.
    keyspace: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Returned-column allowlist; every introspected column when unset.
    columns: list[str] | None = None
    max_rows: int = 200


class CassandraAdapterSettings(BaseModel):
    hosts: list[str] = Field(min_length=1)
    port: int = 9042
    keyspace: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    #: Username is not a secret and may live here; the password never does.
    username: str | None = None
    password_env: str | None = None
    allow_write_operations: bool = False
    tables: list[CassandraTableSettings] = Field(default_factory=list)
    timeout_seconds: PositiveFiniteFloat = 15.0

    @model_validator(mode="after")
    def _check_tables(self) -> CassandraAdapterSettings:
        names = [t.name for t in self.tables]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"tables: lists {', '.join(duplicates)} more than once.")
        if self.password_env is not None and self.username is None:
            raise ValueError("username is required when password_env is set.")
        if self.username is not None and self.password_env is None:
            raise ValueError("password_env is required when username is set.")
        return self

    def resolve_password(self) -> str:
        if self.password_env is None:
            raise ValueError("password_env is not set, so there is no Cassandra password to read.")
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.password_env}' is not set (required for the Cassandra password)."
            )
        return value

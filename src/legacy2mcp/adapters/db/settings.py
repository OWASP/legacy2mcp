"""Config model for the `db` adapter (`type: db` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
)


class DbTableSettings(BaseModel):
    """One allowlisted table. Columns are introspected from the live DB schema
    at startup -- not hand-maintained here -- so tools can't drift from the
    database the way the SOAP adapter's tools can't drift from the WSDL."""

    name: str
    db_schema: str | None = Field(default=None, alias="schema")
    # Operations exposed for this table. "insert" additionally requires the
    # adapter-level allow_write_operations: true (defense in depth on top of
    # this already-explicit allowlist).
    operations: list[Literal["select", "insert"]] = Field(default_factory=lambda: ["select"])
    # Column allowlist. None = all introspected columns are exposed.
    columns: list[str] | dict[str, str] | None = None
    description: str = ""
    # Subset of `columns` usable as equality filters on select_<table>.
    filterable_columns: list[str] = Field(default_factory=list)
    max_rows: int = 200

    model_config = {"populate_by_name": True}


class DbQueryParamSettings(BaseModel):
    name: str
    type: Literal["string", "integer", "number", "boolean"] = "string"
    required: bool = True


class DbQuerySettings(BaseModel):
    """A named, parameterized query. `sql` is written by whoever owns the
    config file, with `:param_name` placeholders -- never by the LLM, which
    only ever supplies the placeholder values declared in `params`."""

    name: str
    sql: str
    description: str = ""
    params: list[DbQueryParamSettings] = Field(default_factory=list)
    # Write queries (INSERT/UPDATE/DELETE) also require allow_write_operations.
    write: bool = False
    max_rows: int = 200


PROCEDURE_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


class DbProcedureSettings(BaseModel):
    """One allowlisted stored procedure or function, exposed as a
    `proc_<name>` tool. Only the name lives here: parameters, their
    IN/OUT/INOUT modes and procedure-vs-function are read from the live
    catalog at startup, the same way table columns are. The LLM only ever
    supplies values for the IN/INOUT parameters -- it never names a
    procedure."""

    # The routine's name exactly as the catalog has it. Also the tool-name
    # suffix, hence the plain-identifier rule (it's still quoted in the SQL).
    name: str = Field(pattern=PROCEDURE_NAME_PATTERN)
    db_schema: str | None = Field(default=None, alias="schema")
    description: str = ""
    # We can't tell from the catalog what a procedure does, so every one
    # counts as a write (hidden unless allow_write_operations: true) unless
    # it's marked read_only here -- and a read_only call runs in a read-only
    # transaction, so Postgres and Oracle refuse any table write it attempts
    # anyway (SQL Server, which has no such transaction, rolls the call back).
    read_only: bool = False
    max_rows: int = 200  # caps a function's result set

    model_config = {"populate_by_name": True}


class DbAdapterSettings(BaseModel):
    dialect: Literal[
        "postgres",
        "mssql",
        "access",
        "oracle",
        "sqlite",
        "mysql",
        "db2",
        "teradata",
        "firebird",
        "sqlanywhere",
        "openedge",
        "sybase",
        "informix",
        "snowflake",
    ]
    dsn_env: str
    allow_write_operations: bool = False
    tables: list[DbTableSettings] = Field(default_factory=list)
    queries: list[DbQuerySettings] = Field(default_factory=list)
    procedures: list[DbProcedureSettings] = Field(default_factory=list)
    timeout_seconds: PositiveFiniteFloat = 15.0

    @model_validator(mode="after")
    def _check_procedures(self) -> DbAdapterSettings:
        if self.procedures and self.dialect not in ("postgres", "mssql", "oracle"):
            raise ValueError(
                f"procedures: is only supported for dialects 'postgres', 'mssql' and 'oracle' so far, "
                f"not '{self.dialect}'."
            )
        names = [p.name for p in self.procedures]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            raise ValueError(f"procedures: lists {', '.join(duplicates)} more than once.")
        return self

    def resolve_dsn(self) -> str:
        value = os.environ.get(self.dsn_env)
        if value is None:
            raise ValueError(
                f"Environment variable '{self.dsn_env}' is not set (required for the DB connection string)."
            )
        return value

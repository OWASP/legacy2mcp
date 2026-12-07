"""
Unit tests for how each dialect translates our dialect-neutral `:name`
SQL placeholders into whatever its real driver accepts. These don't
need a live database or even the driver package installed -- they
exercise execute_named() against a tiny fake DB-API connection/cursor
that just records what it was called with.
"""

from __future__ import annotations

import sys

import pytest

from legacy2mcp.adapters.db_dialects import (
    MySqlDialect,
    OracleDialect,
    PostgresDialect,
    SqlAnywhereDialect,
    SqlServerDialect,
    build_dialect,
)


class FakeProcCursor:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeProcConnection:
    def __init__(self, rows):
        self.cur = FakeProcCursor(rows)

    def cursor(self):
        return self.cur


class FakeCursor:
    def __init__(self):
        self.calls: list[tuple[str, object]] = []
        self.description = [("id",), ("status",)]

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return [(1, "open")]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    def __init__(self):
        self.cur = FakeCursor()
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True


def test_postgres_translates_named_to_pyformat_dict():
    conn = FakeConnection()
    rows = PostgresDialect().execute_named(conn, "SELECT id, status FROM orders WHERE status = :status", {"status": "open"})

    sql, params = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = %(status)s"
    assert params == {"status": "open"}
    assert rows == [{"id": 1, "status": "open"}]
    assert conn.committed


def test_oracle_passes_named_placeholders_through_unchanged():
    conn = FakeConnection()
    OracleDialect().execute_named(conn, "SELECT id, status FROM orders WHERE status = :status", {"status": "open"})

    sql, params = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = :status"
    assert params == {"status": "open"}


def test_sqlserver_translates_named_to_ordered_positional():
    conn = FakeConnection()
    SqlServerDialect().execute_named(
        conn,
        "SELECT id, status FROM orders WHERE status = :status AND id = :id",
        {"status": "open", "id": 1},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id, status FROM orders WHERE status = ? AND id = ?"
    assert values == ["open", 1]


def test_sqlanywhere_translates_repeated_named_params_to_ordered_positional():
    conn = FakeConnection()
    SqlAnywhereDialect().execute_named(
        conn,
        "SELECT id FROM orders WHERE status = :status OR previous_status = :status",
        {"status": "open"},
    )

    sql, values = conn.cur.calls[0]
    assert sql == "SELECT id FROM orders WHERE status = ? OR previous_status = ?"
    assert values == ["open", "open"]
    assert conn.committed


def test_postgres_groups_procedure_rows_by_routine_name():
    rows = [
        ("update_order_status", "PROCEDURE", "order_id", "integer", "IN"),
        ("update_order_status", "PROCEDURE", "new_status", "character varying", "IN"),
        ("get_order_total", "FUNCTION", "order_id", "integer", "IN"),
    ]
    conn = FakeProcConnection(rows)
    procs = PostgresDialect().introspect_stored_procedures(conn, "public")

    sql, params = conn.cur.calls[0]
    assert "information_schema.routines" in sql
    assert params == {"schema": "public"}

    by_name = {p.name: p for p in procs}
    assert by_name["update_order_status"].kind == "procedure"
    assert [p.name for p in by_name["update_order_status"].params] == ["order_id", "new_status"]
    assert by_name["get_order_total"].kind == "function"


def test_sqlserver_groups_procedure_rows_and_defaults_schema_to_dbo():
    rows = [("do_thing", "PROCEDURE", "x", "int", "IN")]
    conn = FakeProcConnection(rows)
    procs = SqlServerDialect().introspect_stored_procedures(conn, None)

    sql, params = conn.cur.calls[0]
    assert params == ("dbo",)
    assert procs[0].name == "do_thing"
    assert procs[0].params[0].mode == "IN"


def test_oracle_requires_an_owner():
    conn = FakeProcConnection([])
    with pytest.raises(ValueError):
        OracleDialect().introspect_stored_procedures(conn, None)


def test_oracle_groups_procedure_rows_by_object_name():
    rows = [
        ("UPDATE_ORDER_STATUS", "PROCEDURE", "ORDER_ID", "NUMBER", "IN"),
        ("UPDATE_ORDER_STATUS", "PROCEDURE", "NEW_STATUS", "VARCHAR2", "IN"),
    ]
    conn = FakeProcConnection(rows)
    procs = OracleDialect().introspect_stored_procedures(conn, "myschema")

    sql, params = conn.cur.calls[0]
    assert params == {"owner": "MYSCHEMA"}
    assert procs[0].name == "UPDATE_ORDER_STATUS"
    assert len(procs[0].params) == 2


def test_postgres_lists_base_tables_of_public_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert PostgresDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "information_schema.tables" in sql and "table_type = 'BASE TABLE'" in sql
    assert params == {"schema": "public"}
    PostgresDialect().list_tables(conn, "sales")
    assert conn.cur.calls[1][1] == {"schema": "sales"}


def test_sqlserver_lists_base_tables_of_dbo_by_default():
    conn = FakeProcConnection([("Customers",)])

    assert SqlServerDialect().list_tables(conn, None) == ["Customers"]
    sql, params = conn.cur.calls[0]
    assert "table_type = 'BASE TABLE'" in sql
    assert params == ("dbo",)


def test_sqlanywhere_lists_base_tables_for_current_user_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert SqlAnywhereDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "SYS.SYSTAB" in sql and "table_type = 1" in sql
    assert "SYS.SYSUSER" in sql and "CURRENT USER" in sql
    assert params == (None,)


def test_sqlanywhere_maps_columns_defaults_identity_computed_and_primary_keys():
    rows = [
        ("id", "unsigned integer", "N", None, "R", 42, 1),
        ("status", "varchar(30)", "N", "'open'", "R", None, 0),
        ("display_total", "numeric(12,2)", "Y", None, "C", None, 0),
        ("note", "long varchar", "Y", None, "R", None, 0),
    ]
    conn = FakeProcConnection(rows)

    columns = SqlAnywhereDialect().introspect_columns(conn, "orders", "app")

    sql, params = conn.cur.calls[0]
    assert "SYS.SYSTABCOL" in sql and "SYS.SYSIDXCOL" in sql
    assert "index_category = 1" in sql
    assert params == ("app", "orders")
    assert [(c.name, c.sql_type, c.nullable, c.has_default, c.primary_key) for c in columns] == [
        ("id", "unsigned integer", False, True, True),
        ("status", "varchar(30)", False, True, False),
        ("display_total", "numeric(12,2)", True, True, False),
        ("note", "long varchar", True, False, False),
    ]


def test_sqlanywhere_groups_procedures_and_skips_catalog_only_parameter_rows():
    rows = [
        ("apply_discount", "PROCEDURE", "order_id", "integer", "IN"),
        ("apply_discount", "PROCEDURE", "new_total", "numeric(12,2)", "OUT"),
        ("order_total", "FUNCTION", "order_id", "integer", "IN"),
        ("ping", "PROCEDURE", None, None, "IN"),
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in SqlAnywhereDialect().introspect_stored_procedures(conn, None)}

    sql, params = conn.cur.calls[0]
    assert "SYS.SYSPROCEDURE" in sql and "SYS.SYSPROCPARM" in sql
    assert "a.parm_type = 0" in sql and "r.parm_type = 4" in sql
    assert params == (None,)
    assert procs["apply_discount"].kind == "procedure"
    assert [(p.name, p.mode) for p in procs["apply_discount"].params] == [
        ("order_id", "IN"),
        ("new_total", "OUT"),
    ]
    assert procs["order_total"].kind == "function"
    assert procs["ping"].params == []


def test_oracle_lists_its_own_tables_or_another_owners():
    conn = FakeProcConnection([("CUSTOMERS",)])

    assert OracleDialect().list_tables(conn, None) == ["CUSTOMERS"]
    assert "FROM user_tables" in conn.cur.calls[0][0]
    OracleDialect().list_tables(conn, "sales")
    sql, params = conn.cur.calls[1]
    assert "FROM all_tables WHERE owner = :owner" in sql
    assert params == {"owner": "SALES"}


def test_mysql_translates_named_to_pyformat_and_keeps_a_literal_percent():
    conn = FakeConnection()
    rows = MySqlDialect().execute_named(
        conn, "SELECT id, status FROM orders WHERE status = :status AND note LIKE 'rush%'", {"status": "open"}
    )

    sql, params = conn.cur.calls[0]
    # PyMySQL fills placeholders in with `%`, which turns `%%` back into `%`
    assert sql == "SELECT id, status FROM orders WHERE status = %(status)s AND note LIKE 'rush%%'"
    assert params == {"status": "open"}
    assert rows == [{"id": 1, "status": "open"}]


def test_mysql_quotes_identifiers_with_backticks():
    dialect = MySqlDialect()
    assert dialect.quote_ident("order `items`") == "`order ``items```"
    assert dialect.qualify("orders", "sales") == "`sales`.`orders`"
    assert dialect.qualify("orders", None) == "`orders`"


def test_mysql_lists_base_tables_of_the_dsn_database_by_default():
    conn = FakeProcConnection([("customers",), ("orders",)])

    assert MySqlDialect().list_tables(conn, None) == ["customers", "orders"]
    sql, params = conn.cur.calls[0]
    assert "information_schema.tables" in sql and "COALESCE(%(schema)s, DATABASE())" in sql
    assert "'BASE TABLE', 'SYSTEM VERSIONED'" in sql
    assert params == {"schema": None}
    MySqlDialect().list_tables(conn, "sales")
    assert conn.cur.calls[1][1] == {"schema": "sales"}


def test_mysql_maps_mysql_and_mariadb_catalog_rows_to_column_info():
    rows = [
        ("id", "int", "NO", None, "auto_increment"),
        ("status", "varchar", "NO", "open", ""),  # MySQL: string default unquoted
        ("kind", "varchar", "NO", "'retail'", ""),  # MariaDB: quoted
        ("total", "decimal", "NO", None, ""),
        ("note", "text", "YES", None, ""),  # MySQL: no default
        ("memo", "text", "YES", "NULL", ""),  # MariaDB: no default
        ("doubled", "decimal", "NO", None, "VIRTUAL GENERATED"),
        ("kept", "decimal", "YES", "NULL", "STORED GENERATED"),
        ("created", "datetime", "YES", "CURRENT_TIMESTAMP", "DEFAULT_GENERATED"),
    ]
    conn = FakeProcConnection(rows)

    columns = MySqlDialect().introspect_columns(conn, "orders", None)

    sql, params = conn.cur.calls[0]
    assert "information_schema.columns" in sql
    assert params == {"schema": None, "table": "orders"}
    assert [(c.name, c.sql_type, c.nullable, c.has_default) for c in columns] == [
        ("id", "int", False, True),
        ("status", "varchar", False, True),
        ("kind", "varchar", False, True),
        ("total", "decimal", False, False),
        ("note", "text", True, False),
        ("memo", "text", True, False),
        ("doubled", "decimal", False, True),
        ("kept", "decimal", True, True),
        ("created", "datetime", True, True),
    ]


def test_mysql_groups_procedure_rows_and_skips_a_functions_return_value():
    rows = [
        ("apply_discount", "PROCEDURE", "p_order_id", "int", "IN"),
        ("apply_discount", "PROCEDURE", "p_new_total", "decimal", "OUT"),
        ("order_total", "FUNCTION", None, "decimal", None),  # the return value
        ("order_total", "FUNCTION", "p_order_id", "int", "IN"),
        ("ping", "PROCEDURE", None, None, None),  # no parameters at all
    ]
    conn = FakeProcConnection(rows)

    procs = {p.name: p for p in MySqlDialect().introspect_stored_procedures(conn, "sales")}

    sql, params = conn.cur.calls[0]
    assert "information_schema.routines" in sql and "information_schema.parameters" in sql
    assert params == {"schema": "sales"}
    assert procs["apply_discount"].kind == "procedure"
    assert [(p.name, p.mode) for p in procs["apply_discount"].params] == [("p_order_id", "IN"), ("p_new_total", "OUT")]
    assert procs["order_total"].kind == "function"
    assert [p.name for p in procs["order_total"].params] == ["p_order_id"]
    assert procs["ping"].params == []


class FakePyMySQL:
    def __init__(self):
        self.calls: list[dict] = []

    def connect(self, **kwargs):
        self.calls.append(kwargs)
        return object()


@pytest.fixture()
def fake_pymysql(monkeypatch):
    module = FakePyMySQL()
    monkeypatch.setitem(sys.modules, "pymysql", module)
    return module


def test_mysql_connect_reads_the_dsn_url_and_opens_a_read_only_session(fake_pymysql):
    MySqlDialect().connect("mysql://app%40corp:p%40ss%2Fw%3Ard@db.internal:3307/legacy%20db", 7.5)

    assert fake_pymysql.calls == [
        {
            "host": "db.internal",
            "port": 3307,
            "user": "app@corp",
            "password": "p@ss/w:rd",
            "database": "legacy db",
            "init_command": "SET SESSION TRANSACTION READ ONLY",
            "autocommit": True,
            "connect_timeout": 7.5,
        }
    ]


def test_mysql_connect_leaves_the_session_writable_only_when_writes_are_allowed(fake_pymysql):
    build_dialect("mysql", allow_writes=True).connect("mariadb://app@db/legacy", 5)

    [kwargs] = fake_pymysql.calls
    assert "init_command" not in kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["password"]) == ("db", 3306, "")


def test_mysql_connect_passes_tls_options_and_checks_the_certificate_against_ssl_ca(fake_pymysql):
    dialect = MySqlDialect()
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_cert=/c.pem&ssl_key=/k.pem", 5)
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_verify_identity=true", 5)
    dialect.connect("mysql://app:pw@db/legacy?ssl_ca=/etc/ca.pem&ssl_verify_identity=false", 5)

    with_ca, with_identity, opted_out = fake_pymysql.calls
    assert (with_ca["ssl_ca"], with_ca["ssl_cert"], with_ca["ssl_key"]) == ("/etc/ca.pem", "/c.pem", "/k.pem")
    # PyMySQL only encrypts with ssl_ca unless told to verify as well
    assert with_ca["ssl_verify_cert"] is True
    assert with_ca["ssl_verify_identity"] is True
    assert with_identity["ssl_verify_identity"] is True
    assert opted_out["ssl_verify_identity"] is False
    assert opted_out["ssl_verify_cert"] is True


@pytest.mark.parametrize(
    "dsn, message",
    [
        ("postgresql://app:s3cret@db/legacy", "mysql://"),
        ("app:s3cret@db/legacy", "mysql://"),
        ("mysql://app:s3cret@db:port/legacy", "port"),
        ("mysql://app:s3cret@db/legacy?ssl=true", "Unknown option 'ssl'"),
        ("mysql://app:s3cret@db/legacy?ssl_verify_identity=yes", "true or false"),
        ("mysql://app:s3cret@db/legacy?ssl_verify_identity=true", "needs ssl_ca"),
        ("mysql://app:s3cret@db/legacy?ssl_cert=/c.pem&ssl_key=/k.pem", "needs ssl_ca"),
    ],
)
def test_mysql_rejects_a_bad_dsn_without_quoting_it(fake_pymysql, dsn, message):
    with pytest.raises(ValueError, match=message) as excinfo:
        MySqlDialect().connect(dsn, 5)

    assert "s3cret" not in str(excinfo.value)
    assert fake_pymysql.calls == []


def test_mysql_imports_pymysql_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)

    dialect = build_dialect("mysql")
    assert isinstance(dialect, MySqlDialect)
    with pytest.raises(ImportError):
        dialect.connect("mysql://app:pw@db/legacy", 5)


class FakeSqlAnyDb:
    def __init__(self):
        self.calls: list[dict[str, str]] = []

    def connect(self, **kwargs):
        self.calls.append(kwargs)
        return object()


def test_sqlanywhere_connect_parses_connection_params_and_adds_timeout(monkeypatch):
    module = FakeSqlAnyDb()
    monkeypatch.setitem(sys.modules, "sqlanydb", module)

    SqlAnywhereDialect().connect(
        "UID=app;PWD={semi;colon};Host=db.internal:2638;DBN=legacy",
        7.5,
    )

    assert module.calls == [
        {
            "UID": "app",
            "PWD": "{semi;colon}",
            "Host": "db.internal:2638",
            "DBN": "legacy",
            "Connection timeout": "7",
        }
    ]


def test_sqlanywhere_connect_accepts_a_configured_data_source_name(monkeypatch):
    module = FakeSqlAnyDb()
    monkeypatch.setitem(sys.modules, "sqlanydb", module)

    SqlAnywhereDialect().connect("Legacy Orders", 5)

    assert module.calls == [{"DSN": "Legacy Orders", "Connection timeout": "5"}]


def test_sqlanywhere_imports_driver_only_on_connect(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlanydb", None)

    dialect = build_dialect("sqlanywhere")
    assert isinstance(dialect, SqlAnywhereDialect)
    with pytest.raises(ImportError):
        dialect.connect("Legacy Orders", 5)


def test_procedures_are_rejected_for_mysql_until_calling_them_is_implemented():
    from legacy2mcp.config import DbAdapterSettings

    with pytest.raises(ValueError, match="only supported for dialect 'postgres'"):
        DbAdapterSettings.model_validate(
            {"dialect": "mysql", "dsn_env": "LEGACY_DB_DSN", "procedures": [{"name": "close_order"}]}
        )

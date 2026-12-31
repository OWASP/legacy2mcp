# Databases (SQL) adapter (`type: db`)

Reads allowlisted tables and columns, runs reviewed queries and calls listed stored procedures on Postgres, MySQL, SQL Server, Oracle, Db2, SQLite and more.

Read-only by default: anything that can change the backend stays hidden unless the config sets `allow_write_operations: true`, and every call is audit-logged.

## Files

| File | What it is |
| --- | --- |
| [`adapter.py`](adapter.py) | the adapter: discovers tools and runs calls |
| [`dialects.py`](dialects.py) | one dialect per database engine |
| [`settings.py`](settings.py) | its config model (what's allowed under `config:`), re-exported from `legacy2mcp.config` |

## Tests

In [`tests/adapters/db/`](../../../../tests/adapters/db/):

- [`test_db_adapter.py`](../../../../tests/adapters/db/test_db_adapter.py)
- [`test_db_dialect_hana_live.py`](../../../../tests/adapters/db/test_db_dialect_hana_live.py)
- [`test_db_dialect_mysql_live.py`](../../../../tests/adapters/db/test_db_dialect_mysql_live.py)
- [`test_db_dialect_sqlite.py`](../../../../tests/adapters/db/test_db_dialect_sqlite.py)
- [`test_db_dialects.py`](../../../../tests/adapters/db/test_db_dialects.py)
- [`test_db_oracle_tables_live.py`](../../../../tests/adapters/db/test_db_oracle_tables_live.py)
- [`test_db_postgres_recovery.py`](../../../../tests/adapters/db/test_db_postgres_recovery.py)
- [`test_db_procedures.py`](../../../../tests/adapters/db/test_db_procedures.py)
- [`test_db_procedures_live.py`](../../../../tests/adapters/db/test_db_procedures_live.py)
- [`test_db_procedures_mssql.py`](../../../../tests/adapters/db/test_db_procedures_mssql.py)
- [`test_db_procedures_mssql_live.py`](../../../../tests/adapters/db/test_db_procedures_mssql_live.py)
- [`test_db_procedures_oracle.py`](../../../../tests/adapters/db/test_db_procedures_oracle.py)
- [`test_db_procedures_oracle_live.py`](../../../../tests/adapters/db/test_db_procedures_oracle_live.py)

## Example configs

- [`examples/db/`](../../../../examples/db/)
- [`examples/db2/`](../../../../examples/db2/)
- [`examples/access/`](../../../../examples/access/)
- [`examples/firebird/`](../../../../examples/firebird/)
- [`examples/hana/`](../../../../examples/hana/)
- [`examples/informix/`](../../../../examples/informix/)
- [`examples/snowflake/`](../../../../examples/snowflake/)
- [`examples/sqlanywhere/`](../../../../examples/sqlanywhere/)
- [`examples/sybase/`](../../../../examples/sybase/)
- [`examples/teradata/`](../../../../examples/teradata/)

## Docs

- Full docs (setup, every config key, security notes): [docs/adapters/db.md](../../../../docs/adapters/db.md)
- Adding or changing an adapter: [docs/adding-an-adapter.md](../../../../docs/adding-an-adapter.md)

# Databases (SQL) (`type: db`)

Everything about the `db` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/db/`](../../src/legacy2mcp/adapters/db/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### Point it at your own database

```bash
pip install "legacy2mcp[db-postgres]"   # or db-access / db-mssql / db-oracle / db-mysql / db-db2 / db-teradata / db-firebird / db-sqlanywhere / db-openedge / db-sybase / db-informix / db-snowflake / db-hana; sqlite needs no extra
```

```yaml
# config.yaml
adapters:
  - id: orders
    type: db
    config:
      dialect: postgres             # postgres | access | mssql | oracle | sqlite | mysql | db2 | teradata | firebird | sqlanywhere | openedge | sybase | informix | snowflake | hana
      dsn_env: "ORDERS_DB_DSN"      # connection string, read from the environment
      allow_write_operations: false # insert_<table> / write: true queries stay hidden
      tables:
        - name: orders
          operations: [select]
          columns: [id, status, total, created_at]   # column allowlist
          filterable_columns: [status]                # equality filters on select_orders
          max_rows: 200
      queries:
        - name: orders_by_status_since
          sql: "SELECT id, status, total FROM orders WHERE status = :status AND created_at >= :since"
          params:
            - { name: status, type: string, required: true }
            - { name: since, type: string, required: true }
      procedures:                   # postgres, mssql and oracle so far
        - name: orders_by_status    # a function: rows come back
          read_only: true           # runs in a read-only transaction
        - name: apply_discount      # a write: hidden unless allow_write_operations
          schema: public
```

```bash
export ORDERS_DB_DSN=...
legacy2mcp inspect --config config.yaml   # review the generated tools
```

For `dialect: sqlite` the DSN is the path to the database file, and there is no driver to
install. The file is opened read-only unless `allow_write_operations: true`, so with writes
off SQLite itself refuses any statement that would change it, and a path that doesn't exist
is an error rather than a new empty database. SQLite has no stored procedures, so
`procedures:` doesn't apply to it. The dialect needs SQLite 3.26 or newer, which is what
`python -c "import sqlite3; print(sqlite3.sqlite_version)"` prints.

`dialect: access` supports Microsoft Access `.mdb` and `.accdb` files through pyodbc
(`pip install "legacy2mcp[db-access]"`). The Microsoft Access ODBC driver must also be
installed on the host; Microsoft's driver is primarily available on Windows, and the
application and driver bitness must match. Put either a DSN name or an ODBC connection
string in the environment variable named by `db_dsn_env` (for example `ACCESS_DB_DSN`),
never in the YAML file. Values that look like recognized ODBC attributes (`DSN=`,
`DRIVER=`, `DBQ=`, and related keys) are treated as connection strings; other values are
treated as DSN names. Prefix an ambiguous DSN name with `DSN:` (for example
`DSN:DSN=archive`) to force DSN interpretation. The dialect requests ODBC read-only access and sets the Access
driver's `READONLY=TRUE` connection option by default. Access's ODBC driver documentation
states that the generic ODBC read-only attribute does not prevent updates; use the
driver's file-read-only option and filesystem permissions as enforcement. Writes require
`allow_write_operations: true`. Access has no database schemas, so omit table `schema`.
Saved queries are not treated as stored procedures; procedure introspection is unsupported.
The optional pyodbc package does not install the Microsoft driver, and no live Access
integration is implied on platforms without it.

`dialect: mysql` covers MySQL and MariaDB, through PyMySQL (`pip install
"legacy2mcp[db-mysql]"`). The DSN is a URL, `mysql://user:password@host:3306/database`,
with user, password and database percent-encoded where needed. Its query string takes
`ssl_ca`, `ssl_cert` and `ssl_key` (file paths) and `ssl_verify_identity`; with
`ssl_ca` the server's certificate must chain to that CA and its host name must match;
`ssl_verify_identity=false` opts out of the name check (for example when connecting by IP).
`ssl_cert`, `ssl_key` and `ssl_verify_identity` without `ssl_ca` are refused, because
PyMySQL would verify nothing. Any other option is an error. A table's `schema` is a database
name, and defaults to the DSN's database. Unless `allow_write_operations: true`, the
session is set `READ ONLY` when it opens, so the server itself refuses any statement that
would change data or schema. `discover --stored-procs` reads MySQL's procedures and
functions, but `procedures:` is Postgres, SQL Server and Oracle only so far. `information_schema.ROUTINES` only
lists the routines the user may run, so a user granted `SELECT` alone finds none: grant it
`EXECUTE` on the database (or the global `SHOW_ROUTINE` on MySQL 8.0.20 and later) for discovery.

`dialect: oracle` uses python-oracledb (`pip install "legacy2mcp[db-oracle]"`). A table's
`name` and `schema` are matched in upper case, the way Oracle resolves an unquoted name, so
`schema: sales` means `SALES`. A table or schema that exists only under a quoted lower- or
mixed-case name is not supported. `columns` and `filterable_columns` must use the catalog's
spelling, normally upper case (`[ID, STATUS]`).

`dialect: db2` targets IBM Db2 LUW through `ibm_db_dbi` (`pip install
"legacy2mcp[db-db2]"`). The DSN is the Db2 connection string held by `dsn_env`,
for example `DATABASE=LEGACY;HOSTNAME=db.internal;PORT=50000;PROTOCOL=TCPIP;UID=app;PWD=...`.
Leave `schema` unset to use Db2's `CURRENT SCHEMA`. Tables, columns and stored procedures
are read from the `SYSCAT` catalog; `discover --stored-procs` supports LUW procedures,
while exposing configured `procedures:` for calls is Postgres, SQL Server and Oracle only. Use a Db2 role
with only the catalog and table `SELECT` privileges the MCP server needs: Db2 has no
portable connection-level read-only switch, so server grants enforce read-only access.
Db2 for z/OS and IBM i use different catalog views and are not included in this first
dialect slice; connecting to those platforms commonly also requires a Db2 Connect license.

`dialect: hana` targets SAP HANA through SAP's `hdbcli` driver (`pip install
"legacy2mcp[db-hana]"`; the driver has its own SAP licence). The DSN held by `dsn_env`
is a URL, `hana://user:password@host:port`, with user and password percent-encoded
where needed. The port is required (for example `30015`, or `443` on SAP HANA Cloud).
`databaseName`, `encrypt`, `sslValidateCertificate` and `sslTrustStore` can be added as
query options. Leave `schema` unset to use `CURRENT_SCHEMA`. Table, column and schema
names use the catalog's spelling, normally upper case. `init` lists base tables; a view
can be added under `tables:` by hand. `discover --stored-procs` reads procedures, while
exposing configured `procedures:` for calls is Postgres, SQL Server and Oracle only.
Unless `allow_write_operations: true`, the session is set `READ ONLY` when it opens, so
HANA itself refuses a write from a named query that isn't marked `write: true`. SQL can
switch that back, so still use a HANA user with only `SELECT` on what the server needs.
Don't expose writes to SAP standard tables: a direct write skips SAP's business logic. Use
the [SAP RFC adapter](sap_rfc.md) or [SAP OData](../connecting/sap-odata.md) for that. So
far this dialect has only been tested offline, not against a live SAP HANA system.

`dialect: teradata` targets Teradata through the `teradatasql` driver (`pip install
"legacy2mcp[db-teradata]"`). The DSN is the driver's JSON connection string held by
`dsn_env`, for example `{"host": "td.internal", "user": "app", "password": "..."}`.
Leave `schema` unset to use the session's current `DATABASE`. Tables, columns and stored
procedures are read from the `DBC.TablesVX`, `DBC.ColumnsVX` and `DBC.IndicesVX` views. Base
tables include tables with no primary index (NoPI). For now a column is marked as a primary
key when it is part of the table's primary index, partitioned (PPI) or not, which on
Teradata is not always unique.
`DBC.ColumnsVX` has no type for a view's columns, so a view listed under `tables:` gets
plain string schemas. `discover --stored-procs` reads Teradata's SQL and external stored
procedures and their parameters (external procedures have not been tested against a live
system yet), while exposing configured `procedures:` for calls is Postgres, SQL Server and Oracle only. Use a
Teradata user with only `SELECT` on those `DBC` views and on the tables the MCP server
needs: the adapter is read-only by default, but the database grants are what enforce it.
A table select sends its row cap to Teradata as `TOP n`, so the database stops after that
many rows; still keep `max_rows` low on large tables (the example uses 50) and expose
`filterable_columns` so callers can narrow what is read.

`dialect: firebird` targets Firebird through the optional `firebird-driver` package
(`pip install "legacy2mcp[db-firebird]"`). InterBase inherited many of the same
`RDB$` catalogs, but its current protocol/driver combinations are not covered. The
`dsn_env` variable contains a Firebird connection string such as
`inet://app:password@db.internal:3050/legacy`. Firebird has no schemas, so leave
`schema` unset. Configure the driver's `ConnectionTimeout` when the default is not
appropriate. Use a database account with only the table and system-catalog privileges
the MCP server needs; the adapter remains read-only by default but Firebird has no
portable connection-level read-only switch.

`dialect: sqlanywhere` uses SAP SQL Anywhere's `sqlanydb` driver (`pip install
"legacy2mcp[db-sqlanywhere]"`). `dsn_env` may hold either a configured data-source
name or a SQL Anywhere connection string such as
`UID=app;PWD=secret;Host=db.example:2638;DBN=legacy`. Its value remains in the
environment and is never copied into generated config. The optional `schema`
is the SQL Anywhere object owner and defaults to the current user. Table,
column, primary-key, procedure, and function metadata comes from the `SYS`
catalog; result, SQLSTATE, SQLCODE, and function-return pseudo-parameters are
not exposed as routine inputs. A SQL Anywhere client installation providing
the native DBCAPI library is required in addition to the Python package.

`dialect: openedge` connects to Progress OpenEdge SQL92 databases over ODBC via
`pyodbc` (`pip install "legacy2mcp[db-openedge]"`). The **Progress DataDirect
OpenEdge ODBC driver must be installed separately** on the host. Set `dsn_env`
to an ODBC connection string, for example:
`Driver={Progress OpenEdge 12.8 Driver};Host=db.example.com;Port=2055;Database=sports2000;UID=sysprogress;PWD=secret`.
A table's `schema` defaults to `PUB` (the standard OpenEdge ABL owner), identifiers
use double quotes so hyphenated names such as `cust-num` work cleanly, and
`discover --stored-procs` (and `procedures:`) isn't supported. Note one common
OpenEdge SQL92 gotcha: ABL `CHARACTER` fields can store strings longer than
their defined SQL width, and if a row exceeds that limit the OpenEdge SQL engine
fails the whole `SELECT`. If you hit SQL-width errors against a live database,
run Progress's `dbtool` utility to scan and widen column SQL widths first. Table
selects send their row cap as `SELECT TOP n`, which needs OpenEdge 10.1B or later.

`dialect: sybase` connects to SAP Adaptive Server Enterprise (Sybase ASE) over
ODBC via `pyodbc` (`pip install "legacy2mcp[db-sybase]"`). The **SAP ASE ODBC
driver (or FreeTDS) must be installed separately** on the host. Set `dsn_env` to
an ODBC connection string, for example:
`Driver={Adaptive Server Enterprise};Server=db.example;Port=5000;Database=legacy;UID=app;PWD=secret`.
Identifiers are bracketed, so they work regardless of the session's
`quoted_identifier` setting. A table's `schema` is its owner and defaults to the
connecting user (`user_name()`). Tables, columns, and stored-procedure parameters
come from `sysobjects`, `syscolumns`, `sysusers`, and `systypes`; primary-key
columns come from `sysindexes` and `index_col()`, because ASE only fills the
legacy `syskeys` table through `sp_primarykey`. `discover --stored-procs`
supports ASE procedures, while exposing configured `procedures:` for calls
is Postgres, SQL Server and Oracle only. Table selects send their row cap as `SELECT TOP n`.

`dialect: informix` connects to IBM Informix over ODBC via `pyodbc`
(`pip install "legacy2mcp[db-informix]"`). The **IBM Informix ODBC driver**
(part of IBM's Informix Client SDK) must be installed separately on the host.
Set `dsn_env` to an ODBC connection string, for example
`Driver={IBM INFORMIX ODBC DRIVER};Host=db.example;Service=9088;Server=ol_informix;Protocol=onsoctcp;Database=stores;UID=app;PWD=secret`,
or to the name of a configured data source. legacy2mcp always adds
`DELIMIDENT=y` to the connection (replacing any value already there), because
Informix only treats `"name"` as a quoted identifier when DELIMIDENT is on, and
every table and column name is double-quoted. That also means **string literals
in a named query's SQL must use single quotes** (`WHERE status = 'open'`); with
DELIMIDENT on, `"open"` refers to a column. The connection runs in autocommit
mode, so databases created without transaction logging work too. A table's
`schema` is its owner (`systables.owner`) and defaults to the connecting user
(`USER`); pass `--db-schema informix` (or set `schema:`) for tables owned by
`informix`. Only user tables are read (`tabid >= 100`, `tabtype = 'T'`).
Column types are decoded from `syscolumns.coltype` into names such as `CHAR`,
`INTEGER`, `DECIMAL`, `SERIAL` or `DATETIME` (opaque types like `LVARCHAR` and
`BLOB` are named from `sysxtdtypes`); `SERIAL`, `SERIAL8` and `BIGSERIAL`
columns count as having a default. Primary-key columns come from the `P`
constraint in `sysconstraints` and its index's `part1`..`part16` in `sysindexes`.
Table selects send their row cap as `SELECT FIRST n`. `discover --stored-procs`
and `procedures:` aren't supported for Informix yet (SPL routines are planned as
a follow-up). So far this dialect has only been tested offline, against fake
connections: neither a real Informix server nor the Informix ODBC driver was
involved yet.

`dialect: snowflake` goes through snowflake-connector-python (`pip install
"legacy2mcp[db-snowflake]"`). **Give it a login that can only read**: Snowflake has no
read-only session, so the role's grants are what stop a write. See
[Snowflake: use a read-only role](#snowflake-use-a-read-only-role). The DSN is a URL,
`snowflake://user:password@account/database/schema?warehouse=WH&role=ROLE`, where `account`
is the account identifier (`myorg-myaccount`, or a locator such as `xy12345.us-east-1`), the
schema is optional, and user, password, database and schema are percent-encoded where needed.
Its query string takes `warehouse`, `role` and `authenticator`. For key-pair authentication,
give `private_key_file` (the path of the private key) in place of the password, and, if the key
is encrypted, `private_key_file_pwd_env`, the name of the environment variable that holds its
passphrase, so the passphrase stays out of the DSN. Any other option is an error. A table's
`schema` defaults to the DSN's schema, or else the session's current one. Snowflake stores an
unquoted name in upper case, so a schema created as `sales` is `SALES` in the catalog.
In named queries a `::` cast works, but a `column:path` lookup would be read as a placeholder:
use `GET_PATH(column, 'path')` or `column['path']` for semi-structured data instead. `VARIANT`,
`OBJECT` and `ARRAY` columns come back as JSON text. Table selects send their row cap as
`LIMIT n`. `discover --stored-procs` reads Snowflake's procedures and functions from their
argument signatures, but `procedures:` is Postgres, SQL Server and Oracle only so far. So far
this dialect has only been tested offline, not against a live Snowflake account.

Each entry under `procedures:` becomes a `proc_<name>` tool for that stored procedure or
function. Only the name is configured: its parameters, their `IN`/`OUT`/`INOUT` modes and
whether it's a procedure or a function are read from the live catalog at startup. `IN`
and `INOUT` parameters are the tool's arguments (required unless the parameter has a
default), and `INOUT` and `OUT` values come back in the result:

```sql
CREATE PROCEDURE apply_discount(IN p_order_id integer, IN p_pct numeric,
                                INOUT p_note text, OUT p_new_total numeric) ...
```

```text
orders_proc_apply_discount({"p_order_id": 1, "p_pct": 10, "p_note": "vip"})
-> {"p_note": "vip (-10%)", "p_new_total": "9.45"}
```

A function's result set comes back as rows, capped at `max_rows` (default 200), with its
`OUT` (or `RETURNS TABLE`) columns as the keys. Every procedure counts as a write, since
the catalog can't say what it does: it stays hidden unless `allow_write_operations: true`,
or unless you mark it `read_only: true`, in which case it runs in a read-only transaction
and Postgres refuses any table write it attempts (a read-only transaction doesn't stop
everything, e.g. `nextval()` on a sequence or calls out to other systems). Overloaded
procedures, parameters with no name, and procedures that `COMMIT` or `ROLLBACK` themselves
(the call runs inside the driver's transaction) aren't supported yet.

On `dialect: mssql` (default schema `dbo`) a few things work differently, because T-SQL does:

- An `OUTPUT` parameter is `INOUT`: the tool accepts a value for it but never requires one,
  and passes `NULL` when it's left out. Its value comes back in the result, read through a
  declared variable, so a procedure that also `SELECT`s rows of its own still returns just
  its `OUTPUT` values:

  ```sql
  CREATE PROCEDURE dbo.apply_discount @order_id int, @pct decimal(5, 2),
      @note nvarchar(200) OUTPUT, @new_total decimal(10, 2) OUTPUT AS ...
  ```

  ```text
  orders_proc_apply_discount({"order_id": 1, "pct": 10, "note": "vip"})
  -> {"note": "vip (-10%)", "new_total": "9.45"}
  ```

- Every other parameter is required. SQL Server keeps a T-SQL parameter's default in the
  procedure's source, not the catalog, so the tool can't tell which ones have one.
- A table-valued function's rows come back like a Postgres function's. A scalar function
  comes back as one row with one column named after the function.
- `read_only: true` rolls the call back instead of committing it, since SQL Server has no
  read-only transaction (see [security.md](../security.md)).
- Table-valued, `cursor` and `sql_variant` parameters aren't supported.

On `dialect: oracle` the routine is looked up in `schema:` when it's set, and otherwise in
the session's current schema, which is also where the unqualified call resolves:

- Names are matched the way Oracle resolves an unquoted identifier, so `apply_discount`
  and `APPLY_DISCOUNT` reach the same routine. Parameters are exposed in lower case, and
  only plain unquoted parameter names (letters, digits and `_`) are accepted.
- A parameter declared with a `DEFAULT` can be left out: the call uses named notation, so
  it's simply not passed. Every other `IN` and `IN OUT` parameter is required. `OUT` and
  `IN OUT` values come back in the result:

  ```sql
  CREATE PROCEDURE apply_discount (order_id IN NUMBER, pct IN NUMBER DEFAULT 10,
      note IN OUT VARCHAR2, new_total OUT NUMBER) AS ...
  ```

  ```text
  orders_proc_apply_discount({"order_id": 1, "note": "vip"})
  -> {"note": "vip (-10%)", "new_total": 9.45}
  ```

- A function's return value comes back as one row with one column named after the
  function, plus any `OUT` parameters it has.
- `read_only: true` runs the call in a read-only transaction (`SET TRANSACTION READ ONLY`),
  so Oracle refuses any DML the routine attempts, and the call is rolled back. A routine
  that issues its own `COMMIT` or uses an autonomous transaction can still write. Such a
  transaction also can't read a table created in the last few seconds (`ORA-01466`).
- Only standalone routines can be called: packaged procedures and functions, and
  `REF CURSOR`, record, collection and object parameters or return types aren't supported.

Columns are introspected from the live schema at startup, the same way SOAP operation
schemas come from the WSDL -- there's nothing to hand-maintain. **There is no path from
the LLM to arbitrary SQL, ever**: it can only call `select_<table>` / `insert_<table>` for
tables listed under `tables:`, a `query_<name>` tool whose SQL you wrote under
`queries:`, or a `proc_<name>` tool for a procedure listed under `procedures:` -- the LLM
supplies only the placeholder values a query's `params` declare or a procedure's
parameter values, never SQL text or a procedure name. A production-shaped template lives at
[`examples/db/config.template.yaml`](../../examples/db/config.template.yaml).

### Snowflake: use a read-only role

Create a role that can only read, and a login that has no other role:

```sql
CREATE ROLE legacy2mcp_reader;
GRANT USAGE ON WAREHOUSE reporting_wh TO ROLE legacy2mcp_reader;
GRANT USAGE ON DATABASE legacy TO ROLE legacy2mcp_reader;
GRANT USAGE ON SCHEMA legacy.sales TO ROLE legacy2mcp_reader;
GRANT SELECT ON TABLE legacy.sales.orders TO ROLE legacy2mcp_reader;

GRANT ROLE legacy2mcp_reader TO USER mcp_app;
ALTER USER mcp_app SET DEFAULT_ROLE = legacy2mcp_reader, DEFAULT_SECONDARY_ROLES = ();
```

Name the role in the DSN with `role=LEGACY2MCP_READER`. Snowflake can also turn on a login's other
roles as secondary roles, and their write grants then apply as well. The adapter runs
`USE SECONDARY ROLES NONE` right after it connects, so only the role in the DSN (or the login's
default role) counts, and it doesn't use the connection if that statement fails. The last statement
above sets the same default for everything else that uses the login.

Every query the adapter sends has the query tag `legacy2mcp`, so a DBA can audit them:

```sql
SELECT start_time, user_name, role_name, query_text
FROM snowflake.account_usage.query_history
WHERE query_tag = 'legacy2mcp'
ORDER BY start_time DESC;
```

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.dialect` | — | `postgres`, `access`, `mssql`, `oracle`, `sqlite`, `mysql` (MySQL and MariaDB), `db2` (Db2 LUW), `teradata`, `firebird`, `sqlanywhere`, `openedge` (Progress OpenEdge), `sybase` (SAP ASE), `informix` (IBM Informix), `snowflake`, or `hana` (SAP HANA) |
| `adapters[].config.dsn_env` | — | env var holding the connection string/DSN (for `sqlite`, the database file path; for `access`, an Access ODBC DSN or connection string; for `mysql`, a `mysql://` URL; for `db2`, an `ibm_db` connection string; for `teradata`, a `teradatasql` JSON connection string; for `firebird`, an `inet://` DSN; for `sqlanywhere`, a data-source name or SQL Anywhere connection string; for `openedge`, an ODBC connection string; for `sybase`, an ODBC connection string for the SAP ASE ODBC driver or FreeTDS; for `informix`, an ODBC connection string for the IBM Informix ODBC driver or a data-source name; for `snowflake`, a `snowflake://` URL; for `hana`, a `hana://user:password@host:port` URL) |
| `adapters[].config.allow_write_operations` | `false` | expose `insert_<table>` and `write: true` queries |
| `adapters[].config.timeout_seconds` | `15` | connection timeout |
| `adapters[].config.tables[].name` / `.schema` | — | table (and optional schema/owner) to allowlist |
| `adapters[].config.tables[].operations` | `[select]` | `select` and/or `insert` |
| `adapters[].config.tables[].columns` | all introspected | column allowlist |
| `adapters[].config.tables[].filterable_columns` | `[]` | columns usable as equality filters on `select_<table>`; a column named `limit` is refused, since `limit` is the row-limit argument (filter on it with a named query) |
| `adapters[].config.tables[].max_rows` | `200` | row cap, written into the query where the dialect supports it and enforced again after it runs |
| `adapters[].config.queries[].name` / `.sql` / `.params` | — | a named query; `sql` uses `:param_name` placeholders |
| `adapters[].config.queries[].write` | `false` | gates this query behind `allow_write_operations` |

## Security

### DB adapter (v0.2)

1. **No arbitrary SQL from the LLM, ever.** This is a hard design
   constraint, not a configurable option. The LLM can only call
   `select_<table>` / `insert_<table>` for tables explicitly
   allowlisted in config, or a named `query_<name>` tool whose SQL
   text was written by whoever owns the config file -- the LLM only
   ever supplies the placeholder *values* a named query declares in
   `params`, never SQL text.
2. **Columns are introspected from the live schema**, not
   hand-maintained in config, so a tool's JSON Schema can't silently
   drift from what the table actually looks like.
3. **Inserts and write-marked named queries require
   `allow_write_operations: true`** on top of being explicitly listed
   -- the same "read-only by default, explicit opt-in for writes"
   posture as the SOAP adapter's `allow_write_operations` flag.
4. **Connection strings never live in the config file.** They're read
   from an environment variable named in `dsn_env`.
5. **Row counts are capped** (`max_rows` per table/query) and enforced
   in the adapter after the query runs, as a safety cap against an
   unexpectedly huge result set -- not a pagination feature. Table
   selects also send the cap to the database (`LIMIT`, `TOP`, `FIRST`
   or `FETCH FIRST`) on every dialect except Oracle, which doesn't
   yet.
6. **Stored procedures are allowlisted by name in config, and the LLM
   never names one** (Postgres, SQL Server and Oracle so far). Each entry under
   `procedures:` is a fixed `proc_<name>` tool. Its name must be a plain
   identifier, must match exactly one routine in the live catalog (an
   overloaded name is refused), and is quoted and schema-qualified in the
   call. Every argument is a bound parameter, keyed by a generated
   placeholder, never SQL text. Since the catalog can't say what a
   procedure does, each one counts as a write and needs
   `allow_write_operations: true` unless config marks it `read_only:
   true`. A `read_only` call runs in a read-only transaction, so Postgres
   and Oracle refuse any table write the procedure attempts anyway -- though not
   every side effect (a sequence's `nextval()`, calls to other systems),
   so mark a procedure `read_only` only when you know what it does.
   SQL Server has no read-only transaction, so a `read_only` call there
   is rolled back instead of committed; a procedure that issues its own
   `COMMIT` or reaches outside the database (linked servers, mail) can
   still make a change stick. On SQL Server a parameter name goes into
   the `EXEC` text unquoted (T-SQL can't delimit one), so only names made
   of letters, digits and `_` are accepted. Oracle parameter names go into
   the call's named notation unquoted for the same reason, with the same
   rule. On Oracle too, a routine that issues its own `COMMIT` (which
   ends the read-only transaction) or uses an autonomous transaction can
   still make a change stick from a `read_only` call.
7. **A SQLite file is opened read-only unless `allow_write_operations:
   true`.** With writes off, SQLite itself refuses any statement that
   would change the file, so a named query that writes without being
   marked `write: true` fails instead of running. The file is never
   created: a path that doesn't exist is an error.
8. **A MySQL/MariaDB session is read-only unless
   `allow_write_operations: true`.** It is set `READ ONLY` when it
   opens, so the server refuses writes, DDL and temporary tables alike,
   and a named query that writes without being marked `write: true`
   fails instead of running. That is a session setting, so SQL that
   switches it back would get past it: the guard is against a
   mislabelled query, and the SQL itself stays yours to review. PyMySQL
   sends one statement per call, so a query can't chain a second one
   with `;`. Each statement commits on its own, so a failed one never
   holds locks on the cached connection.
9. **Access opens in read-only mode by default.** The dialect requests
   ODBC `SQL_MODE_READ_ONLY` and sets the Microsoft Access driver's
   `READONLY=TRUE` option. Microsoft's Access driver documentation says
   `SQL_MODE_READ_ONLY` alone does not prevent updates, so enforce file
   permissions (and the driver's file read-only setting) when writes must
   be impossible. `allow_write_operations: true` opts into a writable
   connection. Keep DSNs and credentials in the environment variable named
   by `dsn_env`; pyodbc and the Microsoft Access ODBC driver are optional,
   and the Microsoft driver is primarily available on Windows.
10. **On Snowflake, only the role's grants enforce read-only access.**
    There is no read-only session to open, so `allow_write_operations:
    false` hides `insert_<table>` and `write: true` queries, but Snowflake
    itself won't refuse a mislabelled one. Use a login with a
    [read-only role and no other](#snowflake-use-a-read-only-role). The
    connector runs one statement per call by default, so a query can't
    chain a second one with `;`, and every query is tagged `legacy2mcp`
    for auditing.

What it does *not* do yet: no column-level data masking (if a column
is allowlisted, its values are returned as-is), no query timeout
enforcement beyond the driver's own connect timeout, and the
SQL Server / Oracle dialects have less real-world testing than
Postgres (see `src/legacy2mcp/adapters/db/dialects.py`) -- review the
generated `inspect` output against your actual schema before trusting
it in production.

"""sql_effect(): the read/write classification every SQL-aware analyzer shares."""

from __future__ import annotations

import json
import textwrap
import time

import pytest

from legacy2mcp.analysis.analyzers.common import sql_effect
from legacy2mcp.cli import main


@pytest.mark.parametrize("sql, expected", [
    ("SELECT * FROM orders", ("read", "orders", "SELECT")),
    ("DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH o AS (SELECT id FROM orders) SELECT * FROM o", ("read", "orders", "WITH")),
    ("SELECT * FROM t WITH (NOLOCK)", ("read", "t", "SELECT")),
])
def test_plain_statements_and_read_only_ctes(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql, expected", [
    ("select*from orders", ("read", "orders", "SELECT")),
    ("SELECT(id) FROM orders", ("read", "orders", "SELECT")),
    ("SELECT'x' FROM orders", ("read", "orders", "SELECT")),
    ('SELECT"id" FROM orders', ("read", "orders", "SELECT")),
    ("SELECT/*+ INDEX(orders) */ * FROM orders", ("read", "orders", "SELECT")),
    ("UPDATE[orders] SET paid = 1", ("write", "orders", "UPDATE")),
    ("UPDATE`orders` SET paid = 1", ("write", "orders", "UPDATE")),
    ("INSERT/*+ APPEND */INTO orders VALUES (1)", ("write", "orders", "INSERT")),
    ("DELETE/**/FROM orders", ("write", "orders", "DELETE")),
    ("DELETE--old rows\nFROM orders", ("write", "orders", "DELETE")),
    ("WITH[old] AS (SELECT id FROM src) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT 1; DELETE/**/FROM orders", ("write", "orders", "DELETE")),
    ("SET NOCOUNT ON; UPDATE[orders] SET paid = 1", ("write", "orders", "UPDATE")),
])
def test_a_keyword_without_a_space_after_it(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("text", ["select('id')", "select(option)", "update('orders')", "delete(order)", "create-order"])
def test_a_function_call_is_not_sql(text):
    assert sql_effect(text) is None


@pytest.mark.parametrize("sql, expected", [
    ("WITH old AS (SELECT id FROM orders) DELETE FROM invoices USING old", ("write", "invoices", "DELETE")),
    ("with s as (select 1) insert into audit select * from s", ("write", "audit", "INSERT")),
    ("WITH s AS (SELECT id FROM src) UPDATE orders SET paid = 1", ("write", "orders", "UPDATE")),
    ("WITH s AS (SELECT id FROM src) MERGE INTO orders USING s ON 1 = 1", ("write", "orders", "MERGE")),
    ("WITH a AS (SELECT 1), b(x) AS (SELECT 2) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH RECURSIVE t AS (SELECT 1 UNION ALL SELECT 2) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH t AS NOT MATERIALIZED (SELECT 1) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH [old rows] AS (SELECT id FROM src) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH `old` AS (SELECT id FROM src) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH s AS (SELECT ')' FROM src) DELETE FROM orders", ("write", "orders", "DELETE")),
    # PostgreSQL: the CTE itself writes, whatever the main statement does
    ("WITH gone AS (DELETE FROM orders RETURNING id) SELECT * FROM gone", ("write", "orders", "DELETE")),
])
def test_a_with_statement_that_writes_is_a_write(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql", [
    "WITH s AS (SELECT id FROM orders WHERE note = 'DELETE FROM x') SELECT * FROM s",
    "WITH s AS (SELECT id FROM orders /* DELETE FROM x */) SELECT * FROM s",
    "WITH s AS (SELECT id FROM orders) SELECT * FROM s FOR UPDATE",
    "WITH s AS (SELECT deleted, updated_at FROM orders) SELECT * FROM s",
    "WITH s AS (SELECT id FROM orders) (SELECT * FROM s)",
])
def test_write_words_that_are_not_statements_keep_a_cte_read_only(sql):
    assert sql_effect(sql) == ("read", "orders", "WITH")


def test_a_with_statement_that_cannot_be_followed_is_not_read_only():
    assert sql_effect("WITH s AS (SELECT id FROM orders") == ("unknown", "orders", "WITH")
    assert sql_effect("WITH {} AS (SELECT id FROM orders) DELETE FROM x") == ("unknown", "orders", "WITH")


@pytest.mark.parametrize("text", ["With order {} as requested", "with", "With love from us"])
def test_prose_starting_with_with_is_not_sql(text):
    assert sql_effect(text) is None


@pytest.mark.parametrize("sql, expected", [
    ("-- header\nSELECT * FROM orders", ("read", "orders", "SELECT")),
    ("/* header */ SELECT * FROM orders", ("read", "orders", "SELECT")),
    ("-- first\n/* second */\nSELECT * FROM orders", ("read", "orders", "SELECT")),
    ("/* header */ SELECT 1; SELECT * FROM users", ("read", "SELECT", "SELECT")),
    ("-- header\nWITH s AS (SELECT id FROM orders) SELECT * FROM s", ("read", "orders", "WITH")),
    ("/* only a comment */", None),
])
def test_leading_comments_do_not_hide_sql_effect(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("text", ["", ";", " ; ;", "; charset=utf-8", "text/html; charset=utf-8"])
def test_text_with_semicolons_that_is_not_sql(text):
    assert sql_effect(text) is None


def test_explain_analyze_with_nothing_after_it():
    assert sql_effect("EXPLAIN ANALYZE") == ("read", "EXPLAIN", "EXPLAIN")


@pytest.mark.parametrize("sql, expected", [
    ("EXPLAIN ANALYZE DELETE FROM orders", ("write", "orders", "DELETE")),
    ("explain analyze verbose update orders set paid = 1", ("write", "orders", "UPDATE")),
    ("EXPLAIN (ANALYZE, BUFFERS) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("EXPLAIN ANALYZE WITH s AS (SELECT 1) DELETE FROM orders", ("write", "orders", "DELETE")),
    # without ANALYZE the statement is planned, not run
    ("EXPLAIN DELETE FROM orders", ("read", "orders", "EXPLAIN")),
    ("EXPLAIN (ANALYZE FALSE, COSTS) DELETE FROM orders", ("read", "orders", "EXPLAIN")),
    ("EXPLAIN QUERY PLAN DELETE FROM orders", ("read", "orders", "EXPLAIN")),
    ("EXPLAIN ANALYZE SELECT * FROM orders", ("read", "orders", "EXPLAIN")),
])
def test_explain_is_a_write_only_when_it_runs_one(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql, expected", [
    ("SELECT * INTO backup FROM orders", ("write", "backup", "SELECT INTO")),
    ("SELECT * INTO [dbo.backup] FROM orders", ("write", "dbo.backup", "SELECT INTO")),
    ('SELECT * INTO "backup" FROM orders', ("write", "backup", "SELECT INTO")),
    ("SELECT max(id) INTO UNLOGGED TABLE backup FROM orders", ("write", "backup", "SELECT INTO")),
    ("SELECT * INTO {name} FROM orders", ("write", "SELECT INTO", "SELECT INTO")),
    ("WITH s AS (SELECT id FROM orders) SELECT * INTO backup FROM s", ("write", "backup", "SELECT INTO")),
    ("SELECT * INTO OUTFILE '/tmp/x' FROM orders", ("write", "OUTFILE", "SELECT INTO")),
    ("SELECT * FROM orders INTO OUTFILE '/tmp/x'", ("write", "OUTFILE", "SELECT INTO")),
])
def test_select_into_a_table_or_file_is_a_write(sql, expected):
    assert sql_effect(sql) == expected


TABLE_NAMES = [
    # as written, as reported
    ("[Order Archive]", "Order Archive"),
    ("dbo.[Order Archive]", "dbo.Order Archive"),
    ("[dbo].[Order Archive]", "dbo.Order Archive"),
    ("[dbo] . [Order Archive]", "dbo.Order Archive"),
    ("[srv].[shop]..[Order Archive]", "srv.shop..Order Archive"),
    ("[dbo].backup", "dbo.backup"),
    ("shop..backup", "shop..backup"),
    ('"Order Archive"', "Order Archive"),
    ('"dbo"."Order Archive"', "dbo.Order Archive"),
    ("`shop`.`Order Archive`", "shop.Order Archive"),
    ('UNLOGGED TABLE "Order Archive"', "Order Archive"),
    ("[Order-Archive]", "Order-Archive"),
    ("[2024 Orders]", "2024 Orders"),
    ("[Sheet1$]", "Sheet1$"),
    ("[Bob's orders]", "Bob's orders"),
    ("[Orders (old)]", "Orders (old)"),
    ("[a(b]", "a(b"),
    ("[a--b]", "a--b"),
    ("Übersicht", "Übersicht"),
    ("backup$1", "backup$1"),
    # Access, and a SQL Server filegroup
    ("backup IN 'C:\\b.mdb'", "backup"),
    ("[Order Archive] IN 'C:\\b.mdb'", "Order Archive"),
    ('[Order Archive] IN "C:\\b.mdb"', "Order Archive"),
    ("[Order Archive] IN '' [ODBC;DSN=x;]", "Order Archive"),
    ("[Order Archive] ON [Old data]", "Order Archive"),
    # a name that is filled in when the program runs
    ("[Order {year}]", "Order"),
    ("[{name}]", "SELECT INTO"),
    ("${name}", "SELECT INTO"),
    ("%s", "SELECT INTO"),
    ("[?]", "SELECT INTO"),
    # only the start of a name that could hold a password or HTML
    ("[Text;DATABASE=C:\\x;PWD=secret].[out.csv]", "Text"),
    ("[<img src=x>]", "SELECT INTO"),
    ("{{table}}", "SELECT INTO"),
    ("data_{{year}}", "data_"),
    ("%(table)s", "SELECT INTO"),
    ("archive_%s", "archive_"),
    ("archive_%(year)s", "archive_"),
    ("बैकअप", "बैकअप"),
    ("dbo--x\n.[Order Archive]", "dbo.Order Archive"),
    ('U&"Order Archive"', "Order Archive"),
    ('public.U&"Order Archive"', "public.Order Archive"),
    ("$(db).dbo.backup", "$(db).dbo.backup"),
    ("archive_$(year)", "archive_$(year)"),
    ("[a]]b]", "a]b"),
    ("[dbo].[a.b]", "dbo.a.b"),
    ("[dbo] /* x */ . /* y */ [Order Archive]", "dbo.Order Archive"),
    ("[Bob's\norders; old]", "Bob"),
    ("temp$hist", "temp$hist"),
    ("[Order Archive]ON[PRIMARY]", "Order Archive"),
    ("[Order Archive] ON [#old]", "Order Archive"),
]


@pytest.mark.parametrize("statement", [
    "SELECT * INTO {} FROM orders",
    "select id, total\n into {}\n from [Order Details] where id = 1;",
    "SELECT [a;b] INTO {} FROM (SELECT * FROM [x y]) q",
    "WITH s AS (SELECT id FROM orders) SELECT * INTO {} FROM s",
    "SELECT 1; SELECT * INTO {} FROM orders",
    "SELECT * INTO /* old */ {} -- new\nFROM orders",
])
@pytest.mark.parametrize("written, reported", TABLE_NAMES)
def test_select_into_is_a_write_however_the_table_is_written(statement, written, reported):
    assert sql_effect(statement.replace("{}", written)) == ("write", reported, "SELECT INTO")


@pytest.mark.parametrize("sql", [
    "SELECT * INTO [#recent] FROM orders",
    "SELECT * INTO [#my orders] FROM orders",
    "SELECT * INTO tempdb..#recent FROM orders",
    "SELECT * INTO tempdb..[#recent] FROM orders",
    'SELECT * INTO TEMP TABLE "my orders" FROM orders',
    "SELECT id INTO :last FROM orders",
    "SELECT tags[1], ARRAY['; DELETE FROM x'] FROM orders",
    "SELECT [unfinished INTO FROM orders",
])
def test_temporary_tables_and_text_in_brackets_stay_read_only(sql):
    assert sql_effect(sql)[0] == "read"


@pytest.mark.parametrize("sql, expected", [
    ("SELECT * INTO[Order Archive]FROM[Orders]", ("write", "Order Archive", "SELECT INTO")),
    ("SELECT [it's] FROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT note['it''s'] FROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT tags[1] FROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT [a\nFROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH [a;b] AS (SELECT 1) DELETE FROM orders", ("write", "orders", "DELETE")),
    ('SELECT * INTO"backup"FROM"orders"', ("write", "backup", "SELECT INTO")),
    ('SELECT * INTO [Order Archive] ON "PRIMARY" FROM"orders"', ("write", "Order Archive", "SELECT INTO")),
    ('SELECT * INTO backup"x" FROM orders', ("write", "backup", "SELECT INTO")),
    ("SELECT * INTO [backup FROM orders", ("write", "backup", "SELECT INTO")),
    ("SELECT DISTINCT[it's] INTO backup FROM orders", ("write", "backup", "SELECT INTO")),
    ("SELECT [Bob's\norders] INTO backup FROM orders", ("write", "backup", "SELECT INTO")),
    # PostgreSQL arrays, where the first `]` can be inside a string
    ("SELECT ARRAY [']']; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT ARRAY[[']']]; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT tags [length(']')] FROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT ARRAY [']'] AS a INTO backup FROM orders", ("write", "backup", "SELECT INTO")),
])
def test_a_bracket_does_not_hide_a_write(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("part", ["[", "[a", "[a]", "INTO [a", "INTO [a].", "a.", "{", "{{", "[a\n", "a IN '", "/*x*/", "--x\n", "ü", "\xa0", ".\xa0b", "$(a)", "U&", "INTO[x].", ".INTOQ", "INTOQी"])
def test_long_broken_sql_is_read_quickly(part):
    start = time.monotonic()
    sql_effect("SELECT * INTO " + part * 10_000 + " FROM orders")
    sql_effect("SELECT * INTO backup " + part * 10_000 + " FROM orders")
    sql_effect("SELECT * INTO backup" + part * 10_000 + " WHERE x")
    sql_effect("SELECT * INTO backup IN '" + part * 10_000 + "' WHERE x")
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("sql", [
    "SELECT * INTO #recent FROM orders",
    "SELECT * INTO TEMP recent FROM orders",
    "SELECT id INTO @last FROM orders",
    "SELECT id, total INTO a, b FROM orders",
    "SELECT 'moved INTO backup FROM x' FROM orders",
    "SELECT id FROM orders -- INTO backup FROM x",
    "Select items into cart",
])
def test_other_uses_of_into_stay_read_only(sql):
    assert sql_effect(sql)[0] == "read"


@pytest.mark.parametrize("sql, expected", [
    ("SELECT 1; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM src; /* purge */ DELETE FROM orders;", ("write", "orders", "DELETE")),
    ("WITH s AS (SELECT 1) SELECT * FROM s; DROP TABLE orders", ("write", "orders", "DROP")),
    ("INSERT INTO audit VALUES (1); DELETE FROM orders", ("write", "orders", "DELETE")),
    ("DELETE FROM orders; INSERT INTO audit VALUES (1)", ("write", "orders", "DELETE")),
    ("SELECT id FROM orders;", ("read", "orders", "SELECT")),
    ("SELECT id FROM orders; SELECT id FROM users", ("read", "orders", "SELECT")),
    ("SELECT id FROM orders WHERE note = '; DELETE FROM x'", ("read", "orders", "SELECT")),
    ("SELECT id FROM orders -- ; DELETE FROM x", ("read", "orders", "SELECT")),
    ("SELECT begin FROM orders; DELETE FROM orders", ("write", "orders", "DELETE")),
    # the DELETE is the trigger's body, not something this string runs
    ("CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; DELETE FROM b; END", ("write", "b", "CREATE")),
])
def test_the_most_dangerous_of_several_statements_is_reported(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql, expected", [
    ("BEGIN; DELETE FROM orders; COMMIT", ("write", "orders", "DELETE")),
    ("START TRANSACTION; INSERT INTO audit VALUES (1); DELETE FROM orders; COMMIT", ("write", "orders", "DELETE")),
    ("SET search_path TO shop; UPDATE orders SET paid = 1", ("write", "orders", "UPDATE")),
    ("SET @note = 'a;b'; INSERT INTO orders VALUES (@note)", ("write", "orders", "INSERT")),
    ("DECLARE @id INT = 1; DELETE orders WHERE id = @id", ("write", "DELETE", "DELETE")),
    ("USE shop; TRUNCATE orders", ("write", "TRUNCATE", "TRUNCATE")),
    ("USE shop; DROP TABLE orders", ("write", "orders", "DROP")),
    ("BEGIN; WITH s AS (SELECT 1) DELETE FROM orders; COMMIT", ("write", "orders", "DELETE")),
    ("BEGIN; EXPLAIN ANALYZE DELETE FROM orders; ROLLBACK", ("write", "orders", "DELETE")),
    # INTO can name a table or, in a block, a variable
    ("BEGIN SELECT total INTO t FROM orders; END;", ("unknown", "t", "SELECT INTO")),
    ('BEGIN; DELETE FROM "orders"; COMMIT', ("write", "orders", "DELETE")),
    # BEGIN with no semicolon of its own
    ("BEGIN DELETE FROM orders; COMMIT; END;", ("write", "orders", "DELETE")),
    ("BEGIN TRAN UPDATE orders SET paid = 1 COMMIT", ("write", "orders", "UPDATE")),
    ("SELECT 1; BEGIN DELETE FROM orders; END", ("write", "orders", "DELETE")),
    # a comment before the first statement
    ("-- purge\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("/* job 7; nightly */ BEGIN; DELETE FROM orders", ("write", "orders", "DELETE")),
    # the DELETE is the trigger's body
    (
        "SET x = 1; CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; DELETE FROM b; END",
        ("write", "CREATE", "CREATE"),
    ),
])
def test_a_write_after_an_unrecognised_first_statement_is_reported(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql", [
    "BEGIN",
    "BEGIN; COMMIT",
    "SET search_path TO shop",
    # the unrecognised statement could write, so the string isn't called a read
    "VACUUM orders; SELECT * FROM orders",
    "BEGIN; SELECT * FROM orders; COMMIT",
    "SET @note = '; DELETE FROM orders'; COMMIT",
    "BEGIN; -- DELETE FROM orders",
])
def test_an_unrecognised_first_statement_without_a_write_stays_unclassified(sql):
    assert sql_effect(sql) is None


@pytest.mark.parametrize("text", [
    "Login failed; update your password",
    "Not saved; insert a disk and retry",
    "Please wait; create an account; delete the old one",
    "Begin update of the catalogue",
    "Done; drop the file here",
])
def test_prose_with_a_write_verb_after_a_semicolon_is_not_sql(text):
    assert sql_effect(text) is None


@pytest.mark.parametrize("sql, expected", [
    ("SET NOCOUNT ON DELETE FROM orders", ("write", "orders", "DELETE")),
    ("set nocount on\nupdate orders set paid = 1", ("write", "orders", "UPDATE")),
    ("SET NOCOUNT, XACT_ABORT ON DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SET IDENTITY_INSERT orders ON INSERT INTO orders (id) VALUES (1)", ("write", "orders", "INSERT")),
    ("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SET ROWCOUNT 100 DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SET @id = 5 DELETE FROM orders WHERE id = @id", ("write", "orders", "DELETE")),
    ("DECLARE @id INT = 5 DELETE FROM orders WHERE id = @id", ("write", "orders", "DELETE")),
    ("SET NOCOUNT ON -- quiet\nDROP TABLE orders", ("write", "orders", "DROP")),
    ("SET NOCOUNT ON SET XACT_ABORT ON DELETE FROM orders", ("write", "orders", "DELETE")),
    ("BEGIN TRAN SET NOCOUNT ON DELETE FROM orders COMMIT", ("write", "orders", "DELETE")),
    # the most dangerous one, wherever it is
    ("SET NOCOUNT ON INSERT INTO audit VALUES (1) DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SET NOCOUNT ON SELECT id FROM src DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SET NOCOUNT ON INSERT audit SELECT id FROM src", ("write", "src", "INSERT")),
    ("SET NOCOUNT ON DELETE FROM orders; SELECT 1", ("write", "orders", "DELETE")),
    ("SELECT 1; SET NOCOUNT ON DELETE FROM orders", ("write", "orders", "DELETE")),
    # the table of the SELECT isn't the one deleted from
    ("SET NOCOUNT ON DELETE orders WHERE id = 1 SELECT id FROM audit", ("write", "DELETE", "DELETE")),
    ("SET NOCOUNT ON SELECT * INTO backup FROM orders", ("unknown", "backup", "SELECT INTO")),
    # the DELETE is the procedure's body
    ("SET ANSI_NULLS ON CREATE PROCEDURE p AS DELETE FROM b", ("write", "CREATE", "CREATE")),
])
def test_a_write_after_a_tsql_set_or_declare_needs_no_semicolon(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql", [
    "SET NOCOUNT ON",
    "SET NOCOUNT ON SELECT * FROM orders",
    "SET NOCOUNT ON -- DELETE FROM orders",
    "SET @delete = 1 SELECT @delete FROM orders",
    "SET @c = CURSOR FOR SELECT id FROM orders FOR UPDATE OPEN @c SET @n = 1",
    # prose
    "Set the filter, then delete from the list",
    "Set focus on delete from the menu",
    "Declare a value and update the set",
])
def test_a_set_or_declare_without_a_write_stays_unclassified(sql):
    assert sql_effect(sql) is None


@pytest.mark.parametrize("sql, expected", [
    ("SELECT 1\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("select id from audit\r\n  delete from orders where id = 1", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit -- list\nUPDATE orders SET paid = 1", ("write", "orders", "UPDATE")),
    ("SELECT 1\nDELETE TOP (10) FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM orders FOR UPDATE\nUPDATE orders SET paid = 1", ("write", "orders", "UPDATE")),
    ("SELECT id FROM audit -- clean up all\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit /* first, */\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit -- purge all\nEXEC purge_orders", ("unknown", "purge_orders", "EXEC")),
    ("SELECT 'a, -- b'\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id, 'x'\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT 1\nINSERT audit EXEC list_orders", ("write", "INSERT", "INSERT")),
    ("SET NOCOUNT ON\nINSERT #t EXEC load_rows\nSELECT * FROM #t", ("write", "INSERT", "INSERT")),
    ("SET NOCOUNT ON INSERT audit (id, name) EXEC list_orders", ("write", "INSERT", "INSERT")),
    ("SELECT id FROM #old DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit WHERE kind = 'x'\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit\nTRUNCATE TABLE orders", ("write", "orders", "TRUNCATE")),
    ("SELECT id FROM a UNION SELECT id FROM b\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("WITH s AS (SELECT 1 AS id) SELECT id FROM s\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM [audit log]\nDELETE FROM [orders]", ("write", "orders", "DELETE")),
    ("SELECT REPLACE(name, 'a', 'b') FROM audit\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT id FROM audit\nEXEC purge_orders @days = 30", ("unknown", "purge_orders", "EXEC")),
    # the most dangerous one, wherever it is
    ("SELECT 1\nINSERT INTO audit VALUES (1)\nDELETE FROM orders\nSELECT 2", ("write", "orders", "DELETE")),
    ("SELECT * INTO backup FROM audit\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT 1; SELECT 2\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("USE shop\nDELETE FROM orders", ("write", "orders", "DELETE")),
    ("USE [my shop] DELETE FROM orders", ("write", "orders", "DELETE")),
    ("use shop\nset nocount on\nupdate orders set paid = 1", ("write", "orders", "UPDATE")),
    ("USE shop\nSELECT 1\nEXEC purge_orders", ("unknown", "purge_orders", "EXEC")),
    # the DELETE is the procedure's body
    ("USE shop\nCREATE PROCEDURE p AS DELETE FROM b", ("write", "CREATE", "CREATE")),
])
def test_a_write_after_a_query_or_use_needs_no_semicolon(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("sql", [
    "SELECT id\nFROM orders\nFOR UPDATE",
    "SELECT id FROM orders FOR\n  UPDATE OF orders",
    "SELECT id FROM orders -- then\n-- DELETE FROM orders",
    "SELECT id FROM orders WHERE note = '\nDELETE FROM orders'",
    'SELECT "\nDELETE FROM orders" FROM orders',
    "SELECT id FROM orders WHERE id IN (\nSELECT id FROM b)",
    # functions, names and hints that share a write's keyword
    "SELECT id,\nREPLACE (name, 'a', 'b') FROM orders UNION SELECT 1, 'x'",
    "SELECT TRUNCATE (price, 2) total",
    "SELECT a.id FROM orders a INNER MERGE JOIN b ON a.id = b.id UNION SELECT 1",
    "SELECT id,\ndelete\nFROM orders",
    "SELECT DELETE FROM orders",
    "SELECT id, -- don't\ndelete\nFROM orders",
    "SELECT id FROM orders FOR\n\n  UPDATE\nUNION SELECT 1 SET",
    "SELECT id AS [TO DELETE FROM LIST] FROM orders",
    "SELECT id FROM orders # then DELETE FROM b by hand",
    "SELECT o.delete, @update FROM orders o",
    # prose
    "Select rows to delete from the list",
    "Select a file, then update the set",
])
def test_a_query_with_a_write_keyword_in_it_is_still_a_read(sql):
    assert sql_effect(sql)[0] == "read"


@pytest.mark.parametrize("text", [
    "USE shop",
    "USE shop\nSELECT id FROM orders",
    "USE shop -- DELETE FROM orders",
    "Use the form to delete from the list",
    "Use this to update the set",
    "Use your keyboard\nDelete from the list",
])
def test_use_without_a_write_stays_unclassified(text):
    assert sql_effect(text) is None


@pytest.mark.parametrize("sql, expected", [
    (r"\nDELETE FROM orders", ("write", "orders", "DELETE")),
    (r"SELECT 1\r\n\tDELETE FROM orders", ("write", "orders", "DELETE")),
    (r"SET NOCOUNT ON\nDELETE FROM orders", ("write", "orders", "DELETE")),
    (r"-- old ones\nDELETE FROM orders", ("write", "orders", "DELETE")),
    (r"SELECT\nid\nFROM\norders", ("read", "orders", "SELECT")),
    (r"SELECT id FROM orders WHERE note = 'a\nDELETE FROM b'", ("read", "orders", "SELECT")),
    (r"EXEC purge_orders -- see C:\new\docs", ("unknown", "purge_orders", "EXEC")),
    (r"SELECT id FROM orders -- a\\nDELETE FROM b", ("read", "orders", "SELECT")),
])
def test_a_line_break_written_as_an_escape_is_whitespace(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("text", [
    "SELECT 1 " + "\nUPDATE a" * 20_000,
    "SELECT 1 " + "INSERT a " * 20_000,
    "SELECT 1 " + "\nMERGE a" * 20_000,
    "SELECT 1 " + "update a set b = 1 " * 10_000,
    "SELECT 1 " + "EXEC a " * 20_000,
    "SELECT " + "REPLACE (a), " * 20_000,
    "SELECT " + "[a DELETE " * 20_000,
    "SELECT 1" + " " * 100_000 + "UPDATE" + " " * 100_000,
    "USE " + "a." * 50_000,
    "SELECT " + "(" * 50_000,
    "\\" * 100_000,
])
def test_a_long_query_with_many_write_keywords_is_read_quickly(text):
    start = time.process_time()
    sql_effect(text)
    assert time.process_time() - start < 5


@pytest.mark.parametrize("sql, expected", [
    ("CALL purge_orders()", ("unknown", "purge_orders", "CALL")),
    ("call shop.purge_orders(%s, %s)", ("unknown", "shop.purge_orders", "CALL")),
    ("call purge(1)", ("unknown", "purge", "CALL")),
    ("CALL purge", ("unknown", "purge", "CALL")),
    ('CALL "Purge Orders"(1)', ("unknown", "Purge Orders", "CALL")),
    ("{call purge_orders(?)}", ("unknown", "purge_orders", "CALL")),
    ("{ ? = call shop.purge(?, ?) }", ("unknown", "shop.purge", "CALL")),
    ("{call purge}", ("unknown", "purge", "CALL")),
    ("EXEC PurgeOrders", ("unknown", "PurgeOrders", "EXEC")),
    ("exec dbo.PurgeOrders @days = 30", ("unknown", "dbo.PurgeOrders", "EXEC")),
    ("exec PurgeOrders @days", ("unknown", "PurgeOrders", "EXEC")),
    ("Execute [dbo].[Purge Orders] 'all', 1", ("unknown", "dbo.Purge Orders", "EXECUTE")),
    ("EXEC @result = purge_orders ?", ("unknown", "purge_orders", "EXEC")),
    ("EXEC sp_executesql N'DELETE FROM orders'", ("unknown", "sp_executesql", "EXEC")),
    ("EXEC ('DELETE FROM ' + @name)", ("unknown", "EXEC", "EXEC")),
    ("EXEC @procedure", ("unknown", "EXEC", "EXEC")),
    # next to other statements, with and without a semicolon
    ("SELECT 1; EXEC purge_orders", ("unknown", "purge_orders", "EXEC")),
    ("CALL purge_orders(); SELECT * FROM orders", ("unknown", "purge_orders", "CALL")),
    ("SET NOCOUNT ON EXEC purge_orders", ("unknown", "purge_orders", "EXEC")),
    ("SET NOCOUNT ON; EXEC purge_orders @days = 30", ("unknown", "purge_orders", "EXEC")),
    ("SET @sql = 'DELETE FROM orders' EXEC (@sql)", ("unknown", "EXEC", "EXEC")),
    ("BEGIN TRAN EXEC purge_orders COMMIT", ("unknown", "purge_orders", "EXEC")),
    # a write that can be read from the string is still the one reported
    ("EXEC log_run; DELETE FROM orders", ("write", "orders", "DELETE")),
    ("INSERT INTO audit EXEC list_orders", ("write", "audit", "INSERT")),
])
def test_a_stored_procedure_call_is_unknown_not_a_read(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("text", [
    "Call the support team",
    "Call support",
    "call failed",
    "call",
    "Execute order 66",
    "execute query",
    "exec failed: no such file",
    "EXEC format error",
    "EXECUTE IMMEDIATE 'DELETE FROM orders'",  # dynamic SQL, which each analyzer reports itself
    "Executing purge_orders",
    "executed (3 rows)",
    "{called: true}",
    "SET @exec = 1",
])
def test_prose_about_calls_is_not_a_stored_procedure_call(text):
    assert sql_effect(text) is None


def test_a_long_text_after_a_call_keyword_is_read_quickly():
    start = time.perf_counter()
    for text in ("EXEC " + "a." * 20_000, "CALL " + "a" * 40_000 + " b", "{call " + "a .." * 10_000,
                 "SET NOCOUNT ON " + "EXEC a " * 5_000):
        sql_effect(text)
    assert time.perf_counter() - start < 10


@pytest.mark.parametrize("sql, sequence", [
    # SQL Server, Db2, Firebird, MariaDB
    ("SELECT NEXT VALUE FOR dbo.OrderSeq", "dbo.OrderSeq"),
    ("select next value for order_seq as id", "order_seq"),
    ("SELECT NEXT VALUE FOR [dbo].[Order Seq]", "dbo.Order Seq"),
    ("SELECT NEXT\n  VALUE /* one */ FOR\torder_seq FROM orders", "order_seq"),
    ("SELECT NEXTVAL FOR order_seq FROM sysibm.sysdummy1", "order_seq"),
    ("SELECT NEXT VALUE FOR json.order_seq", "json.order_seq"),
    ("SELECT NEXTVAL FOR xml.order_seq FROM sysibm.sysdummy1", "xml.order_seq"),
    # Oracle
    ("SELECT order_seq.NEXTVAL FROM dual", "order_seq"),
    ("select app.order_seq.nextval from dual", "app.order_seq"),
    ('SELECT "ORDER_SEQ".nextval FROM dual', "ORDER_SEQ"),
    ("SELECT order_seq.NEXTVAL INTO :id FROM dual", "order_seq"),
    ("BEGIN SELECT order_seq.NEXTVAL INTO v FROM dual; END;", "order_seq"),
    ("SELECT {seq}.NEXTVAL FROM dual", "NEXT VALUE"),
    # PostgreSQL
    ("SELECT nextval('order_seq')", "order_seq"),
    ("SELECT pg_catalog.nextval ('app.order_seq'::regclass)", "app.order_seq"),
    ("SELECT nextval('\"OrderSeq\"')", "OrderSeq"),
    ("SELECT setval('order_seq', 1)", "order_seq"),
    ("SELECT setval(pg_get_serial_sequence('orders', 'id'), 1)", "NEXT VALUE"),
    ("SELECT nextval(%s)", "NEXT VALUE"),
    ("SELECT nextval(E'order_seq')", "NEXT VALUE"),
    ("SELECT nextval('order' || '_seq')", "NEXT VALUE"),
    ("SELECT nextval('no name; here')", "NEXT VALUE"),
    ("WITH n AS (SELECT nextval('order_seq') AS id) SELECT id FROM n", "order_seq"),
    ("SELECT id FROM orders WHERE id > (SELECT nextval('order_seq'))", "order_seq"),
    ("EXPLAIN ANALYZE SELECT nextval('order_seq')", "order_seq"),
    # Firebird
    ("SELECT GEN_ID(g_orders, 1) FROM RDB$DATABASE", "g_orders"),
    ('SELECT GEN_ID("G_ORDERS", 10) FROM RDB$DATABASE', "G_ORDERS"),
    ("SELECT gen_id(g_orders, ?) FROM RDB$DATABASE", "g_orders"),
    ("SELECT GEN_ID(g_orders, 0), GEN_ID(g_lines, 1) FROM RDB$DATABASE", "g_lines"),
    ("SELECT 1; SELECT nextval('order_seq')", "order_seq"),
])
def test_a_query_that_moves_a_sequence_is_a_write(sql, sequence):
    assert sql_effect(sql) == ("write", sequence, "NEXT VALUE")


@pytest.mark.parametrize("sql", [
    "SELECT currval('order_seq')",
    "SELECT order_seq.CURRVAL FROM dual",
    "SELECT PREVIOUS VALUE FOR order_seq FROM sysibm.sysdummy1",
    "SELECT last_value FROM order_seq",
    "SELECT GEN_ID(g_orders, 0) FROM RDB$DATABASE",  # only looks at the value
    "SELECT GEN_ID( g_orders , 0 ) FROM RDB$DATABASE",
    "SELECT max(id) + 1 AS nextval FROM orders",
    "SELECT nextval FROM counters",
    "SELECT nextval FROM counters WHERE id = nextval FOR UPDATE",
    "SELECT my_gen_id(g_orders, 1) FROM orders",
    "SELECT id FROM orders WHERE note = 'NEXT VALUE FOR order_seq'",
    "SELECT id FROM orders -- nextval('order_seq')",
    "EXPLAIN SELECT nextval('order_seq')",  # only planned
])
def test_a_query_that_only_looks_at_a_sequence_is_a_read(sql):
    assert sql_effect(sql)[0] == "read"


@pytest.mark.parametrize("sql, expected", [
    ("INSERT INTO orders VALUES (nextval('order_seq'))", ("write", "orders", "INSERT")),
    ("SELECT order_seq.NEXTVAL AS id INTO backup FROM orders", ("write", "backup", "SELECT INTO")),
    ("SELECT nextval('order_seq'); DELETE FROM orders", ("write", "orders", "DELETE")),
    ("SELECT nextval('order_seq'); UPDATE orders SET paid = 1", ("write", "orders", "UPDATE")),
    ("SELECT nextval('order_seq'); INSERT INTO orders VALUES (1)", ("write", "orders", "INSERT")),
])
def test_a_table_write_is_named_before_the_sequence_it_uses(sql, expected):
    assert sql_effect(sql) == expected


@pytest.mark.parametrize("piece", [
    "GEN_ID(", "GEN_ID(a,", "GEN_ID(a, 0) ", ".nextval", ". nextval ", "nextval ", "next value ", "a.",
    "NEXT VALUE FOR ", "nextval(", "'", '"a".', " ",
])
def test_a_long_query_with_sequence_words_is_read_quickly(piece):
    start = time.perf_counter()
    sql_effect("SELECT " + piece * (60_000 // len(piece)) + " x")
    assert time.perf_counter() - start < 5


def _analyze(tmp_path, name, source):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / name).write_text(textwrap.dedent(source), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["analyze", str(repo), "--no-ai", "--out", str(out)]) in (None, 0)
    return json.loads((out / "analysis.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name, grammar, source", [
    ("app.py", None, """
        from flask import Flask

        app = Flask(__name__)

        @app.get("/run")
        def run():
            cur = conn.cursor()
            cur.callproc("purge_orders", [30])
            return ""
    """),
    ("app.js", "tree_sitter_javascript", """
        const app = require("express")();
        app.get("/run", (req, res) => { db.run("CALL purge_orders()"); res.json({}); });
    """),
    ("Orders.java", "tree_sitter_java", """
        @RestController
        public class Orders {
          private Connection connection;
          @GetMapping("/run")
          public String run() { connection.prepareCall("{call purge_orders()}").execute(); return ""; }
        }
    """),
    ("Built.java", "tree_sitter_java", """
        @RestController
        public class Built {
          private Connection connection;
          @GetMapping("/run")
          public String run() { connection.prepareCall(sql).execute(); return ""; }
        }
    """),
    ("Orders.kt", "tree_sitter_kotlin", """
        import java.sql.Connection
        import org.springframework.web.bind.annotation.*

        @RestController
        class Orders(private val connection: Connection) {
            @GetMapping("/run")
            fun run(): String { connection.prepareCall("{call purge_orders()}").execute(); return "" }
        }
    """),
])
def test_a_route_that_calls_a_stored_procedure_is_not_exposed_by_default(tmp_path, name, grammar, source):
    if grammar:
        pytest.importorskip(grammar)
    analysis = _analyze(tmp_path, name, source)
    assert [f["risk"] for f in analysis["flows"]] == ["low_risk_write"]
    assert analysis["tools"] and not any(t["include"] for t in analysis["tools"])


@pytest.mark.parametrize("sql", [
    "BEGIN; DELETE FROM orders; COMMIT",
    "SELECT nextval('order_seq')",
    "SET search_path TO shop; UPDATE orders SET paid = 1",
    "SET NOCOUNT ON DELETE FROM orders",
    "SELECT 1\\nDELETE FROM orders",
    "USE shop\\nDELETE FROM orders",
    "\\nDELETE FROM orders",
])
def test_a_javascript_route_with_a_write_after_begin_or_set_is_not_exposed_by_default(tmp_path, sql):
    pytest.importorskip("tree_sitter_javascript")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.js").write_text(textwrap.dedent(f"""
        const express = require("express");
        const app = express();
        app.get("/run", (req, res) => {{ db.run("{sql}"); res.json({{}}); }});
    """), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["analyze", str(repo), "--no-ai", "--out", str(out)]) in (None, 0)

    analysis = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    assert analysis["flows"] and analysis["tools"]
    assert [f["risk"] for f in analysis["flows"]] != ["read_only"]
    assert not any(t["include"] for t in analysis["tools"])


@pytest.mark.parametrize("call", [
    'db.exec("DELETE FROM orders")',
    'sequelize.query("DELETE FROM orders")',
    'knex.raw("DELETE FROM orders")',
    'db.none("DELETE FROM orders")',
    "sql`DELETE FROM orders`",
    "prisma.$queryRaw`DELETE FROM orders RETURNING id`",
    "db.delete(orders).where(eq(orders.id, 1))",
    'knex("orders").del().where({ id: 1 })',
    'trx("orders").where({ id: 1 }).del()',
    'db.deleteFrom("orders").execute()',
    'supabase.from("orders").delete().eq("id", 1)',
    "prisma.$transaction(async (tx) => { await tx.order.delete({ where: { id: 1 } }); })",
    "db.order.delete({ where: { id: 1 } })",
    'db.collection("orders").deleteMany({})',
    "db.dropDatabase()",
])
def test_a_javascript_route_that_deletes_through_any_sql_library_is_not_exposed_by_default(tmp_path, call):
    pytest.importorskip("tree_sitter_javascript")
    analysis = _analyze(tmp_path, "app.js", f"""
        const app = require("express")();
        app.get("/run", async (req, res) => {{ await {call}; res.json({{}}); }});
    """)
    assert [f["risk"] for f in analysis["flows"]] == ["high_risk"]
    assert analysis["tools"] and not any(t["include"] for t in analysis["tools"])


@pytest.mark.parametrize("sql", [
    "EXPLAIN ANALYZE DELETE FROM orders",
    "SELECT * INTO backup FROM orders",
    "SELECT * INTO [Order Archive] FROM orders",
    "SELECT * INTO [dbo].[Order Archive] FROM orders",
    "SELECT 1; DELETE FROM orders",
    "SELECT 1\\nDELETE FROM orders",
    "SELECT 1 EXEC purge_orders",
])
def test_a_route_with_a_hidden_write_is_not_exposed_by_default(tmp_path, sql):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(textwrap.dedent(f"""
        from flask import Flask

        app = Flask(__name__)

        @app.get("/run")
        def run():
            conn.execute("{sql}")
    """), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["analyze", str(repo), "--no-ai", "--out", str(out)]) in (None, 0)

    analysis = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    assert [f["risk"] for f in analysis["flows"]] != ["read_only"]
    assert not any(t["include"] for t in analysis["tools"])


def test_a_route_that_deletes_through_a_cte_is_not_exposed_by_default(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(textwrap.dedent("""
        from flask import Flask

        app = Flask(__name__)

        @app.get("/purge")
        def purge():
            conn.execute("WITH old AS (SELECT id FROM orders) DELETE FROM orders WHERE id IN (SELECT id FROM old)")
    """), encoding="utf-8")
    (repo / "server.js").write_text(textwrap.dedent("""
        const app = require('express')();
        app.get('/purge-js', async (req, res) => {
          await db.query('WITH old AS (SELECT id FROM orders) DELETE FROM orders USING old');
          res.send('ok');
        });
    """), encoding="utf-8")
    out = tmp_path / "out"
    assert main(["analyze", str(repo), "--no-ai", "--out", str(out)]) in (None, 0)

    analysis = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    assert {f["name"]: f["risk"] for f in analysis["flows"]} == {
        "GET /purge": "high_risk", "GET /purge-js": "high_risk",
    }
    assert not any(t["include"] for t in analysis["tools"])

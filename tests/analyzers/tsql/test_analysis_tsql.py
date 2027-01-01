"""Tests for the T-SQL static analyzer."""

from __future__ import annotations

from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import default_analyzers
from legacy2mcp.analysis.analyzers.tsql import analyzer as tsql
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.risk import rules
from legacy2mcp.analysis.walk import SourceFile

FIXTURES = Path(__file__).parents[2] / "fixtures" / "analyze"


def analyze(text: str, rel: str = "payroll.sql"):
    return tsql.TSQLAnalyzer().analyze(SourceFile(path=Path(rel), rel=rel, language="tsql"), text)


def body_of(statements: str):
    """The function read from a procedure with these statements on line 2 onwards."""
    result = analyze(f"CREATE PROCEDURE dbo.p AS\n{statements}\nGO\n")
    assert result.module.parse_error is None
    return result.module.functions[0]


def effects(statements: str):
    return [(e.kind, e.op, e.verb, e.detail) for e in body_of(statements).side_effects]


def writes(statements: str):
    return [(verb, detail) for _, op, verb, detail in effects(statements) if op == "write"]


def flows_of(tmp_path: Path, files: dict[str, str]):
    for rel, text in files.items():
        (tmp_path / rel).write_text(text, encoding="utf-8")
    return {flow.entry_name: flow for flow in run_analysis(tmp_path).flows}


def test_registration():
    assert ("tsql",) in [a.languages for a in default_analyzers()]


def test_routines_triggers_and_parameters():
    result = analyze("""
CREATE OR ALTER PROC [sales].[Close Order];1
    @Id INT, @Amount DECIMAL(10, 2) = 0, @Note AS NVARCHAR(MAX) = NULL, @Done BIT OUTPUT
WITH EXECUTE AS OWNER, RECOMPILE
AS
SELECT 1
GO
create function dbo.fn_Total(@Id int) returns int begin return 1 end
go
CREATE TRIGGER dbo.trg_Orders ON [dbo].[Orders] INSTEAD OF INSERT, UPDATE AS
    UPDATE dbo.Totals SET n = n + 1
GO
""")

    assert result.module.parse_error is None
    assert [(e.kind, e.framework, e.name, e.handler, e.line) for e in result.entry_points] == [
        ("stored_procedure", "tsql", "sales.Close Order", "payroll.sql::sales.Close Order", 2),
        ("stored_procedure", "tsql", "dbo.fn_Total", "payroll.sql::dbo.fn_Total", 8),
        ("message_handler", "tsql", "trigger dbo.trg_Orders on dbo.Orders", "payroll.sql::dbo.trg_Orders", 10),
    ]
    assert [(p.name, p.type, p.required) for p in result.entry_points[0].params] == [
        ("Id", "INT", True), ("Amount", "DECIMAL(10,2)", False), ("Note", "NVARCHAR(MAX)", False),
        ("Done", "BIT", True),
    ]
    # The events in a trigger's header aren't statements.
    trigger = result.module.functions[2]
    assert [(e.verb, e.detail) for e in trigger.side_effects] == [("update", "dbo.Totals")]


def test_a_routine_ends_at_go_and_later_batches_are_not_its_code():
    result = analyze("CREATE PROC p AS SELECT a FROM t\nGO 1 -- once\nDELETE FROM dbo.Seed\nGO\n")

    assert [(e.op, e.detail) for f in result.module.functions for e in f.side_effects] == [("read", "t")]


def test_the_last_definition_in_a_file_wins():
    result = analyze("CREATE PROC dbo.P AS RETURN 0\nGO\nALTER PROC dbo.p AS DELETE FROM t\nGO\n")

    assert [(f.qualname, f.line) for f in result.module.functions] == [("dbo.p", 3)]
    assert len(result.entry_points) == 1


@pytest.mark.parametrize("statement, expected", [
    ("INSERT INTO dbo.Orders (id) VALUES (1)", [("insert", "dbo.Orders")]),
    ("INSERT Orders VALUES (1)", [("insert", "Orders")]),
    ("INSERT TOP (5) INTO Orders SELECT 1", [("insert", "Orders")]),
    ("UPDATE TOP (5) PERCENT [Order Details] SET a = 1", [("update", "Order Details")]),
    ("DELETE FROM Payroll..Orders WHERE id = 1", [("delete", "Payroll..Orders")]),
    ("DELETE Orders", [("delete", "Orders")]),
    # An alias or a CTE stands for the table behind it.
    ("UPDATE o SET a = CASE WHEN 1 = 1 THEN 1 ELSE 2 END FROM dbo.Orders AS o", [("update", "dbo.Orders")]),
    ("DELETE FROM o FROM dbo.Lines l JOIN dbo.Orders o ON o.id = l.id", [("delete", "dbo.Orders")]),
    ("DELETE b FROM dbo.A a WITH (NOLOCK), dbo.B b", [("delete", "dbo.B")]),
    ("WITH d AS (SELECT * FROM dbo.Orders) DELETE FROM d WHERE n > 1", [("delete", "dbo.Orders")]),
    # A linked-server write is an ordinary db write.
    ("INSERT INTO [SRV].Bank.dbo.Inbound SELECT 1", [("insert", "SRV.Bank.dbo.Inbound")]),
    ("DELETE OPENQUERY(SRV, 'SELECT id FROM t')", [("delete", "SRV")]),
    ("INSERT INTO $(Db).dbo.Orders VALUES (1)", [("insert", "$(Db).dbo.Orders")]),
    ("SELECT * INTO dbo.Backup1 FROM dbo.Orders", [("into", "dbo.Backup1")]),
    ("DELETE FROM a OUTPUT deleted.id INTO dbo.Archive", [("delete", "a"), ("into", "dbo.Archive")]),
    ("SELECT NEXT VALUE FOR dbo.OrderSeq", [("next value", "dbo.OrderSeq")]),
    ("DECLARE @id INT = next value for [dbo].[Order Seq]", [("next value", "dbo.Order Seq")]),
    ("SET @id = NEXT /* one */ VALUE FOR OrderSeq", [("next value", "OrderSeq")]),
    ("INSERT INTO Orders VALUES (NEXT VALUE FOR OrderSeq)", [("insert", "Orders"), ("next value", "OrderSeq")]),
    ("TRUNCATE TABLE dbo.Staging", [("truncate", "dbo.Staging")]),
    ("DROP TABLE IF EXISTS dbo.Staging", [("drop", "dbo.Staging")]),
    ("CREATE UNIQUE INDEX ix ON dbo.Orders (id)", [("create", "dbo.Orders")]),
    ("ALTER TABLE dbo.Orders DROP COLUMN note", [("alter", "dbo.Orders")]),
    ("GRANT INSERT, DELETE ON dbo.Orders TO clerk", [("grant", "permissions")]),
    ("BULK INSERT dbo.Orders FROM 'orders.csv'", [("insert", "dbo.Orders")]),
])
def test_writes(statement, expected):
    assert writes(statement) == expected


@pytest.mark.parametrize("statement", [
    "INSERT INTO @t VALUES (1)",
    "INSERT INTO #t SELECT 1",
    "SELECT 1 AS a INTO #t",
    "UPDATE x SET a = 1 FROM #t AS x",
    "DROP TABLE IF EXISTS #t",
    "CREATE TABLE #t (id INT)",
    "MERGE #t AS t USING @s AS s ON 1 = 1 WHEN MATCHED THEN DELETE;",
    "IF UPDATE(Gross) PRINT 'changed'",
    "UPDATE STATISTICS dbo.Orders",
    "SELECT 1 OPTION (MERGE JOIN)",
    "DECLARE c CURSOR FOR SELECT id FROM t FOR UPDATE",
    "-- DELETE FROM t\n/* outer /* DELETE FROM t */ DELETE FROM t */ PRINT 'DELETE FROM t'",
    "SELECT [delete], \"update\" FROM t",
    "SELECT next, value FROM t",
    "PRINT 'NEXT VALUE FOR OrderSeq' -- NEXT VALUE FOR OrderSeq",
])
def test_not_a_write(statement):
    assert writes(statement) == []


def test_merge_with_a_delete_clause_is_high_risk():
    function = body_of("""MERGE INTO dbo.Rates AS r USING dbo.NewRates AS n ON n.id = r.id
WHEN MATCHED THEN UPDATE SET r.v = n.v
WHEN NOT MATCHED THEN INSERT (id) VALUES (n.id)
WHEN NOT MATCHED BY SOURCE THEN DELETE;""")

    assert [(e.op, e.verb, e.detail, e.line) for e in function.side_effects] == [
        ("write", "merge", "dbo.Rates", 2),
        ("read", "select", "dbo.NewRates", 2),
        ("write", "delete", "dbo.Rates", 5),
    ]
    assert rules.classify_effect(function.side_effects[-1])[0] == rules.HIGH


def test_a_procedure_that_hands_out_a_number_is_not_read_only(tmp_path):
    flows = flows_of(tmp_path, {"a.sql": "CREATE PROCEDURE dbo.NextId AS\nSELECT NEXT VALUE FOR dbo.OrderSeq\nGO\n"})
    flow = flows["dbo.NextId"]
    assert flow.risk == rules.LOW
    assert [(r.text, r.where) for r in flow.reasons] == [("writes dbo.OrderSeq", "a.sql:2")]


@pytest.mark.parametrize("statement, tables", [
    ("SELECT * FROM a x, dbo.b AS y JOIN c ON 1 = 1", ["a", "dbo.b", "c"]),
    ("SELECT * FROM Orders (NOLOCK)", ["Orders"]),
    ("SELECT * FROM (SELECT id FROM a) d CROSS APPLY dbo.fn_Lines(d.id)", ["a"]),
    ("WITH d AS (SELECT * FROM a) SELECT * FROM d", ["a"]),
    ("WITH d AS (SELECT * FROM a), e (id) AS (SELECT id FROM d) SELECT * FROM e JOIN b ON 1 = 1", ["a", "b"]),
    ("REVOKE SELECT ON a FROM clerk", []),
    ("FETCH NEXT FROM cur INTO @id", []),
    ("SELECT id FROM a ORDER BY id OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY SELECT id FROM b", ["a", "b"]),
    ("SELECT * FROM inserted i JOIN @t t ON 1 = 1", []),
    ("SELECT value FROM STRING_SPLIT(@s, ',')", []),
])
def test_reads(statement, tables):
    assert [e for e in effects(statement) if e[1] == "read"] == [
        ("db", "read", "select", table) for table in tables]


@pytest.mark.parametrize("statement, call", [
    ("EXEC (@sql)", "EXEC (...)"),
    ("EXECUTE (N'SELECT 1 FROM ' + @t) AT SRV", "EXEC (...)"),
    ("EXEC sp_executesql @sql, N'@id INT', @id = 1", "sp_executesql"),
    ("EXEC @rc = sys.sp_executesql @stmt = @sql", "sys.sp_executesql"),
    ("EXEC @proc @id = 1", "EXEC @proc"),
    ("SELECT * FROM OPENQUERY(SRV, 'SELECT 1')", "OPENQUERY"),
])
def test_dynamic_sql_is_never_read_only(statement, call):
    (effect,) = [e for e in body_of(statement).side_effects if e.op != "read"]

    assert (effect.kind, effect.op, effect.verb, effect.call) == ("db", "unknown", "dynamic sql", call)
    assert rules.classify_effect(effect) == (
        rules.LOW, f"runs dynamic SQL ({call}); verify its effects"
    )


def test_literal_dynamic_sql_also_reports_what_it_shows():
    function = body_of("EXEC sp_executesql\n    N'DELETE FROM dbo.Orders\nWHERE id = @id;\nEXEC dbo.usp_Log', N'@id INT', 1")

    assert [(e.op, e.verb, e.detail, e.line) for e in function.side_effects] == [
        ("unknown", "dynamic sql", "", 2),
        ("write", "delete", "dbo.Orders", 3),
        ("unknown", "stored procedure", "dbo.usp_Log", 5),
    ]
    assert function.call_sites == {"dbo.usp_Log": 5}


def test_literal_dynamic_sql_that_cannot_be_read_is_still_flagged():
    assert effects("EXEC ('SELECT ''oops')") == [("db", "unknown", "dynamic sql", "")]


@pytest.mark.parametrize("statement", [
    "EXEC msdb.dbo.sp_send_dbmail @recipients = N'a@example.com'",
    "EXEC msdb..sp_send_dbmail N'Payroll'",
    "EXEC master.dbo.xp_sendmail 'a@example.com'",
])
def test_database_mail_is_email(statement):
    (effect,) = body_of(statement).side_effects

    assert (effect.kind, effect.op) == ("email", "write")


@pytest.mark.parametrize("name", ["xp_cmdshell", "master..xp_cmdshell", "[master].[dbo].[XP_CMDSHELL]"])
def test_xp_cmdshell_is_a_high_risk_process(name):
    (effect,) = body_of(f"EXEC @rc = {name} 'net use Z: secret-password'").side_effects

    assert (effect.kind, effect.op, effect.verb) == ("process", "write", "xp_cmdshell")
    assert rules.classify_effect(effect) == (
        rules.HIGH, "runs a program outside the analyzed code; verify its effects"
    )
    # A command line can hold a password, so it stays out of the report.
    assert "secret" not in repr(effect)


@pytest.mark.parametrize("open_args, expected", [
    ("'open', NULL, 'GET', 'https://api.example.com/rates', false", ("read", "get", "https://api.example.com/rates")),
    ("'Open', NULL, 'POST', @url", ("write", "post", "")),
    ("'open', NULL, @method, @url", ("unknown", "open", "")),
])
def test_ole_automation_http(open_args, expected):
    assert effects(f"EXEC sp_OACreate 'WinHttp.WinHttpRequest.5.1', @h OUT\nEXEC sp_OAMethod @h, {open_args}\n"
                   "EXEC sp_OAMethod @h, 'send'") == [("http_out", *expected)]


def test_ole_automation_without_a_visible_request():
    assert effects("EXEC sp_OACreate 'MSXML2.XMLHTTP', @h OUT") == [("http_out", "unknown", "sp_oacreate", "")]
    # Any other COM object is code outside the database.
    assert effects("EXEC sp_OACreate @progid, @h OUT") == [("process", "write", "sp_oacreate", "")]


@pytest.mark.parametrize("declaration", [
    "PROCEDURE dbo.p @a INT",
    "FUNCTION dbo.f (@a INT) RETURNS INT",
    "FUNCTION dbo.f (@a INT) RETURNS TABLE (Id INT)",
])
def test_clr_routine_runs_outside_code(declaration):
    result = analyze(f"CREATE {declaration} AS EXTERNAL NAME Payroll.[Ns.Class].Run\nGO")

    assert [(e.kind, e.op, e.detail) for e in result.module.functions[0].side_effects] == [
        ("process", "write", "Payroll.Ns.Class.Run")]


def test_agent_job_steps(tmp_path):
    flows = flows_of(tmp_path, {
        "purge.sql": "CREATE PROCEDURE dbo.usp_Purge AS\nDELETE FROM dbo.Old\nGO\n",
        "jobs.sql": """
EXEC msdb.dbo.sp_add_job @job_name = N'Nightly'
EXEC msdb.dbo.sp_add_jobstep @job_name = N'Nightly', @step_name = N'purge', @command = N'
    EXEC dbo.usp_Purge'
EXEC msdb.dbo.sp_add_jobstep @job_id = @id, @step_name = N'no exec', @subsystem = N'TSQL', @command = N'dbo.usp_Purge'
EXEC msdb.dbo.sp_add_jobstep @job_id = @id, @step_name = N'shell', @subsystem = N'PowerShell', @command = N'rm x'
EXEC msdb.dbo.sp_add_jobstep @job_id = @id, @step_name = N'built', @command = @cmd
EXEC msdb.dbo.sp_add_jobstep @job_id = @id, @step_name = N'read', @command = N'SELECT 1 FROM dbo.Old'
GO
"""})
    jobs = {name: flow for name, flow in flows.items() if flow.entry_kind == "scheduled_job"}

    assert {name: flow.risk for name, flow in jobs.items()} == {
        "job Nightly / purge": rules.HIGH,
        "job Nightly / no exec": rules.HIGH,
        "job Nightly / shell": rules.LOW,
        "job Nightly / built": rules.LOW,
        "job Nightly / read": rules.READ_ONLY,
    }
    purge = jobs["job Nightly / purge"]
    assert purge.framework == "sql_agent"
    assert [(s.kind, s.line) for s in purge.steps] == [("enter", 3), ("call", 4), ("effect", 2)]
    assert [r.where for r in purge.reasons] == ["purge.sql:2"]
    assert [r.where for r in jobs["job Nightly / shell"].reasons] == ["jobs.sql:6"]


def test_exec_resolves_across_files_whatever_the_spelling(tmp_path):
    flows = flows_of(tmp_path, {
        "a.sql": "CREATE PROC dbo.Outer1 AS EXEC USP_Purge\nGO\nCREATE PROC dbo.Outer2 AS EXEC Payroll..[usp_purge]\nGO\n"
                 "CREATE PROC hr.Outer3 AS EXEC usp_Local\nGO\n",
        "b.sql": "CREATE PROC [dbo].[usp_Purge] AS DELETE FROM t\nGO\n",
        "c.sql": "CREATE PROC hr.usp_Local AS DELETE FROM t\nGO\nCREATE PROC dbo.usp_Local AS SELECT a FROM dbo.t\nGO\n",
    })

    assert {name: flows[name].functions[-1] for name in ("dbo.Outer1", "dbo.Outer2", "hr.Outer3")} == {
        "dbo.Outer1": "b.sql::dbo.usp_Purge",
        "dbo.Outer2": "b.sql::dbo.usp_Purge",
        "hr.Outer3": "c.sql::hr.usp_Local",
    }
    assert all(flows[f"{name}"].risk == rules.HIGH for name in ("dbo.Outer1", "dbo.Outer2", "hr.Outer3"))
    # The procedure is in the repo, so it isn't also reported as one that can't be seen.
    assert not any("not visible" in r.text for r in flows["dbo.Outer1"].reasons)


@pytest.mark.parametrize("call", ["dbo.usp_Missing", "SRV.Payroll.dbo.usp_Purge", "sp_start_job N'x'"])
def test_a_procedure_that_is_not_in_the_repo_is_not_read_only(tmp_path, call):
    flows = flows_of(tmp_path, {
        "a.sql": f"CREATE PROC dbo.Caller AS\nEXEC {call}\nGO\nCREATE PROC dbo.usp_Purge AS DELETE FROM t\nGO\n"})

    assert flows["dbo.Caller"].risk == rules.LOW
    (reason,) = flows["dbo.Caller"].reasons
    assert reason.where == "a.sql:2"
    assert "its effects are not visible here" in reason.text


def test_two_definitions_in_other_files_are_not_guessed_between(tmp_path):
    procedure = "CREATE PROC dbo.usp_Purge AS DELETE FROM t\nGO\n"
    flows = flows_of(tmp_path, {
        "a.sql": "CREATE PROC dbo.Caller AS EXEC dbo.usp_Purge\nGO\n", "b.sql": procedure, "c.sql": procedure})

    assert flows["dbo.Caller"].functions == ["a.sql::dbo.Caller"]
    assert flows["dbo.Caller"].risk == rules.LOW


@pytest.mark.parametrize("source, error", [
    ("CREATE PROC p AS\nSELECT 'unclosed\nGO", "Unterminated string at line 2"),
    ("CREATE PROC p AS\n/* unclosed /* */", "Unterminated comment at line 2"),
    ("CREATE PROC p AS SELECT [unclosed", "Unterminated name at line 1"),
    ("CREATE PROC p\n@a INT", "Incomplete declaration at line 1"),
    ("CREATE PROC p AS\nBEGIN\nDELETE FROM t\nGO", "Unclosed BEGIN at line 2"),
    ("CREATE PROC p AS\nDELETE FROM t\nEND\nGO", "Unexpected END at line 3"),
])
def test_parse_errors(source, error):
    assert analyze(source).module.parse_error == error


@pytest.mark.parametrize("piece", ["a.b(,", ", a AS (SELECT ", "FROM a(,", "DELETE a ("])
def test_unclosed_parentheses_do_not_stall_the_scan(piece):
    # When every `(` searched the rest of the file, this didn't finish within a minute.
    assert len(analyze("CREATE PROC p AS " + piece * 20_000).module.functions) == 1


def test_an_unbalanced_routine_keeps_what_was_read():
    result = analyze("CREATE PROC p AS BEGIN DELETE FROM t\nGO\nCREATE PROC q AS SELECT 1\nGO")

    assert result.module.parse_error
    assert [f.qualname for f in result.module.functions] == ["p", "q"]
    assert result.module.functions[0].side_effects[0].verb == "delete"


def test_blocks_that_are_not_begin_end():
    result = analyze("""CREATE PROC p AS
BEGIN TRY
    BEGIN TRAN
    BEGIN DISTRIBUTED TRANSACTION
    BEGIN DIALOG @h FROM SERVICE a TO SERVICE 'b'
    END CONVERSATION @h
    SELECT CASE WHEN 1 = 1 THEN 1 END
END TRY
BEGIN CATCH
    THROW
END CATCH
GO""")

    assert result.module.parse_error is None


def test_a_file_that_does_not_parse_does_not_stop_the_run(tmp_path):
    (tmp_path / "bad.sql").write_text("CREATE PROC dbo.a AS\nSELECT 'x\nGO\n", encoding="utf-8")
    (tmp_path / "good.sql").write_text("CREATE PROC dbo.b AS SELECT 1\nGO\n", encoding="utf-8")

    analysis = run_analysis(tmp_path)

    assert {m.path: bool(m.parse_error) for m in analysis.modules} == {"bad.sql": True, "good.sql": False}
    assert [e.name for e in analysis.entry_points] == ["dbo.b"]


def test_payroll_fixture_flows():
    analysis = run_analysis(FIXTURES / "tsql_payroll")
    flows = {flow.entry_name: flow for flow in analysis.flows}

    assert {name: flow.risk for name, flow in flows.items()} == {
        "dbo.fn_NetPay": rules.READ_ONLY,
        "dbo.usp_GetPayslip": rules.READ_ONLY,
        "dbo.usp_AddTimesheet": rules.LOW,
        "dbo.usp_SearchEmployees": rules.LOW,
        "trigger dbo.trg_Payslips_Audit on dbo.Payslips": rules.LOW,
        "job Nightly payroll / Archive files": rules.LOW,
        "dbo.usp_ExportToBank": rules.HIGH,
        "dbo.usp_NotifyPayrollTeam": rules.HIGH,
        "dbo.usp_PurgeDraftPayslips": rules.HIGH,
        "dbo.usp_RunPayroll": rules.HIGH,
        "job Nightly payroll / Run payroll": rules.HIGH,
    }
    assert "functions/fn_NetPay.sql::dbo.fn_NetPay" in flows["dbo.usp_GetPayslip"].functions
    # Stored procedures are proposed as tools; only read-only ones are ticked.
    assert len(analysis.tools) == 8
    assert {t.name for t in analysis.tools if t.include} == {"dbo_fn_net_pay", "dbo_usp_get_payslip"}


def test_every_payroll_reason_points_at_the_line_that_causes_it():
    root = FIXTURES / "tsql_payroll"
    run = next(f for f in run_analysis(root).flows if f.entry_name == "dbo.usp_RunPayroll")

    def source(where: str) -> str:
        path, _, line = where.rpartition(":")
        return (root / path).read_text(encoding="utf-8").splitlines()[int(line) - 1].strip()

    assert [(r.level, r.text, source(r.where)) for r in run.reasons] == [
        (rules.HIGH, "deletes dbo.Payslips records", "DELETE p"),
        (rules.LOW, "writes dbo.Payslips", "INSERT INTO dbo.Payslips (EmployeeId, PeriodEnd, Gross)"),
        (rules.HIGH, "sends email outside the system", "EXEC msdb.dbo.sp_send_dbmail"),
    ]

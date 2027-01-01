"""Saved Access queries that are in the repository as files. All of them are made up."""

from __future__ import annotations

import time

import pytest

from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.walk import walk

READ, LOW, HIGH = "read_only", "low_risk_write", "high_risk"
CLEAR = 'Operation =5\nOption =0\nBegin InputTables\n    Name ="Orders"\nEnd\nBegin OutputColumns\n    Expression ="Orders.*"\nEnd\ndbBoolean "ReturnsRecords" ="0"\n'
LIST = 'Operation =1\nOption =0\nBegin InputTables\n    Name ="Orders"\nEnd\nBegin OutputColumns\n    Expression ="Orders.Total"\nEnd\ndbBoolean "ReturnsRecords" ="-1"\n'
LAYOUT = (
    'dbBoolean "ReturnsRecords" ="-1"\ndbBinary "GUID" = Begin\n    0x00ff00ff00ff00ff\nEnd\nBegin\n    Begin\n'
    '        dbText "Name" ="Orders.Total"\n        dbInteger "ColumnWidth" ="2280"\n    End\nEnd\n'
)


def _sql(text, connect=""):
    """As Access writes it: in pieces, with line breaks and quotes escaped."""
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\015\\012")
    pieces = [text[i:i + 60] for i in range(0, len(text), 60)]
    while any(p.endswith("\\") or len(p) - len(p.rstrip("0123456789")) in (1, 2) and "\\" in p[-4:] for p in pieces[:-1]):
        pieces = [text]
    return 'dbMemo "SQL" =' + "\n    ".join(f'"{p}"' for p in pieces) + f'\ndbMemo "Connect" ="{connect}"\n' + LAYOUT


def _module(body, name="Desk"):
    return f'Attribute VB_Name = "{name}"\nOption Explicit\n{body}\n'


def _main(body):
    return _module(f"Sub Main()\n{body}\nEnd Sub")


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))


def _scan(root, files):
    _write(root, files)
    return run_analysis(root)


def _flow(analysis, name="Desk.Main"):
    flow, = (f for f in analysis.flows if f.entry_name == name)
    return flow


def _run(root, query, body='DoCmd.OpenQuery "Orders query"', **files):
    """The flow of a `Main` that runs one query."""
    return _flow(_scan(root, {"modules/Desk.bas": _main(body), "queries/Orders query.bas": query, **files}))


def _effects(analysis, path):
    module, = (m for m in analysis.modules if m.path == path)
    return {(e.op, e.verb, e.detail) for f in module.functions for e in f.side_effects}


def _query(root, text, name="q.bas", **files):
    analysis = _scan(root, {"modules/Desk.bas": _main("Beep"), f"queries/{name}": text, **files})
    return _effects(analysis, f"queries/{name}")


# -- what a query does --------------------------------------------------------


@pytest.mark.parametrize("operation,risk,verb", [
    ('1', READ, "SELECT"), ('2\nName ="Old orders"', LOW, "SELECT INTO"), ('3\nName ="Old orders"', LOW, "INSERT"),
    ('5', HIGH, "DELETE"), ('6', READ, "TRANSFORM"),
])
def test_the_operation_number_decides(tmp_path, operation, risk, verb):
    flow = _run(tmp_path, CLEAR.replace("=5", f"={operation}", 1) + LAYOUT)
    assert flow.risk == risk
    table = "Old orders" if "Name" in operation else "Orders"
    analysis = run_analysis(tmp_path)
    assert (("read" if risk == READ else "write"), verb, table) in _effects(analysis, "queries/Orders query.bas")


def test_the_flow_shows_the_query_and_its_table(tmp_path):
    flow = _run(tmp_path, CLEAR)
    assert any(step.function.endswith("::Orders query") for step in flow.steps if step.kind == "call")
    assert [(r.resource.rpartition(":")[2], r.op) for r in flow.resources] == [("Orders", "write")]
    assert any("deletes Orders records" in reason.text for reason in flow.reasons)


@pytest.mark.parametrize("number", ["0", "7", "9", "42"])
def test_an_unknown_operation_is_never_a_read(tmp_path, number):
    assert _run(tmp_path, LIST.replace("=1", f"={number}", 1)).risk == LOW


@pytest.mark.parametrize("sql,effect", [
    ("DELETE Orders.* FROM Orders;", ("write", "DELETE", "Orders")),
    ("DELETE DISTINCTROW Lines.*\nFROM Orders INNER JOIN Lines ON Orders.Id = Lines.Id;", ("write", "DELETE", "Lines")),
    ("UPDATE Orders INNER JOIN Prices ON Orders.Id = Prices.Id SET Prices.Amount = 1;", ("write", "UPDATE", "Prices")),
    ("UPDATE Orders AS o INNER JOIN Prices AS p ON o.Id = p.Id SET p.Amount = 1, p.Day = 2;", ("write", "UPDATE", "Prices")),
    ("UPDATE DISTINCTROW Orders SET Total = 0;", ("write", "UPDATE", "Orders")),
    ("INSERT INTO [Old Orders] ( Id )\nSELECT Id FROM Orders;", ("write", "INSERT", "Old Orders")),
    ("INSERT INTO [Old Orders] (Id, Total)\nVALUES (1, 2);", ("write", "INSERT", "Old Orders")),
    ("SELECT * INTO Backup FROM Orders;", ("write", "SELECT INTO", "Backup")),
    ("PARAMETERS [Which day] DateTime;\nDELETE * FROM Orders WHERE Day = [Which day];", ("write", "DELETE", "Orders")),
    ("SELECT * INTO [Backup (May)] FROM Orders;", ("write", "SELECT INTO", "Backup (May)")),
    ("PARAMETERS a Long;\nUPDATE Orders INNER JOIN Prices ON Orders.Id = Prices.Id SET Prices.Amount = a;", ("write", "UPDATE", "Prices")),
    ("DROP TABLE [Old Orders];", ("write", "DROP", "Old Orders")),
    ("DROP TABLE Backup;", ("write", "DROP", "Backup")),
    ("CREATE TABLE Backup (\n  Id LONG,\n  Label TEXT(50)\n);", ("write", "CREATE", "Backup")),
    ("SELECT * FROM Orders;", ("read", "SELECT", "Orders")),
    ("(SELECT Id FROM Orders) UNION (SELECT Id FROM Backup);", ("read", "SELECT", "Backup")),
    ("TRANSFORM\n  Sum(Total)\nSELECT Day FROM Orders GROUP BY Day PIVOT Shop;", ("read", "SELECT", "Orders")),
    ("SELECT Id FROM [Orders (old), all];", ("read", "SELECT", "Orders (old), all")),
])
@pytest.mark.parametrize("plain", [False, True])
def test_sql_as_a_property_and_as_a_file(tmp_path, sql, effect, plain):
    found = _query(tmp_path, sql, "q.sql") if plain else _query(tmp_path, _sql(sql))
    assert effect in found
    assert {op for op, _, _ in found} == {effect[0]}


def test_each_of_several_statements_names_its_table(tmp_path):
    """A pass-through query can hold more than one."""
    found = _query(tmp_path, _sql("INSERT INTO Log (Id) SELECT 1; DROP TABLE Orders;", connect="ODBC;"))
    assert {e for e in found if e[0] == "write"} == {("write", "INSERT", "Log"), ("write", "DROP", "Orders")}


def test_every_table_of_a_select_is_listed(tmp_path):
    sql = "SELECT * FROM (Orders AS o INNER JOIN Lines ON o.Id = Lines.Id) LEFT JOIN Shops ON Pick(o.A, Lines.B) = Shops.Id, Days WHERE 'FROM Secrets' = o.X"
    found = _query(tmp_path, _sql(sql))
    assert {table for op, _, table in found if op == "read"} == {"Orders", "Lines", "Shops", "Days"}
    assert ("unknown", "", "") in found  # `Pick` isn't in the repository


@pytest.mark.parametrize("query,effect", [
    ('Operation =4\nBegin InputTables\n    Name ="Orders"\n    Name ="Prices"\nEnd\nBegin OutputColumns\n    Name ="Prices.Amount"\n'
     '    Expression ="1"\nEnd\n', ("write", "UPDATE", "Prices")),
    ('Operation =4\nBegin InputTables\n    Name ="Old Orders"\n    Alias ="o"\n    Name ="Prices"\nEnd\nBegin OutputColumns\n'
     '    Name ="o.Total"\n    Expression ="1"\nEnd\n', ("write", "UPDATE", "Old Orders")),
    ('Operation =4\nBegin InputTables\n    Name ="Orders"\nEnd\nBegin OutputColumns\n    Name ="Total"\n    Expression ="1"\nEnd\n',
     ("write", "UPDATE", "Orders")),
    ('Operation =5\nBegin InputTables\n    Name ="Orders"\n    Name ="Lines"\nEnd\nBegin OutputColumns\n    Expression ="[Lines].*"\nEnd\n',
     ("write", "DELETE", "Lines")),
    ('Operation =5\nBegin InputTables\n    Name ="Orders"\n    Name ="Lines"\nEnd\n', ("write", "DELETE", "")),
])
def test_the_table_of_a_join_that_changes(tmp_path, query, effect):
    assert {e for e in _query(tmp_path, query) if e[0] == "write"} == {effect}


def test_a_long_text_goes_on_over_several_lines(tmp_path):
    query = 'dbMemo "SQL" ="SELECT Id FROM Orders WHERE Note = \\"a \\\\ b\\" AND X IN (1,\\015\\012"\n    "2) UNION SELECT Id FR"\n    "OM Lines;"\ndbMemo "Connect" =""\n'
    assert {table for _, _, table in _query(tmp_path, query)} == {"Orders", "Lines"}


# -- which query a name means -------------------------------------------------


@pytest.mark.parametrize("body", [
    'DoCmd.OpenQuery "Orders query"', 'DoCmd.OpenQuery ("ORDERS QUERY")', 'DoCmd.OpenQuery QueryName:="Orders query", View:=acViewNormal',
    'Application.DoCmd.OpenQuery "Orders query"', 'Const Q = "Orders query"\nDoCmd.OpenQuery Q',
    'Dim s As String\ns = "Orders"\ns = s & " query"\nDoCmd.OpenQuery s',
    'CurrentDb.Execute "Orders query", dbFailOnError', 'CurrentDb.Execute "[Orders query]"', 'CurrentDb.QueryDefs("Orders query").Execute',
    'Dim db As DAO.Database\nSet db = CurrentDb\ndb.Execute "Orders query"',
    'Dim q As DAO.QueryDef\nSet q = CurrentDb.QueryDefs("Orders query")\nq.Parameters(0) = 5\nq.Execute',
    'Dim a As DAO.QueryDef\nDim b As DAO.QueryDef\nSet a = CurrentDb.QueryDefs("Orders query")\nSet b = a\nb.Execute',
    'With CurrentDb.QueryDefs("Orders query")\n.Execute\nEnd With',
])
def test_every_way_to_run_a_query(tmp_path, body):
    assert _run(tmp_path, CLEAR, body).risk == HIGH
    (tmp_path / "queries/Orders query.bas").write_text(LIST)
    assert _flow(run_analysis(tmp_path)).risk == READ


@pytest.mark.parametrize("body", [
    'CurrentDb.OpenRecordset "Orders query"', 'Dim rs As DAO.Recordset\nSet rs = CurrentDb.OpenRecordset("Orders query")',
    'Dim n\nn = DCount("*", "Orders query")', 'Dim n\nn = DLookup("Id", "[Orders query]")',
    'CurrentDb.OpenRecordset "SELECT * FROM [Orders query] WHERE Id = 1"',
    'CurrentDb.Execute "INSERT INTO Backup SELECT * FROM [Orders query]"',
])
def test_reading_from_a_query_that_writes(tmp_path, body):
    """A pass-through query can run anything on the server and still give rows."""
    query = _sql("EXEC dbo.PurgeOrders", connect="ODBC;")
    flow = _run(tmp_path, query, body)
    assert flow.risk == LOW
    assert any(step.kind == "call" and step.function.endswith("::Orders query") for step in flow.steps)


@pytest.mark.parametrize("body", [
    'DoCmd.OpenQuery "Orders query", acViewDesign', 'Dim s\ns = CurrentDb.QueryDefs("Orders query").SQL',
    'Dim s\ns = CurrentDb.QueryDefs("Orders query").Name',
])
def test_a_query_that_is_only_looked_at(tmp_path, body):
    analysis = _scan(tmp_path, {"modules/Desk.bas": _main(body), "queries/Orders query.bas": CLEAR})
    assert not [f for f in analysis.flows if f.risk != READ]
    assert "1 saved Access query with side effects: no entry point that leads there was found." in analysis.scan.notes


@pytest.mark.parametrize("body", [
    'DoCmd.OpenQuery "Orders query 2"', "DoCmd.OpenQuery Me.Tag", 'DoCmd.OpenQuery "Orders query" & n',
    'If n Then s = "Orders query" Else s = "Another"\nDoCmd.OpenQuery s', "DoCmd.OpenQuery",
    'CurrentDb.QueryDefs(n).Execute', 'CurrentDb.QueryDefs("Another").Execute',
    'Set q = CurrentDb.QueryDefs("Orders query")\nSet q = CurrentDb.QueryDefs(n)\nq.Execute',
])
def test_a_name_that_is_not_in_the_repository_stays_unknown(tmp_path, body):
    flow = _run(tmp_path, LIST, body)
    assert flow.risk == LOW


def test_the_text_of_a_query_is_not_its_name(tmp_path):
    """`q.SQL` is text the analyzer doesn't put together again, so it is unknown, not a table called `Orders query`."""
    body = 'Dim q As DAO.QueryDef\nDim s As String\nSet q = CurrentDb.QueryDefs("Orders query")\ns = q.SQL\nCurrentDb.OpenRecordset s'
    assert _run(tmp_path, LIST, body).risk == LOW


def test_one_of_two_names_that_writes_decides(tmp_path):
    body = 'Dim s\nIf n Then s = "Orders query" Else s = "Clear"\nDoCmd.OpenQuery s'
    assert _run(tmp_path, LIST, body, **{"queries/Clear.bas": CLEAR}).risk == HIGH


def test_a_name_with_characters_a_file_cannot_have(tmp_path):
    files = {"modules/Desk.bas": _main('DoCmd.OpenQuery "In/Out: 100%"'), "queries/In%2FOut%3A 100%25.bas": CLEAR}
    assert _flow(_scan(tmp_path, files)).risk == HIGH


@pytest.mark.parametrize("body", [
    'Dim cn As ADODB.Connection\ncn.Execute "Orders query"',
    'Dim db As DAO.Database\nSet db = OpenDatabase("C:\\old.mdb")\ndb.Execute "Orders query"',
    'Dim db As DAO.Database\nSet db = DBEngine.OpenDatabase("C:\\old.mdb")\ndb.QueryDefs("Orders query").Execute',
    'Dim q As DAO.QueryDef\nSet q = OpenDatabase("C:\\old.mdb").QueryDefs("Orders query")\nq.Execute',
    'Dim app As Access.Application\napp.DoCmd.OpenQuery "Orders query"',
    'Dim app As New Access.Application\napp.CurrentDb.Execute "Orders query"',
    'Dim app As Object\nSet app = CreateObject("Access.Application")\napp.DoCmd.OpenQuery "Orders query"',
])
def test_a_namesake_in_another_database_proves_nothing(tmp_path, body):
    assert _run(tmp_path, LIST, body).risk == LOW


@pytest.mark.parametrize("opened,body", [
    ('Private db As DAO.Database\nPrivate Sub Init()\nSet db = OpenDatabase("C:\\old.mdb")\nEnd Sub', 'db.Execute "Orders query"'),
    ('Private Sub Go(db As DAO.Database)\ndb.Execute "Orders query"\nEnd Sub', 'Go OpenDatabase("C:\\old.mdb")'),
    ('Private Sub Go(q As DAO.QueryDef)\nq.Execute\nEnd Sub', 'Go OpenDatabase("C:\\old.mdb").QueryDefs("Orders query")'),
    ('Private Function Old() As DAO.Database\nSet Old = OpenDatabase("C:\\old.mdb")\nEnd Function',
     'Dim db As DAO.Database\nSet db = Old()\ndb.Execute "Orders query"'),
    ('Private Sub Init(ByRef d As DAO.Database)\nSet d = OpenDatabase("C:\\old.mdb")\nEnd Sub',
     'Dim db As DAO.Database\nSet db = CurrentDb\nInit db\ndb.Execute "Orders query"'),
])
def test_a_database_opened_in_another_procedure(tmp_path, opened, body):
    source = _module(f"{opened}\nSub Main()\n{body}\nEnd Sub")
    assert _run(tmp_path, LIST, body="Beep", **{"modules/Desk.bas": source}).risk == LOW


def test_the_own_database_is_still_known_when_others_are_opened(tmp_path):
    other = _module('Private Sub Old()\nDim o\nSet o = OpenDatabase("C:\\old.mdb")\nEnd Sub', "Other")
    body = 'Dim db As DAO.Database\nDim q As DAO.QueryDef\nSet db = CurrentDb\nSet q = db.QueryDefs("Orders query")\nq.Execute\nDoCmd.OpenQuery "Orders query"'
    assert _run(tmp_path, LIST, body, **{"modules/Other.bas": other}).risk == READ


@pytest.mark.parametrize("body", [
    'Set q = CurrentDb.QueryDefs("Orders query")\nSet qs = CurrentDb.QueryDefs\nSet q = qs("Clear")\nq.Execute',
    'Set q = CurrentDb.QueryDefs("Orders query")\nSet q = CurrentDb.QueryDefs!Clear\nq.Execute',
    'Set q = CurrentDb.QueryDefs("Orders query")\nFor Each q In CurrentDb.QueryDefs\nq.Execute\nNext',
    'Set q = CurrentDb.QueryDefs("Orders query")\nSet q = Pick()\nq.Execute',
])
def test_a_querydef_that_is_replaced(tmp_path, body):
    source = f"Dim q As DAO.QueryDef\nDim qs As DAO.QueryDefs\n{body}"
    assert _run(tmp_path, LIST, source, **{"queries/Clear.bas": CLEAR}).risk != READ


@pytest.mark.parametrize("code", [
    'Sub SetIt(x, s)\nx.SQL = s\nEnd Sub\nSub Start()\nSetIt CurrentDb.QueryDefs("Orders query"), "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt(x As Object)\nx.SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt(n)\nCurrentDb.QueryDefs(n).SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt()\nCurrentDb.QueryDefs("Orders query").SQL = "SELECT Gone() FROM Orders"\nEnd Sub',
    'Sub SetIt()\nCurrentDb.CreateQueryDef "Orders query", "SELECT Gone() FROM Orders"\nEnd Sub',
    'Sub SetIt()\nCurrentDb.QueryDefs("Orders query").SQL = "SELECT * FROM Clear"\nEnd Sub',
    'Sub SetIt()\nApplication.LoadFromText acQuery, "Orders query", "x.txt"\nEnd Sub',
    'Sub SetIt()\nLoadFromText 1, "Orders query", "x.txt"\nEnd Sub',
    'Sub SetIt()\nDoCmd.TransferDatabase acImport, "Microsoft Access", "x.mdb", acQuery, "a", "Orders query"\nEnd Sub',
    'Sub SetIt()\nCurrentDb.QueryDefs("tmp").Name = "Orders query"\nEnd Sub',
])
@pytest.mark.parametrize("folder", ["app/modules", "app/db/modules", "common"])
@pytest.mark.parametrize("above", [{}, {"queries/other.bas": LIST}, {"queries/Orders query.bas": LIST}])
def test_other_code_that_changes_a_query(tmp_path, code, folder, above):
    analysis = _scan(tmp_path, above | {
        "app/db/modules/Desk.bas": _main('DoCmd.OpenQuery "Orders query"'), "app/db/queries/Orders query.bas": LIST,
        "app/db/queries/Clear.bas": _sql("SELECT Gone() FROM Orders;"), f"{folder}/Setup.bas": _module(code, "Setup"),
    })
    assert _flow(analysis).risk != READ


@pytest.mark.parametrize("code", [
    'Sub SetIt()\nCurrentDb.QueryDefs("Orders query").SQL = "SELECT Id FROM Shops"\nEnd Sub',
    'Sub SetIt()\nApplication.LoadFromText acForm, "Orders query", "x.txt"\nEnd Sub',
    'Sub SetIt(kind, name, file)\nApplication.LoadFromText kind, name, file\nEnd Sub',
    'Sub SetIt()\nCurrentDb.QueryDefs("other").SQL = "DELETE FROM Orders"\nEnd Sub',
])
def test_other_code_that_leaves_it_a_read(tmp_path, code):
    assert _run(tmp_path, LIST, **{"modules/Setup.bas": _module(code, "Setup")}).risk == READ


@pytest.mark.parametrize("code", [
    'Sub SetIt(n)\nCurrentDb.QueryDefs(n).SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt()\nDim db\nSet db = OpenDatabase("a.mdb")\nDim q\nSet q = db.QueryDefs("Orders query")\nq.SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt()\nDim db\nSet db = OpenDatabase("a.mdb")\nWith db.QueryDefs("Orders query")\n.SQL = "DELETE FROM Orders"\nEnd With\nEnd Sub',
    'Sub SetIt()\nOpenDatabase("a.mdb").QueryDefs("Orders query").SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt()\nDim q\nFor Each q In CurrentDb.QueryDefs\nq.SQL = "DELETE FROM Orders"\nNext\nEnd Sub',
    'Dim q\nSub SetIt()\nMake\nq.SQL = "DELETE FROM Orders"\nEnd Sub\nSub Make()\nSet q = CurrentDb.QueryDefs("Orders query")\nEnd Sub',
    'Function Pick()\nSet Pick = CurrentDb.QueryDefs("Orders query")\nEnd Function\nSub SetIt()\nPick().SQL = "DELETE FROM Orders"\nEnd Sub',
    'Sub SetIt()\nDim db\nSet db = OpenDatabase("..\\a\\a.mdb")\ndb.QueryDefs("Orders query").SQL = "DELETE FROM Orders"\nEnd Sub',
])
def test_code_next_to_another_database_can_change_it(tmp_path, code):
    setup = _module(code, "Setup")
    analysis = _scan(tmp_path, {
        "a/modules/Desk.bas": _main('DoCmd.OpenQuery "Orders query"'), "a/queries/Orders query.bas": LIST,
        "b/modules/Setup.bas": setup, "b/queries/Orders query.bas": LIST,
    })
    assert _flow(analysis).risk == HIGH


def test_a_query_that_a_lot_of_code_changes(tmp_path):
    code = "\n".join(f'Sub S{i}(n)\nCurrentDb.QueryDefs(n).SQL = "DELETE FROM T{i}"\nEnd Sub' for i in range(60))
    analysis = _scan(tmp_path, {"modules/Setup.bas": _module(code, "Setup"), "queries/a.bas": LIST, "queries/b.bas": LIST})
    query, = (f for m in analysis.modules if m.path == "queries/a.bas" for f in m.functions)
    assert len(query.side_effects) < 15
    assert "DELETE" in {e.verb for e in query.side_effects}


def test_the_nearest_database_is_meant(tmp_path):
    files = {f"{app}/modules/Desk.bas": _module(f'Sub Main{app}()\nDoCmd.OpenQuery "Tidy"\nEnd Sub', f"Desk{app}") for app in ("A", "B", "C")}
    analysis = _scan(tmp_path, {**files, "A/queries/Tidy.bas": CLEAR, "B/queries/Tidy.bas": LIST})
    assert _flow(analysis, "DeskA.MainA").risk == HIGH
    assert _flow(analysis, "DeskB.MainB").risk == READ
    # C has no such query. That B's only reads says nothing about it
    assert _flow(analysis, "DeskC.MainC").risk != READ


def test_a_query_file_next_to_the_module(tmp_path):
    assert _flow(_scan(tmp_path, {"Desk.bas": _main('DoCmd.OpenQuery "Tidy"'), "Tidy.qry": CLEAR})).risk == HIGH


# -- queries that use other queries and functions -----------------------------


def test_a_query_of_a_query(tmp_path):
    files = {"queries/Inner.bas": _sql("EXEC dbo.PurgeOrders", connect="ODBC;")}
    for query in (LIST.replace("Orders", "Inner"), _sql("SELECT * FROM Orders WHERE Id IN (SELECT Id FROM [Inner]);")):
        flow = _run(tmp_path, query, **files)
        assert flow.risk == LOW
        assert any(step.function.endswith("::Inner") for step in flow.steps if step.kind == "call")


def test_queries_that_use_each_other_end(tmp_path):
    assert _run(tmp_path, LIST.replace("Orders", "Inner"), **{"queries/Inner.bas": CLEAR + 'dbMemo "SQL" ="SELECT * FROM [Orders query]"\n'}).risk == HIGH


@pytest.mark.parametrize("query", [
    LIST.replace("Orders.Total", "Tidy([Orders].[Total])"), 'Where ="Tidy([Total])"\n'.join(LIST.partition("Option =0\n")[::2]),
    _sql("SELECT Tidy(Total) FROM Orders;"), _sql("SELECT * FROM Orders INNER JOIN Shops ON Tidy(Orders.Shop) = Shops.Id;"),
    _sql("INSERT INTO Orders (Id) SELECT Tidy(Id) FROM Shops;"), _sql("SELECT [Tidy](Total) FROM Orders;"), _sql("SELECT [Tidy] (Total) FROM Orders;"),
])
def test_a_function_in_a_query_runs(tmp_path, query):
    helper = 'Public Function Tidy(x)\nCurrentDb.Execute "DELETE FROM Lines"\nEnd Function'
    analysis = _scan(tmp_path, {"modules/Desk.bas": _main('DoCmd.OpenQuery "q"'), "modules/Tools.bas": _module(helper, "Tools"),
                                "queries/q.bas": query})
    assert _flow(analysis).risk == HIGH
    assert "Tools.Tidy" not in {e.name for e in analysis.entry_points}  # the query calls it


PURGE = 'Public Function Purge()\nCurrentDb.Execute "DELETE FROM Lines"\n'


@pytest.mark.parametrize("tools", [
    PURGE + 'DoCmd.OpenQuery "q"\nEnd Function',
    PURGE + 'Again\nEnd Function\nPublic Function Again()\nDoCmd.OpenQuery "q"\nEnd Function',
    PURGE + 'End Function\nPrivate Sub Never()\nDoCmd.OpenQuery "q"\nEnd Sub',
])
def test_a_function_and_a_query_that_only_run_each_other(tmp_path, tools):
    analysis = _scan(tmp_path, {"modules/Tools.bas": _module(tools, "Tools"), "queries/q.bas": _sql("SELECT Purge() FROM Orders;")})
    assert any(f.risk == HIGH for f in analysis.flows)


@pytest.mark.parametrize("text,risk", [
    ("SELECT DLookup('Purge()', 'Orders') FROM Shops;", HIGH), ("SELECT DLookup(\"[Id]\", \"Clear\") FROM Shops;", HIGH),
    ("SELECT DLookup('Gone(1)', 'Orders') FROM Shops;", LOW), ("SELECT DLookup('Id', 'Orders', 'Id = 1') FROM Shops;", READ),
    ("SELECT DSum('Total', 'Orders') AS s, 'Total (EUR)' AS label FROM Orders;", READ),
    ("SELECT 'Total (EUR)', DSum(Left('Total', (5)), 'Orders', 'x = Gone(1)') FROM Orders;", LOW),
])
def test_a_domain_function_in_a_query(tmp_path, text, risk):
    files = {"modules/Tools.bas": _module(PURGE + "End Function", "Tools"), "queries/Clear.bas": CLEAR}
    assert _run(tmp_path, _sql(text), **files).risk == risk


def test_an_empty_query_does_nothing(tmp_path):
    text = 'Operation =1\nOption =0\nBegin InputTables\nEnd\nBegin OutputColumns\nEnd\ndbBoolean "ReturnsRecords" ="-1"\n'
    assert _query(tmp_path, text) == set()


def test_a_function_of_a_query_that_nothing_runs_stays_an_entry_point(tmp_path):
    helper = 'Public Function Tidy(x)\nCurrentDb.Execute "DELETE FROM Lines"\nEnd Function'
    analysis = _scan(tmp_path, {"modules/Tools.bas": _module(helper, "Tools"), "queries/q.bas": _sql("SELECT Tidy(Total) FROM Orders;")})
    assert _flow(analysis, "Tools.Tidy").risk == HIGH


@pytest.mark.parametrize("expression,risk", [
    ("IIf(IsNull([Total]), 0, Round(Sum([Total]), 2))", READ), ('DLookUp(\\"[Id]\\",\\"Lines\\")', READ), ("'Purge(1)'", READ),
    ("[Total (all)]", READ), ("dbo.Purge(1)", LOW), ("dbo.[Left](1)", LOW), ("[Purge](1)", LOW), ("PurgeLines([Id])", LOW), ('Eval(\\"PurgeLines()\\")', LOW), ('Shell(\\"cmd\\")', LOW),
])
def test_functions_that_are_not_in_the_repository(tmp_path, expression, risk):
    assert _run(tmp_path, LIST.replace("Orders.Total", expression)).risk == risk


# -- queries that the code changes --------------------------------------------


@pytest.mark.parametrize("change,risk", [
    ('CurrentDb.QueryDefs("Orders query").SQL = "DELETE FROM Orders"', HIGH), ('CurrentDb.QueryDefs("Orders query").SQL = n', LOW),
    ("CurrentDb.QueryDefs(n).SQL = n", LOW), ('Set q = CurrentDb.QueryDefs("Orders query")\nq.SQL = q.SQL & n', LOW),
    ('CurrentDb.CreateQueryDef "Orders query", "DELETE FROM Orders"', HIGH), ('DoCmd.CopyObject , "Orders query", acQuery, "Other"', LOW),
    ('DoCmd.Rename "Orders query", acQuery, "Other"', LOW),
    ('CurrentDb.QueryDefs("Orders query").SQL = "SELECT 1"', READ), ('CurrentDb.QueryDefs("Other").SQL = n', READ),
    ('DoCmd.CopyObject , "Orders query", acTable, "Other"', READ), ('CurrentDb.CreateQueryDef "", "DELETE FROM Orders"', READ),
])
def test_a_query_whose_sql_is_replaced_elsewhere(tmp_path, change, risk):
    other = _module(f"Dim q As DAO.QueryDef\nPrivate Sub Prepare(n)\n{change}\nEnd Sub", "Other")
    assert _run(tmp_path, LIST, **{"modules/Other.bas": other}).risk == risk


def test_sql_set_in_the_same_procedure(tmp_path):
    body = 'Dim q As DAO.QueryDef\nSet q = CurrentDb.QueryDefs("Orders query")\nq.SQL = "DELETE FROM Orders"\nq.Execute'
    assert _run(tmp_path, LIST, body).risk == HIGH


# -- files --------------------------------------------------------------------


@pytest.mark.parametrize("query", [
    'Operation =1\nBegin InputTables\n    Name ="Orders"\n', 'Operation =1\nOption =0\nEnd\n', "Operation =1\n<<<<<<< HEAD\n",
    'dbMemo "SQL" ="SELECT * FROM Orders\ndbMemo "Connect" =""\n', 'dbMemo "SQL" ="SELECT Id"\n', "Operation =1\n",
    'dbMemo "SQL" ="SELECT Id, "\n', 'Operation =1\ndbBoolean "ReturnsRecords" ="-1"\n', LIST.partition("dbBoolean")[0], 'dbMemo "SQL" =""\n', 'dbMemo "Connect" =""\n',
])
def test_a_damaged_query_is_not_a_read(tmp_path, query):
    flow = _run(tmp_path, query)
    assert flow.risk == LOW


def test_a_damaged_query_is_reported(tmp_path):
    analysis = _scan(tmp_path, {"modules/Desk.bas": _main("Beep"), "queries/q.bas": 'Operation =1\nBegin InputTables\n'})
    module, = (m for m in analysis.modules if m.path == "queries/q.bas")
    assert module.parse_error.startswith("line ")


@pytest.mark.parametrize("text", [
    CLEAR.encode("utf-8-sig"), CLEAR.replace("\n", "\r\n").encode("utf-16"), CLEAR.replace("Orders", "Aufträge").encode("cp1252"),
])
def test_encodings(tmp_path, text):
    table = "Aufträge" if b"Auftr" in text else "Orders"
    assert ("write", "DELETE", table) in _query(tmp_path, text)


def test_passwords_stay_out_of_the_report(tmp_path):
    secret = "hunter2"
    connect = f"ODBC;DSN=x;UID=sa;PWD={secret};"
    files = {
        "modules/Desk.bas": _main("Beep"), "queries/a.bas": _sql("SELECT 1 AS n", connect=connect),
        "queries/b.sql": f"SELECT * FROM [{connect}].Orders", "queries/c.sql": f"INSERT INTO [{connect}].Orders SELECT * FROM Lines",
        "queries/d.bas": CLEAR.replace('Name ="Orders"', f'Name ="[{connect}].Orders"'),
        "queries/e.bas": CLEAR.replace("Option", f'Name ="T"\nDatabase ="{connect}"\nOption').replace("=5", "=2", 1),
        "queries/f.sql": f"SELECT * FROM Orders IN '' [{connect}]", "queries/g.sql": f"login {secret}",
        "queries/h.bas": f'dbMemo "SQL" ="login {secret}\n',
        "queries/i.sql": f"SELECT * FROM [{connect}].Load(1);", "queries/j.sql": f"SELECT * FROM [//srv/{secret}/a.mdb].Orders",
        "queries/k.sql": f"DELETE FROM [/srv/{secret}/a.mdb].Orders", "queries/l.sql": f"SELECT [C:\\{secret}.mdb].Load(1) FROM Orders",
        "queries/m.sql": f"INSERT INTO [{secret}.accdb].Orders SELECT * FROM [{secret}/a.xlsx].Orders",
    }
    analysis = _scan(tmp_path, files)
    assert len(analysis.modules) == 14
    assert secret not in str(analysis)


def test_sql_files_belong_to_access_only_next_to_vba_code(tmp_path):
    proc = "CREATE PROCEDURE dbo.Purge AS\nBEGIN\n  DELETE FROM dbo.Orders\nEND\nGO\n"
    _write(tmp_path, {
        "db/modules/Desk.bas": _main("Beep"), "db/queries/a.sql": "SELECT 1", "db/queries/b.sql": "SELECT 1", "db/queries/b.qdef": LIST,
        "db/scripts/c.sql": proc, "db/queries/e.sql": proc, "db/queries/f.sql": "EXEC dbo.Purge @a = 1", "db/queries/f.json": '{"Info": {"Class": "clsDbQuery"}}',
        "db/queries/g.sql": proc, "db/queries/g.json": '{"Info": {"Class": "clsDbQuery"}}',
        "db/queries/h.sql": "EXEC dbo.Purge @a = 1", "db/queries/h.json": "{}", "server/queries/d.sql": proc, "x.qry": "not a query", "y.bas": '10 PRINT "Operation =5"\n',
    })
    assert {f.rel: f.language for f in walk(tmp_path).files} == {
        "db/modules/Desk.bas": "vb6", "db/queries/a.sql": "vb6", "db/queries/b.qdef": "vb6", "db/scripts/c.sql": "tsql",
        "server/queries/d.sql": "tsql", "db/queries/e.sql": "tsql", "db/queries/f.sql": "vb6",
        "db/queries/g.sql": "tsql", "db/queries/h.sql": "tsql",
    }


def test_many_and_long_queries_take_no_time(tmp_path):
    sql = "SELECT " + ", ".join(f"T.[Column {i} (old)]" for i in range(3000)) + " FROM " + "(" * 2000 + "T" + ")" * 2000
    files = {f"queries/q{i}.bas": LIST.replace("Orders", f"q{i + 1}") for i in range(500)}
    start = time.perf_counter()
    for text in (sql, sql.replace("(", " f("), "SELECT " + "a(" * 20000, "SELECT * FROM [" * 5000, "UPDATE " + "a, " * 20000, "SELECT * FROM " + "[" * 160000, "SELECT '" * 20000, "SELECT DLookup('a', '" + "b" * 60000 + "'), " + "c" * 60000 + ", DSum(" + " " * 60000,
                 "SELECT " + "a . " * 40000 + "a FROM t", "SELECT * FROM " + "a . " * 40000 + "a", "UPDATE t SET " + "a . " * 40000):
        files[f"queries/long{len(files)}.sql"] = text
    files["queries/comments.bas"] = _sql("SELECT * FROM t " + "/* " * 50000)
    _scan(tmp_path, {"modules/Desk.bas": _main('DoCmd.OpenQuery "q0"'), **files})
    assert time.perf_counter() - start < 20

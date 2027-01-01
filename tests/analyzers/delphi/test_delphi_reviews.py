"""What reviews of the analyzer found."""

from __future__ import annotations

import time

import pytest

from legacy2mcp.analysis.report import render_html

from .support import analyze, click, effects, flow, reasons, risk

QUERY = "    Q: TFDQuery;"


def _pascal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


DELETES = "  DeleteFile('x');"


@pytest.mark.parametrize("statement", [
    "Q.SQL.Text := Format('%.*s', [5, 'SELECT 1; DELETE'])",
    "Q.SQL.Text := Format('%" + "1" * 4301 + ":s', ['SELECT 1'])",
    "Q.SQL.Text := 'SELECT purge_orders()'", "Q.SQL.Text := 'select * from t where shop.clear(id) = 1'",
])
def test_sql_that_can_do_more_than_it_seems_is_not_a_read(tmp_path, statement):
    analysis = click(tmp_path, f"  {statement};\n  Q.Open;", fields=QUERY)
    assert [e[:2] for e in effects(analysis)] == [("db", "unknown")]
    assert risk(analysis) == "low_risk_write"


@pytest.mark.parametrize("sql", ["SELECT GEN_ID(g_orders, 1) FROM RDB$DATABASE", "SELECT NEXT VALUE FOR g_orders", "SELECT setval('g_orders', 1)"])
def test_a_query_that_moves_a_sequence_is_a_write(tmp_path, sql):
    analysis = click(tmp_path, f"  Q.SQL.Text := {_pascal(sql)};\n  Q.Open;", fields=QUERY)
    assert effects(analysis) == [("db", "write", "next value", "g_orders")]
    assert risk(analysis) == "low_risk_write"


# A quote inside a Pascal text is written twice, which `_pascal` does.
@pytest.mark.parametrize("sql", [
    "select a, purge(1)", "select '--', purge(1)", "select '/*', purge(1), '*/'", 'select "--", purge(1)', "select a.purge ( 1 )", "select /*! purge(1) */ 1",
    "select `purge`(1)", "select [purge](1)", "select array[purge(1)]", "select array [purge(1)]", "with purge (a) as (select 1) select purge(1)",
    "select $$x$$, purge(1)", r"select '\'', purge(1), '\''", "select 1 where 1 = purge(1)", "select * from openrowset('a', 'b', 'delete from t')",
    "select * from openquery(L, 'delete from t')", "select purge(1", "select x.dbo.purge(1)",
])
def test_a_function_that_is_not_known_can_write(tmp_path, sql):
    analysis = click(tmp_path, f"  Q.SQL.Text := {_pascal(sql)};\n  Q.Open;", fields=QUERY)
    assert [e[:2] for e in effects(analysis)] == [("db", "unknown")] and risk(analysis) == "low_risk_write"


@pytest.mark.parametrize("sql", [
    "select a from (select b from t) c (d)", "with a (x) as materialized (select 1), b (y) as (select 2) select x, y from a, b",
    "select a from t where b = 'it''s f(x)' and c in (1)", "select 1 /* old(b) */", "select name from pragma_table_info('t')", "select [Name (x)], \"b (y)\" from t",
])
def test_what_only_looks_like_a_function_stays_a_read(tmp_path, sql):
    assert risk(click(tmp_path, f"  Q.SQL.Text := {_pascal(sql)};\n  Q.Open;", fields=QUERY)) == "read_only"


@pytest.mark.parametrize("sql", [
    "select count(*), max(id) from t where id in (1, 2) and exists (select 1 from u)", "with a (x) as (select 1) select x from a",
    "select cast(a as varchar(10)), isnull(b, 0) from t", "select dbo.FullName(id) from t", "select a from t -- old(b)", "select ''f(x)'' from t",
    "select row_number() over (partition by a order by b) from t", "select a from (select b from t) as c (d)", "select [Name (x)] from t",
])
def test_a_query_with_known_functions_stays_a_read(tmp_path, sql):
    assert risk(click(tmp_path, f"  Q.SQL.Text := '{sql}';\n  Q.Open;", fields=QUERY)) == "read_only"


# As in the other languages: what the statement does is known, only its table or filter isn't. The docs say so.
@pytest.mark.parametrize("statement", [
    "Q.SQL.Text := 'SELECT * FROM t WHERE ' + Other", "Q.SQL.Text := 'SELECT 1'; Q.SQL.AddStrings(Other)", "Q.SQL.Text := Format('SELECT %q', [1])",
])
def test_sql_that_starts_as_a_select_is_a_read(tmp_path, statement):
    assert risk(click(tmp_path, f"  {statement};\n  Q.Open;", fields=QUERY)) == "read_only"


@pytest.mark.parametrize("statement", ["Q.SQL.Text := Other", "Q.SQL.Text := Other + ' SELECT 1'", "Q.SQL.AddStrings(Other)"])
def test_sql_with_an_unknown_start_is_not_a_read(tmp_path, statement):
    analysis = click(tmp_path, f"  {statement};\n  Q.Open;", fields=QUERY)
    assert ("db", "unknown") in [e[:2] for e in effects(analysis)] and risk(analysis) == "low_risk_write"


def test_format_that_cuts_a_text_does_not_hide_the_rest(tmp_path):
    analysis = click(tmp_path, "  Q.SQL.Text := Format('%.0sDELETE FROM t', ['SELECT 1 -- ']);\n  Q.ExecSQL;", fields=QUERY)
    assert risk(analysis) != "read_only" and [e[1] for e in effects(analysis)] != ["read"]


def test_format_with_a_plain_width_is_followed(tmp_path):
    analysis = click(tmp_path, "  Q.SQL.Text := Format('SELECT * FROM %s WHERE a = ''100%%''', ['orders']);\n  Q.Open;", fields=QUERY)
    assert effects(analysis) == [("db", "read", "", "orders")]


@pytest.mark.parametrize("lines, expected", [
    ("['; DELETE FROM t']", "high_risk"), ("['INTO backup FROM t']", "low_risk_write"), ("['FROM', 't']", "read_only"),
])
def test_lines_that_are_added_together(tmp_path, lines, expected):
    analysis = click(tmp_path, f"  Q.SQL.Text := 'SELECT *';\n  Q.SQL.AddStrings({lines});\n  Q.Open;", fields=QUERY)
    assert risk(analysis) == expected


@pytest.mark.parametrize("comment", ["// a => b", "{ class x { } => }", "(* node a { *)"])
def test_a_program_is_not_taken_for_a_puppet_manifest(tmp_path, comment):
    analysis = analyze(tmp_path, {"app.pp": f"program app;\nuses SysUtils; {comment}\nbegin\n  DeleteFile('x');\nend.\n"})
    assert [(f.entry_name, f.risk) for f in analysis.flows] == [("app.pp", "low_risk_write")]


INIT = "    procedure Init(Sender: TObject);\n"


def _after_init(folder, field, create, body):
    """`create` runs in one handler and `body` in another."""
    return click(folder, f"  {body};", fields=field, methods=INIT, helpers=f"procedure TMain.Init(Sender: TObject);\nbegin\n  {create};\nend;\n",
                 components="  object Other: TButton\n    OnClick = Init\n  end\n")


@pytest.mark.parametrize("field, create, body, expected", [
    ("F: TFileStream", "F := TFileStream.Create('x', fmOpenReadWrite)", "F.Size := 0", ("file", "write")),
    ("F: TStream", "F := TFileStream.Create('x', fmCreate)", "F.WriteBuffer(Tag, 4)", ("file", "write")),
    ("F: TStream", "F := TFileStream.Create('x', fmCreate)", "F.Size := 0", ("file", "write")),
    ("F: TStream", "F := Missing(1)", "F.WriteBuffer(Tag, 4)", ("unresolved", "unknown")),
    ("F: TStreamWriter", "F := TStreamWriter.Create('x')", "F.WriteLine('a')", ("file", "write")),
])
def test_a_file_that_another_routine_opened_is_written(tmp_path, field, create, body, expected):
    analysis = _after_init(tmp_path, f"    {field};", create, body)
    assert expected in [e[:2] for e in effects(analysis)] and risk(analysis) == "low_risk_write"


@pytest.mark.parametrize("field, create, body", [
    ("F: TStream", "F := TMemoryStream.Create", "F.WriteBuffer(Tag, 4)"), ("F: TStreamWriter", "F := TStreamWriter.Create(TMemoryStream.Create)", "F.WriteLine('a')"),
    ("F: TStream", "F := TMemoryStream.Create", "F.Size := 0"),
])
def test_a_stream_in_memory_is_no_file(tmp_path, field, create, body):
    assert risk(_after_init(tmp_path, f"    {field};", create, body)) == "not listed"


@pytest.mark.parametrize("kind", ["TIdHTTP", "TNetHTTPClient"])
def test_a_download_into_a_file_writes(tmp_path, kind):
    analysis = _after_init(tmp_path, f"    H: {kind};\n    F: TFileStream;", "F := TFileStream.Create('x', fmCreate)", "H.Get('https://example.org/x', F)")
    assert ("file", "write") in [e[:2] for e in effects(analysis)] and risk(analysis) == "low_risk_write"


TYPES = ("  TOther = class(TForm)\n    procedure FormShow(Sender: TObject);\n  end;\n  TBase = class\n  end;\n"
         "  TSub = class(TBase)\n    destructor Destroy; override;\n  end;\n")
BODIES = f"procedure TOther.FormShow(Sender: TObject);\nbegin\n{DELETES}\nend;\ndestructor TSub.Destroy;\nbegin\n{DELETES}\n  inherited;\nend;\n"


@pytest.mark.parametrize("local, body", [
    ("A: TBase;", "A := TSub.Create; A.Free"), ("A: TObject;", "A := TSub.Create; A.Free"), ("A: TBase;", "A := TSub.Create; FreeAndNil(A)"),
    ("A: TObject;", "A := TSub.Create; FreeAndNil(A)"), ("A: TForm;", "A := TOther.Create(nil); A.ShowModal"), ("A: TForm;", "A := TOther.Create(nil); A.Show"),
])
def test_a_variable_of_a_general_type_is_what_it_was_given(tmp_path, local, body):
    files = {"OtherForm.dfm": "object Other: TOther\n  OnShow = FormShow\nend\n"}
    analysis = click(tmp_path, f"  {body};", local, types=TYPES, helpers=BODIES, files=files)
    assert reasons(analysis) == ["deletes local files"]


@pytest.mark.parametrize("call", ["A.Execute", "A.OnExecute(A)", "Button1.Action.Execute"])
def test_an_action_runs_its_handler(tmp_path, call):
    components = "  object A: TAction\n    OnExecute = Save\n  end\n"
    analysis = click(tmp_path, f"  {call};", fields="    A: TAction;", methods="    procedure Save(Sender: TObject);\n",
                     helpers=f"procedure TMain.Save(Sender: TObject);\nbegin\n{DELETES}\nend;\n", components=components)
    assert risk(analysis) == "low_risk_write"


def test_unloading_a_part_of_the_registry_is_a_change(tmp_path):
    analysis = click(tmp_path, "  X := TRegistry.Create;\n  X.UnLoadKey('TempHive');", "X: TRegistry;")
    assert effects(analysis) == [("file", "write", "delete", "registry")]


@pytest.mark.parametrize("component", [
    "TEdit\n    PasswordChar = '*'\n    Text = 'SECRET'", "TEdit\n    Text = 'SECRET'", "TButton\n    Caption = 'Server=x;User Id=a;Password=SECRET'",
    "TButton\n    Caption = 'https://example.org/SECRET'", "TButton\n    Caption = 'Password: SECRET'",
])
def test_what_a_user_typed_or_a_secret_is_no_caption(tmp_path, component):
    analysis = click(tmp_path, DELETES, components=f"  object Other: {component}\n    OnClick = Go\n  end\n")
    assert flow(analysis) is not None
    assert "SECRET" not in render_html(analysis) and "SECRET" not in str(analysis.to_dict())


@pytest.mark.parametrize("sql", ["a . " * 2000, "f " * 4000, "/* " * 2600, "as a (" * 1300, "((" * 4000, "\"a" * 3000, "[" * 6000, "a (b " * 1500, "`a" * 3001, ") a (" * 1500])
def test_looking_for_functions_takes_no_long_time(tmp_path, sql):
    started = time.monotonic()
    click(tmp_path, f"  Q.SQL.Text := 'select {sql}';\n  Q.Open;", fields=QUERY)
    assert time.monotonic() - started < 10


def test_showing_a_form_that_is_not_known_is_unresolved(tmp_path):
    analysis = click(tmp_path, "  Open(Self);", helpers="procedure Open(F: TForm);\nbegin\n  F.ShowModal;\nend;\n")
    assert reasons(analysis) == ["calls F.ShowModal, which could not be resolved; its effects are unverified"]

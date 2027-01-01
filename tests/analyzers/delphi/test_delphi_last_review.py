"""What the last review found: each of these was a read, not listed, or shown in the report."""

from __future__ import annotations

import time

import pytest

from legacy2mcp.analysis.delphi_detection import looks_like_pascal
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.report import render_html

from .support import click, effects, flow, reasons, risk

QUERY = "    Q: TFDQuery;"
DELETES = "  DeleteFile('x');"


def query(tmp_path, sql, then="Q.Open"):
    return click(tmp_path, f"  Q.SQL.Text := {sql};\n  {then};", fields=QUERY)


@pytest.mark.parametrize("line", [
    "Q.SQL.Strings[0] := 'DELETE FROM orders'", "Q.SQL[0] := 'DELETE FROM orders'", "Q.SQL.Strings[0] := 'DELETE FROM ' + 'orders'",
    "with Q.SQL do Strings[0] := 'DELETE FROM orders'",
])
def test_a_line_of_the_sql_can_be_replaced(tmp_path, line):
    analysis = click(tmp_path, f"  Q.SQL.Text := 'SELECT 1';\n  {line};\n  Q.ExecSQL;", fields=QUERY)
    assert risk(analysis) == "high_risk" and "deletes orders records" in reasons(analysis)


def test_reading_a_line_of_the_sql_changes_nothing(tmp_path):
    analysis = click(tmp_path, "  Q.SQL.Text := 'SELECT * FROM orders';\n  S := Q.SQL.Strings[0];\n  Q.Open;", "S: string;", fields=QUERY)
    assert risk(analysis) == "read_only"


def test_setting_active_starts_a_process(tmp_path):
    analysis = click(tmp_path, "  P.Executable := 'backup.exe';\n  P.Active := True;", fields="    P: TProcess;")
    assert [e[0] for e in effects(analysis)] == ["process"] and risk(analysis) != "read_only"


def test_setting_active_to_false_starts_nothing(tmp_path):
    assert risk(click(tmp_path, "  P.Active := False;", fields="    P: TProcess;")) == "not listed"


SUB = "  TSub = class(TObject)\n    Name: string;\n    destructor Destroy; override;\n  end;\n  TPoint2 = record\n    X: Integer;\n  end;\n"
DESTROY = f"destructor TSub.Destroy;\nbegin\n{DELETES}\n  inherited;\nend;\n"


@pytest.mark.parametrize("body", [
    "  with TSub.Create do\n  try\n  finally\n    Free;\n  end;", "  with TSub.Create do Destroy;", "  with TSub.Create do begin Name := 'a'; DisposeOf; end;",
    "  A := TSub.Create;\n  with A do Free;", "  with TSub.Create, P do Free;",
])
def test_free_in_a_with_runs_the_destructor(tmp_path, body):
    assert reasons(click(tmp_path, body, "A: TSub; P: TPoint2;", types=SUB, helpers=DESTROY)) == ["deletes local files"]


def test_free_in_a_with_is_of_the_last_object(tmp_path):
    body = "  A := TSub.Create;\n  with A, TStringList.Create do Free;"
    assert risk(click(tmp_path, body, "A: TSub;", types=SUB, helpers=DESTROY)) == "not listed"


@pytest.mark.parametrize("call", ["BeginGet(nil, U, F)", "Get(U, F)", "SimpleGet(U, F)", "GetAsync(nil, U, F)", "Execute(R, F)", "BeginExecute(nil, R, F)"])
def test_a_download_into_a_file_writes_it(tmp_path, call):
    analysis = click(tmp_path, f"  H.{call};", "F: TFileStream; U: string; R: IHTTPRequest;", fields="    H: THTTPClient;")
    assert ("file", "write") in [e[:2] for e in effects(analysis)] and risk(analysis) != "read_only"


@pytest.mark.parametrize("caption", [
    "access_token=SECRET", "Pass&word: SECRET", "&Password = SECRET", "DB_PASSWORD=SECRET", "dbPassword: SECRET", "client_secret : SECRET", "my_user_id=SECRET",
    "x-api-key: SECRET", "Authorization: SECRET", "Bearer SECRET", "https:&//SECRET",
])
def test_a_secret_in_a_caption_is_not_shown(tmp_path, caption):
    analysis = click(tmp_path, DELETES, components=f"  object Other: TButton\n    Caption = '{caption}'\n    OnClick = Go\n  end\n")
    assert flow(analysis) is not None
    assert "SECRET" not in render_html(analysis) and "SECRET" not in str(analysis.to_dict())


def test_a_long_caption_takes_no_long_time(tmp_path):
    started = time.monotonic()
    caption = "password" * 20000
    click(tmp_path, DELETES, components=f"  object Other: TButton\n    Caption = '{caption}'\n    OnClick = Go\n  end\n")
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("caption", ["Change &password", "Save && close", "Fluid: 5 l", "Delete order"])
def test_an_ordinary_caption_is_shown(tmp_path, caption):
    analysis = click(tmp_path, DELETES, components=f"  object Other: TButton\n    Caption = '{caption}'\n    OnClick = Go\n  end\n")
    assert caption.replace("&&", "\0").replace("&", "").replace("\0", "&") in str(analysis.to_dict())


@pytest.mark.parametrize("sql", ["SELECT audit.log(id) FROM orders", "SELECT purge$orders()", "SELECT my.audit.count(1)", 'SELECT "audit".log(id) FROM orders', "SELECT log$(1)"])
def test_a_function_of_a_schema_is_not_the_one_of_the_database(tmp_path, sql):
    assert risk(query(tmp_path, f"'{sql}'")) == "low_risk_write"


@pytest.mark.parametrize("sql", ["SELECT log(id) FROM orders", "SELECT pg_catalog.upper(name) FROM orders", "SELECT dbo.total(id) FROM orders", "SELECT sys.fn_x FROM orders"])
def test_a_function_of_the_database_is_a_read(tmp_path, sql):
    assert risk(query(tmp_path, f"'{sql}'")) == "read_only"


@pytest.mark.parametrize("sql", [
    "Format('SELECT * %.80s FROM orders', ['INTO backup'])", "Format('SELECT %.*s', [50, 'pg_notify(''a'', ''b'')'])",
    "Format('SELECT * %*s FROM orders', [20, 'INTO backup'])", "Format('SELECT * %1:.80s FROM %0:s', ['orders', 'INTO backup'])",
])
def test_format_with_a_precision_is_followed(tmp_path, sql):
    assert risk(query(tmp_path, sql)) == "low_risk_write"


def test_format_cuts_at_the_precision(tmp_path):
    analysis = query(tmp_path, "Format('%.20sgone', ['DELETE FROM orders; SELECT 1'])", "Q.ExecSQL")
    assert risk(analysis) == "high_risk"
    assert risk(query(tmp_path, "Format('SELECT * FROM orders %.0s', ['; DELETE FROM orders'])")) == "read_only"


def test_many_branches_take_no_long_time(tmp_path):
    started = time.monotonic()
    names = [f"S{i}" for i in range(4000)]
    click(tmp_path, "".join(f"  if Tag > 0 then {n} := 1;\n" for n in names) + DELETES, f"{', '.join(names)}: Integer;")
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("text", [
    "uses SysUtils;\nbegin\n  DeleteFile('x');\nend.\n", "{$mode objfpc}\nbegin\n  DeleteFile('x');\nend.\n", "var A: Integer;\nbegin\n  DeleteFile('x');\nEND .\n",
])
def test_a_program_without_a_heading_is_found(tmp_path, text):
    (tmp_path / "app.pp").write_text(text, encoding="utf-8")
    [found] = run_analysis(tmp_path).flows
    assert found.risk == "low_risk_write"


@pytest.mark.parametrize("text", [
    "class shop { file { '/x': ensure => absent } }", "type Shop::Port = Integer[1, 2]", "function shop::a() { 'end.' }", "# begin\nnode default { }",
    "type Shop::A = Struct[{ a => 'the end.' }]", "begin", "",
])
def test_a_puppet_manifest_is_no_program(text):
    assert not looks_like_pascal(text, ".pp")

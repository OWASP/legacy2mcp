"""What the report shows: captions that are only labels, notes, and never a password."""

from __future__ import annotations

import json

import pytest

from legacy2mcp.analysis.analyzers.delphi.forms import read_form
from legacy2mcp.analysis.delphi_detection import looks_like_form, looks_like_pascal
from legacy2mcp.analysis.pipeline import run_analysis
from legacy2mcp.analysis.report import render_html

from .support import analyze, click, flow, reasons, risk, write

SECRET = "s3cret-Pa55"
READS = ("  Q.SQL.Text := 'select * from orders'; Q.Open;", "    Q: TFDQuery;")


def _with_caption(folder, written, prop="Caption"):
    body, fields = READS
    analysis = click(folder, body, fields=fields)
    text = (folder / "MainUnit.dfm").read_text(encoding="utf-8")
    return analyze(folder, {"MainUnit.dfm": text.replace("    Caption = 'Go'", f"    {prop} = {written}")}) if analysis else None


CAPTIONS = [
    ("'&Save order'", "Save order"), ("'Save && close'", "Save & close"), ("'<script>alert(1)</script>'", "<script>alert(1)</script>"),
    ("'a \"quote\" | b'", 'a "quote" | b'), ("'two'#13#10'lines'", "two lines"), ("'It''s'", "It's"), ("'Gr'#246#223'e'", "Größe"),
    ("'x'#8238'y'", "xy"), ("'" + "long " * 500 + "'", "long " * 11 + "long…"), ("'Delete everything'", "Delete everything"),
]


@pytest.mark.parametrize("written, shown", CAPTIONS, ids=[c[1][:20] for c in CAPTIONS])
def test_a_caption_is_a_label_and_nothing_more(tmp_path, written, shown):
    analysis = _with_caption(tmp_path, written)
    found = flow(analysis)
    assert found.name == f"TMain.Go (“{shown}”)"
    assert found.risk == "read_only" and reasons(analysis) == []
    assert found.entry_name == "TMain.Go" and analysis.entry_points[0].name == "TMain.Go"
    assert "<script>alert" not in render_html(analysis)


def test_a_caption_that_is_not_there_or_empty(tmp_path):
    assert flow(_with_caption(tmp_path / "a", "''")).name == "TMain.Go"
    assert flow(_with_caption(tmp_path / "b", "5", "Tag")).name == "TMain.Go"
    assert flow(_with_caption(tmp_path / "c", "'Go'", "Text")).name == "TMain.Go (“Go”)"


def test_many_buttons_with_one_handler(tmp_path):
    body, fields = READS
    buttons = "\n".join(f"  object B{n}: TButton\n    Caption = 'Number {n}'\n    OnClick = Go\n  end" for n in range(5))
    analysis = click(tmp_path, body, fields=fields, components=buttons)
    name = flow(analysis).name
    assert name.count("“") == 3 and name.endswith(", …)")


SECRETS = {
    "connection string": (f"  C.ConnectionString := 'Provider=x;Password={SECRET};User Id=sa'; C.Open;", "    C: TADOConnection;", ""),
    "params": (f"  C.Params.Add('Password={SECRET}'); C.Params.Values['PASSWORD'] := '{SECRET}'; C.Open;", "    C: TFDConnection;", ""),
    "an unknown call": (f"  Thing.Login('sa', '{SECRET}'); Login('{SECRET}');", "", ""),
    "a web address": (f"  H.Get('https://sa:{SECRET}@api.test/x?password={SECRET}');", "    H: TIdHTTP;", ""),
    "a program": (f"  ShellExecute(0, 'open', 'psql.exe', '--password={SECRET}', nil, 1);", "", ""),
    "sql": (f"  C.ExecSQL('alter user sa identified by {SECRET}');", "    C: TFDConnection;", ""),
    "a form file": ("  C.Open;", "    C: TADOConnection;",
                    f"  object C: TADOConnection\n    ConnectionString = 'Password={SECRET}'\n    Password = '{SECRET}'\n    Params.Strings = (\n      'password={SECRET}')\n  end"),
    "a table name": (f"  T.TableName := 'Password={SECRET}'; T.Delete;", "    T: TADOTable;", ""),
    "a procedure name": (f"  P.StoredProcName := 'Pwd={SECRET}'; P.ExecProc;", "    P: TADOStoredProc;", ""),
    "a broken line": (f"  C.ConnectionString := 'Password={SECRET}' ) (;\n  C.Open;", "    C: TADOConnection;", ""),
    "a text that doesn't end": (f"  C.ConnectionString := 'Password={SECRET};\n  C.Open;", "    C: TADOConnection;", ""),
    "a broken form": ("  C.Open;", "    C: TADOConnection;", f"  object C: TADOConnection\n    ConnectionString = 'Password={SECRET}\n    Password = {SECRET} {SECRET}\n  end"),
}


@pytest.mark.parametrize("name", SECRETS)
def test_no_password_reaches_the_report(tmp_path, name):
    body, fields, components = SECRETS[name]
    analysis = click(tmp_path, body, fields=fields, components=components)
    assert flow(analysis) is not None or "C.Open" in body
    everything = json.dumps(analysis.to_dict(), ensure_ascii=False) + render_html(analysis)
    assert SECRET not in everything


# -- notes ---------------------------------------------------------------------


def _notes(tmp_path, files):
    return analyze(tmp_path, files).scan.notes


UNIT = "unit U;\ninterface\ntype\n  TMain = class(TForm)\n    procedure Go(Sender: TObject);\n  end;\nimplementation\nprocedure TMain.Go(Sender: TObject);\nbegin\nend;\nend.\n"
NAVIGATOR = "object Main: TMain\n  object N: TDBNavigator\n{}  end\nend\n"
MOVES = "    VisibleButtons = [nbFirst, nbPrior, nbNext, nbLast]\n"
CONTROL = "1 form control, such as TDBNavigator, can change data without any code: not listed as entry points."
NOTES = [
    ({"U.pas": UNIT, "U.dfm": NAVIGATOR.format("")}, [CONTROL]),
    ({"U.pas": UNIT, "U.dfm": NAVIGATOR.format("    VisibleButtons = [nbFirst, nbPost]\n")}, [CONTROL]),
    ({"U.pas": UNIT, "U.dfm": NAVIGATOR.format(MOVES)}, []),
    ({"U.pas": UNIT, "U.dfm": "object Main: TMain\n  object A: TDataSetDelete\n  end\nend\n"}, [CONTROL]),
    ({"U.pas": UNIT, "U.dfm": "object Main: TMain\n  OnShow = Go\nend\n"}, ["1 of 1 Delphi entry points are not listed: no side effect was found in them."]),
    ({"Main.dfm": "object Main: TMain\n  OnShow = Go\nend\n"},
     ["1 form file without a Pascal class in this project (C++Builder, or a missing unit): handlers not listed."]),
    ({"U.pas": UNIT.replace("begin\nend;", "begin\n  {$I one.inc}\n  {$INCLUDE 'two.inc'}\n  DeleteFile('x');\nend;")},
     ["2 Pascal include files ({$I ...}) not followed: a routine that includes one is never read-only.",
      "1 Delphi routine with side effects: no entry point that leads there was found."]),
    ({"U.pas": UNIT.replace("begin\nend;", "begin\n  {$I+} {$IFDEF X} {$ENDIF}\nend;")}, []),
]


@pytest.mark.parametrize("files, expected", NOTES)
def test_what_is_not_followed_is_counted(tmp_path, files, expected):
    assert _notes(tmp_path, files) == expected


# -- which files are Delphi's --------------------------------------------------


@pytest.mark.parametrize("text, suffix, expected", [
    ("unit A;", ".pas", True), ("{ a } // b\n(* c *)\n  Program A;", ".pas", True), ("\ufeffunit A;", ".pas", True), ("{$MODE OBJFPC}\nunit A;", ".pp", True),
    ("library A;", ".dpr", True), ("procedure A; begin end;", ".pas", True), ("class apache { package { 'x': } }", ".pp", False),
    ("node 'a' { }", ".pp", False), ("# puppet\nclass a { }", ".pp", False), ("procedure A;", ".pp", False), ("", ".pas", False), ("%PDF-1.4", ".pas", False),
    ("PASSWORD=1", ".pas", False),
])
def test_what_a_pascal_file_looks_like(text, suffix, expected):
    assert looks_like_pascal(text, suffix) is expected


@pytest.mark.parametrize("start, expected", [
    (b"object A: TA", True), (b"\xef\xbb\xbfinherited A: TA", True), (b"  inline A: TA", True), (b"TPF0\x02TA", True), (b"\xff\x0a\x00TMAIN\x00\x30\x10\x00\x00\x00\x00TPF0", True),
    (b"\x7fELF", False), (b"", False), (b"<?xml", False), (b"objective", False),
])
def test_what_a_form_file_looks_like(start, expected):
    assert looks_like_form(start) is expected


def test_files_of_others_are_left_alone(tmp_path):
    files = {"site.pp": "class apache {\n  file { '/a': ensure => present }\n}\n", "report.fmx": b"\x00\x01ORACLE FORMS", "app.py": "print(1)\n", "notes.lfm": "nothing"}
    analysis = analyze(tmp_path, files)
    assert [m.path for m in analysis.modules] == ["app.py"]
    assert analysis.scan.notes == run_analysis(write(tmp_path / "x", {"app.py": "print(1)\n"}) or tmp_path / "x").scan.notes


def test_a_large_form_is_read_and_a_large_unit_is_not(tmp_path):
    picture = "    Picture.Data = {\n" + "      0A544A504547496D616765\n" * 60_000 + "    }\n"
    assert len(picture) > 1_000_000
    components = f"  object I: TImage\n{picture}  end\n  object Q: TIBQuery\n    SQL.Strings = (\n      'delete from orders')\n  end"
    analysis = click(tmp_path, "  Q.ExecSQL;", components=components, fields="    Q: TIBQuery;", files={"Big.pas": "unit Big;\n" + "// x\n" * 250_000})
    assert risk(analysis) == "high_risk"
    assert "Big.pas" not in [m.path for m in analysis.modules]
    assert read_form((tmp_path / "MainUnit.dfm").read_bytes()).errors == []


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8-sig", "utf-16"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_encodings_and_line_ends_keep_the_line_numbers(tmp_path, encoding, newline):
    click(tmp_path, "  // für\n  Q.SQL.Text := 'delete from größe';\n  Q.ExecSQL;", fields="    Q: TIBQuery;")
    text = (tmp_path / "MainUnit.pas").read_text(encoding="utf-8")
    line = text.split("\n").index("  Q.ExecSQL;") + 1
    analysis = analyze(tmp_path, {"MainUnit.pas": text.replace("\n", newline).encode(encoding)})
    assert [(r.text, r.where) for r in flow(analysis).reasons] == [("deletes größe records", f"MainUnit.pas:{line}")]

"""Following the code: which SQL a query holds when it runs, over branches, loops, routines, objects and units."""

from __future__ import annotations

import pytest

from .support import analyze, click, effects, flow, reasons, risk, write

QUERY = "    Q: TFDQuery;"
READ, ERASE = "Q.SQL.Text := 'select * from orders';", "Q.SQL.Text := 'delete from orders';"
DELETES = "deletes orders records"
UNKNOWN_SQL = "runs SQL that couldn't be classified as read or write"

# Each of these deletes, on at least one way through the code
HIGH = {
    "text in a variable": ("S := 'delete from orders'; Q.SQL.Text := S; Q.ExecSQL;", "S: string;"),
    "text put together": ("S := 'delete'; S := S + ' from ' + 'orders'; Q.SQL.Text := S; Q.ExecSQL;", "S: string;"),
    "lines": ("Q.SQL.Clear; Q.SQL.Add('delete from orders'); Q.SQL.Add('where id = 1'); Q.ExecSQL;", ""),
    "Append on the lines": ("Q.SQL.Clear; Q.SQL.Append('delete from orders'); Q.ExecSQL;", ""),
    "a list of lines": ("L.Text := 'delete from orders'; Q.SQL.Assign(L); Q.ExecSQL;", "L: TStringList;"),
    "SQL := list": ("L.Add('delete from orders'); Q.SQL := L; Q.ExecSQL;", "L: TStringList;"),
    "Format": ("Q.SQL.Text := Format('delete from %s', ['orders']); Q.ExecSQL;", ""),
    "Format with places": ("Q.SQL.Text := Format('%1:s from %0:s', ['orders', 'delete']); Q.ExecSQL;", ""),
    "StringReplace": ("Q.SQL.Text := StringReplace('delete from #', '#', 'orders', []); Q.ExecSQL;", ""),
    "one branch": (f"if A then {ERASE[:-1]} else {READ[:-1]}; Q.ExecSQL;", "A: Boolean;"),
    "a branch without else": (f"{ERASE} if A then {READ} Q.ExecSQL;", "A: Boolean;"),
    "case": (f"case N of 1: {READ} 2: {ERASE} else {READ} end; Q.ExecSQL;", "N: Integer;"),
    "set at the end of a loop": (f"{READ} while A do begin Q.ExecSQL; {ERASE} end;", "A: Boolean;"),
    "repeat": (f"{READ} repeat Q.ExecSQL; {ERASE} until A;", "A: Boolean;"),
    "for in": (f"{READ} for S in L do begin Q.ExecSQL; {ERASE} end;", "S: string; L: TStringList;"),
    "break": (f"{READ} while True do begin {ERASE} if A then Break; {READ} end; Q.ExecSQL;", "A: Boolean;"),
    "continue": (f"{READ} for N := 1 to 3 do begin Q.ExecSQL; {ERASE} if A then Continue; {READ} end;", "A: Boolean; N: Integer;"),
    "except": (f"{ERASE} try StrToInt('x'); {READ} except Q.ExecSQL; end;", ""),
    "finally": (f"{ERASE} try StrToInt('x'); {READ} finally Q.ExecSQL; end;", ""),
    "after a try": (f"try {ERASE} except {READ} end; Q.ExecSQL;", ""),
    "goto": (f"{READ} goto Two; One: Q.ExecSQL; Exit; Two: {ERASE} goto One;", ""),
    "with": ("with Q do begin SQL.Text := 'delete from orders'; ExecSQL; end;", ""),
    "with on the lines": ("with Q.SQL do begin Clear; Add('delete from orders'); end; Q.ExecSQL;", ""),
    "with two objects": ("with Button1, Q do begin SQL.Text := 'delete from orders'; ExecSQL; end;", ""),
    "with inside with": ("with Button1 do with Q do begin SQL.Text := 'delete from orders'; ExecSQL; end;", ""),
    "the last object of a with": ("with M, Q do Delete;", "M: TFDMemTable;"),
    "with on a new object": ("with TFDQuery.Create(nil) do begin SQL.Text := 'delete from orders'; ExecSQL; Free; end;", ""),
    "another name for it": ("R := Q; R.SQL.Text := 'delete from orders'; Q.ExecSQL;", "R: TFDQuery;"),
    "a dataset through its base class": ("D := Q; D.Delete;", "D: TDataSet;"),
    "a cast": ("D := Q; (D as TFDQuery).SQL.Text := 'delete from orders'; TFDQuery(D).ExecSQL;", "D: TDataSet;"),
    "other spelling": ("q.sql.TEXT := 'DELETE FROM orders'; Q.EXECSQL;", ""),
    "an anonymous method": ("P := procedure begin C.ExecSQL('delete from orders'); end; P();", "P: TProc; C: TFDConnection;"),
    "a constant": ("Q.SQL.Text := K; Q.ExecSQL;", "X: Integer; const K = 'delete ' + 'from orders';"),
    "an inline variable": ("var S := 'delete from orders'; Q.SQL.Text := S; Q.ExecSQL;", ""),
    "both sides of an IFDEF": (f"{{$IFDEF PROD}} {ERASE} {{$ELSE}} {READ} {{$ENDIF}} Q.ExecSQL;", ""),
    "a second statement": ("Q.SQL.Text := 'select * from orders; delete from orders'; Q.Open;", ""),
    "seventeen reads and one delete": ("".join(f"if A then Q.SQL.Text := 'select {n} from orders';" for n in range(17)) + f"if A then {ERASE} Q.ExecSQL;", "A: Boolean;"),
}


@pytest.mark.parametrize("name", HIGH)
def test_a_delete_on_any_way_through_the_code_counts(tmp_path, name):
    body, local = HIGH[name]
    analysis = click(tmp_path, f"  {body}", local, fields=QUERY)
    assert risk(analysis) == "high_risk", reasons(analysis)
    assert any(r in (DELETES, "deletes database records") for r in reasons(analysis))


# The text can't be known, so it isn't a read
UNKNOWN = {
    "from the screen": ("Q.SQL.Text := Button1.Caption; Q.Open;", ""),
    "from a file": ("Q.SQL.LoadFromFile('a.sql'); Q.Open;", ""),
    "never set": ("Q.Open;", ""),
    "a table name from the screen as verb": ("Q.SQL.Text := Button1.Caption + ' from orders'; Q.Open;", ""),
    "a macro": ("Q.SQL.Text := 'select * from orders !Filter'; Q.Open;", ""),
    "a macro with &": ("Q.SQL.Text := 'select * from orders &Filter'; Q.Open;", ""),
    "a procedure that is selected from": ("Q.SQL.Text := 'select * from close_day(1)'; Q.Open;", ""),
    "a query from elsewhere": ("R := FindComponent('Q') as TFDQuery; R.Open;", "R: TFDQuery;"),
    "a loop that puts it together": ("Q.SQL.Text := ''; while A do Q.SQL.Text := Q.SQL.Text + Button1.Caption; Q.Open;", "A: Boolean;"),
    "sixteen plain reads and a procedure": (
        "".join(f"if A then Q.SQL.Text := 'select {n} from orders';" for n in range(16)) + "if A then Q.SQL.Text := 'select * from close_day(1)'; Q.Open;", "A: Boolean;"),
    "MySQL runs this comment": ("Q.SQL.Text := '/*!50000 delete from orders */ select 1'; Q.Open;", ""),
    "a variable that is replaced": ("Q := TFDQuery(FindComponent('Q2')); Q.Open;", ""),
}


@pytest.mark.parametrize("name", UNKNOWN)
def test_sql_that_cannot_be_followed_is_never_a_read(tmp_path, name):
    body, local = UNKNOWN[name]
    analysis = click(tmp_path, f"  {body}", local, fields=QUERY)
    assert risk(analysis) in ("low_risk_write", "high_risk"), effects(analysis)
    assert reasons(analysis)


READS = {
    "plain": (f"{READ} Q.Open;", ""),
    "replaced before it runs": (f"{ERASE} {READ} Q.Open;", ""),
    "cleared before it runs": ("Q.SQL.Text := 'delete from orders'; Q.SQL.Clear; Q.SQL.Add('select * from orders'); Q.Open;", ""),
    "a value in the text": ("Q.SQL.Text := 'select * from orders where id = ' + IntToStr(5); Q.Open;", ""),
    "an order from the screen": ("Q.SQL.Text := 'select * from orders order by ' + QuotedStr(Button1.Caption); Q.Open;", ""),
    "a database first": ("Q.SQL.Text := 'use shop; select * from orders'; Q.Open;", ""),
    "a declared value first": ("Q.SQL.Text := 'declare @id as integer; set @id = :id; select * from orders where id = @id'; Q.Open;", ""),
    "a & in a text": ("Q.SQL.Text := 'select * from orders where name = ''a&b'''; Q.Open;", ""),
}


@pytest.mark.parametrize("name", READS)
def test_a_read_stays_a_read(tmp_path, name):
    body, local = READS[name]
    analysis = click(tmp_path, f"  {body}", local, fields=QUERY)
    assert effects(analysis) == [("db", "read", "", "orders")] and risk(analysis) == "read_only"


ROUTINES = {
    "the caller gives the text": ("Run('delete from orders');", "procedure Run(const S: string); begin Main.Q.SQL.Text := S; Main.Q.ExecSQL; end;"),
    "over two routines": ("Run('delete from orders');",
                          "procedure Two(S: string); begin Main.Q.SQL.Text := S; Main.Q.ExecSQL; end; procedure Run(S: string); begin Two(S); end;"),
    "the caller gives a part": ("Run('orders');", "procedure Run(T: string); begin Main.Q.SQL.Text := 'delete from ' + T; Main.Q.ExecSQL; end;"),
    "the caller gives the query": ("Q.SQL.Text := 'delete from orders'; Run(Q);", "procedure Run(D: TFDQuery); begin D.ExecSQL; end;"),
    "a function gives the text": ("Q.SQL.Text := Text; Q.ExecSQL;", "function Text: string; begin Result := 'delete from orders'; end;"),
    "a function's own name": ("Q.SQL.Text := Text; Q.ExecSQL;", "function Text: string; begin Text := 'delete from orders'; end;"),
    "Exit with a value": ("Q.SQL.Text := Text; Q.ExecSQL;", "function Text: string; begin Exit('delete from orders'); end;"),
    "a function gives a query": ("Make.ExecSQL;",
                                 "function Make: TFDQuery; begin Result := TFDQuery.Create(nil); Result.SQL.Text := 'delete from orders'; end;"),
    "another routine sets the text": ("Q.SQL.Text := 'select * from orders'; Fill; Q.ExecSQL;", "procedure Fill; begin Main.Q.SQL.Text := 'delete from orders'; end;"),
    "another routine set it before": ("Q.ExecSQL;", "procedure Fill; begin Main.Q.SQL.Text := 'delete from orders'; end;"),
    "a routine changes the query it is given": ("Q.SQL.Text := 'select * from orders'; Fill(Q); Q.ExecSQL;",
                                                "procedure Fill(D: TFDQuery); begin D.SQL.Text := 'delete from orders'; end;"),
    "it gives the query on": ("Q.SQL.Text := 'select 1 from orders'; One(Q); Q.ExecSQL;", (
        "procedure Three(D: TFDQuery); begin D.SQL.Text := 'delete from orders'; end; procedure Two(D: TFDQuery); begin Three(D); end;"
        "procedure One(D: TFDQuery); begin Two(D); end;")),
    "routines that call each other": ("One(1);", (
        "procedure Two(N: Integer); forward; procedure One(N: Integer); begin Two(N); end;"
        "procedure Two(N: Integer); begin One(N); Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;")),
    "a nested routine": ("Run;", "procedure Run; var S: string; procedure Inner; begin S := 'delete from orders'; end;"
                                 "begin S := 'select 1 from orders'; Inner; Main.Q.SQL.Text := S; Main.Q.ExecSQL; end;"),
    "an overload": ("Run(1);", "procedure Run(N: Integer); overload; begin end;"
                               "procedure Run(S: string); overload; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
}


@pytest.mark.parametrize("name", ROUTINES)
def test_over_routines(tmp_path, name):
    body, helpers = ROUTINES[name]
    analysis = click(tmp_path, f"  {body}", fields=QUERY, helpers=helpers)
    expected = {"the caller gives a part": "deletes database records", "a routine changes the query it is given": UNKNOWN_SQL, "it gives the query on": UNKNOWN_SQL}
    assert expected.get(name, DELETES) in reasons(analysis), effects(analysis)


CLASSES = {
    "a method": ("Shop.Clean;", "  TShop = class procedure Clean; end;", "procedure TShop.Clean; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a virtual method of a child": ("Shop.Clean;", "  TShop = class procedure Clean; virtual; abstract; end; TBig = class(TShop) procedure Clean; override; end;",
                                    "procedure TBig.Clean; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a property that writes": ("Shop.State := 1;", "  TShop = class procedure SetState(N: Integer); property State: Integer read FState write SetState; end;",
                               "procedure TShop.SetState(N: Integer); begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a property that reads": ("if Shop.State = 1 then Exit;", "  TShop = class function GetState: Integer; property State: Integer read GetState; end;",
                              "function TShop.GetState: Integer; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a constructor": ("Shop := TShop.Create;", "  TShop = class constructor Create; end;",
                      "constructor TShop.Create; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "inherited": ("Big.Clean;", "  TShop = class procedure Clean; virtual; end; TBig = class(TShop) procedure Clean; override; end;",
                  "procedure TShop.Clean; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end; procedure TBig.Clean; begin inherited; end;"),
    "an interface": ("Face.Clean;", "  IClean = interface procedure Clean; end; TShop = class(TInterfacedObject, IClean) procedure Clean; end;",
                     "procedure TShop.Clean; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a class helper": ("Shop.Clean;", "  TShop = class end; TShopHelper = class helper for TShop procedure Clean; end;",
                       "procedure TShopHelper.Clean; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
    "a thread": ("Worker := TWorker.Create(False);", "  TWorker = class(TThread) procedure Execute; override; end;",
                 "procedure TWorker.Execute; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"),
}


@pytest.mark.parametrize("name", CLASSES)
def test_over_classes(tmp_path, name):
    body, types, helpers = CLASSES[name]
    declared = {"TShop": "Shop: TShop;", "TBig": "Big: TBig;", "IClean": "Face: IClean;", "TWorker": "Worker: TWorker;"}
    local = " ".join(text for kind, text in declared.items() if f"{kind} =" in types)
    analysis = click(tmp_path, f"  {body}", local, fields=QUERY, helpers=helpers, types=types)
    assert risk(analysis) == "high_risk" and DELETES in reasons(analysis), effects(analysis)


@pytest.mark.parametrize("name", ["Fill", "Print", "Close", "Update", "Show", "Text"])
def test_a_routine_named_like_something_a_form_has(tmp_path, name):
    """`Print` is TForm's own method, but a routine of the project with that name is not passed over."""
    helpers = f"procedure {name}; begin Main.Q.SQL.Text := 'delete from orders'; Main.Q.ExecSQL; end;"
    assert risk(click(tmp_path / "plain", f"  {name};", fields=QUERY, helpers=helpers)) == "high_risk"
    assert risk(click(tmp_path / "with", f"  with Button1 do {name};", fields=QUERY, helpers=helpers)) == "high_risk"


def test_a_variable_named_like_something_a_control_has(tmp_path):
    body = "  with Button1 do Text := 'delete from orders';\n  Q.SQL.Text := Text; Q.ExecSQL;"
    assert risk(click(tmp_path / "assigned", body, "Text: string;", fields=QUERY)) == "high_risk"
    body = "  Hint := 'delete from orders';\n  with Button1 do Q.SQL.Text := Hint;\n  Q.ExecSQL;"
    assert risk(click(tmp_path / "used", body, "Hint: string;", fields=QUERY)) == "high_risk"


def test_a_method_without_code_is_unresolved(tmp_path):
    analysis = click(tmp_path, "  Shop.Clean;", "Shop: TShop;", types="  TShop = class procedure Clean; virtual; abstract; end;")
    assert reasons(analysis) == ["calls Shop.Clean, which could not be resolved; its effects are unverified"]


def test_a_routine_in_another_unit_is_found_through_uses(tmp_path):
    other = "unit Work;\ninterface\nprocedure Clean;\nimplementation\nuses MainUnit;\nprocedure Clean;\nbegin\n  Main.Q.SQL.Text := 'delete from orders';\n  Main.Q.ExecSQL;\nend;\nend.\n"
    analysis = click(tmp_path, "  Clean;", fields=QUERY, uses=", Work", files={"Work.pas": other})
    assert risk(analysis) == "high_risk"
    assert [r.where for r in flow(analysis).reasons] == ["Work.pas:9"]


def test_the_last_unit_of_uses_wins(tmp_path):
    def unit(name, sql):
        return f"unit {name};\ninterface\nuses FireDAC.Comp.Client;\nprocedure Clean(C: TFDConnection);\nimplementation\nprocedure Clean(C: TFDConnection);\nbegin\n  C.ExecSQL('{sql}');\nend;\nend.\n"

    files = {"One.pas": unit("One", "select 1 from orders"), "Two.pas": unit("Two", "delete from orders")}
    write(tmp_path, {})
    assert risk(click(tmp_path / "a", "  Clean(C);", "C: TFDConnection;", uses=", One, Two", files=files)) == "high_risk"
    assert risk(click(tmp_path / "b", "  Clean(C);", "C: TFDConnection;", uses=", Two, One", files=files)) == "read_only"
    assert risk(click(tmp_path / "c", "  Two.Clean(C);", "C: TFDConnection;", uses=", Two, One", files=files)) == "high_risk"


def test_two_units_with_the_same_name_do_not_hide_the_write(tmp_path):
    def unit(sql):
        return f"unit Work;\ninterface\nprocedure Clean(C: TFDConnection);\nimplementation\nprocedure Clean(C: TFDConnection);\nbegin\n  C.ExecSQL('{sql}');\nend;\nend.\n"

    for number, texts in enumerate((("select 1 from orders", "delete from orders"), ("delete from orders", "select 1 from orders"))):
        files = {"a/Work.pas": unit(texts[0]), "b/Work.pas": unit(texts[1])}
        assert risk(click(tmp_path / str(number), "  Clean(C);", "C: TFDConnection;", uses=", Work", files=files)) == "high_risk"


def test_two_classes_with_the_same_name_do_not_hide_the_write(tmp_path):
    def unit(sql):
        return ("unit Work;\ninterface\ntype\n  TShop = class\n    procedure Clean(C: TFDConnection);\n  end;\nimplementation\n"
                f"procedure TShop.Clean(C: TFDConnection);\nbegin\n  C.ExecSQL('{sql}');\nend;\nend.\n")

    for number, texts in enumerate((("select 1 from orders", "delete from orders"), ("delete from orders", "select 1 from orders"))):
        files = {"a/Work.pas": unit(texts[0]), "b/Work.pas": unit(texts[1])}
        for uses in ("", ", Work"):
            analysis = click(tmp_path / f"{number}{len(uses)}", "  Shop.Clean(C);", "C: TFDConnection; Shop: TShop;", uses=uses, files=files)
            assert risk(analysis) == "high_risk"


def test_code_that_cannot_be_parsed_is_never_read_only(tmp_path):
    analysis = click(tmp_path, f"  {READ} Q.Open;\n  if ) then ((;", fields=QUERY)
    assert risk(analysis) == "low_risk_write"
    assert any("could not be parsed" in r or "parse" in r for r in reasons(analysis)), reasons(analysis)


def test_an_include_file_is_named_and_never_read_only(tmp_path):
    analysis = click(tmp_path, f"  {READ} Q.Open;\n  {{$I clean.inc}}", fields=QUERY)
    assert risk(analysis) == "low_risk_write"
    assert any("clean.inc" in r for r in reasons(analysis)), reasons(analysis)
    assert "1 Pascal include file ({$I ...}) not followed: a routine that includes one is never read-only." in analysis.scan.notes


def test_units_in_a_circle(tmp_path):
    files = {f"U{n}.pas": f"unit U{n};\ninterface\nuses U{(n + 1) % 3};\nprocedure P{n};\nimplementation\nprocedure P{n};\nbegin\n  P{(n + 1) % 3};\nend;\nend.\n" for n in range(3)}
    files["U2.pas"] = files["U2.pas"].replace("  P0;", "  P0;\n  DeleteFile('x');")
    files["App.dpr"] = "program App;\nuses U0;\nbegin\n  P0;\nend.\n"
    assert risk(analyze(tmp_path, files), "App.dpr") == "low_risk_write"


@pytest.mark.parametrize("base, method, body, expected", [
    ("TDataLink", "Edit", "inherited", [("db", "write", "update")]), ("TDataLink", "Edit", "inherited Edit", [("db", "write", "update")]),
    ("TQuery", "Post", "inherited", [("db", "write", "update")]), ("TIdHTTP", "Delete", "inherited", [("http_out", "write", "delete")]),
    ("TIniFile", "UpdateFile", "inherited", [("file", "write", "")]), ("TMissing", "Save", "inherited", [("unresolved", "unknown", "")]),
    ("TMissing", "WMPaste", "inherited", []), ("TButton", "Click", "inherited", []), ("TList", "Clear", "inherited", []),
])
def test_inherited_runs_what_the_library_class_does(tmp_path, base, method, body, expected):
    types = f"  TMine = class({base})\n    procedure {method}; override;\n  end;\n"
    helpers = f"procedure TMine.{method};\nbegin\n  {body};\nend;\n"
    analysis = click(tmp_path, f"  Mine.{method};", fields="    Mine: TMine;", types=types, helpers=helpers)
    assert [e[:3] for e in effects(analysis, f"TMine.{method}")] == expected

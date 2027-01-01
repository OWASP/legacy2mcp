"""What each type and function of the libraries does: one row, one test, with the exact effect."""

from __future__ import annotations

import pytest

from .support import click, effects, reasons, risk

WRITES, READS, ERASES = ("file", "write", "", ""), ("file", "read", "", ""), ("file", "write", "delete", "")
REGISTRY = ("file", "write", "", "registry")
SELECT = ("db", "read", "", "orders")

DATASET = [  # on `Q: TFDQuery` with SELECT text, so the text is read and the member changes the records
    ("Q.Edit", "update"), ("Q.Append", "insert"), ("Q.Insert", "insert"), ("Q.Post", "update"), ("Q.Delete", "delete"),
    ("Q.ApplyUpdates(0)", "update"), ("Q.AppendRecord([1])", "insert"), ("Q.InsertRecord([1])", "insert"), ("Q.UpdateRecord", "update"),
    ("Q.CheckBrowseMode", "update"), ("Q.SetFields([1])", "update"), ("Q.EmptyDataSet", "delete"),
    ("Q.FieldByName('Paid').AsBoolean := True", "update"), ("Q.Fields[0].Value := 1", "update"), ("Q['Paid'] := 1", "update"),
    ("Q.FieldValues['Paid'] := 1", "update"), ("Q.Fields.FieldByName('Paid').AsString := 'x'", "update"),
    ("Q.FieldByName('Paid').Clear", "update"), ("(Q.FieldByName('Photo') as TBlobField).LoadFromFile('a.png')", "update"),
]


@pytest.mark.parametrize("statement, verb", DATASET)
def test_a_dataset_member_that_changes_records(tmp_path, statement, verb):
    analysis = click(tmp_path, f"  Q.SQL.Text := 'select * from orders';\n  {statement};", fields="    Q: TFDQuery;")
    assert effects(analysis) == [("db", "write", verb, "orders")]
    assert risk(analysis) == ("high_risk" if verb == "delete" else "low_risk_write")


@pytest.mark.parametrize("statement", [
    "Q.First", "Q.Next", "Q.Close", "Q.DisableControls", "if Q.Eof then Exit", "Total := Q.FieldByName('Total').AsInteger", "Q.Filter := 'x = 1'",
    "Q.ParamByName('Id').AsInteger := 5", "Q.Params[0].Value := 5", "Q.Cancel", "Total := Q['Total']", "Q.Prepare", "Q.Locate('Id', 1, [])",
    "Q.Connection := nil", "Total := Q.RecordCount",
])
def test_a_dataset_member_that_changes_nothing(tmp_path, statement):
    analysis = click(tmp_path, f"  {statement};", "Total: Integer;", fields="    Q: TFDQuery;")
    assert effects(analysis) == []
    assert risk(analysis) == "not listed"


@pytest.mark.parametrize("kind", [
    "TQuery", "TADOQuery", "TADODataSet", "TFDQuery", "TIBQuery", "TSQLQuery", "TZQuery", "TUniQuery", "TMyQuery", "TOraQuery", "TpFIBDataSet",
    "TIBDataSet", "TADQuery", "TZReadOnlyQuery", "TADOCommand", "TIBSQL", "TFDCommand", "TpFIBQuery",
])
def test_the_text_of_a_query_decides(tmp_path, kind):
    analysis = click(tmp_path, "  Q.SQL.Text := 'delete from orders';\n  Q.ExecSQL;", fields=f"    Q: {kind};")
    assert effects(analysis) == [("db", "write", "delete", "orders")]
    (tmp_path / "read").mkdir()
    analysis = click(tmp_path / "read", "  Q.SQL.Text := 'select * from orders';\n  Q.Open;", fields=f"    Q: {kind};")
    assert effects(analysis) == [SELECT] and risk(analysis) == "read_only"


ROWS = [
    # tables, procedures and connections
    ("T: TADOTable", "T.TableName := 'orders'; T.Open", [("db", "read", "", "orders")]),
    ("T: TTable", "T.TableName := 'orders'; T.Delete", [("db", "write", "delete", "orders")]),
    ("T: TTable", "T.TableName := 'orders'; T.EmptyTable", [("db", "write", "delete", "orders")]),
    ("P: TStoredProc", "P.StoredProcName := 'CloseDay'; P.ExecProc", [("db", "unknown", "stored procedure", "CloseDay")]),
    ("P: TFDStoredProc", "P.StoredProcName := 'CloseDay'; P.Open", [("db", "unknown", "stored procedure", "CloseDay")]),
    ("C: TFDConnection", "C.ExecSQL('delete from orders')", [("db", "write", "delete", "orders")]),
    ("C: TADOConnection", "C.Execute('update orders set a = 1')", [("db", "write", "update", "orders")]),
    ("C: TZConnection", "C.ExecuteDirect('drop table orders')", [("db", "write", "drop", "orders")]),
    ("C: TFDConnection", "C.ExecSQLScalar('select count(*) from orders')", [SELECT]),
    ("C: TFDConnection", "C.StartTransaction; C.Commit", []),
    ("Q: TFDQuery", "Q.Open('select * from orders')", [SELECT]),
    ("Q: TFDQuery", "Q.ExecSQL('insert into orders values (1)')", [("db", "write", "insert", "orders")]),
    ("Q: TADOQuery", "Q.SQL.Text := 'select * from orders'; Q.Active := True", [SELECT]),
    ("Q: TADOQuery", "Q.SQL.Text := 'select * from orders'; Q.Active := False", []),
    ("D: TADODataSet", "D.CommandText := 'delete from orders'; D.Open", [("db", "write", "delete", "orders")]),
    ("B: TBatchMove", "B.Execute", [("db", "write", "insert", "")]),
    ("D: TClientDataSet", "D.ApplyUpdates(0)", [("db", "write", "update", "")]),
    # records that are only in memory
    ("M: TFDMemTable", "M.Append; M.FieldByName('A').AsString := 'x'; M.Post; M.Delete", []),
    ("M: TRxMemoryData", "M.SaveToFile('a.dat')", [WRITES]),
    # the names are the same, the objects aren't
    ("L: TStringList", "L.Delete(0)", []),
    ("L: TStringList", "L.Append('x'); L.Insert(0, 'delete from orders')", []),
    ("L: TList", "L.Delete(0); L.Insert(0, nil)", []),
    ("S: string", "Delete(S, 1, 2); Insert('x', S, 1)", []),
    ("G: TListView", "G.Items.Delete(0)", []),
    # web
    ("H: TIdHTTP", "H.Get('https://api.test/orders')", [("http_out", "read", "", "https://api.test")]),
    ("H: TIdHTTP", "H.Post('https://api.test/orders', nil)", [("http_out", "write", "post", "https://api.test")]),
    ("H: TIdHTTP", "H.Put('https://api.test/orders', nil)", [("http_out", "write", "put", "https://api.test")]),
    ("H: TIdHTTP", "H.Delete('https://api.test/orders')", [("http_out", "write", "delete", "https://api.test")]),
    ("H: TNetHTTPClient", "H.Patch('https://api.test/orders')", [("http_out", "write", "patch", "https://api.test")]),
    ("H: THTTPSend", "H.HTTPMethod('GET', 'https://api.test/a')", [("http_out", "read", "", "https://api.test")]),
    ("H: THTTPSend", "H.HTTPMethod('DELETE', 'https://api.test/a')", [("http_out", "write", "delete", "https://api.test")]),
    ("H: THTTPSend; M: string", "M := Button1.Caption; H.HTTPMethod(M, 'https://api.test/a')", [("http_out", "unknown", "", "https://api.test")]),
    ("R: TRESTRequest", "R.Method := rmPOST; R.Execute", [("http_out", "write", "post", "")]),
    ("R: TRESTRequest", "R.Method := rmDELETE; R.Execute", [("http_out", "write", "delete", "")]),
    ("R: TRESTRequest", "R.Method := TRESTRequestMethod.rmGET; R.Execute", [("http_out", "read", "", "")]),
    ("S: TIdTCPClient", "S.IOHandler.WriteLn('x')", [("http_out", "write", "", "")]),
    ("F: TIdFTP", "F.Put('a.txt')", [("http_out", "write", "", "")]),
    ("F: TIdFTP", "F.Get('a.txt', 'b.txt')", [WRITES, ("http_out", "read", "", "")]),
    # mail
    ("M: TIdSMTP", "M.Send(nil)", [("email", "write", "send", "")]),
    ("M: TIdSMTP", "M.Connect; M.Disconnect", []),
    # programs
    ("", "ShellExecute(0, 'open', 'notepad.exe', nil, nil, 1)", [("process", "write", "", "")]),
    ("", "ShellExecute(0, 'open', PChar(Button1.Caption), nil, nil, 1)", [("process", "write", "dynamic", "")]),
    ("", "WinExec('calc.exe', 1)", [("process", "write", "", "")]),
    ("S: string", "S := Button1.Caption; WinExec(PAnsiChar(S), 1)", [("process", "write", "dynamic", "")]),
    ("S: string", "S := Button1.Caption; CreateProcess(nil, PChar(S), nil, nil, False, 0, nil, nil, SI, PI)", [("process", "write", "dynamic", "")]),
    ("P: TProcess", "P.Executable := 'ls'; P.Execute", [("process", "write", "", "")]),
    ("P: TProcess", "P.Execute", [("process", "write", "dynamic", "")]),
    ("X: OleVariant", "X := CreateOleObject('Excel.Application'); X.Workbooks.Open('a.xls')", [("unresolved", "unknown", "", "")]),
    ("X: OleVariant", "X := CreateOleObject('ADODB.Connection'); X.Execute('delete from orders')", [("db", "write", "delete", "orders")]),
    # files
    ("F: TextFile", "AssignFile(F, 'a'); Rewrite(F); Writeln(F, 'x'); CloseFile(F)", [WRITES, WRITES]),
    ("F: TextFile; S: string", "AssignFile(F, 'a'); Reset(F); Readln(F, S); CloseFile(F)", [READS, READS]),
    ("", "Writeln('x')", []),
    ("", "DeleteFile('a.txt')", [ERASES]),
    ("", "SysUtils.DeleteFile('a.txt')", [ERASES]),
    ("", "RenameFile('a', 'b')", [WRITES]),
    ("", "ForceDirectories('a')", [WRITES]),
    ("", "CopyFile('a', 'b', False)", [WRITES]),
    ("", "if FileExists('a') then Exit", []),
    ("", "TFile.WriteAllText('a', 'b')", [WRITES]),
    ("", "TFile.Delete('a')", [ERASES]),
    ("S: string", "S := TFile.ReadAllText('a')", [READS]),
    ("", "TDirectory.Delete('a', True)", [ERASES]),
    ("L: TStringList", "L.SaveToFile('a')", [WRITES]),
    ("L: TStringList", "L.LoadFromFile('a')", [READS]),
    ("S: TFileStream", "S := TFileStream.Create('a', fmCreate)", [WRITES]),
    ("S: TFileStream", "S := TFileStream.Create('a', fmOpenRead or fmShareDenyNone)", [READS]),
    ("S: TFileStream; M: Word", "S := TFileStream.Create('a', M)", [WRITES]),
    ("S: TStreamWriter", "S := TStreamWriter.Create('a')", [WRITES]),
    ("S: TMemoryStream", "S.Write(S, 1)", []),
    ("I: TIniFile", "I.WriteString('a', 'b', 'c')", [WRITES]),
    ("I: TIniFile", "I.ReadString('a', 'b', 'c')", []),
    ("I: TIniFile", "I.EraseSection('a')", [ERASES]),
    ("R: TRegistry", "R.WriteString('a', 'b')", [REGISTRY]),
    ("R: TRegistry", "R.DeleteKey('a')", [("file", "write", "delete", "registry")]),
    ("R: TRegistry", "R.OpenKey('a', True)", [REGISTRY]),
    ("R: TRegistry", "R.OpenKey('a', False); R.ReadString('b')", []),
    ("Z: TZipFile", "Z.ExtractAll('a')", [WRITES]),
    # what can't be seen
    ("U: TSomething", "U.DoWork(1)", [("unresolved", "unknown", "", "")]),
    ("", "SomethingUnseen(1)", [("unresolved", "unknown", "", "")]),
    ("", "SomethingUnseen", [("unresolved", "unknown", "", "")]),
    ("B: Boolean", "B := SaveEverything", [("unresolved", "unknown", "", "")]),
    ("B: Boolean", "B := TCPSend(1)", [("unresolved", "unknown", "", "")]),
    ("U: TSomething", "TcxEdit(U).SetFocus", []),
]


@pytest.mark.parametrize("local, statements, expected", ROWS, ids=[r[1][:60] for r in ROWS])
def test_what_a_library_does(tmp_path, local, statements, expected):
    analysis = click(tmp_path, f"  {statements};", f"{local};" if local else "", uses=", FMTBcd")
    assert effects(analysis) == expected


def test_an_unresolved_call_is_never_read_only_and_says_why(tmp_path):
    analysis = click(tmp_path, "  Q.SQL.Text := 'select 1 from orders'; Q.Open; Report.Launch(1);", fields="    Q: TFDQuery;")
    assert risk(analysis) == "low_risk_write"
    assert reasons(analysis) == ["calls Report.Launch, which could not be resolved; its effects are unverified"]


@pytest.mark.parametrize("library, name, expected", [
    ("user32.dll", "MessageBeep", []), ("shell32.dll", "ShellExecuteA", [("process", "write", "dynamic", "")]),
    ("kernel32.dll", "DeleteFileA", [ERASES]), ("fiscal.dll", "PrintReceipt", [("process", "write", "", "fiscal.dll")]),
])
def test_a_function_of_a_dll(tmp_path, library, name, expected):
    analysis = click(tmp_path, f"  {name}(Button1.Caption);", helpers=f"function {name}(S: PChar): Integer; stdcall; external '{library}';")
    assert effects(analysis) == expected


PARTS = "    Q: TFDQuery;\n    Src: TDataSource;\n    Link: TFieldDataLink;\n    Chart1: TChart;\n    Grid: TDBGrid;\n    P: TDataSetProvider;\n    Lbl: TLabel;"


@pytest.mark.parametrize("statement, expected", [
    ("Grid.Columns[0].Grid.DataSource.DataSet.Post", ("db", "write", "update")),
    ("TColumn(Sender).Grid.DataSource.DataSet.Edit", ("db", "write", "update")),
    ("TColumn(Sender).Field.AsString := 'x'", ("db", "write", "update")),
    ("Src.Edit", ("db", "write", "update")), ("Link.Edit", ("db", "write", "update")), ("Link.UpdateRecord", ("db", "write", "update")),
    ("P.ApplyUpdates(Data, 0, Errors)", ("db", "write", "update")), ("Src.DataSet.Delete", ("db", "write", "delete")),
    ("Chart1.SaveToBitmapFile('x.bmp')", ("file", "write", "")), ("Grid.Foo.ApplyUpdates", ("unresolved", "unknown", "")),
])
def test_a_dataset_or_file_behind_a_component_is_still_seen(tmp_path, statement, expected):
    analysis = click(tmp_path, f"  {statement};", fields=PARTS)
    assert [e[:3] for e in effects(analysis)] == [expected]


@pytest.mark.parametrize("statement", [
    "Grid.DataSource.DataSet.First", "Src.DataSet.Close", "Lbl.Caption := Grid.DataSource.DataSet.FieldByName('a').AsString", "Lbl.DataSource := Src",
])
def test_reading_what_is_behind_a_component_changes_nothing(tmp_path, statement):
    assert risk(click(tmp_path, f"  {statement};", fields=PARTS)) == "not listed"


@pytest.mark.parametrize("statement", [
    "Updates.Commands[arInsert].Execute", "Items.Items[0].SendCommand('x')", "Items.Last.LoadSomeData", "Other.Reload", "Other.Reload(1)", "Self.Missing",
    "Method.Invoke(Self, [])",
])
def test_a_call_that_only_its_name_tells_about_is_not_harmless(tmp_path, statement):
    fields = "    Updates: TFDUpdateSQL;\n    Items: TObjectList;\n    Other: TOther;"
    analysis = click(tmp_path, f"  {statement};", fields=fields, types="  TOther = class(TForm)\n  end;\n")
    assert [e[:2] for e in effects(analysis)] == [("unresolved", "unknown")]


@pytest.mark.parametrize("statement", ["Other.Show", "if Other.Ready then Close", "Other.Tag := 1", "Caption := Http.Request.UserAgent", "Http.Request.Accept := 'x'"])
def test_members_of_known_components_are_harmless(tmp_path, statement):
    analysis = click(tmp_path, f"  {statement};", fields="    Other: TOther;\n    Http: TIdHTTP;", types="  TOther = class(TForm)\n  end;\n")
    assert risk(analysis) == "not listed"


@pytest.mark.parametrize("statement, expected", [
    ("with Q, List do Delete(0)", []), ("with Q, Objects do Delete(0)", []), ("with Q, Names do Delete(0)", []),
    ("with List, Q do Delete", [("db", "write", "delete")]), ("with Q, List do Post", [("db", "write", "update")]),
])
def test_the_last_object_of_a_with_that_has_the_member_is_meant(tmp_path, statement, expected):
    fields = "    Q: TFDQuery;\n    List: TList;\n    Objects: TObjectList<TObject>;\n    Names: TStringList;"
    assert [e[:3] for e in effects(click(tmp_path, f"  {statement};", fields=fields))] == expected


@pytest.mark.parametrize("fields, local, globals", [
    ("    Selection: TFDQuery;\n", "", ""), ("", "Selection: TFDQuery;", ""), ("", "", "var\n  Selection: TFDQuery;\n"),
])
def test_an_object_of_the_project_is_not_hidden_by_a_member_the_with_may_have(tmp_path, fields, local, globals):
    analysis = click(tmp_path, "  with Grid do Selection.Delete;", local, fields=fields + "    Grid: TStringGrid;", globals=globals)
    assert risk(analysis) == "high_risk"

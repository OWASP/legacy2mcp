"""What starts the code: events of a form, actions, messages, programs and WebBroker routes."""

from __future__ import annotations

import pytest

from .support import analyze, click, effects, flow, reasons, risk

CLEAN = "  C.ExecSQL('delete from orders');"


def _unit(name, declared, code, uses="Forms"):
    return f"unit {name};\ninterface\nuses {uses};\ntype\n{declared}\nimplementation\n{code}\nend.\n"


def _form(methods, body=CLEAN, name="Main", base="TForm", fields="    C: TFDConnection;", extra="", unit=None, uses="Forms"):
    """A form class whose methods all run `body`."""
    declared = f"  T{name} = class({base})\n{fields}\n" + "".join(f"    {m}\n" for m in methods) + "  end;"
    code = "".join(f"{m.split(' ')[0]} T{name}.{m.split(' ', 1)[1].split(' message')[0].rstrip(';')};\nbegin\n{body}\nend;\n" for m in methods)
    return _unit(unit or f"U{name}", declared, code + extra, uses)


def _listed(analysis):
    return sorted(f.entry_name for f in analysis.flows)


# -- events -------------------------------------------------------------------


@pytest.mark.parametrize("event", ["OnClick", "OnShow", "BeforePost", "AfterScroll", "OnMyOwnEvent", "Whatever"])
def test_a_property_that_names_a_method_is_an_event(tmp_path, event):
    analysis = analyze(tmp_path, {
        "UMain.pas": _form(["procedure Run(Sender: TObject);"]),
        "UMain.dfm": f"object Main: TMain\n  object B: TThing\n    {event} = Run\n  end\nend\n",
    })
    assert [(e.kind, e.framework, e.name, e.file, e.line) for e in analysis.entry_points] == [("message_handler", "delphi", "TMain.Run", "UMain.pas", 10)]
    assert [(r.text, r.where) for r in flow(analysis, "TMain.Run").reasons] == [("deletes orders records", "UMain.pas:12")]


def test_a_name_or_a_sender_alone_is_not_an_event(tmp_path):
    analysis = analyze(tmp_path, {
        "UMain.pas": _form(["procedure Button1Click(Sender: TObject);", "procedure FormCreate(Sender: TObject);"]),
        "UMain.dfm": "object Main: TMain\n  Caption = 'FormCreate'\n  object Button1: TButton\n    Caption = 'Button1Click'\n    Tag = Other\n  end\nend\n",
    })
    assert analysis.entry_points == []
    assert "2 Delphi routines with side effects: no entry point that leads there was found." in analysis.scan.notes


def test_a_handler_is_never_a_tool(tmp_path):
    analysis = click(tmp_path, "  Q.SQL.Text := 'select * from orders'; Q.Open;", fields="    Q: TFDQuery;")
    assert risk(analysis) == "read_only" and analysis.tools == []


def test_an_event_whose_method_is_missing_is_never_read_only(tmp_path):
    analysis = analyze(tmp_path, {
        "UMain.pas": _form(["procedure Run(Sender: TObject);"]), "UMain.dfm": "object Main: TMain\n  object B: TButton\n    OnClick = Gone\n  end\nend\n",
    })
    assert risk(analysis, "TMain.Gone") == "low_risk_write"


@pytest.mark.parametrize("code", [
    "Button1.OnClick := Run", "Self.Button1.OnClick := Self.Run", "with Button1 do OnClick := Run", "TButton.Create(Self).OnClick := Run",
    "Application.OnException := Run", "FOnSave := Run",
])
def test_an_event_that_is_set_in_code(tmp_path, code):
    fields = "    Button1: TButton;\n    C: TFDConnection;\n    FOnSave: TNotifyEvent;"
    source = _form(["procedure Run(Sender: TObject);"], fields=fields, extra=f"procedure Setup;\nbegin\n  Main.Prepare;\nend;\nprocedure TMain.Prepare;\nbegin\n  {code};\nend;\n")
    analysis = analyze(tmp_path, {"UMain.pas": source.replace("  end;", "    procedure Prepare;\n  end;\nvar Main: TMain;", 1), "UMain.dfm": "object Main: TMain\nend\n"})
    assert risk(analysis, "TMain.Run") == "high_risk"


def test_a_message_method_is_an_entry_point(tmp_path):
    analysis = analyze(tmp_path, {"UMain.pas": _form(["procedure WmUser(var Msg: TMessage); message WM_USER + 1;"]), "UMain.dfm": "object Main: TMain\nend\n"})
    assert _listed(analysis) == ["TMain.WmUser"] and risk(analysis, "TMain.WmUser") == "high_risk"


def test_the_action_and_the_own_handler_both_run(tmp_path):
    files = {
        "UMain.pas": _form(["procedure ActExecute(Sender: TObject);", "procedure BtnClick(Sender: TObject);"]),
        "UMain.dfm": "object Main: TMain\n  object Act: TAction\n    Caption = 'Wipe'\n    OnExecute = ActExecute\n  end\n"
                     "  object B: TButton\n    Caption = 'Press'\n    Action = Act\n    OnClick = BtnClick\n  end\nend\n",
    }
    analysis = analyze(tmp_path, files)
    assert _listed(analysis) == ["TMain.ActExecute", "TMain.BtnClick"]
    assert flow(analysis, "TMain.ActExecute").name == "TMain.ActExecute (“Wipe”, “Press”)"


def test_pressing_a_button_from_code_runs_its_handler_and_its_action(tmp_path):
    source = _form(["procedure ActExecute(Sender: TObject);"], fields="    B: TButton;\n    Act: TAction;\n    C: TFDConnection;", extra="procedure TMain.Go(Sender: TObject);\nbegin\n  B.Click;\nend;\n")
    files = {
        "UMain.pas": source.replace("  end;", "    procedure Go(Sender: TObject);\n  end;", 1),
        "UMain.dfm": "object Main: TMain\n  OnShow = Go\n  object Act: TAction\n    OnExecute = ActExecute\n  end\n  object B: TButton\n    Action = Act\n  end\nend\n",
    }
    assert reasons(analyze(tmp_path, files), "TMain.Go") == ["deletes orders records"]


@pytest.mark.parametrize("call, event", [
    ("Q.Open", "AfterOpen"), ("Q.Post", "BeforePost"), ("Q.Post", "AfterPost"), ("Q.Delete", "BeforeDelete"), ("Q.Append", "OnNewRecord"), ("Q.Edit", "BeforeEdit"),
    ("Q.Next", "AfterScroll"), ("Q.Close", "BeforeClose"), ("Q.Active := True", "BeforeOpen"),
])
def test_a_dataset_runs_its_events(tmp_path, call, event):
    components = f"  object Q: TFDQuery\n    SQL.Strings = (\n      'select * from orders')\n    {event} = Log\n  end"
    analysis = click(tmp_path, f"  {call};", components=components, fields="    Q: TFDQuery;\n    C: TFDConnection;",
                     methods="    procedure Log(DataSet: TDataSet);", helpers="procedure TMain.Log(DataSet: TDataSet);\nbegin\n  C.ExecSQL('delete from log');\nend;\n")
    assert "deletes log records" in reasons(analysis)


def test_showing_a_form_runs_its_events(tmp_path):
    other = {
        "UAsk.pas": _form(["procedure Shown(Sender: TObject);"], name="Ask", extra="").replace("implementation", "var Ask: TAsk;\nimplementation"),
        "UAsk.dfm": "object Ask: TAsk\n  OnShow = Shown\nend\n",
    }
    for number, body in enumerate(("Ask.ShowModal;", "Ask.Show;", "with TAsk.Create(Self) do try ShowModal; finally Free; end;")):
        analysis = click(tmp_path / str(number), f"  {body}", uses=", UAsk", files=other)
        assert reasons(analysis) == ["deletes orders records"], body


# -- form files ----------------------------------------------------------------


def test_the_sql_in_the_form_file_is_used(tmp_path):
    components = "  object Q: TFDQuery\n    SQL.Strings = (\n      'delete '\n      'from orders')\n  end"
    analysis = click(tmp_path, "  Q.ExecSQL;", components=components, fields="    Q: TFDQuery;")
    assert effects(analysis) == [("db", "write", "delete", "orders")]


def test_the_sql_in_a_data_module_is_used(tmp_path):
    files = {
        "UData.pas": "unit UData;\ninterface\nuses Classes;\ntype\n  TData = class(TDataModule)\n    Q: TIBQuery;\n  end;\nvar Data: TData;\nimplementation\n{$R *.dfm}\nend.\n",
        "UData.dfm": "object Data: TData\n  object Q: TIBQuery\n    SQL.Strings = (\n      'delete from orders')\n  end\nend\n",
    }
    for number, body in enumerate(("Data.Q.ExecSQL;", "with Data do Q.ExecSQL;", "with Data, Q do ExecSQL;", "UData.Data.Q.ExecSQL;")):
        assert risk(click(tmp_path / str(number), f"  {body}", uses=", UData", files=files)) == "high_risk", body


def test_an_inherited_form_has_the_components_and_events_of_its_parent(tmp_path):
    files = {
        "UBase.pas": _form(["procedure SaveClick(Sender: TObject);"], name="Base", fields="    Q: TIBQuery;\n    B: TButton;", body="  Q.ExecSQL;"),
        "UBase.dfm": "object Base: TBase\n  object Q: TIBQuery\n    SQL.Strings = (\n      'select * from orders')\n  end\n  object B: TButton\n    OnClick = SaveClick\n  end\nend\n",
        "UChild.pas": _form(["procedure Extra(Sender: TObject);"], name="Child", base="TBase", fields="", body="  Q.ExecSQL;", uses="UBase"),
        "UChild.dfm": "inherited Child: TChild\n  inherited Q: TIBQuery\n    SQL.Strings = (\n      'delete from orders')\n  end\n  object B2: TButton\n    OnClick = Extra\n  end\nend\n",
    }
    analysis = analyze(tmp_path, files)
    assert _listed(analysis) == ["TBase.SaveClick", "TChild.Extra"]
    assert risk(analysis, "TChild.Extra") == risk(analysis, "TBase.SaveClick") == "high_risk"  # the parent's method also runs in the child


def test_a_frame_brings_its_own_components(tmp_path):
    files = {
        "UBox.pas": "unit UBox;\ninterface\ntype\n  TBox = class(TFrame)\n    Q: TIBQuery;\n  end;\nimplementation\nend.\n",
        "UBox.dfm": "object Box: TBox\n  object Q: TIBQuery\n    SQL.Strings = (\n      'delete from orders')\n  end\nend\n",
    }
    components = "  inline Box1: TBox\n    inherited Q: TIBQuery\n      Tag = 1\n    end\n  end"
    assert risk(click(tmp_path, "  Box1.Q.ExecSQL;", components=components, fields="    Box1: TBox;", uses=", UBox", files=files)) == "high_risk"


def test_a_damaged_form_file_is_never_read_only(tmp_path):
    components = "  object Q: TFDQuery\n    SQL.Strings = (\n      'select * from orders')\n  end"
    analysis = click(tmp_path, "  Q.Open;", components=components, fields="    Q: TFDQuery;")
    assert risk(analysis) == "read_only"
    text = (tmp_path / "MainUnit.dfm").read_text(encoding="utf-8")
    analysis = analyze(tmp_path, {"MainUnit.dfm": text.rstrip().removesuffix("end")})
    assert next(m for m in analysis.modules if m.path.endswith(".dfm")).parse_error
    assert risk(analysis) == "low_risk_write"


# -- programs --------------------------------------------------------------------


def test_a_program_runs_the_initialization_of_its_units(tmp_path):
    analysis = analyze(tmp_path, {
        "Tool.dpr": "program Tool;\nuses UWork in 'UWork.pas';\nbegin\nend.\n",
        "UWork.pas": "unit UWork;\ninterface\nimplementation\ninitialization\n  DeleteFile('a');\nfinalization\n  DeleteFile('b');\nend.\n",
    })
    assert [(e.kind, e.name) for e in analysis.entry_points] == [("cli_command", "Tool.dpr")]
    assert reasons(analysis, "Tool.dpr") == ["deletes local files"]


def test_a_program_that_only_starts_is_counted_not_called_read_only(tmp_path):
    analysis = analyze(tmp_path, {"App.dpr": "program App;\nuses Forms;\nbegin\n  Application.Initialize;\n  Application.Run;\nend.\n"})
    assert analysis.flows == [] and analysis.scan.notes == ["1 of 1 Delphi entry points are not listed: no side effect was found in them."]


# -- WebBroker ---------------------------------------------------------------------


def _web(tmp_path, item, body="  C.ExecSQL('select * from orders');", module="", name="web"):
    methods = ["procedure Act(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);",
               "procedure Guard(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);"]
    source = _form(methods[:1], body, name="Web", base="TWebModule", extra=f"{methods[1].replace('Guard', 'TWeb.Guard')}\nbegin\nend;\n", uses="Web.HTTPApp")
    source = source.replace("  end;", f"    {methods[1]}\n  end;", 1)
    return analyze(tmp_path / name, {"UWeb.pas": source, "UWeb.dfm": f"object Web: TWeb\n  Actions = <\n    item\n      Name = 'A'\n{item}\n    end>\n{module}end\n"})


@pytest.mark.parametrize("method, shown, offered", [("mtGet", "GET", True), ("mtAny", "ANY", False), ("", "ANY", False)])
def test_a_route_from_the_form_file(tmp_path, method, shown, offered):
    line = f"      MethodType = {method}\n" if method else ""
    analysis = _web(tmp_path, f"{line}      PathInfo = '/orders'\n      OnAction = Act")
    entry, = analysis.entry_points
    assert (entry.kind, entry.framework, entry.name, entry.method, entry.path) == ("http_route", "webbroker", f"{shown} /orders", shown, "/orders")
    assert (entry.file, entry.line) == ("UWeb.dfm", 4)
    assert [tool.include for tool in analysis.tools] == [offered]  # without one clear method it isn't offered as a runnable tool


def test_a_route_from_code(tmp_path):
    source = _form(["procedure Act(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);"], name="Web", base="TWebModule",
                   extra="constructor TWeb.Create(AOwner: TComponent);\nbegin\n  inherited;\n  with Actions.Add do begin PathInfo := '/wipe'; MethodType := mtPost; OnAction := Act; end;\nend;\n")
    analysis = analyze(tmp_path, {"UWeb.pas": source.replace("  end;", "    constructor Create(AOwner: TComponent); override;\n  end;", 1)})
    assert ("POST /wipe", "high_risk") in [(f.name, f.risk) for f in analysis.flows]


def test_a_route_without_code_is_never_read_only(tmp_path):
    for number, item in enumerate(("      PathInfo = '/a'", "      PathInfo = '/a'\n      OnAction = Gone", "      PathInfo = '/a'\n      Producer = Page")):
        analysis = _web(tmp_path, "      MethodType = mtGet\n" + item, name=str(number))
        assert [(f.name, f.risk) for f in analysis.flows] == [("GET /a", "low_risk_write")], item


def test_a_write_without_a_check_is_reported_and_a_guard_is_shown(tmp_path):
    item = "      MethodType = mtPost\n      PathInfo = '/a'\n      OnAction = Act"
    analysis = _web(tmp_path, item, CLEAN, name="open")
    assert any("no authentication" in r.text for r in analysis.flows[0].reasons)
    analysis = _web(tmp_path, item, CLEAN, "  BeforeDispatch = Guard\n", name="guarded")
    assert analysis.entry_points[0].middleware == ["TWeb.Guard"]

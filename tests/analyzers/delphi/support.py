"""Small made-up Delphi projects for the tests."""

from __future__ import annotations

from legacy2mcp.analysis.pipeline import run_analysis

FORM = """object Main: TMain
  Caption = 'Main'
{components}
  object Button1: TButton
    Caption = 'Go'
    OnClick = Go
  end
end
"""
UNIT = """unit MainUnit;
interface
uses SysUtils, Classes, Forms, DB{uses};
type
{types}
  TMain = class(TForm)
    Button1: TButton;
{fields}
    procedure Go(Sender: TObject);
{methods}
  end;
var
  Main: TMain;
{globals}
implementation
{{$R *.dfm}}
{helpers}
procedure TMain.Go(Sender: TObject);
{local}
begin
{body}
end;
end.
"""


def write(folder, files):
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def analyze(folder, files):
    write(folder, files)
    return run_analysis(folder)


def click(folder, body, local="", components="", fields="", helpers="", methods="", types="", uses="", globals="", files=None):
    """Analyze a form with a button that runs `body`."""
    unit = UNIT.format(body=body, local=f"var {local}" if local else "", fields=fields, helpers=helpers, methods=methods, types=types, uses=uses, globals=globals)
    return analyze(folder, {"MainUnit.pas": unit, "MainUnit.dfm": FORM.format(components=components), **(files or {})})


def flow(analysis, name="TMain.Go"):
    return next((f for f in analysis.flows if f.entry_name.startswith(name) or f.name.startswith(name)), None)


def risk(analysis, name="TMain.Go"):
    found = flow(analysis, name)
    return found.risk if found is not None else "not listed"


def reasons(analysis, name="TMain.Go"):
    found = flow(analysis, name)
    return [r.text for r in found.reasons if r.level != "info"] if found is not None else []


def effects(analysis, name="TMain.Go"):
    """(kind, op, verb, detail) of the effects a routine has itself. A read of a table has no verb here."""
    function = next(f for m in analysis.modules for f in m.functions if f.qualname == name)
    return [(e.kind, e.op, e.verb.lower() if e.op != "read" else "", e.detail) for e in function.side_effects]

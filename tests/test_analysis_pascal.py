from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from legacy2mcp.analysis.analyzers import pascal
from legacy2mcp.analysis.walk import SourceFile

pytestmark = pytest.mark.skipif(not pascal.available(), reason="tree-sitter-pascal not installed")


def _analyze(rel: str, code: str):
    analyzer = pascal.PascalAnalyzer()
    return analyzer.analyze(SourceFile(path=Path(rel), rel=rel, language="pascal"), textwrap.dedent(code))


def _func(result, qualname: str):
    return next(f for f in result.module.functions if f.qualname == qualname)


def test_form_event_handler_and_query_open_vs_execsql():
    result = _analyze(
        "OrderForm.pas",
        """
        unit OrderForm;
        interface
        uses System.SysUtils, FireDAC.Comp.Client, Vcl.Forms;
        type
          TOrderForm = class(TForm)
            procedure btnLoadClick(Sender: TObject);
            procedure btnSaveClick(Sender: TObject);
          end;
        implementation
        procedure TOrderForm.btnLoadClick(Sender: TObject);
        var
          q: TFDQuery;
        begin
          q.SQL.Text := 'SELECT id, total FROM orders';
          q.Open;
        end;
        procedure TOrderForm.btnSaveClick(Sender: TObject);
        var
          q: TADOQuery;
        begin
          q.SQL.Text := 'UPDATE orders SET status = :s';
          q.ExecSQL;
          q.Post;
          q.Delete;
        end;
        end.
        """,
    )
    assert result.module.parse_error is None
    assert result.module.name == "OrderForm"
    assert "Client" in result.module.imports
    assert [ep.handler for ep in result.entry_points] == [
        "OrderForm.pas::TOrderForm.btnLoadClick",
        "OrderForm.pas::TOrderForm.btnSaveClick",
    ]
    assert all(ep.kind == "message_handler" for ep in result.entry_points)

    load_effects = [(e.kind, e.op, e.detail, e.verb) for e in _func(result, "TOrderForm.btnLoadClick").side_effects]
    assert load_effects == [("db", "read", "orders", "SELECT")]

    save_effects = [(e.kind, e.op, e.detail, e.verb) for e in _func(result, "TOrderForm.btnSaveClick").side_effects]
    assert save_effects == [
        ("db", "write", "orders", "UPDATE"),
        ("db", "write", "q", "post"),
        ("db", "write", "q", "delete"),
    ]


def test_webbroker_action_route():
    result = _analyze(
        "WebOrders.pas",
        """
        unit WebOrders;
        interface
        uses Web.HTTPApp;
        type
          TWebModule1 = class(TWebModule)
            procedure WebModuleCreate(Sender: TObject);
            procedure OrdersAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
          end;
        implementation
        procedure TWebModule1.WebModuleCreate(Sender: TObject);
        var
          Action: TWebActionItem;
        begin
          Action := Actions.Add;
          Action.PathInfo := '/api/orders';
          Action.MethodType := mtPost;
          Action.OnAction := OrdersAction;
        end;
        procedure TWebModule1.OrdersAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
        var
          q: TQuery;
        begin
          q.SQL.Text := 'INSERT INTO orders (name) VALUES (:n)';
          q.ExecSQL;
        end;
        end.
        """,
    )
    http_eps = [ep for ep in result.entry_points if ep.kind == "http_route"]
    assert len(http_eps) == 1
    assert http_eps[0].framework == "webbroker"
    assert http_eps[0].method == "POST"
    assert http_eps[0].path == "/api/orders"
    assert http_eps[0].handler == "WebOrders.pas::TWebModule1.OrdersAction"


def test_indy_http_smtp_and_filestream():
    result = _analyze(
        "Notifier.pas",
        """
        unit Notifier;
        interface
        uses IdHTTP, IdSMTP, System.Classes;
        procedure SendOrderNotice;
        implementation
        procedure SendOrderNotice;
        var
          http: TIdHTTP;
          smtp: TIdSMTP;
          fs: TFileStream;
        begin
          http.Get('https://api.example.com/status');
          http.Post('https://api.example.com/webhook', nil);
          smtp.Send(nil);
          fs := TFileStream.Create('audit.log', fmCreate);
          fs.WriteBuffer(buf, 16);
        end;
        end.
        """,
    )
    effects = [(e.kind, e.op, e.verb) for e in _func(result, "SendOrderNotice").side_effects]
    assert effects == [
        ("http_out", "read", "get"),
        ("http_out", "write", "post"),
        ("email", "write", "send"),
        ("file", "write", "create"),
        ("file", "write", "writebuffer"),
    ]


def test_parse_error_is_recorded_without_crashing():
    result = _analyze(
        "Broken.pas",
        """
        unit Broken;
        interface
        implementation
        procedure BadProc(
        begin
          x := ;
        end;
        """,
    )
    assert result.module.parse_error is not None
    assert result.module.language == "pascal"

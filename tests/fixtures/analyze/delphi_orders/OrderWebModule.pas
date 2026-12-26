unit OrderWebModule;

interface

uses
  System.SysUtils,
  System.Classes,
  Web.HTTPApp,
  Data.Win.ADODB;

type
  TOrderWebModule = class(TWebModule)
    procedure WebModuleCreate(Sender: TObject);
    procedure CreateOrderAction(Sender: TObject; Request: TWebRequest;
      Response: TWebResponse; var Handled: Boolean);
  end;

implementation

procedure TOrderWebModule.WebModuleCreate(Sender: TObject);
var
  Action: TWebActionItem;
begin
  Action := Actions.Add;
  Action.PathInfo := '/api/orders';
  Action.MethodType := mtPost;
  Action.OnAction := CreateOrderAction;
end;

procedure TOrderWebModule.CreateOrderAction(Sender: TObject;
  Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
var
  q: TADOQuery;
begin
  q.SQL.Text := 'INSERT INTO orders (status) VALUES (:status)';
  q.ExecSQL;
end;

end.

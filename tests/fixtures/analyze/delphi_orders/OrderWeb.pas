unit OrderWeb;

interface

uses
  System.SysUtils, System.Classes, Web.HTTPApp, OrderData;

type
  TOrderWebModule = class(TWebModule)
    procedure ListOrdersAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
    procedure ShipOrderAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
  end;

implementation

{$R *.dfm}

procedure TOrderWebModule.ListOrdersAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
begin
  OrderDM.OpenOrders.Open;
  Response.Content := IntToStr(OrderDM.OpenOrders.RecordCount);
end;

procedure TOrderWebModule.ShipOrderAction(Sender: TObject; Request: TWebRequest; Response: TWebResponse; var Handled: Boolean);
begin
  OrderDM.RunSql('UPDATE orders SET shipped = 1 WHERE id = ' + QuotedStr(Request.ContentFields.Values['id']));
  Response.Content := 'ok';
end;

end.

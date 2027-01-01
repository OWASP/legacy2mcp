unit OrderData;

interface

uses
  System.SysUtils, System.Classes, Data.DB, FireDAC.Comp.Client;

type
  TOrderDM = class(TDataModule)
    Connection: TFDConnection;
    OpenOrders: TFDQuery;
    Customers: TFDTable;
    CustomersName: TStringField;
    WorkQuery: TFDQuery;
    procedure CustomersAfterPost(DataSet: TDataSet);
  public
    procedure RunSql(const Sql: string);
    procedure RemoveOrder(OrderId: Integer);
  end;

var
  OrderDM: TOrderDM;

implementation

{$R *.dfm}

procedure TOrderDM.RunSql(const Sql: string);
begin
  WorkQuery.SQL.Text := Sql;
  WorkQuery.ExecSQL;
end;

procedure TOrderDM.RemoveOrder(OrderId: Integer);
begin
  RunSql('DELETE FROM order_lines WHERE order_id = ' + IntToStr(OrderId));
  RunSql('DELETE FROM orders WHERE id = ' + IntToStr(OrderId));
end;

procedure TOrderDM.CustomersAfterPost(DataSet: TDataSet);
begin
  RunSql('INSERT INTO audit_log (what) VALUES (''customer saved'')');
end;

end.

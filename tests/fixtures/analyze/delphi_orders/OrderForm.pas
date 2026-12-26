unit OrderForm;

interface

uses
  System.SysUtils,
  System.Classes,
  Vcl.Forms,
  FireDAC.Comp.Client,
  IdHTTP,
  IdSMTP;

type
  TOrderForm = class(TForm)
    procedure btnLoadClick(Sender: TObject);
    procedure btnSaveClick(Sender: TObject);
    procedure btnNotifyClick(Sender: TObject);
  private
    procedure HelperSendReceipt(const OrderId: Integer);
  end;

implementation

procedure TOrderForm.btnLoadClick(Sender: TObject);
var
  q: TFDQuery;
begin
  q.SQL.Text := 'SELECT id, customer_name, total FROM orders';
  q.Open;
end;

procedure TOrderForm.btnSaveClick(Sender: TObject);
var
  q: TFDQuery;
begin
  q.SQL.Text := 'INSERT INTO orders (customer_name, total) VALUES (:name, :total)';
  q.ExecSQL;
  q.Post;
end;

procedure TOrderForm.btnNotifyClick(Sender: TObject);
var
  fs: TFileStream;
begin
  fs := TFileStream.Create('receipt.txt', fmCreate);
  fs.WriteBuffer(buf, 32);
  HelperSendReceipt(42);
end;

procedure TOrderForm.HelperSendReceipt(const OrderId: Integer);
var
  http: TIdHTTP;
  smtp: TIdSMTP;
begin
  http.Post('https://billing.example.com/webhooks/receipt', nil);
  smtp.Send(nil);
end;

end.

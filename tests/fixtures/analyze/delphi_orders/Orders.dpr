program Orders;

uses
  Vcl.Forms,
  MainForm in 'MainForm.pas' {OrderForm},
  OrderData in 'OrderData.pas' {OrderDM: TDataModule},
  OrderWeb in 'OrderWeb.pas' {OrderWebModule: TWebModule};

begin
  Application.Initialize;
  Application.CreateForm(TOrderDM, OrderDM);
  Application.CreateForm(TOrderForm, OrderForm);
  Application.Run;
end.

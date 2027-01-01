unit MainForm;

interface

uses
  System.SysUtils, System.Classes, Vcl.Controls, Vcl.Forms, Vcl.StdCtrls, Vcl.Dialogs, OrderData;

type
  TOrderForm = class(TForm)
    NameEdit: TEdit;
    OrderIdEdit: TEdit;
    Button1: TButton;
    Button2: TButton;
    Button3: TButton;
    HelpButton: TButton;
    procedure Button1Click(Sender: TObject);
    procedure Button2Click(Sender: TObject);
    procedure Button3Click(Sender: TObject);
    procedure HelpButtonClick(Sender: TObject);
  end;

var
  OrderForm: TOrderForm;

implementation

{$R *.dfm}

procedure TOrderForm.Button1Click(Sender: TObject);
begin
  OrderDM.OpenOrders.Close;
  OrderDM.OpenOrders.Open;
end;

procedure TOrderForm.Button2Click(Sender: TObject);
begin
  with OrderDM.Customers do
  begin
    Edit;
    FieldByName('name').AsString := Trim(NameEdit.Text);
    Post;
  end;
end;

procedure TOrderForm.Button3Click(Sender: TObject);
begin
  if MessageDlg('Delete this order?', mtConfirmation, [mbYes, mbNo], 0) = mrYes then
    OrderDM.RemoveOrder(StrToInt(OrderIdEdit.Text));
end;

procedure TOrderForm.HelpButtonClick(Sender: TObject);
begin
  ShowMessage('Call the order desk.');
end;

end.

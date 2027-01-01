object OrderForm: TOrderForm
  Caption = 'Orders'
  ClientHeight = 240
  ClientWidth = 420
  object NameEdit: TEdit
    Left = 16
    Top = 16
  end
  object OrderIdEdit: TEdit
    Left = 16
    Top = 48
  end
  object Button1: TButton
    Caption = '&Refresh list'
    OnClick = Button1Click
  end
  object Button2: TButton
    Caption = '&Save customer'
    OnClick = Button2Click
  end
  object Button3: TButton
    Caption = '&Delete order'
    OnClick = Button3Click
  end
  object HelpButton: TButton
    Caption = 'Help'
    OnClick = HelpButtonClick
  end
end

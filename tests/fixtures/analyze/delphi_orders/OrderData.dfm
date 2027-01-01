object OrderDM: TOrderDM
  Height = 300
  Width = 400
  object Connection: TFDConnection
    Params.Strings = (
      'Database=orders'
      'User_Name=orders_app'
      'Password=not-a-real-password'
      'DriverID=PG')
    LoginPrompt = False
  end
  object OpenOrders: TFDQuery
    Connection = Connection
    SQL.Strings = (
      'SELECT id, customer_id, total'
      'FROM orders'
      'WHERE shipped = 0')
  end
  object Customers: TFDTable
    AfterPost = CustomersAfterPost
    Connection = Connection
    TableName = 'customers'
    object CustomersName: TStringField
      FieldName = 'name'
      Size = 80
    end
  end
  object WorkQuery: TFDQuery
    Connection = Connection
  end
end

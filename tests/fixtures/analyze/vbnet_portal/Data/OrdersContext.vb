Imports System.Data.Entity

Public Class OrdersContext
    Inherits DbContext

    Public Property Orders As DbSet(Of Order)
End Class

Public Class Order
    Public Property Id As Integer
    Public Property CustomerId As Integer
End Class

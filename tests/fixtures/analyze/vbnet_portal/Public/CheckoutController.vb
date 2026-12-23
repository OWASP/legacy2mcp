Imports System.Data.SqlClient
Imports System.Messaging
Imports System.Web.Mvc

Public Class CheckoutController
    Inherits Controller

    Private ReadOnly _queue As New MessageQueue(".\private$\orders")

    <HttpPost>
    <Route("checkout")>
    Public Function Submit(order As Order) As ActionResult
        Dim cmd As New SqlCommand("INSERT INTO Orders (CustomerId) VALUES (@customerId)", Nothing)
        cmd.Parameters.AddWithValue("@customerId", order.CustomerId)
        cmd.ExecuteNonQuery()
        _queue.Send(order.CustomerId)
        Return View()
    End Function
End Class

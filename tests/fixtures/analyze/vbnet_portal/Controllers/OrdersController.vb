Imports System.Data.SqlClient
Imports System.IO
Imports System.Net
Imports System.Web.Mvc

<Authorize>
<RoutePrefix("api/[controller]")>
Public Class OrdersController
    Inherits Controller

    Private ReadOnly _db As New OrdersContext()
    Private ReadOnly _gateway As New PaymentGateway()

    <HttpGet("orders/{id:int}")>
    Public Function GetOrder(id As Integer) As ActionResult
        Dim cmd As New SqlCommand("SELECT * FROM Orders WHERE Id = @id", Nothing)
        cmd.Parameters.AddWithValue("@id", id)
        Dim reader = cmd.ExecuteReader()
        Return View(reader)
    End Function

    <HttpPost>
    <Route("orders")>
    Public Function CreateOrder(order As Order) As ActionResult
        Dim cmd As New SqlCommand("INSERT INTO Orders (CustomerId) VALUES (@customerId)", Nothing)
        cmd.Parameters.AddWithValue("@customerId", order.CustomerId)
        cmd.ExecuteNonQuery()
        _db.Orders.Add(order)
        _db.SaveChanges()
        Return RedirectToAction("Index")
    End Function

    <HttpPost>
    <Route("orders/{id}/refund")>
    Public Function RefundOrder(id As Integer) As ActionResult
        _gateway.Refund(id)
        Return View()
    End Function

    <HttpGet>
    <Route("orders/export")>
    Public Function ExportOrders() As ActionResult
        File.WriteAllText("C:\temp\orders.csv", "id")
        Return View()
    End Function

    <HttpGet>
    <Route("orders/report")>
    Public Function DownloadReport() As ActionResult
        Dim client As New WebClient()
        Dim data = client.DownloadString("https://reports.example.com/orders.csv")
        Return Content(data)
    End Function
End Class

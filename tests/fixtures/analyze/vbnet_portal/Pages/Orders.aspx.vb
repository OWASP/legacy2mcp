Imports System.Data
Imports System.Data.SqlClient
Imports System.Messaging
Imports System.Net.Mail
Imports System.Web.UI

Public Class Orders
    Inherits Page

    Private ReadOnly _adapter As New OrdersTableAdapter()
    Private ReadOnly _mail As New SmtpClient("smtp.example.com")
    Private ReadOnly _queue As New MessageQueue(".\private$\receipts")

    Protected Sub Page_Load(sender As Object, e As EventArgs) Handles Me.Load
        Dim cmd As New SqlCommand("SELECT * FROM Orders", Nothing)
        Dim reader = cmd.ExecuteReader()
        Dim orderId = Request.QueryString("id")
    End Sub

    Protected Sub btnSave_Click(sender As Object, e As EventArgs) Handles btnSave.Click
        Dim orderId = Request.Form("orderId")
        Dim cmd As New SqlCommand("UPDATE Orders SET Status = 'Paid' WHERE Id = @id", Nothing)
        cmd.Parameters.AddWithValue("@id", orderId)
        cmd.ExecuteNonQuery()
        _adapter.Update(Nothing)
        _mail.Send(New MailMessage())
        _queue.Send(orderId)
    End Sub
End Class

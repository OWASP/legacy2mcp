Imports System.IO
Imports System.Net

Public Class PaymentGateway
    Public Sub Refund(orderId As Integer)
        Dim req As HttpWebRequest = CType(WebRequest.Create("https://payments.example.com/v1/refunds"), HttpWebRequest)
        req.Method = "POST"
        req.ContentType = "application/json"
        Using body As New StreamWriter(req.GetRequestStream())
            body.Write("{""order"":" & orderId & "}")
        End Using
        Dim response = req.GetResponse()
    End Sub
End Class

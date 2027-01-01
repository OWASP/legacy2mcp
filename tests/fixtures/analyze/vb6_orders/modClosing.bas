Attribute VB_Name = "modClosing"
Option Explicit

Public Sub CloseMonth()
    CurrentDb.Execute "qryArchiveOrders", dbFailOnError
    DoCmd.OpenQuery "qryClearVoided"
End Sub

Public Sub ShowOpenOrders()
    DoCmd.OpenQuery "qryOpenOrders"
End Sub

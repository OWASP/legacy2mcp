Operation =3
Name ="OrderArchive"
Option =0
Where ="(((Orders.Closed)=True))"
Begin InputTables
    Name ="Orders"
End
Begin OutputColumns
    Name ="OrderId"
    Expression ="Orders.OrderId"
    Name ="Total"
    Expression ="Orders.Total"
End
dbBoolean "ReturnsRecords" ="0"
Begin
End

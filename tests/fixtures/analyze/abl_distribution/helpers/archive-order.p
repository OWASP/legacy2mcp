/* Helper procedure that archives an Order record and writes a CSV export. */
DEFINE INPUT PARAMETER piOrderNum AS INTEGER NO-UNDO.
DEFINE BUFFER bSrc FOR Order.
DEFINE BUFFER bArc FOR OrderArchive.

FIND FIRST bSrc WHERE bSrc.OrderNum = piOrderNum NO-LOCK NO-ERROR.
IF AVAILABLE bSrc THEN DO:
    BUFFER-COPY bSrc TO bArc.
    OUTPUT TO "/tmp/order-archive.csv".
    EXPORT bArc.
    OUTPUT CLOSE.
END.

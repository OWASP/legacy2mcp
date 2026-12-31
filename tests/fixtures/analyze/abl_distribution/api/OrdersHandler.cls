/* PASOE WebHandler exposing order operations with unresolved URI mappings. */
USING OpenEdge.Web.IWebRequest.
USING OpenEdge.Web.WebHandler.

CLASS Api.OrdersHandler INHERITS WebHandler:
    {defs/temp-tables.i}

    METHOD OVERRIDE PROTECTED INTEGER HandleGet(INPUT poRequest AS IWebRequest):
        DEFINE VARIABLE vNote AS CHARACTER NO-UNDO.
        vNote = "DELETE Order. RUN smtpmail.p.".
        FOR EACH Order NO-LOCK:
            CREATE ttOrder.
            ASSIGN ttOrder.OrderNum = Order.OrderNum
                   ttOrder.Status   = Order.Status.
        END.
        OUTPUT TO TERMINAL.
        RETURN 200.
    END METHOD.

    METHOD OVERRIDE PROTECTED INTEGER HandlePost(INPUT poRequest AS IWebRequest):
        DEFINE BUFFER bOrder FOR Order.
        CREATE bOrder.
        ASSIGN bOrder.Status = "NEW".
        RETURN 201.
    END METHOD.

    METHOD OVERRIDE PROTECTED INTEGER HandlePut(INPUT poRequest AS IWebRequest):
        RUN helpers/archive-order.p (1001).
        RUN helpers/notify-dispatch.p ("1001").
        RETURN 200.
    END METHOD.

    METHOD OVERRIDE PROTECTED INTEGER HandleDelete(INPUT poRequest AS IWebRequest):
        RUN helpers/delete-order.p (1001).
        RETURN 200.
    END METHOD.
END CLASS.

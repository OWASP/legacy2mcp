/* Helper procedure that deletes a persistent Order record via a buffer alias. */
DEFINE INPUT PARAMETER piOrderNum AS INTEGER NO-UNDO.
DEFINE BUFFER bOrder FOR Order.

FIND FIRST bOrder WHERE bOrder.OrderNum = piOrderNum EXCLUSIVE-LOCK NO-ERROR.
IF AVAILABLE bOrder THEN
    DELETE bOrder.

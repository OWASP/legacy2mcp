/* Standalone nightly batch export procedure. */
DEFINE VARIABLE vCount AS INTEGER NO-UNDO.

OUTPUT TO "/tmp/customers-export.csv".
FOR EACH Customer NO-LOCK:
    vCount = vCount + 1.
    EXPORT Customer.
END.
OUTPUT CLOSE.

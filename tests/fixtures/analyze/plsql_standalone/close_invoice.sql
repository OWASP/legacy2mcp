CREATE OR REPLACE PROCEDURE close_invoice (
    p_invoice_id IN NUMBER
) IS
BEGIN
    UPDATE invoices SET status = 'CLOSED' WHERE id = p_invoice_id;
END close_invoice;
/
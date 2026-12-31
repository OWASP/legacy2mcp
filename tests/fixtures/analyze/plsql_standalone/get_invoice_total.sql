CREATE OR REPLACE PROCEDURE get_invoice_total (
    p_customer_id IN NUMBER,
    p_total OUT NUMBER
) IS
BEGIN
    SELECT SUM(amount) INTO p_total FROM invoices WHERE customer_id = p_customer_id;
END get_invoice_total;
/
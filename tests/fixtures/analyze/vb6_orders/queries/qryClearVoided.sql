DELETE Orders.*
FROM
  Orders
WHERE
  Orders.Voided = True;

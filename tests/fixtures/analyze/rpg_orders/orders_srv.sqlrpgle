**FREE
ctl-opt nomain;

dcl-f ORDERS usage(*update:*delete:*output);

dcl-proc create_order export;
  dcl-pi *n;
    order_id char(10);
    amount packed(9:2);
  end-pi;

  write ORDREC;
  exec sql
    insert into order_audit (order_id, amount)
    values (:order_id, :amount);
end-proc;

dcl-proc cancel_order export;
  dcl-pi *n;
    order_id char(10);
  end-pi;

  chain order_id ORDERS;
  delete ORDREC;
  notify_webhook(order_id);
end-proc;

dcl-proc notify_webhook;
  dcl-pi *n;
    order_id char(10);
  end-pi;

  exec sql
    select qsys2.http_post('https://hooks.example.com/orders', '{"id":"1"}')
    into :resp
    from sysibm.sysdummy1;
end-proc;

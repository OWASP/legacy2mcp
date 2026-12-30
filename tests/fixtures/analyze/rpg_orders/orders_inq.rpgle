**FREE
ctl-opt nomain;

dcl-f ORDERS keyed;

dcl-proc get_order export;
  dcl-pi *n ind;
    order_id char(10);
  end-pi;

  chain order_id ORDERS;
  return %found(ORDERS);
end-proc;

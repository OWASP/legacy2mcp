# ONC RPC fixtures

`billing.x` is a made-up billing service. `captured.json` holds bytes from one
run against a server built from it with real `rpcgen` (rpcsvc-proto 1.4.3),
libtirpc 1.3.3 and rpcbind 1.2.6 on Debian bookworm (aarch64). All values are
invented. Each sequence is the record-marked TCP bytes, and says who made it:

- `C client`: sent by the client stub `rpcgen` generates, taken off a TCP relay.
- `Python client, answered by the C server`: sent by a standalone socket script,
  or the server's answer to it. Where a request is from the C client, the reply
  is the answer to the script's identical request (only the transaction id
  differs).

`N_ADD_CHARGE` and `N_SUM` come from a second program built with `rpcgen -N`
(several arguments per procedure), whose definition is `MULTI` in
`tests/test_oncrpc_adapter.py`. The long reply is zlib-compressed: it is two
record fragments of repeating letters. The 9001-byte one is what the server
really sends when a bare `string` result passes libtirpc's 9000-byte limit: a
cut-off success reply, then a SYSTEM_ERR reply with the same transaction id.

## Rebuilding

    apt-get install rpcsvc-proto libtirpc-dev rpcbind netbase gcc libc6-dev
    rpcgen -C -h billing.x > billing.h
    rpcgen -C -c billing.x > billing_xdr.c
    rpcgen -C -m billing.x > billing_svc.c    # dispatch only
    rpcgen -C -l billing.x > billing_clnt.c

Write the `_svc` functions and a `main()` that binds a TCP port and calls
`svc_register`, link with `-I/usr/include/tirpc -ltirpc`, and start `rpcbind`
first. `netbase` matters in a slim container: without `/etc/services`, rpcbind
runs but opens no network socket.

The values the server answered with: account `ACC-1001` has a balance of 125050,
a payment of 2500 gets transaction 900001, and `GET_STATEMENT` returns the
alphabet repeated.

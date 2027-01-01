# IBM i XMLSERVICE adapter

The IBM i adapter exposes only configured programs and service-program procedures through the XMLSERVICE CGI HTTP endpoint. It uses typed, closed tool schemas and never accepts XML or command text from a caller.

- Public guide: [docs/adapters/ibmi.md](../../../../docs/adapters/ibmi.md)
- Example: [examples/ibmi/config.template.yaml](../../../../examples/ibmi/config.template.yaml)
- Tests: [tests/adapters/ibmi/](../../../../tests/adapters/ibmi/)

Configure an HTTPS `xmlcgi.pgm` endpoint and set the configured username and password environment variables before starting the server. Calls use the stateless XMLSERVICE values `ctl=*here` and `ipc=*NA`. Every operation is write-like unless `read_only: true`; writes remain hidden unless `allow_write_operations: true`.

Version 1 supports `char(n)`, `varchar(n)`, `packed(p,s)`, `zoned(p,s)`, and signed `int` parameters. It does not support data structures, arrays, or service-program return values.

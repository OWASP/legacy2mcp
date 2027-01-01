# IBM i XMLSERVICE (`type: ibmi`)

## Overview

The adapter maps an explicit allowlist of IBM i programs and service-program procedures to MCP tools using XMLSERVICE's CGI endpoint. Request XML is generated from validated configuration and arguments. Calls use the stateless `ctl=*here`, `ipc=*NA` mode.

## Setup

Install/configure XMLSERVICE and expose `XMLSERVICE.LIB/XMLCGI.PGM` through an authenticated Apache CGI endpoint (commonly `/cgi-bin/xmlcgi.pgm`). Use HTTPS outside local offline tests. Set `IBMI_USERNAME` and `IBMI_PASSWORD` before starting legacy2mcp.

```yaml
adapters:
  - id: ibmi
    type: ibmi
    config:
      endpoint_url: https://ibmi.example.internal/cgi-bin/xmlcgi.pgm
      db2: "*LOCAL"
      username_env: IBMI_USERNAME
      password_env: IBMI_PASSWORD
      timeout_seconds: 15
      max_response_bytes: 1048576
      xmlout_bytes: 1048576
      allow_write_operations: false
      programs:
        - name: get_customer
          description: Retrieve one customer
          library: CUSTLIB
          program: GETCUST
          read_only: true
          parameters:
            - name: CUSTID
              type: char(10)
              direction: in
            - name: CUSTNAME
              type: varchar(50)
              direction: out
      procedures:
        - name: calculate_total
          library: ORDERS
          service_program: ORDERUTIL
          procedure: CALCTOTAL
          read_only: true
          parameters:
            - name: quantity
              type: int
              direction: in
            - name: total
              type: packed(11,2)
              direction: out
```

## Configuration

| Key | Meaning |
|---|---|
| `endpoint_url` | XMLSERVICE CGI URL. HTTPS is required except for loopback HTTP tests. No URL credentials, query, or fragment. |
| `db2` | XMLSERVICE database selector, `*LOCAL` or a valid IBM i database identifier. |
| `username_env`, `password_env` | Environment variable names containing runtime credentials. |
| `timeout_seconds` | Bounded request timeout, greater than zero and at most 300 seconds. |
| `max_response_bytes` | Hard cap enforced while streaming the HTTP response (1 KiB–64 MiB). |
| `xmlout_bytes` | XMLSERVICE requested output size (1 KiB–64 MiB and no larger than the HTTP cap). |
| `allow_write_operations` | Defaults to false; permits explicitly configured operations without `read_only: true`. |
| `programs` | Explicit program allowlist. Each item supplies `name`, `library`, `program`, typed `parameters`, and optional `read_only`. |
| `procedures` | Explicit service-program procedure allowlist. Each item supplies `name`, `library`, `service_program`, `procedure`, typed `parameters`, and optional `read_only`. |

Tool names are prefixed with the adapter ID. Configured tool names must match `^[a-z0-9_]+$`. Parameter identifiers must be valid IBM i names and unique per operation. Directions are `in`, `out`, and `both`; only input and both parameters appear in tool schemas.

## Parameter types

`char(n)` and `varchar(n)` use XMLSERVICE `nA`, with `varying="on"` for varchar. v1 accepts ASCII strings only and rejects overlength values. This avoids treating Python Unicode codepoint counts as IBM i storage widths; XMLSERVICE/IBM i performs CCSID conversion for the accepted ASCII characters. XMLSERVICE's signed `10i0` represents an RPG 10 digit precision integer stored in 4 bytes, so the supported range is -2,147,483,648 through 2,147,483,647. `packed(p,s)` maps to `p` + `p` + `s`; `zoned(p,s)` maps to `p` + `s` + `s`. Precision is 1–63, scale is 0–precision. Decimal inputs must be strings matching the configured precision and scale; floats are rejected and no rounding occurs. Decimal outputs are strings to preserve precision.

## Tool discovery

One tool is created for each eligible allowlisted operation. Every operation is write-like unless `read_only: true` is explicitly set. Write-like entries stay hidden unless `allow_write_operations: true`; enabling writes does not add anything outside the configured allowlist. Invocation repeats allowlist and write checks.

## Security and errors

The model supplies only typed argument values. It cannot set endpoints, identifiers, XML, CL, shell, or SQL. The adapter sends one POST and never retries. Redirects are rejected. Responses are streamed and closed, with an actual byte cap independent of `Content-Length`. Credentials come from environment variables and argument values are omitted from audit logging.

XML is parsed with `defusedxml`. When XMLSERVICE includes program, service-program, procedure, or library identity attributes, they are checked against configuration; absent optional identity attributes are accepted. Backend errors return short messages, with a safe IBM message ID preserved when present; joblogs and raw backend bodies are never returned. If a write request attempt times out or loses its connection, the client cannot establish whether it reached or ran on IBM i; the error reports that the write may have taken effect, and no automatic retry occurs.

XMLSERVICE documentation shows output parameters in the same order as the request. This adapter expects one returned `<parm>` for every configured parameter, including `direction: in`, and maps by that position. The documentation does not explicitly state whether every XMLSERVICE version echoes `io="in"` parameters; a response count mismatch fails closed with `AdapterError`. Confirm this behavior against the target XMLSERVICE version before production use.

## Limitations

Version 1 does not support data structures, arrays, service-program procedure return values beyond simple types, arbitrary CL commands, shell commands, SQL execution, or persistent IPC sessions. It has not been verified against a live IBM i system.

## Testing

Tests run offline using local/fake HTTP behavior and need no IBM i credentials or system. Run `pytest tests/adapters/ibmi/ -v`.

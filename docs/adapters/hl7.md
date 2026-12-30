# HL7 v2 (MLLP) (`type: hl7`)

Everything about the `hl7` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/hl7/`](../../src/legacy2mcp/adapters/hl7/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Security](#security)

## Setup

### Query an HL7 v2 (MLLP) endpoint

```bash
pip install "legacy2mcp[hl7]"   # adds the hl7 parser; MLLP itself is plain sockets
```

```yaml
# config.yaml
adapters:
  - id: hl7
    type: hl7
    config:
      host: hl7-gateway.example.internal
      port: 2575
      tls: true                      # MLLP itself is plaintext
      tls_ca_file_env: HL7_CA_FILE   # optional: env var holding the path of a CA bundle
      timeout_seconds: 10
      mask_fields: [PID-11]          # hide the address too; SSN fields are masked by default
      redact_audit_arguments: true   # the default: keep patient identifiers out of the audit log
      queries:
        - name: find_patient
          message_type: QBP
          trigger_event: Q22
          query_name: "PATIENT_LOOKUP"   # the name your endpoint gives the query
          max_rows: 20
          params:
            - name: patient_id
              field: 3               # QPD-3
              pattern: "[A-Z0-9-]+"
```

Every query you list becomes one `query_<name>` tool, and there is one
`parse_message` tool. Nothing else is reachable:

| Tool | What it does |
|---|---|
| `query_<name>` | Sends one QBP or QRY message built from the entry, and returns the reply as parsed segments. The model supplies only the declared parameter values and an optional `limit`. |
| `parse_message` | Parses HL7 v2 text the caller already holds. No network call. Set `enable_parse_tool: false` to drop it. |

A reply looks like `{"message_type", "message_control_id", "acknowledgement_code"
(MSA-1), "query_status" (QAK-2), "segment_count", "truncated", "segments"}`. Each
segment is `{"name": "PID", "fields": {"3": "123^^^MR", "5": "DOE^JANE"}}`, keyed
by the standard HL7 field number (MSH-1 is the field separator). Empty fields are
left out; repetitions, components and escape sequences are returned as they came.

**Masking.** The value of a masked field is returned as `[masked]`. The fields the
standard defines as a social security number are masked by default: `PID-19`
(patient), `NK1-37` (next of kin), `GT1-12` (guarantor) and `IN2-2` (insured).
`mask_fields` adds more, as `SEGMENT-FIELD` paths such as `PID-11` (address); a path
covers that whole field in every segment of that name, for both tools.
`mask_ssn: false` turns the default off. **Every field that is not masked is visible
to the AI client**, so list the ones it does not need.

The model never sends message text. Parameter values go into one field each
(`QPD-3` and up for QBP, `QRD-8` to `QRD-12` except `QRD-9` for QRY), and a value
containing `| ^ ~ \ &` or a control character is refused, so it cannot add a
field, segment or message. That also means a query whose values need components, such
as the `@PID.3.1^123` parameters of an IHE PDQ query, cannot be sent. The adapter only sends the query message types QBP and
QRY: an ADT, ORM or any other type is rejected when the config loads. v1 has no
write tool, so `allow_write_operations` is accepted but turns nothing on.

An acknowledgement code of `AE`, `AR`, `CE` or `CR`, a reply with no MSA segment
or with any MSA-1 code other than `AA` or `CA`, a query status of `AE` or `AR`, a
reply to a different message, a reply that is not MLLP, a timeout and a
connection failure all raise an error that names the problem and the endpoint but
never quotes the message. `NF` (no data found) is an empty result, not an error:
`query_status` is `NF` and `segments` is empty. `timeout_seconds` covers the whole
exchange apart from the DNS lookup, so a reply whose MLLP end block never arrives
also times out. A message that mixes line feeds with carriage-return segment ends, or
has a line that starts with neither a standard segment name nor a `Z` one, is refused,
because masking could not be applied to it reliably. So is one with an `ADD` segment,
which continues the segment before it. `truncated` is true when `max_segments` cut the
reply short or the endpoint says it holds more (`DSC-1`); the rest is not fetched.

**TLS.** With `tls: true` the server's certificate and host name are always checked,
against the system CAs or the bundle whose path is in the variable named by
`tls_ca_file_env`. Python 3.13+ (and newer OpenSSL builds) enforce strict X.509
verification (`VERIFY_X509_STRICT`), so a private CA certificate must include
`keyUsage = critical, keyCertSign, cRLSign`. `tls_client_cert_env` and
`tls_client_key_env` name the variables holding a client certificate and unencrypted
key path for mutual TLS. Plain TCP is allowed, but `legacy2mcp inspect` and `run`
warn that patient data is sent unencrypted.

**HL7 adapter config:**

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.host` | — | MLLP endpoint host name or IP address |
| `adapters[].config.port` | — | MLLP endpoint port |
| `adapters[].config.tls` | `false` | wrap the connection in TLS, verifying the server's certificate and host name; `false` logs a warning |
| `adapters[].config.tls_ca_file_env` | unset | `tls: true` only: env var holding the path of a CA bundle; unset trusts the system CAs |
| `adapters[].config.tls_client_cert_env` / `.tls_client_key_env` | unset | `tls: true` only: env vars holding a client certificate and unencrypted key path for mutual TLS; set both or neither |
| `adapters[].config.allow_write_operations` | `false` | accepted for consistency; v1 has no write tool |
| `adapters[].config.timeout_seconds` | `10` | time limit for one whole query: connect, TLS handshake, send and complete reply; at most `600` |
| `adapters[].config.max_response_bytes` | `1048576` | largest reply, in bytes (and largest message `parse_message` accepts); parsing can use several hundred times that in memory, so lower it if your replies are small |
| `adapters[].config.max_segments` | `500` | segments returned per message; the rest are counted and `truncated` is set |
| `adapters[].config.enable_parse_tool` | `true` | offer `parse_message` |
| `adapters[].config.mask_fields` | `[]` | more fields to return as `[masked]`, e.g. `[PID-11, PID-13]` |
| `adapters[].config.mask_ssn` | `true` | mask the SSN fields `PID-19`, `NK1-37`, `GT1-12` and `IN2-2` |
| `adapters[].config.redact_audit_arguments` | `true` | log argument names but not values for these tools (`limit` is the one value kept) |
| `adapters[].config.sending_application` / `sending_facility` | `LEGACY2MCP` | MSH-3 / MSH-4; may have `^` components |
| `adapters[].config.receiving_application` / `receiving_facility` | empty | MSH-5 / MSH-6; may have `^` components |
| `adapters[].config.processing_id` | `P` | MSH-11: `P`, `T` or `D` |
| `adapters[].config.hl7_version` | `2.5` | MSH-12 |
| `adapters[].config.queries[].name` | — | tool name suffix (letters, digits, `_`) |
| `adapters[].config.queries[].message_type` | — | `QBP` or `QRY` |
| `adapters[].config.queries[].trigger_event` | — | MSH-9.2, e.g. `Q22` |
| `adapters[].config.queries[].message_structure` | unset | MSH-9.3, e.g. `QBP_Q21` |
| `adapters[].config.queries[].query_name` | — | QPD-1 for QBP, QRD-9 for QRY |
| `adapters[].config.queries[].max_rows` | `50` | ceiling for the tool's `limit` (RCP-2 / QRD-7) |
| `adapters[].config.queries[].params[].name` | — | argument name (not `limit`) |
| `adapters[].config.queries[].params[].field` | — | field number in QPD (3 or higher) or QRD (8 to 12, not 9) |
| `adapters[].config.queries[].params[].required` | `true` | whether the argument is required |
| `adapters[].config.queries[].params[].max_length` | `64` | longest accepted value |
| `adapters[].config.queries[].params[].pattern` | unset | regular expression the whole value must match |

MLLP has no login, so there is no credential to configure; who may connect is up
to the network and, with mutual TLS, the client certificate. The adapter's tests use
a fake MLLP endpoint; it has not been tested against a real HL7 engine (Mirth,
Rhapsody, Cloverleaf or any other). See
[HL7 adapter](#hl7-v2-mllp-adapter) for PHI and audit-log handling.

## Security

### HL7 v2 (MLLP) adapter

The `hl7` adapter sends allowlisted query messages to an MLLP endpoint and parses
what comes back. Everything it handles is protected health information (PHI).

1. **Read-only, and no way to send anything else.** Only the query message types
   QBP and QRY can be configured; ADT, ORM and every other type is rejected when
   the config loads. A query message asks for data and changes nothing on the
   receiving system. v1 has no write tool, so `allow_write_operations` is
   accepted but turns nothing on. A write would be a new tool behind that flag
   *and* its own allowlist entry.
2. **The model never writes message text.** Each query is a fixed template from
   config. The model supplies parameter values only, one per field, and a value
   containing an HL7 separator (`| ^ ~ \ &`) or a control character (including
   the segment terminator and the MLLP framing bytes) is refused, so a value
   cannot add a field, segment or second message. The adapter checks this again
   where the message is built, after the schema check, and a parameter's
   `pattern` must match the whole value.
3. **The endpoint is the one in config.** Each call opens one connection to
   `host:port`, sends one message, reads one reply and closes. The reply must
   carry an MSA segment accepting the query (`AA` or `CA`) with this query's
   control id in MSA-2, so a reply without one, or to another message, is
   refused rather than returned. The time for the whole exchange
   (`timeout_seconds`) and the reply size (`max_response_bytes`) are bounded, and
   segments returned are capped by `max_segments`. MLLP has no login, so there is
   no credential to hold.
4. **Encryption is opt-in, and its absence is loud.** MLLP is plaintext. With
   `tls: true` the server's certificate and host name are verified before the query
   is sent, and there is no setting to skip that. The paths of a private CA bundle
   and of a client certificate and key come from environment variables. Without
   TLS, `inspect` and `run` warn that patient data travels unencrypted: keep such a
   link on a trusted network.
5. **Masked fields, and everything else is visible.** The social security number
   fields (`PID-19`, `NK1-37`, `GT1-12`, `IN2-2`) are returned as `[masked]` unless
   `mask_ssn: false`, and `mask_fields` adds paths such as `PID-11`. **Every field
   that is not masked is visible to the AI client**, and to the model and whatever
   that client keeps: name, date of birth, address and results included, by default.
   Masking goes by segment and field number, so text in which those cannot be
   trusted is refused: line feeds mixed with carriage-return segment ends, or a
   line that starts with neither a standard segment name nor a `Z` one, or an
   `ADD` segment, which continues the one before it. That
   catches most stray line breaks inside a segment, but not one where the rest of
   the line happens to start with a valid segment name (or a `Z` word such as
   `ZIP`).
   It does not search values: a social security number sent somewhere
   else, such as an `SS` identifier in `PID-3`, free text in `NTE-3`, or a query
   parameter the reply repeats in `QPD`, is not recognised, so mask those fields
   if your system does that.
6. **Audit log.** The server logs each call's tool, identity, time and outcome.
   By default (`redact_audit_arguments: true`) the argument *names* are logged and
   the *values* are replaced with `[redacted]`: patient identifiers in a query,
   and the whole message given to `parse_message`. Only a valid
   `limit` is logged as-is. The call is logged before the schema check rejects it,
   so a `limit` that is not one is redacted, and arguments the tool does not
   declare are only counted, under `[undeclared]`. A schema-validation failure is
   logged without the message text, which would quote the value. Error messages
   never contain message content. With `redact_audit_arguments: false` the
   values are logged as-is, like any other adapter.
7. **What is not covered.** The audit log is still an unencrypted local file, so
   keep it access-controlled. The tests use a fake MLLP endpoint: no real HL7
   engine (Mirth, Rhapsody, Cloverleaf or any other) has been tested, so try it
   against a test system of your own first. Replies must be
   valid UTF-8: anything else fails with an error rather than being returned with
   altered text, so an endpoint using another character set in MSH-18 is not
   supported. Query messages go out as UTF-8 with MSH-18 left empty, which a
   receiver may read as ASCII: give a parameter a `pattern` such as
   `[A-Za-z0-9 -]+` when the endpoint expects plain ASCII. An encrypted client
   key is not supported.

# Security model

This document says plainly which protections exist today and which
do not, so you can make an informed decision about where to point
this.

The security notes for each adapter (what counts as a write, what is and isn't covered) are on that adapter's own page under [docs/adapters/](adapters/README.md). This page covers what applies to every adapter; the per-adapter headings below are kept so old links still resolve.

## DB adapter (v0.2)

Moved to [Databases (SQL)](adapters/db.md#db-adapter-v02).

## Cassandra / ScyllaDB adapter

Moved to [Apache Cassandra / ScyllaDB](adapters/cassandra.md#cassandra--scylladb-adapter).

## Queue adapter (RabbitMQ)

Moved to [Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ)](adapters/queue.md#queue-adapter-rabbitmq).

## Queue adapter (IBM MQ)

Moved to [Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ)](adapters/queue.md#queue-adapter-ibm-mq).

## Queue adapter (Kafka)

Moved to [Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ)](adapters/queue.md#queue-adapter-kafka).

## Queue adapter (Amazon SQS)

Moved to [Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ)](adapters/queue.md#queue-adapter-amazon-sqs).

## Queue adapter (MSMQ)

Moved to [Message queues (RabbitMQ, IBM MQ, Kafka, SQS, MSMQ)](adapters/queue.md#queue-adapter-msmq).

## JMS adapter

Moved to [JMS](adapters/jms.md#jms-adapter).

## MQTT adapter

Moved to [MQTT](adapters/mqtt.md#mqtt-adapter).

## OPC UA adapter

Moved to [OPC UA](adapters/opcua.md#opc-ua-adapter).

## SWIFT MT adapter

Moved to [SWIFT MT](adapters/swift_mt.md#swift-mt-adapter).

## File drop adapter (SFTP and FTP)

Moved to [SFTP / FTP file drops](adapters/file_drop.md#file-drop-adapter-sftp-and-ftp).

## Redis adapter

Moved to [Redis](adapters/redis.md#redis-adapter).

## HL7 v2 (MLLP) adapter

Moved to [HL7 v2 (MLLP)](adapters/hl7.md#hl7-v2-mllp-adapter).

## ISO 8583 adapter

Moved to [ISO 8583](adapters/iso8583.md#iso-8583-adapter).

## GraphQL adapter

Moved to [GraphQL](adapters/graphql.md#graphql-adapter).

## MongoDB adapter

Moved to [MongoDB](adapters/mongodb.md#mongodb-adapter).

## LDAP adapter

Moved to [LDAP / Active Directory](adapters/ldap.md#ldap-adapter).

## gRPC adapter

Moved to [gRPC](adapters/grpc.md#grpc-adapter).

## ONC RPC adapter

Moved to [ONC RPC (Sun RPC)](adapters/oncrpc.md#onc-rpc-adapter).

## IBM IMS Connect adapter

Moved to [IBM IMS Connect](adapters/ims.md#ibm-ims-connect-adapter).

## Java RMI

Moved to [Java RMI](adapters/rmi.md#java-rmi).

## SAP RFC / BAPI adapter

Moved to [SAP RFC / BAPI](adapters/sap_rfc.md#sap-rfc--bapi-adapter).

## HCL Domino adapter

Calls Domino as one service user, so everyone using the MCP server sees what
that user sees. See [HCL Notes / Domino](adapters/domino.md#hcl-domino-adapter)
for how to set that user up and what counts as a write.

## REST adapter + `legacy2mcp init`

Moved to [REST APIs](adapters/rest.md#rest-adapter--legacy2mcp-init).

## `legacy2mcp discover`

1. **No raw sampled or curated value is ever written into a contract.**
   A Postman collection's saved bearer token, a HAR capture's
   `Authorization`/`Cookie` header values, any other field value read from
   a real request/response -- none of it is persisted. Only *inferred*
   shape (type, required-ness, location) is kept, plus a note when auth was
   detected (e.g. "source declared bearer auth -- configure
   RestAdapterSettings.auth yourself"), never the credential itself.
2. **The one deliberate exception is `enum`**, and it's narrowly gated
   (`src/legacy2mcp/discovery/redact.py::enum_eligible`): a field's observed
   values are only ever recorded as an enum if its name doesn't match a
   sensitive-name pattern (`password`, `secret`, `token`, `api_key`,
   `ssn`, `credit_card`, ...) **and** there were few enough distinct values
   to plausibly be a real closed set (≤10). For `--har-file` specifically,
   there's an additional minimum-sample gate (`_MIN_SAMPLES_FOR_ENUM` in
   `discovery/har.py`) -- with only 1-2 sampled requests, *every* field
   trivially has "few distinct values", which doesn't mean anything; a
   candidate enum is only considered once enough samples have actually
   repeated a small set of values.
3. **`--har-file` never reads header values at all**, only header *names*
   (to produce the auth note) -- so there's no redaction-correctness
   dependency on legacy2mcp's own sensitive-header list catching every
   possible secret-carrying header name; the value is simply never looked
   at in the first place.
4. **Every HAR-derived operation is unconditionally `confidence="low"` and
   `needs_review=True`**, regardless of how confident any individual
   heuristic feels -- it's inferred from whatever traffic happened to be
   sampled, never treated as a declared contract.
5. **Stored-procedure introspection connects to the live database** the
   same way the `db` adapter does (driver imported lazily, DSN read from
   an environment variable named by `--db-dsn-env`, never written to
   disk) -- but only to read the procedure/function catalog; no procedure
   is ever invoked by `discover`.
6. **`--webpage-url` crawls same-site pages only, bounded, and never
   executes anything.** Starting from the URL you give it, it follows
   `<a href>` links found in each page's static HTML, up to `--max-pages`
   (default 25) and `--max-depth` (default 2) -- both bounds exist
   specifically so this stays a small, deliberate crawl and never an
   open-ended one. A link is only ever followed if it resolves to the
   *same host* as the URL you gave (`www.`-prefix differences are treated
   as the same host; a different host entirely, including a form's own
   `action`, is never fetched) -- it cannot wander off to crawl a
   different site. No JavaScript is executed on any page, and no `<form>`
   it finds is ever submitted. A hidden input's *value* is never
   persisted (it may be a per-request token such as CSRF, which a static
   scan can't resolve anyway) -- only its field name, flagged
   `needs_review`. A page with no form becomes a read-only "get this
   page" operation whose only output is that page's extracted text (see
   `legacy2mcp/htmltext.py`) -- never anything beyond what the page's own
   static HTML already made public. Like `--rest-url`'s OpenAPI probe,
   this does fetch URLs you point it at, so the same caution that applies
   to pointing `legacy2mcp` at any live endpoint applies here too -- only
   point it at a site you're authorized to crawl.
7. **`--html-file` reads one local file and makes no network request.** It
   runs the same extraction as `--webpage-url` on a page you saved, with
   the same rules: nothing is executed or submitted, and a hidden input's
   value is never persisted, only its name. Links in the file are not
   followed. The page's URL isn't known, so nothing is inferred from the
   file's location: relative form actions resolve against `/` (never a
   `file://` URL or the local path), `base_url` stays
   `REPLACE_ME_BASE_URL`, and the contract's `source_label` is the file
   path you passed. A page saved while you were signed in can contain
   personal data or a session-bound value in its text; the content
   preview note on a form-less page quotes up to 160 characters of it, so
   review the contract before sharing it.

What it does *not* do yet: path-templating for `--har-file` and
`--webpage-url` is a simple per-entry heuristic (numeric/UUID-shaped
segments become a path param) with no cross-sample agreement -- two
genuinely different endpoints that happen to template to the same path
get merged into one operation; review the result. `--webpage-url` also
can't see a form that client-side JavaScript builds or modifies after
load -- only what's in the page's static HTML.

## What v0.1 actually does

1. **Every tool call is validated against a JSON Schema before it
   reaches the SOAP endpoint.** The schema is derived from the WSDL's
   own XSD types (see `src/legacy2mcp/schema/xsd_to_jsonschema.py`),
   so an LLM can't send a string where the WSDL declares an integer,
   can't omit a required field, and (schemas are generated with
   `additionalProperties: false`) can't smuggle in extra fields the
   operation doesn't expect.
2. **Write-like operations are excluded by default.** Operation names
   are checked against a list of write-suggesting verb prefixes
   (`Create`, `Update`, `Delete`, `Cancel`, `Submit`, `Void`, `Pay`,
   ...) at discovery time. An adapter only exposes those tools if you
   set `allow_write_operations: true` on it explicitly. This is a
   heuristic, not a guarantee -- see "What this does NOT do" below.
3. **Every call is audit-logged.** Tool name, arguments, identity (the
   caller's role when `authorization` sets one, else `"unknown"`),
   timestamp, and success/failure are written as one JSON
   line per event to the path in `security.audit.path`. Good enough to
   answer "who called what, with what arguments, and did it succeed"
   during an incident review. A call the server refuses with
   `Unknown tool` gets one `tool_call_denied` line instead, with `tool`
   (the name, cut after 200 characters), `identity`, `reason` (see
   [Tool authorization](#tool-authorization)) and `timestamp`. The
   arguments of a refused call are never logged.
4. **Credentials never live in the config file.** Basic auth passwords
   are read from an environment variable named in `password_env`, and OAuth2
   credentials are read from `auth.json` (or `client_secret_env`), never written into YAML.
   Since `auth.json` contains plaintext secrets, always add it to `.gitignore`.
5. **SOAP faults don't leak raw stack traces to the caller.** They're
   caught and re-raised as a plain error message.
6. **Mutual TLS protects the WSDL fetch and calls.** The same Requests
   session downloads the WSDL and invokes operations. It presents the client
   certificate and key named by environment variables, and verifies the
   server certificate against `ca_bundle_env` or the system trust store. The
   private key must be unencrypted because Requests cannot load a
   password-protected key; protect it with filesystem permissions or decrypt
   it only into a protected runtime secret.
7. **UsernameToken is message authentication, not encryption.** Its password
   comes from an environment variable and is never a tool argument or audit
   field. `digest: false` sends PasswordText inside the TLS-protected SOAP
   envelope; `digest: true` sends Zeep's digest, nonce, and timestamp. Neither
   mode signs or encrypts the SOAP body. Confidentiality comes from TLS.
8. **XML Signature uses separate client and service certificates.** The
   adapter signs the outgoing Body and a fresh Timestamp with the client key
   and RSA-SHA256/SHA-256. When response verification is enabled, the service
   certificate in `response_cert_env` is required and is the only trust anchor
   for the response signature. A response signed with the client key is
   rejected. Verification requires the signature to cover the exact unique
   SOAP Body consumed by Zeep and permits only RSA-SHA256, SHA-256 digests,
   and exclusive canonicalization. This is direct certificate pinning, not
   X.509 chain or revocation validation. The signing key and certificate are
   cryptographically matched while the client is built, so a wrong key
   password or mismatched pair fails during inspection instead of on the
   first call. The UsernameToken is not signed in this slice.
9. **Response verification fails closed by default.** Unsigned, changed, or
   incorrectly signed responses raise a clean adapter error. A service that
   never signs responses needs the explicit
   `verify_response_signature: false` compatibility setting; those responses
   are then not authenticated by WS-Security. Empty HTTP 201/202 responses are
   also rejected while verification is enabled because they carry no
   signature. An unsigned SOAP Fault is rejected but identified as
   unauthenticated with its bounded fault reason, rather than being mistaken
   for an authenticated service response.
10. **Signed response Timestamps are checked for freshness when present.** A
    Timestamp must be unique, signed, timezone-aware, and contain one
    `Created` and one `Expires`. Responses outside that interval are rejected
    with a 60 second clock skew allowance by default. Body-only signatures
    remain compatible; `require_response_timestamp: true` makes Timestamp
    presence mandatory when replay age enforcement is required for every
    response. If a Timestamp is present, it must be signed even when presence
    is optional; an unsigned Timestamp next to a signed Body is rejected.
11. **Signature is not encryption.** Signing authenticates the selected XML
    elements but does not hide the request or response. TLS still supplies
    confidentiality and verifies the HTTPS server identity. PasswordText is
    rejected for plain-HTTP WSDL and service URLs, including redirects that
    would downgrade HTTPS to HTTP. Non-SOAP WSDL bindings are hidden whenever
    WS-Security is configured because Zeep does not run WS-Security hooks for
    its HTTP bindings.

## The HTTP transport

Over stdio the only caller is the local process that started the server.
Over HTTP (`server.transport: http`) anything that can reach the port can
call the tools, so:

- **It listens on `127.0.0.1` by default.** On a loopback host the MCP
  SDK's DNS-rebinding protection is on: a request whose `Host` or
  `Origin` isn't local is refused (`421`), so a web page in the user's
  browser can't reach the server through a rebound domain name.
- **Beyond localhost, a bearer token is required.** A config with
  `transport: http`, a non-loopback `host` (such as `0.0.0.0`) and
  neither `server.token_env` nor `authorization.roles` fails to load,
  and `run` refuses to start if a token variable is unset. Tokens are
  read from those variables only, never written to the config. Every
  HTTP request must carry `Authorization: Bearer <token>`, compared in
  constant time against every accepted token; anything else gets `401`.
- **On localhost the token is optional**, the same trust as a stdio
  caller: `run` warns that any process on the machine can call the
  tools. Set `token_env` there too if other users share the machine.
- **A token names a role.** With `authorization.roles`, each role has its
  own token, and the audit log records which role made each call
  (`"http:reader"`). `server.token_env`'s token keeps working next to
  them and is logged as `"http:server.token_env"`; with no roles it is
  logged as `"unknown"`, as before. Serve it over TLS (a reverse proxy)
  when a token crosses a network.

## Tool authorization

An adapter's `authorization` block can hide some of its tools with
allow/deny glob patterns, for every caller or per role (see
[configuration](configuration.md#authorization)):

- **It only narrows.** Patterns are applied to the tools the adapter
  discovered, so the write gate (`allow_write_operations`), the
  operation filters and the DB/REST/SAP `write` flags stay the ceiling. A
  pattern can never expose a write tool that the gate hid.
- **Deny wins** over allow.
- **A hidden tool looks like a missing one.** It is left out of
  `tools/list` and `describe_capabilities`, and calling it answers
  `Unknown tool`, word for word the error for a tool that doesn't exist,
  so a caller can't learn it is there. The audit log does record the
  attempt, as a `tool_call_denied` line whose `reason` is `role` for a tool
  the caller's role may not use, or `not_served` for any other name. The
  server never registers a tool hidden by the write gate or the allow/deny
  patterns, so it can't tell a call to one from a mistyped name.
- **The caller's role picks its tools.** Over stdio the role is
  `authorization.stdio_role`, over HTTP the role whose token the request
  carried. It is resolved per request from that request, never from a
  global. An adapter's `authorization.roles` map gives each role its own
  patterns, which narrow the allow/deny patterns further: `["*"]` for a
  role never brings back a denied tool or a write the gate hid.
- **A role the map doesn't name is denied.** Once an adapter has a
  `roles` map, a role it doesn't list gets none of that adapter's tools,
  and so does a caller with no role, including one that sent
  `server.token_env`'s token. Adapters without a `roles` map serve every
  caller. A role or role pattern that matches nothing logs a warning at
  startup.

## Physical-world actions

Some adapters control devices that act outside the database or API: a door
lock, a thermostat, a robot, a garage door. `legacy2mcp` puts a small
fail-closed guard in front of those tools (#589). An adapter opts in by
declaring an action surface (`BaseAdapter.action_surface = True`) or by
attaching an `ActionSpec(risk, device_arg, summary_template)` to each
mutating `ToolDefinition`. Adapters that never declare an action surface are
unchanged and keep the `allow_write_operations` gate.

> **This is not a functional-safety system.** It is a protocol-level guard
> on which tool calls the server forwards, and that a human confirms the
> dangerous ones. It cannot recall or undo an action once it has been sent to
> a device, cannot protect against a compromised adapter, config or process,
> and does not replace a device's own interlocks, limits or emergency stop.
> It also does not provide any of the later PR2 controls yet (rate limits,
> cooldowns, `allowed_hours`, preconditions) -- those belong to a follow-up.

**Registration is fail-closed.** Once an adapter declares an action surface:

- every mutating tool must carry an `ActionSpec` **and** be allowlisted in
  the adapter's `adapters[].actions` map, keyed by the tool name without the
  `<adapter_id>_` prefix. An undeclared write tool is hidden from
  `tools/list` and `describe_capabilities` and is not callable (with a
  startup warning). A config key that matches no discovered action tool, or
  names a read tool, is a startup config error.
- `ActionSpec` names the risk and the argument that identifies the device
  (`device_arg`). The adapter owns classification. Config may **keep or
  raise** a declared risk, never lower it -- lowering is a startup error.
  `device_arg` in config, if set, must match the adapter's declaration. A
  declared `device_arg` that is not in the tool's input schema hides the
  tool with a warning.
- risk levels are `read` (a normal read tool), `low` (reversible; runs
  directly), `high` (needs human confirmation) and `critical`. **`critical`
  actions are not registered at all in v1**, and config may not assign
  `risk: critical` (a config error, not a silent downgrade).

**High-risk actions need a human confirmation**, and never execute on the
direct call:

- By default the server asks through **MCP elicitation**
  (`confirm` boolean form) on the same request. Accept counts as the
  confirmation and the audit log records `method: "elicitation"`. A decline,
  cancel, non-positive answer, unsupported client or elicitation error sends
  nothing; there is no automatic fallback to the two-call flow.
- An operator may opt in per action to the **two-call `confirm_action`
  flow** with `confirmation: tool_call`; it is off by default and
  `confirm_action` is registered only when at least one action opts in. The
  first call validates the arguments and all gates, sends **nothing**, and
  returns `status: "confirmation_required"` with an opaque token (at least
  128 bits from `secrets`), the risk, device, plain-English summary, method
  and TTL. The caller then calls `confirm_action(token)`. Tokens are stored
  server-side, single-use, and bound to the tool, canonical arguments, caller
  identity and role, device and expiry. Confirmation atomically consumes the
  token, re-runs every gate and invokes the adapter once. Replay, a wrong
  identity or role, altered arguments and expiry are refused and audited as
  `action_refusal` with a reason; a token is never written to the audit log
  (only a 16-hex SHA-256 fingerprint).

**Emergency stop** disables every write action immediately, without a
restart, and keeps read tools usable. It is triggered by any of:

- `security.actions.emergency_stop: true` in config,
- the existence of the file named by `security.actions.emergency_stop_file`
  (checked on every action call, so touching the file stops actions in a
  running server; if the file cannot be checked, it is treated as present),
- the process signal -- `SIGUSR1` on POSIX, `SIGBREAK`/console break on
  Windows -- which latches until the process restarts.

An active stop also ends every pending confirmation token and refuses
`confirm_action`. The stop is checked when preparing, when confirming and
immediately before dispatch. No MCP caller can clear it, and a signal stop
stays latched. Write tools of non-device adapters are refused too while the
stop is active. **An action already sent to the device cannot be recalled.**

**Unknown outcomes are never retried.** If the adapter call raises a
timeout, connection error, `OSError`, or `AdapterError(..., outcome_unknown=True)`,
the result is `{"status": "unknown", ...}` with a `check_with` list of that
adapter's read tools. The server does not retry automatically; the caller is
told to read the device state before deciding what to do. A confirmation
token used for that attempt is consumed. A definite adapter error (for
example a command the device rejected) is reported as an error and audited as
`action_error`.

**Audit.** Every action logs `action_prepare`, `action_confirm`,
`action_refusal` (with a `reason`), `action_dry_run`, `action_dispatch`,
`action_success`, `action_error` or `action_unknown` with the risk, tool,
device, caller identity, method, token fingerprint (never the token) and
arguments that pass the tool's existing redaction rules. A failed
pre-dispatch audit write refuses the action. If an adapter declares an action
surface while `security.audit.enabled` is false, startup fails with a config
error -- an unaudited physical action must not run.

**Dry run.** `security.actions.dry_run: true` runs all the gates and logs
`action_dry_run`, then returns `status: "dry_run"` with the planned action
and summary; the adapter is never called.

Action tool results are a JSON envelope: `completed` (with the adapter's
result under `result`), `confirmation_required`, `dry_run` or `unknown`.

## What this does NOT do (yet)

- **No attribute-based rules or external principals.** A caller's
  access depends only on its role. Attribute-based rules, OAuth/JWT
  principals and per-role rate limits are [planned](roadmap.md). Over
  stdio, anything that can spawn the server has `stdio_role`; over HTTP,
  anything with a role's token has that role. Don't expose the server to
  untrusted callers.
- **The write-operation filter is a name heuristic, not semantic
  analysis.** A WSDL operation named `archiveRecord` or `purgeRecords`
  that deletes data does not start with a write verb, so
  `_looks_like_write()` does not catch it. The reverse also happens: a
  read-only `ConvertTemperature` starts with `convert` and is hidden
  until `allow_write_operations` is turned on. Review
  `include_operations` / `exclude_operations` explicitly for any adapter
  pointed at a system where a wrong call has real consequences -- don't
  rely on the heuristic alone.
- **No rate limiting.** A misbehaving or malicious caller can call a
  tool as fast as the underlying SOAP service allows.
- **No XML encryption.** WS-Security Signature authenticates the Body and
  Timestamp, but it does not encrypt either message. The UsernameToken itself
  is not included in the signed references in this slice.
- **No encryption at rest for the audit log.** It's a plain JSONL
  file; arguments (which may include business data) are logged as-is, except where
  an adapter marks them sensitive (the HL7 adapter redacts by default).
  Point `security.audit.path` somewhere with appropriate file
  permissions, and don't point it at a WSDL whose arguments contain
  secrets you don't want written to disk.

## Data flow and privacy

- **No telemetry.** legacy2mcp collects no usage data and phones home to nothing. Every network call it makes is one you configured it to make — verified by checking every outbound HTTP call site in the source before writing this sentence.
- **Adapter calls go exactly where you pointed them, nowhere else.** SOAP calls go to your `wsdl_url` for the WSDL and to the service address it declares or your configured `service_address` override, DB calls go to your `dsn_env` connection, REST calls go to your `base_url`, queue and JMS calls go to the broker in your `url_env`, and SAP calls go to the application host in the environment variable named by `ashost_env`.
- **Adapter calls go exactly where you pointed them, nowhere else.** SOAP calls go to your `wsdl_url` for the WSDL and to the service address it declares or your configured `service_address` override, DB calls go to your `dsn_env` connection, REST calls go to your `base_url`, RabbitMQ queue calls go to the broker in your `url_env`, IBM MQ queue calls go to the queue manager, channel and listener in your config, and SAP calls go to the application host in the environment variable named by `ashost_env`.
- **`legacy2mcp init`'s discovery calls are scoped to what you gave it.** The WSDL path only contacts the URL you passed. The REST path probes the usual OpenAPI/Swagger locations under that URL. `--webpage-url` crawls same-site pages from the URL you passed, bounded by `--max-pages` and `--max-depth`; `--html-file` reads the file you passed and makes no network call. `--db-dialect` connects to the DSN in the environment variable named by `--db-dsn-env` and reads only the system catalog (table and column names); it selects no rows, writes nothing, and records the variable's name, never the DSN. Both the REST and webpage paths follow HTTP redirects, so a server that redirects can send a request to another host. The GitHub/source-code path clones the repo you specify and parses it locally with `ast` — nothing from it is ever executed.
- **The optional LLM-assist step sends only already-detected, ambiguous fragments — never your repo.** It only runs on the GitHub/source-code path of `legacy2mcp init`, only if you provide an API key, and only sends the specific route names/paths/params the static scan already flagged as ambiguous, not a dump of your source. Skip it entirely with `--scan-only`.
- **`legacy2mcp discover` reads local files, except `--stored-procs` and `--webpage-url`.** Postman, OpenAPI, HAR, queue and `--html-file` sources never touch the network — they read a file you passed. `--stored-procs` connects to the DSN in the env var you named, the same way the `db` adapter does, only to read the procedure/function catalog. `--webpage-url` fetches the URL you passed and same-site pages linked from it, following HTTP redirects. No raw secret or sampled value is ever written into the resulting `contract.yaml` — see [docs/security.md](security.md).
- **Secrets never live in `config.yaml`.** Passwords, DSNs, broker URLs, MQ user names and passwords, key repository paths and API tokens are all referenced by environment-variable name (`password_env`, `dsn_env`, `url_env`, `token_env`, `user_env`, `ssl_key_repository_env`) and read at runtime — the YAML stays safe to commit. Fresh analysis artifacts, derived tool descriptions, and AI request structure omit userinfo taken from recorded absolute URL effect details. Source-code scan YAML and HTML also omit userinfo from detected absolute SOAP WSDL URLs. This does not remove secrets from URL paths, queries, or fragments, nor does it repair older files. Only a URL at the start of a recorded string is cleaned; a URL that follows other text in the same string is left unchanged.
- **The audit log stays local and is not encrypted at rest.** Every tool call is appended as one JSON line to `security.audit.path`. Arguments are logged as-is, except those a tool marks sensitive (the HL7 adapter does, by default; see [HL7 adapter](adapters/hl7.md#hl7-v2-mllp-adapter)). A call refused with `Unknown tool` is logged without its arguments.

## Reporting a vulnerability

Report vulnerabilities privately, not in a public issue. Use the
[OWASP Vulnerability Disclosure Program](https://owasp.org/security) or GitHub
private vulnerability reporting on the
[security advisories page](https://github.com/OWASP/legacy2mcp/security/advisories/new).
See [SECURITY.md](../SECURITY.md) for details and other contacts.

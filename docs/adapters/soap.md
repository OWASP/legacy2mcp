# SOAP / WSDL (`type: soap`)

Everything about the `soap` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/soap/`](../../src/legacy2mcp/adapters/soap/), and example configs in [`examples/`](../../examples/).

[Setup](#setup) · [Config keys](#config-keys)

## Setup

### Point it at your own WSDL

```yaml
# config.yaml
server:
  name: my-legacy-mcp

adapters:
  - id: legacy
    type: soap
    config:
      wsdl_url: "https://service.example.com/LegacyService?wsdl"
      auth:
        type: basic
        username: "svc-account"
        password_env: "SERVICE_PASSWORD"   # value read from the environment, never the file
      tls:
        client_cert_env: "SERVICE_CLIENT_CERT"  # env vars contain file paths
        client_key_env: "SERVICE_CLIENT_KEY"
        ca_bundle_env: "SERVICE_CA_BUNDLE"      # optional; system CA store by default
      wsse:
        username_token:
          username: "svc-reader"
          password_env: "SERVICE_WSSE_PASSWORD"
          digest: false
        signature:
          key_env: "SERVICE_WSSE_SIGNING_KEY"       # env vars contain file paths
          cert_env: "SERVICE_WSSE_SIGNING_CERT"
          key_password_env: "SERVICE_WSSE_KEY_PASSWORD" # optional
          verify_response_signature: true
          response_cert_env: "SERVICE_WSSE_SERVICE_CERT"
          timestamp_ttl_seconds: 300
          require_response_timestamp: false
          response_timestamp_clock_skew_seconds: 60
      operation_policy: allowlist          # only the operations listed below
      include_operations: ["GetRecord", "GetRecordDetails", "SearchRecords"]
      allow_write_operations: false        # Create*/Update*/Delete*/… stay hidden

security:
  audit:
    enabled: true
    path: "./legacy2mcp-audit.log"
```

```bash
export SERVICE_PASSWORD=...
export SERVICE_CLIENT_CERT=/run/secrets/client.crt
export SERVICE_CLIENT_KEY=/run/secrets/client.key
export SERVICE_CA_BUNDLE=/run/secrets/service-ca.pem
export SERVICE_WSSE_PASSWORD=...
export SERVICE_WSSE_SIGNING_KEY=/run/secrets/wsse-client.key
export SERVICE_WSSE_SIGNING_CERT=/run/secrets/wsse-client.crt
export SERVICE_WSSE_KEY_PASSWORD=...  # only for an encrypted signing key
export SERVICE_WSSE_SERVICE_CERT=/run/secrets/wsse-service.crt
legacy2mcp inspect --config config.yaml   # review the generated tools
legacy2mcp run     --config config.yaml   # start the MCP server (stdio)
```

A production-shaped template with comments lives at [`examples/soap/config.template.yaml`](../../examples/soap/config.template.yaml).

The SOAP adapter uses one `requests.Session` for the WSDL download and every
SOAP call. Mutual TLS therefore covers services whose WSDL is protected by the
same client certificate as the endpoint. `client_cert_env`, `client_key_env`,
and the optional `ca_bundle_env` contain file paths, not PEM contents. When no
CA bundle is configured, Requests uses the system trust store. Requests cannot
load a password-protected client key, so the key file must be unencrypted and
protected with restrictive filesystem permissions, or decrypted into a
protected runtime secret before the server starts.

`wsse.username_token` adds Zeep's WS-Security `UsernameToken` to outgoing SOAP
envelopes. With `digest: false`, the envelope uses `PasswordText`; with
`digest: true`, it sends a password digest, nonce, and timestamp. In both modes
the source password comes only from `password_env`. A digest does not encrypt
the message, so use TLS in either mode. PasswordText is refused when the WSDL
URL, the WSDL's service address, or a configured `service_address` override
uses plain HTTP. A local WSDL is allowed when its service addresses use HTTPS.
HTTPS-to-HTTP redirects are also refused before Requests follows them, so a
PasswordText envelope is never sent on the downgraded connection.

Install the optional dependency before enabling XML Signature:

```bash
pip install "legacy2mcp[wsse]"
```

The extra installs `xmlsec>=1.3,<2` and keeps Zeep on 4.x because response
verification uses Zeep 4.x signature internals. Some platforms need the
`libxmlsec1` development library and `pkg-config`; see the
[python-xmlsec installation guide](https://github.com/xmlsec/python-xmlsec#install).
If `lxml` and `xmlsec` are built from source, build both against the same
`libxml2` version.

`wsse.signature` signs each outgoing SOAP Body and a fresh `wsu:Timestamp`
with RSA-SHA256 and SHA-256. The signing key, client certificate, optional key
password, and service response certificate all come from environment
variables. The UsernameToken itself is not covered by the signature in this
slice. When both plugins are configured, their fixed application order is
`UsernameToken`, then `Signature`. The signing key, its password, and its
certificate are loaded and cryptographically matched while the SOAP client is
built, so `legacy2mcp inspect` fails before the first call when that material
is invalid.

Response verification is enabled by default. In that mode,
`response_cert_env` is required and must name the service certificate used to
verify the peer's signature. An unsigned response, a changed response, or a
response signed by the client key fails the call. Verification also requires
the signature to reference the unique SOAP Body that Zeep will deserialize,
and requires RSA-SHA256, SHA-256 digests, and exclusive canonicalization.
Empty HTTP 201/202 acknowledgements are rejected because they contain no
signature. Set
`verify_response_signature: false` only for a service that does not sign its
responses; this explicitly accepts responses without WS-Security
authentication. XML Signature authenticates content but does not encrypt it.
The service certificate is used as a pinned verification certificate, not as
a CA bundle: this mode does not perform certificate-chain or revocation
checking. Protect and rotate that certificate as deployment configuration.
Confidentiality and HTTPS server identity still come from TLS.

Signed response Timestamp freshness is checked whenever the service includes
a `wsu:Timestamp`. It must be unique, covered by the response signature, and
contain `Created` and `Expires`; responses that are expired or not valid yet
are rejected. The default clock skew allowance is 60 seconds and can be
changed with `response_timestamp_clock_skew_seconds`. Body-only signatures
remain supported by default. Set `require_response_timestamp: true` to reject
signed responses that omit a Timestamp and require replay age enforcement on
every response. A Timestamp that is present but unsigned is rejected even when
`require_response_timestamp` is false. Timestamp fractions of any precision
are accepted; values beyond microseconds are truncated for Python 3.10
compatibility.

An unsigned SOAP Fault cannot be authenticated, so it is still rejected. Its
error is reported as an **unsigned SOAP Fault (unauthenticated)** with a
bounded fault reason instead of the less useful generic signature failure.

When any WS-Security plugin is configured, non-SOAP WSDL bindings are not
exposed because Zeep's HTTP bindings bypass WS-Security. Calls are dispatched
through the exact SOAP service and port recorded during tool discovery.

#### XML attributes

The attributes of an XSD type are properties next to its elements. An amount
with a currency, `<amount currency="EUR">5</amount>`, is sent as:

```json
{"amount": {"_value_1": 5, "currency": "EUR"}}
```

`_value_1` is the text of an element that also has attributes. Attributes in a
response come back the same way.

| In the XSD | In the tool |
|---|---|
| `use="required"` | a required argument |
| optional, or with a `default` | an optional argument |
| same name as an element of the type | named `attr__<name>`, for example `attr__currency` |
| `fixed` | not an argument; sent automatically when it is also required |
| `use="prohibited"`, `anyAttribute` | not an argument |

Property names may only use letters, digits, `_`, `.` and `-`, up to 64
characters. An optional attribute with any other name is left out. If it is
required, the operation isn't exposed. `inspect` and `init` print the reason.

#### Choices

The elements of an `xsd:choice` are optional arguments, and the tool description
says what to give, for example "Give exactly one of: card and cvv; iban." A call
with none, several or an incomplete option is refused before it is sent.

| In the XSD | In the tool |
|---|---|
| `xsd:choice` | exactly one option, also when an element in it has `minOccurs="0"` |
| `minOccurs="0"` on the choice | one option or none |
| `maxOccurs` above 1 on a choice or sequence | a list named `_value_1`, for example `{"_value_1": [{"card": "1"}, {"iban": "2"}]}` |

Two cases can't always be sent, and `inspect` and `init` print the reason:

- When two options share an element, Zeep may pick the wrong one. A call that
  needs the other option is refused.
- When an option of a choice is itself a choice or sequence with `maxOccurs`
  above 1, the operation isn't exposed.

#### Which SOAP operations are exposed: `operation_policy`

`operation_policy` decides which operations are candidates for exposure:

- `heuristic` (the default when the key is omitted) considers every
  operation in the WSDL. A non-empty `include_operations` list narrows that
  set, as it always has.
- `allowlist` considers only the exact, case-sensitive names in
  `include_operations`. A missing or empty list is a config error at load,
  and a listed name that matches no operation in the WSDL (including one
  that differs only by case) is warned about by name in `inspect` and at
  startup; it exposes nothing.

The allowlist only ever narrows. In both modes `exclude_operations` is a
veto, and an operation whose name looks like a write (`Create*`, `send*`,
`reset*`, …) still needs `allow_write_operations: true` even when it is
listed. Listing an operation is never, by itself, permission to write. Operation
names carrying control or format characters are malformed and fail closed:
they are refused in `include_operations`/`exclude_operations`, dropped from
generated configs, and never exposed as tools.

`legacy2mcp init --wsdl-url ...` reads the WSDL and generates
`operation_policy: allowlist` with `include_operations` pre-filled with the
operations that do not look like writes; write-looking operations are left
commented out under a TODO for review. When no operation looks like a read,
or the WSDL's operations cannot be listed, the generated config stays on
`heuristic` with the allowlist block commented out and a console warning,
rather than emitting an empty allowlist that would fail to load.

`legacy2mcp inspect` prints the exposed tools as JSON and, on stderr, each
SOAP adapter's exposed operations plus the hidden ones grouped by reason
(not in allowlist, write-looking with writes off, excluded). Inspect
succeeds even when an adapter exposes nothing. At `run` startup a SOAP
adapter with no tools is a warning naming the adapter; only a server with
no tools at all refuses to start.

## Config keys

Every key under this adapter's `config:` block. Keys shared by all adapters (`id`, `type`, `authorization`) are in the [configuration reference](../configuration.md#configuration-reference).

| Key | Default | Meaning |
|---|---|---|
| `adapters[].config.wsdl_url` | — | WSDL location (`http(s)://…?wsdl` or a file path) |
| `adapters[].config.service_address` | unset | optional endpoint override for SOAP calls; replaces the address in the WSDL without editing it. An `http://` override is refused when PasswordText is configured |
| `adapters[].config.auth` | `{type: none}` | `none`, `{type: basic, username, password_env}`, or `{type: oauth2, file: "auth.json"}` |
| `adapters[].config.tls.client_cert_env` | unset | env var containing the client certificate file path; requires `client_key_env` |
| `adapters[].config.tls.client_key_env` | unset | env var containing the unencrypted client private-key file path |
| `adapters[].config.tls.ca_bundle_env` | system CA store | optional env var containing a CA-bundle file path for server TLS verification |
| `adapters[].config.wsse.username_token.username` | unset | WS-Security UsernameToken username |
| `adapters[].config.wsse.username_token.password_env` | unset | env var containing the UsernameToken password |
| `adapters[].config.wsse.username_token.digest` | `false` | use Zeep PasswordDigest with nonce and timestamp instead of PasswordText |
| `adapters[].config.wsse.signature.key_env` | unset | env var containing the XML signing private-key file path |
| `adapters[].config.wsse.signature.cert_env` | unset | env var containing the XML signing certificate file path |
| `adapters[].config.wsse.signature.key_password_env` | unset | optional env var containing the signing-key password |
| `adapters[].config.wsse.signature.verify_response_signature` | `true` | require the response to carry a valid signature from the configured service certificate |
| `adapters[].config.wsse.signature.response_cert_env` | required when verification is enabled | env var containing the service response-certificate file path |
| `adapters[].config.wsse.signature.timestamp_ttl_seconds` | `300` | lifetime of the signed `wsu:Timestamp`; must be positive |
| `adapters[].config.wsse.signature.require_response_timestamp` | `false` | reject signed responses that omit a Timestamp; any Timestamp present is always verified for freshness |
| `adapters[].config.wsse.signature.response_timestamp_clock_skew_seconds` | `60` | non-negative clock skew allowed when checking response Timestamp freshness |
| `adapters[].config.allow_write_operations` | `false` | expose write-like operations |
| `adapters[].config.include_operations` | all | allowlist of operation names |
| `adapters[].config.exclude_operations` | `[]` | denylist of operation names |
| `adapters[].config.timeout_seconds` | `15` | per-call SOAP timeout |

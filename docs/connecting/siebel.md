# Connect a Siebel inbound web service

## Overview

Siebel CRM can publish configured business services as SOAP inbound web
services. A deployed Siebel system supplies a WSDL for that configured
service, and legacy2mcp can point its SOAP adapter at the WSDL, inspect the
declared operations, and generate a starting configuration.

This guide covers WSDL-based initialization and static operation discovery.
It does not claim that a particular Siebel deployment or authentication
method was contacted. The official Oracle Account WSDL was used for static
parsing and classification only.

## Supported integration approach

Use the SOAP adapter:

The current CLI does not define a `--wsdl-file` option. Pass a local WSDL as the positional `target` argument, as shown below. Use `--wsdl-url` only for a remote WSDL URL.

```powershell
legacy2mcp init "C:\path\to\Account.wsdl" --out .\siebel.yaml --no-html-report --no-chat
```

`C:\path\to\Account.wsdl` is a placeholder and must be replaced with the
actual existing local WSDL path. For a remote WSDL, use `--wsdl-url` with an
actual HTTP/HTTPS URL.

The WSDL describes the operations and XML types. `legacy2mcp inspect` reads
that contract and reports the operations that are exposed by the configured
policy. The adapter does not discover a universal Siebel API from the
instance name or from a single shared WSDL.

## Prerequisites

- An inbound web service configured in the target Siebel deployment.
- A WSDL for that specific configured inbound web service and deployment.
- Network access to the WSDL and, for live calls, to the Siebel service
  address. This guide was not used against a live Siebel endpoint.
- The authentication details required by that deployment.
- Python and legacy2mcp installed.

## Siebel inbound web services

Siebel inbound web services are deployment-specific. An Account WSDL can
describe the operations and types configured for one Account inbound web
service, while another deployment may expose different business objects,
operations, namespaces, security policies, and endpoint addresses.

Do not assume that one downloaded or Oracle-published WSDL works with every
Siebel installation. Confirm the WSDL matches the target deployment and
the inbound web service being integrated.

## Obtaining or generating the WSDL

Obtain the WSDL from the Siebel deployment or its administrator, or use an
official Oracle example WSDL when live access is unavailable. The WSDL must
describe the configured inbound web service and must not be modified merely
to make initialization pass.

For the official Oracle Account example used for local verification, the
source was:

```text
CRMWeb_WSDL_XML\Account\Account.wsdl
```

The exact Siebel release associated with that local file was not available
from the file or repository context, so the tested Siebel version is
**unknown**.

## WSDL authentication requirements

Authentication is determined by the inbound web service and WSDL, not by
legacy2mcp's discovery step. The SOAP adapter supports these configuration
mechanisms:

| Mechanism | Configuration |
|---|---|
| No authentication | `auth.type: none` |
| HTTP Basic | `auth.type: basic`, `username`, and `password_env` |
| HTTP bearer | `auth.type: bearer` and `token_env` |
| OAuth2 client credentials | `auth.type: oauth2` and OAuth settings |
| WS-Security UsernameToken | `wsse.username_token` |
| WS-Security XML signature | `wsse.signature` |
| Mutual TLS | `tls` with environment-variable-backed certificate files |

Use environment variables or files for secrets. Never put passwords, bearer
tokens, OAuth client secrets, private keys, or private endpoints in
documentation or YAML.

Example HTTP Basic configuration:

```yaml
adapters:
  - id: siebel
    type: soap
    config:
      wsdl_url: ./Account.wsdl
      auth:
        type: basic
        username: YOUR_SIEBEL_USER
        password_env: SIEBEL_PASSWORD
      allow_write_operations: false
```

The WSDL must be reviewed to determine whether Basic authentication,
WS-Security, OAuth, TLS, or another deployment policy is required. A
configuration that is valid for the adapter is not proof that Siebel accepts
it.

## Installing and running legacy2mcp

Install from PyPI or from a checkout:

```bash
pip install legacy2mcp
# or:
pip install -e .
```

Confirm the executable is available:

```bash
legacy2mcp doctor
```

## Exact initialization command

For the local official WSDL, substitute the downloaded WSDL path:

```powershell
legacy2mcp init "C:\path\to\CRMWeb_WSDL_XML\Account\Account.wsdl" --out .\siebel.yaml --no-html-report --no-chat
```

When using a copy or deployment-specific WSDL, replace the path with the
local WSDL path or use `--wsdl-url` with an appropriate URL.

## Generated YAML configuration example

The Account WSDL used for local verification contained only
`AccountCreateAccount` and `AccountUpdateAccount`. The write-safe generated
configuration therefore used heuristic policy and commented out the
allowlist rather than exposing either operation:

```yaml
server:
  name: legacy-mcp
adapters:
  - id: legacy
    type: soap
    config:
      wsdl_url: ./Account.wsdl
      operation_policy: heuristic
      # operation_policy: allowlist
      # include_operations:
      #   - AccountCreateAccount
      #   - AccountUpdateAccount
      allow_write_operations: false
security:
  audit:
    enabled: true
    path: ./legacy2mcp-audit.log
```

Here, `wsdl_url: ./Account.wsdl` is an illustrative relative path. It must
point to an existing WSDL file relative to the runtime working directory.

The comments above are generated review hints, not live verified operation
support. A WSDL with read-looking operations may instead generate an
allowlist containing those operations. Review every generated name before
use.

## Inspecting discovered operations

Inspect the generated configuration:

```powershell
legacy2mcp inspect --config .\siebel.yaml
```

For the official Account WSDL, inspection reported both operations as hidden:

```text
hidden (write-looking, allow_write_operations is false):
  AccountCreateAccount
  AccountUpdateAccount
```

This confirms static WSDL parsing and write protection only. It does not
connect to or execute a Siebel operation.

## Authentication configuration

Choose only the mechanism required by the inbound web service. For HTTP
Basic:

```yaml
auth:
  type: basic
  username: YOUR_SIEBEL_USER
  password_env: SIEBEL_PASSWORD
```

For WS-Security UsernameToken:

```yaml
wsse:
  username_token:
    username: YOUR_SIEBEL_USER
    password_env: SIEBEL_PASSWORD
    digest: false
```

For HTTP OAuth2 or bearer authentication, use the corresponding adapter
settings shown in [the configuration guide](../configuration.md). Check the
target WSDL and service policy before choosing a mechanism.

## Session handling

legacy2mcp does not provide a Siebel-specific login or session-management
workflow. The SOAP adapter uses a requests session for transport and supports
the HTTP and WS-Security mechanisms described above; HTTP cookies set by the
transport can be retained in-process, but that behavior is not a verified
Siebel login/session contract.

If the Siebel inbound web service requires a login operation, a session
cookie, or a session/header value that the adapter cannot set, that workflow
is not supported by this guide and may require a separate adapter or
product change. Do not assume that an operation named `Login` or a successful
HTTP response establishes a reusable Siebel session.

## Read-only and write-operation safety

The SOAP adapter defaults to `allow_write_operations: false`. Operation names
are classified with a shared, case-insensitive heuristic. The Siebel
operations `AccountCreateAccount` and `AccountUpdateAccount` are now
classified as writes even though the write verb is embedded after the business
object name.

With the default, writes are hidden from `inspect` and are not exposed as
tools. An explicit allowlist can narrow read-only exposure, but
`allow_write_operations: true` is still required before a write-looking
operation can be exposed. Enabling writes applies to the adapter; it is not
safe to use as a substitute for reviewing the operation names.

The official Account WSDL contained no read-looking operation for this
local example. Existing read-operation behavior and Salesforce operation
classification are covered by the regression tests.

## Common errors and troubleshooting

- **No operations are exposed:** check `allow_write_operations`,
  `operation_policy`, `include_operations`, and `exclude_operations`.
- **The WSDL cannot be loaded:** verify the path or URL, XML imports,
  redirects, TLS trust, and network access.
- **Authentication fails:** verify the inbound web service policy and use
  only the supported mechanism it requires. Check environment-variable names
  without logging secret values.
- **The endpoint is wrong:** set `service_address` to the deployment's
  effective SOAP address. Do not edit the official WSDL to replace it.
- **The WSDL works locally but calls fail remotely:** static parsing does not
  prove that the endpoint is reachable or that the deployment accepts the
  configured security policy.
- **The operation was not exposed:** inspect the operation name and review
  the write heuristic. Some deployment-specific names may require maintainer
  review or an explicit policy change.

## Known limitations

- No universal Siebel WSDL or deployment discovery is provided.
- The guide and local tests do not prove live connectivity.
- The exact Siebel version for the local Oracle Account WSDL is unknown.
- No live authentication or session workflow was verified.
- No real CRM operation was executed.
- A Siebel-specific login/session protocol is not implemented or documented
  as supported.
- Static name classification is a safety heuristic, not proof of operation
  semantics.

## Testing performed

The following was verified locally:

- The official Oracle Account WSDL was parsed by `legacy2mcp init`.
- The WSDL declared `AccountCreateAccount` and `AccountUpdateAccount`.
- The generated configuration kept `allow_write_operations: false`.
- `legacy2mcp inspect` reported both operations as hidden write-looking
  operations.
- No real CRM operation was executed.
- Focused discovery-heuristic tests covered Siebel embedded write actions,
  case-insensitive behavior, read-operation preservation, and negative
  embedded-word cases.

The following were not verified:

- A live Siebel connection.
- A live Siebel authentication flow.
- Siebel session handling.
- The exact Siebel version associated with the WSDL.
- Whether every operation in a deployment-specific WSDL is semantically
  classified correctly.

## Live Siebel verification checklist

Before approving live use, have someone with access to the target deployment
verify:

- [ ] The WSDL belongs to the exact configured inbound web service and
      deployment.
- [ ] The Siebel release/version and patch level are recorded.
- [ ] The WSDL service address and deployment hostname are approved.
- [ ] The required authentication mechanism is identified.
- [ ] Secrets are supplied only through environment variables or protected
      files.
- [ ] TLS certificates and trust settings are validated.
- [ ] `legacy2mcp inspect` lists only approved operations.
- [ ] Every read-only operation is reviewed and named explicitly.
- [ ] Every write operation is reviewed individually.
- [ ] `allow_write_operations` remains `false` for read-only use.
- [ ] Session/login behavior is tested using a non-production or disposable
      account.
- [ ] HTTP cookies or WS-Security session values, if used, are confirmed to
      persist only as intended.
- [ ] One read-only operation succeeds through the live endpoint.
- [ ] Authentication failure and service fault behavior are checked.
- [ ] No create, update, delete, or other state-changing operation is called
      unless explicitly authorized and separately approved.
- [ ] Audit logging, secret redaction, endpoint ownership, and rollback
      procedures are reviewed.

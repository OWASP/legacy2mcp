# Connect JD Edwards EnterpriseOne through AIS and Orchestrator

JD Edwards EnterpriseOne (JDE) is an ERP system. Its Application Interface
Services (AIS) Server exposes REST endpoints that provide access to
EnterpriseOne services. Orchestrator Studio lets authorized developers
compose business tasks into orchestrations; saving an orchestration publishes
it as a REST service through AIS.

`legacy2mcp` can turn a reviewed OpenAPI description of selected AIS endpoints
into a REST-backed MCP server configuration. It does not connect to
Orchestrator Studio, create orchestrations, or add a JDE-specific adapter.
The AIS Server remains the JDE-facing service; `legacy2mcp` is an additional
client-facing layer:

1. An administrator creates and authorizes an orchestration in Orchestrator
   Studio, or identifies another AIS REST service.
2. The integration owner prepares or obtains an OpenAPI contract for only the
   endpoints the MCP workflow needs.
3. `legacy2mcp` imports that contract, creates a REST adapter configuration,
   and exposes its reviewed endpoints as MCP tools.
4. An MCP client calls the tools; the REST adapter sends requests to AIS.

> **Verification status: Not verified live.** This guide has not been tested
> against a JD Edwards EnterpriseOne or AIS environment. The Oracle references
> describe AIS and Orchestrator behavior; the command and adapter behavior
> described here was checked against the local `legacy2mcp` source. The
> documented workflow is not evidence that an AIS request or orchestration
> succeeds.

## Prerequisites

- An EnterpriseOne environment with an AIS Server reachable from the host
  running `legacy2mcp`, preferably over HTTPS.
- An AIS account and role with only the permissions needed for the selected
  operations.
- The AIS base URL, required environment and role, and the name and input
  schema of each orchestration to expose.
- A reviewed OpenAPI document describing those AIS endpoints. Oracle's REST
  reference documents the APIs, but do not assume that a deployed AIS Server
  publishes an OpenAPI file at a conventional discovery path.
- Python 3.10 or later and `legacy2mcp`:

  ```bash
  pip install legacy2mcp
  ```

Read [Oracle's AIS REST API Quick Start](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/rest-api/QuickStart.html)
and confirm the service paths and authentication behavior for the EnterpriseOne
and AIS releases in your environment. The examples below use the documented
v2 path shape; confirm the correct version for your deployment.

## AIS authentication and the REST adapter

AIS session authentication is distinct from generic HTTP Bearer
authentication. In Oracle's documented token flow, a client requests a
session token from the AIS token-request service. For the documented v2 API,
the request is `POST /jderest/v2/tokenrequest`. Depending on the AIS
configuration, it can use Basic authorization or a supported JWT token
request. Environment, role, and device information can be supplied with
request headers such as `jde-AIS-Auth-Environment`, `jde-AIS-Auth-Role`, and
`jde-AIS-Auth-Device`.

For later AIS service calls, Oracle documents the `jde-AIS-Auth` header for
the session token and the optional `jde-AIS-Auth-Device` header for the device
associated with that token. If the token was requested with a device name,
subsequent requests must use that device name. If no device is provided, AIS
can bind the session to the requesting IP address. Session lifetime and
expiration are controlled by AIS Server settings; an expired session needs a
new token.

This is not automatically implemented by `legacy2mcp`'s generic REST adapter.
The adapter's `auth` setting supports `none`, Basic authentication, and a
static Bearer token read from an environment variable. Basic auth sends
credentials with each request; Bearer auth sends
`Authorization: Bearer <token>`. It does not issue the AIS token request,
send `jde-AIS-Auth` or `jde-AIS-Auth-Device`, or renew an AIS session. The
REST adapter also does not support OAuth2 token acquisition or arbitrary
custom request headers. OpenAPI security definitions do not configure this
authentication behavior during contract import.

Consequently:

- Do not put an AIS session token in `auth.type: bearer`; that sends it in the
  wrong header.
- Use Basic auth only if the AIS service and security configuration explicitly
  accept Basic authentication on each service request. This is different from
  acquiring and reusing an AIS session token.
- Use Bearer auth only if your AIS configuration accepts a reusable token in
  the standard `Authorization` header. The token must be supplied through the
  environment named by `token_env`; `legacy2mcp` does not acquire or refresh
  it.
- If the target requires the AIS session-token headers or token lifecycle,
  this REST adapter cannot authenticate that integration as-is. Do not claim
  it works or try to work around the limitation by exposing credentials as
  tool arguments. A supported authentication enhancement or a separately
  reviewed integration layer would be needed.

See [REST adapter configuration](../configuration.md#point-it-at-your-own-rest-api)
for the supported `auth` values and examples.

## Prepare an OpenAPI contract

The AIS REST reference is not proof that your AIS installation exposes a
machine-readable OpenAPI document. Obtain a suitable specification from your
organization or prepare one from the Oracle API reference and the
orchestration's actual definition. Keep the document limited to the operations
the MCP client needs.

For each operation, review:

- The AIS server URL and API version, including whether the base path is
  `/jderest`, `/jderest/v2`, or another version used in your environment.
- The exact HTTP method and path. For example, Oracle documents v2
  orchestration execution at
  `POST /jderest/v2/orchestrator/{orchestration}`.
- Path and query parameters, JSON request-body properties, required fields,
  and response shapes. An orchestration's inputs are specific to that
  orchestration; there is no universal request body.
- The required authentication mode and any headers. The OpenAPI import
  extracts operations and input details, not a working AIS authentication
  configuration.
- Whether the operation reads data or can submit, approve, create, update, or
  otherwise change ERP data. A contract describes an API shape; it does not
  prove the endpoint's business effects or permissions.

Do not treat successful contract generation as a connectivity, authentication,
authorization, or business-behavior test.

## Import, inspect, and validate

Run these commands from the directory containing the reviewed specification.
`discover --openapi-file` reads the local file and writes a Legacy Interface
Contract; it does not contact AIS:

```bash
legacy2mcp discover \
  --openapi-file jd-edwards-ais-openapi.json \
  --out jd-edwards-contract.yaml \
  --no-chat
```

Review the contract's operation names, methods, paths, input fields,
confidence, and `needs_review` notes. The contract importer marks OpenAPI
operations as high-confidence based on the declared specification; this is
not live verification. It classifies non-GET operations as writes.

Generate a starting configuration from the reviewed contract:

```bash
legacy2mcp init \
  --from-contract jd-edwards-contract.yaml \
  --out jd-edwards-config.yaml \
  --no-html-report \
  --no-chat
```

Inspect the generated configuration before using it. In particular, set the
actual AIS `base_url` and check that its path combines correctly with each
endpoint path; file-based discovery can leave a `REPLACE_ME_BASE_URL`
placeholder. Remove unneeded endpoints, and do not add credentials or tokens
to the YAML file.

The REST adapter defaults to `allow_write_operations: false`. It treats every
non-GET method as a write, even if an OpenAPI contract labels a `POST`
orchestration as read-only. Thus a read-only orchestration that uses POST
will also be hidden by default. Enabling writes exposes the configured
non-GET operations; it is not a determination that those operations are safe.
Keep writes disabled where possible. If a necessary operation requires
enabling them, reduce the endpoint list to the reviewed operations and assess
each operation's effects and permissions first.

Validate and inspect the resulting config:

```bash
legacy2mcp doctor --config jd-edwards-config.yaml
legacy2mcp inspect --config jd-edwards-config.yaml
```

`doctor --config` checks local installation and configuration validity;
`inspect` loads the configuration and lists the MCP tools without invoking
them. Neither command establishes that AIS is reachable or that authentication
works.

## Execute through an MCP client

After confirming the configuration, environment, endpoint allowlist, and
authentication mode, point an MCP client at the server. For a stdio client,
the command shape is:

```json
{
  "mcpServers": {
    "jde": {
      "command": "legacy2mcp",
      "args": ["run", "--config", "/absolute/path/to/jd-edwards-config.yaml"]
    }
  }
}
```

The MCP client starts `legacy2mcp run`; running it directly in a terminal
normally waits for an MCP client over stdio. Start with a harmless,
non-production operation and a least-privileged test account. Verify actual
AIS authentication and the response before relying on the tool. A configured
server can still fail when an AIS token expires, a session is bound to another
device or IP, permissions differ, or the endpoint schema does not match the
orchestration.

## Security guidance

- Use a dedicated JDE account and role with the minimum permissions required.
  Prefer a non-production environment for initial validation.
- Prefer read-only business operations. An HTTP `GET` is not automatically
  safe, and an orchestration's effects must be checked with its owner.
- Keep credentials and tokens in a secret manager or protected process
  environment. In configuration, store only environment-variable names such
  as `JDE_BEARER_TOKEN`, never their values. Do not place secrets in source
  control, command examples, screenshots, audit artifacts, or tool arguments.
- Require HTTPS and validate the AIS server certificate. Restrict access to
  the process environment and deployment secrets.
- Treat orchestration input and returned ERP data as sensitive. Expose only
  the fields and operations needed by the workflow, and ensure the MCP client
  and its users are authorized for that data.
- Protect `legacy2mcp` audit logs and apply appropriate access, retention, and
  deletion policies. Tool arguments are audited, so avoid passing secrets or
  unnecessary sensitive values as arguments.
- Keep non-GET operations disabled unless they are essential, individually
  reviewed, and intentionally exposed. Do not enable them merely to make
  discovery or inspection appear successful.

## Verification checklist

### Configuration

- [ ] `base_url` names the intended AIS host and the correct API-version path.
- [ ] Only required, reviewed endpoints are present.
- [ ] `allow_write_operations` remains false unless reviewed non-GET operations
      are required.
- [ ] No credential or token value is present in YAML, source control, or
      tool arguments.

### Authentication

- [ ] The AIS administrator confirmed the enabled authentication mode and
      token/session policy for this deployment.
- [ ] The configured mode is one the REST adapter actually supports.
- [ ] If AIS session headers or automatic session renewal are required, the
      integration is marked blocked until that capability is provided.
- [ ] Credentials and tokens are supplied securely through the runtime
      environment or an approved secret manager.

### API connectivity and OpenAPI contract

- [ ] The AIS hostname, TLS certificate, network route, and endpoint path are
      correct from the `legacy2mcp` host.
- [ ] The contract matches the deployed AIS version and the orchestration's
      real method, inputs, and response.
- [ ] The OpenAPI security metadata has not been mistaken for configured
      adapter authentication.
- [ ] Each operation's permissions and business effects have been confirmed
      with the JDE service owner.

### Execution

- [ ] `legacy2mcp doctor --config ...` and `legacy2mcp inspect --config ...`
      complete successfully.
- [ ] A least-privileged test account and non-production environment are
      being used.
- [ ] A non-destructive tool call succeeds through the MCP client and its
      result is compared with the expected AIS response.
- [ ] Token expiration, device/IP binding, audit-log access, and sensitive
      data handling are understood before deployment.

## Oracle references

- [JD Edwards EnterpriseOne AIS REST API Quick Start](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/rest-api/QuickStart.html)
- [How Orchestrator works](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/eotos/how-it-works.html)
- [AIS authentication](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/rest-api/Authentication.html)
- [Request a token v2](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/rest-api/op-v2-tokenrequest-post.html)
- [Execute an orchestration v2](https://docs.oracle.com/en/applications/jd-edwards/cross-product/9.2/rest-api/op-v2-orchestrator-orchestration-post.html)

## legacy2mcp references

- [CLI guide](../cli.md)
- [REST adapter configuration](../configuration.md#point-it-at-your-own-rest-api)

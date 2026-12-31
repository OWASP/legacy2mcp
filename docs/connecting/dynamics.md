# Connect Microsoft Dynamics 365 (Dataverse)

The Dynamics 365 customer engagement apps (Sales, Customer Service and the
rest of the CRM family) keep their data in Microsoft Dataverse. Dataverse
serves an OData v4 Web API and describes it in OData CSDL, an XML document at
`$metadata`. legacy2mcp reads OpenAPI, not CSDL, so this guide converts one to
the other and points a `rest` adapter at the result. It says plainly what was
verified and what was not.

## Tested system

Tested on 28 December 2026 with legacy2mcp 0.12.0 against:

| Item | Value |
|---|---|
| Environment | Power Platform trial environment with the Dataverse sample apps and data |
| Dataverse version | 9.2.26121.138, from `RetrieveVersion()` |
| API | Web API `v9.2`, OData 4.0 |
| Authentication | Microsoft Entra app registration, OAuth 2.0 client credentials flow |
| Converter | `odata-openapi` 0.29.0 on Node.js 26.9.0 |
| Python and OS | 3.12.6 on Windows 11 |

Verified live against that environment:

- `init --rest-url`, which finds no OpenAPI document at any of the six probed
  paths and produces an empty scaffold.
- The `$metadata` download, its conversion to OpenAPI, and `discover` and
  `init --from-contract` on a spec filtered to two tables and one function.
- The read-only allowlist below, which returned real rows through an MCP client
  session over stdio and through Claude Code 2.1.355.
- The errors quoted in [Gotchas](#gotchas).

Not verified: Business Central, NAV and AX, any Dynamics SOAP endpoint, and
write operations.
For the ERP APIs, see [Connect Business Central / NAV and Finance & Operations / AX](dynamics-erp.md).

## Prerequisites

- A Dataverse environment and its **Environment URL**, shown on the
  environment's page in the Power Platform admin center. This guide writes it
  as `https://YOUR_ORG.crm.dynamics.com`. The `crm` part differs by region.
- A Microsoft Entra app registration with a client secret.
- That app added to the environment as an **application user** with a security
  role. The role decides which tables and rows the tools can read, so give it
  read access to the tables you need and nothing else. The test used System
  Administrator, on a throwaway trial environment.
- `pip install legacy2mcp`, and Node.js for the converter.

## Get an access token

Set `DATAVERSE_URL` (the Environment URL, no trailing slash),
`DATAVERSE_TENANT_ID`, `DATAVERSE_CLIENT_ID` and `DATAVERSE_CLIENT_SECRET` in
the environment, then request a token. The scope is the Environment URL
followed by `/.default`:

```bash
curl -sS -X POST "https://login.microsoftonline.com/$DATAVERSE_TENANT_ID/oauth2/v2.0/token" \
  --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$DATAVERSE_CLIENT_ID" \
  --data-urlencode "client_secret=$DATAVERSE_CLIENT_SECRET" \
  --data-urlencode "scope=$DATAVERSE_URL/.default"
```

The response carries `access_token` and `expires_in`, which was 3599 seconds.
Put the token in `DATAVERSE_ACCESS_TOKEN`. Keep it and the secret in the
environment, not in the config.

## Direct discovery finds nothing

```bash
legacy2mcp init --rest-url 'https://YOUR_ORG.crm.dynamics.com/api/data/v9.2/' \
  --out dynamics.yaml --no-html-report --no-chat
```

```text
warning: No OpenAPI/Swagger spec found at https://YOUR_ORG.crm.dynamics.com/api/data/v9.2
(tried /openapi.json, /swagger.json, /v1/openapi.json, /api/openapi.json, /api-docs, /v3/api-docs).
```

The result is an empty scaffold with `endpoints: []`. The probe sends no
token, and Dataverse answers all six paths with 401 without one, which the
warning does not say. With a token all six return 404, so there is no OpenAPI
document to find either way.

## Convert $metadata to OpenAPI

`$metadata` needs the token too:

```bash
curl -sS "$DATAVERSE_URL/api/data/v9.2/\$metadata" \
  -H "Authorization: Bearer $DATAVERSE_ACCESS_TOKEN" -o metadata.xml
```

The test environment returned 6.4 MB describing 718 entity sets. Convert only
the ones you need, with one `--keep` for each entity set or function:

```bash
npm install odata-openapi

npx odata-openapi3 --scheme https --host YOUR_ORG.crm.dynamics.com \
  --basePath /api/data/v9.2 \
  --keep accounts --keep contacts --keep WhoAmI --skipBatchPath \
  -p -t dynamics.openapi.json metadata.xml
```

`--keep` is what makes this usable:

| | With the three `--keep` options | Without `--keep` |
|---|---|---|
| Conversion time | 1.1 s | 18.3 s |
| OpenAPI file | 940 KB | 910 MB |
| Operations | 38 | 28,444 |
| `legacy2mcp discover` | 3.1 s | stopped after 250 s, no result |

Then build a config from the filtered file:

```bash
legacy2mcp discover --openapi-file dynamics.openapi.json \
  --out contract.yaml --no-chat --no-write-config

legacy2mcp init --from-contract contract.yaml \
  --out generated.yaml --no-html-report --no-chat
```

Discovery reported 38 high-confidence operations, and the config carried 220
review TODOs. `legacy2mcp inspect --config generated.yaml` listed 21 read tools
and hid the 17 writes.

Make four edits to the generated config before you use it:

- **Set `base_url`.** It is `REPLACE_ME_BASE_URL`, although the OpenAPI file
  names the server.
- **Add `auth`**, as in the allowlist below.
- **Move the `$` options into the path.** The converter turns `$select`, `$top`,
  `$filter` and the rest into tool parameters with those names, and Claude does
  not accept a `$` in a parameter name. 20 of the 21 read tools had one. Claude
  Code skips such a tool:
  `property key "$select" does not match /^[a-zA-Z0-9_.-]{1,64}$/`. The allowlist
  below shows a form that works.
- **Rename the endpoints.** 19 of the 21 tools had names such as
  `legacy_get__accounts(accountid)`. The MCP specification says tool names
  should use only ASCII letters, digits, `_`, `-` and `.`. Claude Code replaced
  the parentheses with `_`, but another client may refuse them.

With `base_url`, `auth` and `accept` set, the generated `get__accounts` and
`get__WhoAmI()` endpoints both returned live data when called from Python.

## A reviewed allowlist

For a few tables it is shorter to write the endpoints by hand and use the
generated config as a reference for names and parameters:

```yaml
server:
  name: dynamics

adapters:
  - id: dv
    type: rest
    config:
      base_url: https://YOUR_ORG.crm.dynamics.com/api/data/v9.2
      auth:
        type: bearer
        token_env: DATAVERSE_ACCESS_TOKEN
      accept: application/json
      allow_write_operations: false
      timeout_seconds: 30
      endpoints:
        - name: who_am_i
          method: GET
          path: /WhoAmI
          description: Return the ids of the calling user, business unit and organization.
          write: false

        - name: list_accounts
          method: GET
          path: /accounts?$select=name,accountnumber,telephone1&$orderby=name&$top={top}
          description: List accounts by name. top is the number of rows to return.
          write: false
          params:
            - name: top
              location: path
              type: integer

        - name: find_accounts
          method: GET
          path: /accounts?$select=name,accountnumber,telephone1&$top=50&$filter={filter}
          description: Find up to 50 accounts with an OData filter, such as contains(name,'Contoso').
          write: false
          params:
            - name: filter
              location: path
              type: string

        - name: get_account
          method: GET
          path: /accounts({accountid})?$select=name,accountnumber,telephone1
          description: Read one account by its id.
          write: false
          params:
            - name: accountid
              location: path
              type: string
```

The query options are part of `path`, and each value the client may choose is a
path parameter with a plain name. That keeps `$` out of the parameter names, and
fixes the columns a tool returns. legacy2mcp percent-encodes the values, so a
filter cannot add another query option.

`legacy2mcp inspect` on that file lists `dv_who_am_i`, `dv_list_accounts`,
`dv_find_accounts` and `dv_get_account`. Against the test environment, with the
token in `DATAVERSE_ACCESS_TOKEN`:

- `dv_who_am_i` returned the ids of the application user, its business unit
  and the organization.
- `dv_list_accounts` with `top` set to 3 returned three accounts.
- `dv_find_accounts` with `contains(name,'Coffee')` returned the one account
  with that word in its name.
- `dv_get_account` with one of the returned ids returned that account.

## Let the adapter renew the token

With `type: oauth2` the REST adapter requests the token itself and renews it, so
the server keeps working after the first hour. Replace the `auth` block above
with:

```yaml
      auth:
        type: oauth2
        token_url: https://login.microsoftonline.com/YOUR_TENANT_ID/oauth2/v2.0/token
        client_id: YOUR_CLIENT_ID
        client_secret_env: DATAVERSE_CLIENT_SECRET
        scope: https://YOUR_ORG.crm.dynamics.com/.default
```

This option is newer than the test above and has not been run against Dataverse.

## Gotchas

- **A `bearer` token lasts about an hour and is not renewed.** When it expires,
  request a new one and restart the server, or use `oauth2` as shown above. An
  invalid token gives
  `401 Client Error: Unauthorized for url: ...` in an `AdapterError`.
- **Copy the secret's Value, not its Secret ID.** Entra shows both, and the
  Value only once. The Secret ID fails the token request with
  `AADSTS7000215: Invalid client secret provided`.
- **`$skip` is rejected** with HTTP 400, `Skip Clause is not supported in CRM`,
  although the converter lists it. The adapter reports only
  `400 Client Error: Bad Request`, so repeat the request with `curl` to see
  Dataverse's reason for any 400.
- **Results are paged.** A response holds up to 5,000 rows, and
  `@odata.nextLink` marks that there are more. The allowlist above does not
  follow that link, so narrow the query with a filter instead.
- **Use the entity set name in paths**, which is usually plural: `accounts`,
  not `account`. The names are in `$metadata`.
- **Quote `$` in a shell.** Inside double quotes, write `\$metadata`.
- **Git Bash on Windows rewrites `--basePath`.** It turns `/api/data/v9.2` into
  a Windows path, with no error, and the OpenAPI file gets a wrong server URL.
  Put `MSYS_NO_PATHCONV=1` in front of the `npx odata-openapi3` command.
- **The audit log records tool arguments.** A filter can contain names, emails
  and record ids.

## Open gaps

- A REST parameter's name is also its name in the URL, so an OData option can only
  get a name that Claude accepts by moving into `path`, where it is always
  required ([#415](https://github.com/OWASP/legacy2mcp/issues/415)).
- Generated tool names can contain characters the MCP specification does not
  allow ([#416](https://github.com/OWASP/legacy2mcp/issues/416)).
- REST errors leave out the response body, so Dataverse's explanation is lost
  ([#418](https://github.com/OWASP/legacy2mcp/issues/418)).
- legacy2mcp does not read CSDL, so the conversion is a separate step. Native
  support is tracked in
  [#396](https://github.com/OWASP/legacy2mcp/issues/396).
- Business Central, NAV and AX were not tested.

## References

- [Use OAuth authentication with Microsoft Dataverse](https://learn.microsoft.com/power-apps/developer/data-platform/authenticate-oauth),
  Microsoft Learn.
- [Web API types and operations](https://learn.microsoft.com/power-apps/developer/data-platform/webapi/web-api-types-operations)
  and [service documents](https://learn.microsoft.com/power-apps/developer/data-platform/webapi/web-api-service-documents),
  Microsoft Learn.
- [Page results using OData](https://learn.microsoft.com/power-apps/developer/data-platform/webapi/query/page-results),
  Microsoft Learn.
- [Tool names](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#tool-names),
  Model Context Protocol specification.
- [odata-openapi](https://github.com/oasis-tcs/odata-openapi), the OASIS
  CSDL to OpenAPI converter.

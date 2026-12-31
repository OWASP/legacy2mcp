# Connect Dynamics 365 Business Central / NAV and Finance & Operations / AX

**Not verified on a live tenant.** The examples below were checked against
local, synthetic OData fixtures with legacy2mcp 0.13.0, not against Microsoft
Dynamics. Use a sandbox with non-production data to complete the live
verification checklist.

Business Central and Finance & Operations expose different OData APIs from
the CRM/Customer Engagement [Dataverse API](dynamics.md). They can both use
the REST adapter, but their service roots, permissions and entity names are
different. Do not reuse a Dataverse token for either ERP.

## Business Central (online API v2.0)

### Prerequisites and token

- A Business Central sandbox, its tenant ID and environment name, and a
  Microsoft Entra application with a client secret.
- Grant the application the Dynamics 365 Business Central
  `API.ReadWrite.All` application permission and administrator consent for
  service-to-service API access. Despite the permission's name, restrict
  the application inside Business Central: register it on the **Microsoft
  Entra Applications** page, enable it and assign permission sets that only
  allow the intended reads in the intended company. Do not grant SUPER.
- Install legacy2mcp and curl.

Set `BC_TENANT_ID`, `BC_CLIENT_ID`, `BC_CLIENT_SECRET` and `BC_ENVIRONMENT`
in your shell. Request a token for Business Central, not the environment URL:

```bash
curl --fail-with-body -sS -X POST "https://login.microsoftonline.com/$BC_TENANT_ID/oauth2/v2.0/token" \
  --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$BC_CLIENT_ID" \
  --data-urlencode "client_secret=$BC_CLIENT_SECRET" \
  --data-urlencode 'scope=https://api.businesscentral.dynamics.com/.default'
```

Store the returned `access_token` in the environment as `BC_ACCESS_TOKEN`
without committing it or sharing the token response. Refresh the token
before expiry and restart the MCP server with the new environment value.

```bash
BC_ROOT="https://api.businesscentral.dynamics.com/v2.0/$BC_TENANT_ID/$BC_ENVIRONMENT/api/v2.0"

curl --fail-with-body -sS "$BC_ROOT/\$metadata" \
  -H "Authorization: Bearer $BC_ACCESS_TOKEN" -o bc-metadata.xml

curl --fail-with-body -sS "$BC_ROOT/companies?\$select=id,name&\$top=10" \
  -H "Authorization: Bearer $BC_ACCESS_TOKEN" -H 'Accept: application/json'
```

Choose the ID of the authorized sandbox company from the response. The
standard API exposes customers below `companies(<company GUID>)/customers`.

### Discovery

```bash
legacy2mcp init --rest-url "$BC_ROOT" --out bc-generated.yaml --no-html-report --no-chat
```

The standard API describes entities in XML CSDL at `$metadata`. Direct
discovery looks for OpenAPI/Swagger and does not send a bearer token.
An empty scaffold is expected when none of the probed URLs returns an
OpenAPI document; it is not evidence that there are no OData entities.
Business Central also publishes an OpenAPI specification separately;
if you have one for your API version, use the import workflow below.

### Reviewed read-only configuration

Save as `bc.yaml`. Replace the tenant and environment in `base_url` and the
example GUID with the authorized sandbox company's actual ID. The company
is fixed in the customer tool; the model cannot choose a new company or
arbitrary query options.

```yaml
server:
  name: business-central
adapters:
  - id: bc
    type: rest
    config:
      base_url: https://api.businesscentral.dynamics.com/v2.0/YOUR_TENANT/YOUR_ENVIRONMENT/api/v2.0
      auth:
        type: bearer
        token_env: BC_ACCESS_TOKEN
      accept: application/json
      allow_write_operations: false
      timeout_seconds: 30
      endpoints:
        - name: list_companies
          method: GET
          path: /companies?$select=id,name&$top=10
          description: List up to ten companies visible to the application.
          write: false
        - name: list_customers
          method: GET
          path: /companies(11111111-1111-1111-1111-111111111111)/customers?$select=id,number,displayName&$top=10
          description: List up to ten customers in the configured company.
          write: false
```

```bash
legacy2mcp inspect --config bc.yaml
```

Expect `bc_list_companies` and `bc_list_customers` as the only backend
tools, each with no arguments, plus the built-in `describe_capabilities`. Start the server via the MCP client's stdio configuration
using `legacy2mcp run --config bc.yaml`, with an absolute config path and
the token available in the server process's environment.

### Published OData v4 services and older NAV

The Business Central standard API is not the same as a published page or
query web service. In Business Central online, the latter uses a root such
as `https://api.businesscentral.dynamics.com/v2.0/<tenant>/<environment>/ODataV4`
and a path such as `Company('<company name>')/<published service>`.
Use the exact OData URL from the **Web Services** page; company and service
names, escaping and available properties must match that deployment's
metadata. Use the same online token scope, but verify the application's
permissions on the published object. Older NAV/on-premises installations
may use another server, port, service root or authentication method, and
may not have API v2.0 or OData v4. This example is not a tested NAV setup;
consult the administrator and version-specific documentation.

## Finance & Operations (cloud OData data entities)

### Prerequisites and token

- A Finance & Operations sandbox and its organization root URL (for example,
  `https://YOUR_ORG.operations.dynamics.com`, without a trailing slash).
- An Entra application and client secret. In Finance & Operations, under
  **System administration > Setup > Microsoft Entra applications** (called
  Azure Active Directory applications in older releases), register the
  application ID and map it to a dedicated user with only the required
  read privileges and legal-entity access.
- A public data entity available to that user. This example uses
  `CustomersV3`; confirm the public collection name and exact field names
  in your sandbox's metadata.

Set `FO_URL`, `FO_TENANT_ID`, `FO_CLIENT_ID` and `FO_CLIENT_SECRET`. Request
a token targeted at the environment:

```bash
curl --fail-with-body -sS -X POST "https://login.microsoftonline.com/$FO_TENANT_ID/oauth2/v2.0/token" \
  --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$FO_CLIENT_ID" \
  --data-urlencode "client_secret=$FO_CLIENT_SECRET" \
  --data-urlencode "scope=$FO_URL/.default"
```

Store the token as `FO_ACCESS_TOKEN`, separately from the Business Central
token, and keep it out of config files and logs.

```bash
FO_ROOT="$FO_URL/data"

curl --fail-with-body -sS "$FO_ROOT/\$metadata" \
  -H "Authorization: Bearer $FO_ACCESS_TOKEN" -o fo-metadata.xml

curl --fail-with-body -sS "$FO_ROOT/CustomersV3?\$select=dataAreaId,CustomerAccount,OrganizationName&\$top=10" \
  -H "Authorization: Bearer $FO_ACCESS_TOKEN" -H 'Accept: application/json'
```

### Discovery

```bash
legacy2mcp init --rest-url "$FO_ROOT" --out fo-generated.yaml --no-html-report --no-chat
```

The OData service exposes public data entities under `/data`, with XML CSDL
at `/data/$metadata`. As with Business Central, the unauthenticated OpenAPI
probe does not import these entities. If no OpenAPI is found, it produces
an empty scaffold. Do not turn every entity in the metadata into a tool.

### Reviewed read-only configuration

Save as `fo.yaml`; replace the organization host with your sandbox URL.
This example uses the mapped user's default company context for
company-specific data; it does not request `cross-company=true`. Confirm
that the returned `dataAreaId` is the expected company before using it.
Do not rely on the query alone for authorization.

```yaml
server:
  name: finance-operations
adapters:
  - id: fo
    type: rest
    config:
      base_url: https://YOUR_ORG.operations.dynamics.com/data
      auth:
        type: bearer
        token_env: FO_ACCESS_TOKEN
      accept: application/json
      allow_write_operations: false
      timeout_seconds: 30
      endpoints:
        - name: list_customers
          method: GET
          path: /CustomersV3?$select=dataAreaId,CustomerAccount,OrganizationName&$top=10
          description: List up to ten customers in the default company context.
          write: false
```

```bash
legacy2mcp inspect --config fo.yaml
```

Expect `fo_list_customers` as the only backend tool, with no arguments,
plus the built-in `describe_capabilities`. Launch with
`legacy2mcp run --config fo.yaml` through an MCP client, using the
Finance & Operations token in the server environment.

Finance & Operations OData v4 data entities are not the same as the
AX 2012 OData query service or AX document services. Older AX deployments
need separate endpoint and authentication verification; do not assume
that they expose `/data/CustomersV3`.

## OpenAPI import and common limitations

Both `init --rest-url` calls probe six conventional paths below the supplied
root: `/openapi.json`, `/swagger.json`, `/v1/openapi.json`,
`/api/openapi.json`, `/api-docs`, and `/v3/api-docs`. They do not probe
`$metadata` or interpret an OData service document. A 401 and a 404 can
both lead to the same warning. A separately published OpenAPI document
can be downloaded and imported, or CSDL can be converted externally
(see the [Dataverse guide](dynamics.md#convert-metadata-to-openapi)).
Conversion of the ERP metadata was not tested here.

```bash
legacy2mcp discover --openapi-file reviewed.openapi.json \
  --out contract.yaml --no-chat --no-write-config
legacy2mcp init --from-contract contract.yaml \
  --out generated.yaml --no-html-report --no-chat
```

Review the operation list, base URL, authentication, parameter names,
and generated TODOs. Remove all but the intended GET operations and
keep `allow_write_operations: false`. Fixed OData options in the sample
configurations avoid unrestricted filters, expansions and row counts.
A read-only adapter is not a substitute for a least-privilege service
account. Tool calls are audit logged; protect those logs and customer data.

OData responses can carry `@odata.nextLink`; these samples return only the
first page and do not follow links. The samples use a fixed token. The REST
adapter can also [request and renew the token itself](dynamics.md#let-the-adapter-renew-the-token)
with `type: oauth2`, but that has not been tested against these products.
Native CSDL discovery is a separate gap already tracked in
[#396](https://github.com/OWASP/legacy2mcp/issues/396).

## Tested vs not tested

Local fixture coverage is reproducible from a development checkout:

```bash
pytest tests/test_dynamics_erp_docs.py -v
```

- Synthetic BC and F&O service roots expose CSDL, not OpenAPI. The test
  checks that `init --rest-url` tries the six OpenAPI URLs without auth,
  does not fetch metadata and writes an empty endpoint list.
- The YAML examples above are parsed directly from this guide, with only
  their base URLs replaced by loopback fixture URLs and audit logging disabled for the test. REST calls are
  checked for the expected GET path, fixed query options, bearer token,
  JSON Accept header and synthetic response.
- Neither real Entra authentication, live permissions, entity availability,
  OData query support, external conversion nor legacy NAV/AX versions have
  been verified.

### Live-tenant verification checklist

- [ ] Use a sandbox and confirm the actual product/version, environment
  root and read-only application/user permissions.
- [ ] Obtain the correct product-specific token and fetch `$metadata`
  successfully. Record HTTP status and API version, not the token.
- [ ] Run `init --rest-url`; record probe results without credentials.
  If a separate OpenAPI document is available, verify import independently.
- [ ] Run the direct GETs above and check the company and field names
  against metadata. Confirm the expected row limit and pagination behavior.
- [ ] Replace the sample host and company GUID in the reviewed config.
  Run `inspect` and check that only the stated read tools appear.
- [ ] From an MCP client, call each tool and compare the returned fields
  and company context to the successful direct API reads. Confirm that
  unauthorized data is inaccessible using the dedicated account.
- [ ] Record the tested versions and limitations; do not report live success
  until these checks have actually passed.

## References

- [Business Central service-to-service authentication](https://learn.microsoft.com/dynamics365/business-central/dev-itpro/administration/automation-apis-using-s2s-authentication)
- [Business Central API overview and endpoint setup](https://learn.microsoft.com/dynamics365/business-central/dev-itpro/developer/devenv-develop-connect-apps)
- [Business Central customer API v2.0](https://learn.microsoft.com/dynamics365/business-central/dev-itpro/api-reference/v2.0/api/dynamics_customer_get)
- [Publish Business Central objects as web services](https://learn.microsoft.com/dynamics365/business-central/across-how-publish-web-service)
- [Finance & Operations service endpoints and authentication](https://learn.microsoft.com/dynamics365/fin-ops-core/dev-itpro/data-entities/services-home-page)
- [Finance & Operations OData](https://learn.microsoft.com/dynamics365/fin-ops-core/dev-itpro/data-entities/odata)
- [Finance & Operations Customers V3 entity](https://learn.microsoft.com/dynamics365/fin-ops-core/dev-itpro/data-entities/entity-customers-v3-customerv3)

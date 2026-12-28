# Connect SAP through OData services

SAP S/4HANA and SAP Gateway expose business objects through OData
services. legacy2mcp can import an OpenAPI specification exported
from SAP Business Accelerator Hub using its existing REST adapter.

This guide describes the tested discovery workflow and its current
authentication and metadata limitations.

## Tested system

Tested on 28 December 2026 with:

| Item | Value |
|---|---|
| legacy2mcp | 0.11.0 |
| Python | 3.12 |
| System | SAP Business Accelerator Hub sandbox |
| API | Business Partner (A2X) |
| API version | 1.7.0 |
| OData version | 2.0 |
| OpenAPI version | 3.0.0 |
| EDMX version | 1.0 |

The sandbox did not establish a specific underlying S/4HANA release.

## Prerequisites

- An SAP account with access to SAP Business Accelerator Hub.
- A sandbox API key.
- An official OpenAPI JSON specification for the Business Partner API.
- An installed copy of legacy2mcp.

Open the [Business Partner (A2X) API](https://api.sap.com/api/API_BUSINESS_PARTNER/overview)
and download the OpenAPI JSON and OData EDMX files from API Specification.

Keep the API key private. Do not commit credentials, downloaded
specifications, or generated configurations containing secrets.

## Test the sandbox directly

The sandbox base URL is:

https://sandbox.api.sap.com/s4hanacloud/sap/opu/odata/sap/API_BUSINESS_PARTNER

SAP's sandbox expects an `APIKey` request header.

The following read-only test prompts for the API key without
displaying or storing it:

```python
import getpass

import requests

base_url = (
    "https://sandbox.api.sap.com/s4hanacloud"
    "/sap/opu/odata/sap/API_BUSINESS_PARTNER"
)

key = getpass.getpass("Enter SAP API key: ")

response = requests.get(
    base_url + "/A_BusinessPartner",
    headers={"APIKey": key, "Accept": "application/json"},
    params={"$top": 1, "$format": "json"},
    timeout=30,
    allow_redirects=False,
)

response.raise_for_status()
print("HTTP status:", response.status_code)
print("OData version:", response.headers.get("DataServiceVersion"))
print("Records:", len(response.json().get("d", {}).get("results", [])))
```

The tested request returned HTTP 200, OData version 2.0,
and one record.

## Discover operations from OpenAPI

Run the following commands from a directory containing the downloaded
`API_BUSINESS_PARTNER.json` file:

```bash
legacy2mcp discover \
  --openapi-file API_BUSINESS_PARTNER.json \
  --out contract.yaml \
  --no-chat \
  --no-write-config

legacy2mcp init \
  --from-contract contract.yaml \
  --out config.yaml \
  --no-html-report \
  --no-chat
```

The downloaded OpenAPI specification contained 203 paths and
440 HTTP operations:

| HTTP method | Operations |
|---|---:|
| GET | 202 |
| POST | 123 |
| PATCH | 65 |
| DELETE | 50 |
| Total | 440 |

Discovery reported 440 high-confidence operations. Configuration
generation produced 522 review TODOs.

These counts describe the imported specification, not verified live
operations. Review the generated fields and operation definitions
before using them.

The generated contract had no base URL. The specification contained
a templated server URL and a concrete sandbox URL. Set the intended
sandbox URL explicitly after reviewing the generated configuration.

## Review the generated REST configuration

For testing, retain only the `GET /A_BusinessPartner` endpoint in the
generated configuration and set `allow_write_operations: false`.

The following is the reviewed subset used during testing:

```yaml
server:
  name: legacy-mcp

adapters:
  - id: legacy
    type: rest
    config:
      base_url: https://sandbox.api.sap.com/s4hanacloud/sap/opu/odata/sap/API_BUSINESS_PARTNER
      allow_write_operations: false
      accept: application/json
      endpoints:
        - name: get__A_BusinessPartner
          method: GET
          path: /A_BusinessPartner
          description: Retrieves business partner general data.
          params:
            - name: top
              wire_name: $top
              location: query
              type: integer
              required: false
            - name: skip
              wire_name: $skip
              location: query
              type: integer
              required: false
            - name: filter
              wire_name: $filter
              location: query
              type: string
              required: false
            - name: inlinecount
              wire_name: $inlinecount
              location: query
              type: string
              required: false
              enum:
                - allpages
                - none
            - name: orderby
              wire_name: $orderby
              location: query
              type: string
              required: false
            - name: select
              wire_name: $select
              location: query
              type: string
              required: false
            - name: expand
              wire_name: $expand
              location: query
              type: string
              required: false
          write: false
          confidence: high
          error_codes:
            - 4XX
          needs_review: false

security:
  audit:
    enabled: true
    path: ./legacy2mcp-audit.log
```

Save the reviewed configuration as `sap-readonly.yaml` and inspect it:

```bash
legacy2mcp inspect --config sap-readonly.yaml
```

Inspection successfully exposed `legacy_get__A_BusinessPartner`
as a read-only tool, alongside the `describe_capabilities` meta-tool.

## Authentication limitation

The REST adapter currently supports Basic and Bearer authentication,
but does not provide a configurable custom API key header.

A direct authenticated SAP request succeeded. Invoking the discovered
operation through the REST adapter with `{"top": 1}` returned
HTTP 401 Unauthorized.

The REST adapter was tested using its Python interface:

```python
import asyncio

import yaml

from legacy2mcp.adapters.rest_adapter import RestAdapter
from legacy2mcp.config import RestAdapterSettings

with open("sap-readonly.yaml") as f:
    config = yaml.safe_load(f)

settings = RestAdapterSettings.model_validate(
    config["adapters"][0]["config"]
)

adapter = RestAdapter("sap", settings)
tools = adapter.discover_tools()

asyncio.run(adapter.invoke(tools[0].name, {"top": 1}))
```

Successful tool discovery does not mean authenticated invocation works.
Custom API key authentication is tracked in
[#395](https://github.com/OWASP/legacy2mcp/issues/395).

## Native OData metadata

SAP exposes native metadata at the service's `$metadata` endpoint.
An authenticated request returned HTTP 200 with content type
`application/xml`, OData version 2.0 and EDMX version 1.0.

Direct REST discovery was tested without an API key:

```bash
legacy2mcp init \
  --rest-url 'https://sandbox.api.sap.com/s4hanacloud/sap/opu/odata/sap/API_BUSINESS_PARTNER' \
  --out direct-config.yaml \
  --no-html-report \
  --no-chat
```

No OpenAPI or Swagger document was discovered at the probed paths.
The resulting configuration contained zero operations.

Import the official OpenAPI file instead. Native CSDL/EDMX discovery
is tracked in [#396](https://github.com/OWASP/legacy2mcp/issues/396).

## Gotchas

- The sandbox API key is not a Bearer token. Do not substitute one
  authentication method for the other.
- Review the server URL and generated fields before running tools.
- OData query options such as `$top`, `$filter` and `$select` are
  prefixed with a dollar sign. Quote them when using a shell.
- MCP clients don't accept `$` in a tool argument name: Claude skips a tool
  with a `$top` argument. `init` exposes each option as a plain argument
  (`top`, `select`, ...) and keeps the `$` name in `wire_name`, which is what
  SAP receives.
- Keep write operations disabled unless explicitly required and reviewed.
- OData paging can limit the records returned in a single response.
- Tool arguments may appear in local audit logs. Do not include
  credentials or sensitive business data in arguments unnecessarily.
- Write operations, CSRF token handling, production SAP authentication
  and OData V4 were not tested.

## References

- [SAP Business Accelerator Hub](https://api.sap.com/)
- [Business Partner (A2X) API](https://api.sap.com/api/API_BUSINESS_PARTNER/overview)
- [SAP integration tracking issue #130](https://github.com/OWASP/legacy2mcp/issues/130)
- [REST API key authentication #395](https://github.com/OWASP/legacy2mcp/issues/395)
- [Native OData metadata discovery #396](https://github.com/OWASP/legacy2mcp/issues/396)

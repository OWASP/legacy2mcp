# Connect CICS and IMS programs through z/OS Connect

IBM z/OS Connect publishes CICS and IMS programs as REST APIs described by
OpenAPI documents. legacy2mcp reads those documents with its existing REST
discovery, so no mainframe-specific adapter is needed.

> **Not verified on a live z/OS Connect server.** Everything below was run
> against synthetic OpenAPI documents and local mock servers. Items marked
> "not verified" come from IBM's documentation or were not tried at all.

## Tested system

Tested on 30 December 2026 with legacy2mcp 0.15.0 (main branch) and Python 3.12.

| Item | Status |
|---|---|
| OpenAPI 2 document, `discover --openapi-file` | Tested with a [synthetic file](../../tests/fixtures/zos_connect/catalog-openapi2.json) |
| OpenAPI 3 document, `discover --openapi-file` | Tested with a [synthetic file](../../tests/fixtures/zos_connect/catalog-openapi3.yaml) |
| OpenAPI 2, `init --rest-url` finding `/<basePath>/api-docs` | Tested against a local mock |
| Basic and bearer (JWT) headers from environment variables | Tested against a local mock, which does not validate the JWT |
| Private CA through `REQUESTS_CA_BUNDLE` | Tested against a local TLS server |
| Client certificates | **Not supported** by the REST adapter; see [Authentication](#authentication) |
| Live z/OS Connect server, CICS, IMS, RACF | Not verified |

The synthetic files are modelled on the CICS catalog manager API in
[IBM's published sample](https://github.com/zosconnect/sample-cics-api).
`POST /itemInquiry` and the nested order body are our additions, to cover
shapes that sample doesn't have. No IMS sample was used.

## Prerequisites

- legacy2mcp installed (`pip install legacy2mcp`).
- The API's OpenAPI document, or network access to the server that publishes it.
- The API's base URL, including its base path, such as
  `https://zosconnect.example.com:9443/catalogManager`.
- A user ID or token limited to the operations you plan to expose.
- The CA certificate as a PEM file, if the server uses a private CA.

## Generate the configuration

### From a file (OpenAPI 2 or 3)

This works for both versions and needs no connection to the mainframe:

```bash
legacy2mcp discover --openapi-file api.json --out contract.yaml --no-chat --no-write-config
legacy2mcp init --from-contract contract.yaml --out config.yaml --no-chat
```

Then replace `REPLACE_ME_BASE_URL` in `config.yaml`. The base path is not
copied from the document, so add the `basePath` (OpenAPI 2) or the path in
`servers` (OpenAPI 3) yourself.

IBM documents OpenAPI 3 support from z/OS Connect 3.0.55, with the
`zosConnect-3.0` feature. Use the `openapi.yaml` from the API project
(`src/main/api/openapi.yaml` in IBM's samples).

### From a URL (OpenAPI 2)

IBM documents the OpenAPI 2 document at `/<basePath>/api-docs`, which is one of
the paths `init --rest-url` tries. Include the base path:

```bash
legacy2mcp init --rest-url "https://zosconnect.example.com:9443/catalogManager" --out config.yaml --no-chat
```

Discovery sends no credentials. If the server asks for them, download the
document with your usual tools and use the file workflow. Whether an OpenAPI 3
server publishes its document at a path legacy2mcp tries is not verified.

## Authentication

The document's security section is not copied into the configuration. Add
`auth` by hand. Secrets are read from environment variables.

| Method | Configuration |
|---|---|
| Basic | `auth: {type: basic, username: MCPUSER, password_env: ZOSCONNECT_PASSWORD}` |
| JWT | `auth: {type: bearer, token_env: ZOSCONNECT_TOKEN}`, sent as `Authorization: Bearer <token>` |
| Client certificate | Not supported |

- **JWT:** legacy2mcp does not request or refresh tokens. When one expires, set
  a new value and restart the server.
- **Client certificates:** many sites use these, but the REST adapter has no
  setting for one, and a key it doesn't know, such as `client_cert`, is ignored
  without an error. A server that requires a certificate rejects the
  connection. One that only *supports* them can still accept basic or JWT, if
  your administrator allows it. Another option is an approved gateway that
  holds the certificate and forwards the calls (not verified).
- **Private CA:** point `REQUESTS_CA_BUNDLE` at the PEM file before running
  `init --rest-url` or `run`. It replaces the default CA list for the process.

## Review reads and writes

z/OS Connect APIs often use `POST` for inquiries, because the program takes a
COMMAREA or message as input. legacy2mcp can't tell that from the document:

| Operation | Classified as | Shown by default |
|---|---|---|
| `GET` | read, unless its name starts with a write verb such as `process` or `update` | yes, if read |
| `POST`, `PUT`, `PATCH`, `DELETE` | write | no |

Setting `write: false` on a `POST` does not change this. The method alone makes
it a write.

To expose a `POST` inquiry:

1. Confirm with the program's owner that it changes nothing. Check the CICS
   program or IMS transaction itself, not only the operation's name or summary.
2. Move only that endpoint into a second adapter with
   `allow_write_operations: true`.
3. Keep `allow_write_operations: false` on the main adapter, so an endpoint
   added later stays hidden if it writes.

`allow_write_operations: true` exposes every endpoint in that adapter, so never
leave an unreviewed one in the list.

## Example configuration

This is the reviewed result for the synthetic catalog API. `POST /orders` was
removed because it places an order.

```yaml
server:
  name: zos-connect

adapters:
  - id: catalog
    type: rest
    config:
      base_url: https://zosconnect.example.com:9443/catalogManager
      auth:
        type: basic
        username: MCPUSER
        password_env: ZOSCONNECT_PASSWORD
      allow_write_operations: false
      endpoints:
        - name: getInquireCatalog
          method: GET
          path: /items
          description: List catalog items
          params:
            - {name: startItemID, location: query, type: string, required: false}
        - name: getInquireSingle
          method: GET
          path: /items/{itemID}
          description: Get one catalog item
          params:
            - {name: itemID, location: path, type: string, required: true}

  # Only POST operations confirmed to be read-only.
  - id: catalog_inquiry
    type: rest
    config:
      base_url: https://zosconnect.example.com:9443/catalogManager
      auth:
        type: basic
        username: MCPUSER
        password_env: ZOSCONNECT_PASSWORD
      allow_write_operations: true
      endpoints:
        - name: postInquireStock
          method: POST
          path: /itemInquiry
          description: Inquire on stock for an item
          params:
            - {name: itemRef, location: body, type: integer, required: true}
            - {name: department, location: body, type: integer, required: false}
          write: true

security:
  audit:
    enabled: true
    path: ./legacy2mcp-audit.log
```

Check the tools, then start the server:

```bash
export ZOSCONNECT_PASSWORD='...'
legacy2mcp inspect --config config.yaml
legacy2mcp run --config config.yaml
```

## Gotchas

- **Nested request bodies don't work yet.** Only the top level of a JSON body
  becomes parameters. A nested object, common when a copybook is mapped
  directly, becomes one `string` marked for review and is sent as a JSON string,
  not an object. Use an API mapping with flat request fields.
- **Field limits are not copied.** `minimum`, `maximum` and `maxLength`, which
  come from the COBOL picture, are not in the tool schema. The server has to
  reject values that don't fit.
- **Header parameters are dropped without a TODO.** That is right for
  `Authorization`, which `auth` replaces. An operation that needs any other
  header can't be called correctly.
- **Tool arguments may appear in the audit log.** Treat it as sensitive if
  arguments contain account or customer numbers.

## Checklist for a live server

- Record the z/OS Connect version and the feature (`zosConnect-2.0` or `zosConnect-3.0`).
- Compare the generated paths and types with the published document.
- Call one `GET` with a low-privilege user ID, and confirm a wrong password is refused.
- Confirm in CICS or IMS that each exposed `POST` inquiry changes nothing.

## References

- [IBM: Documenting your API using Swagger](https://www.ibm.com/docs/en/zos-connect/3.0.0?topic=apis-documenting-your-api-using-swagger)
- [IBM: Migrating an API provider from OpenAPI 2.0 to 3.0](https://www.ibm.com/docs/en/SSNPJM_3.0/developing/oa3/migration2_to_3.html)
- [IBM: API provider authentication and identification](https://www.ibm.com/docs/en/SSNPJM_3.0/securing/oa3/provider_auth_id.html)
- [Tracking issue #128](https://github.com/OWASP/legacy2mcp/issues/128)

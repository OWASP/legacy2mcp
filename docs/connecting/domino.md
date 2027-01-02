# Connect HCL Notes / Domino

**Not verified on a live server.** The examples below were checked against a local, synthetic Domino REST API fixture with legacy2mcp 0.15.0, not against HCL Domino. The API details come from HCL's documentation and its published `openapi.basis.json`, version 1.3.7. Use a test server with non-production data to complete the live verification checklist.

HCL Domino (formerly Lotus Notes) keeps data as documents in `.nsf` databases. The Domino REST API (DRAPI, formerly Project KEEP) serves them over HTTP at `/api/v1`, by default on port 8880. This guide points a `rest` adapter at DRAPI with a small read-only allowlist and says where that falls short. The [`domino` adapter](#or-use-the-domino-adapter) covers most of those gaps. The older Domino Access Services API (`/api/data`) is not covered.

## Prerequisites

- A Domino server with the Domino REST API installed. This guide writes its address as `https://domino.example.com:8880`.
- The database enabled for DRAPI: a schema that lists the views, forms and fields the API may use, and a scope that names the database. The examples use HCL's sample database and its scope, `demo`. See [Enabling a database](https://opensource.hcltechsw.com/Domino-rest-api/howto/database/enablingadb.html).
- A dedicated Domino user for legacy2mcp, with Reader access in the database ACL and only the roles it needs. Do not use an administrator, and never a server ID. Every MCP user sees what this one user can see.
- `pip install legacy2mcp`, `curl` and `jq`.

## Get a token

Set `DOMINO_URL` (no trailing slash), `DOMINO_USER` and `DOMINO_PASSWORD` in the environment, then log in. The `scope` field limits the token to the named databases; HCL's spec says a scope cannot grant access, only narrow it.

```bash
export DOMINO_TOKEN=$(jq -n --arg u "$DOMINO_USER" --arg p "$DOMINO_PASSWORD" \
    '{username: $u, password: $p, scope: "demo"}' |
  curl --fail-with-body -sS -X POST "$DOMINO_URL/api/v1/auth" \
    -H 'Content-Type: application/json' --data @- | jq -r .bearer)
```

The response carries `bearer` (the JWT), `expSeconds` and `claims`. Building the body with `jq` keeps the password off the command line and handles quotes in it. Keep the token and the password in the environment, not in the config.

Check whose token it is before you use it:

```bash
curl --fail-with-body -sS "$DOMINO_URL/api/v1/userinfo" \
  -H "Authorization: Bearer $DOMINO_TOKEN" | jq '{sub, scope}'
```

`sub` must be the dedicated user. If it is an administrator or a server, stop: that token can read far more than the tools should.

## Discovery

```bash
legacy2mcp init --rest-url "$DOMINO_URL/api/v1" \
  --out domino-generated.yaml --no-html-report --no-chat
```

Expect an empty scaffold with `endpoints: []`. DRAPI serves its generic OpenAPI document at `/api/v1/schema/openapi.basis.json` and one per scope at `/api/v1/openapi?dataSource=demo`, and neither is among the six probed paths. The probe also sends no token. This was checked only against the fixture.

The per-scope document can be fed to `legacy2mcp discover --openapi-file`, but this has not been tried. From the spec, expect generic operations such as `/lists/{name}` and `/document/{unid}` rather than one tool per view or form, and operations that must never reach a reviewed config: `POST /run/agent`, `POST /run/formula` and `POST /query`. The REST adapter hides them as writes while `allow_write_operations` is false; delete them from the config anyway. Writing the few endpoints by hand, as below, is shorter.

## A reviewed allowlist

```yaml
server:
  name: domino

adapters:
  - id: crm
    type: rest
    config:
      base_url: https://domino.example.com:8880/api/v1
      auth:
        type: bearer
        token_env: DOMINO_TOKEN
      accept: application/json
      allow_write_operations: false
      timeout_seconds: 30
      endpoints:
        - name: who_am_i
          method: GET
          path: /userinfo
          description: Return the Domino user the server is connected as.
          write: false

        - name: list_customers
          method: GET
          path: /lists/Customers?dataSource=demo&documents=false&markRead=false&count=50
          description: List up to 50 rows of the Customers view, from row start (0 is the first). Each row has its document's @unid.
          write: false
          params:
            - name: start
              location: query
              type: integer
              required: false

        - name: get_customer
          method: GET
          path: /document/{unid}?dataSource=demo&mode=default&markRead=false&computeWithForm=false
          description: Read one document by its 32 character @unid. Check its Form field, which should be Customer.
          write: false
          params:
            - name: unid
              location: path
              type: string
```

Everything the model must not choose is fixed in `path`: the scope, the view, the form mode, the row limit, and the parameters that make a read write (below). The model sends only `start` and `unid`. legacy2mcp percent-encodes `unid`, so it stays one path segment.

`legacy2mcp inspect` on that file lists `crm_who_am_i`, `crm_list_customers` and `crm_get_customer`, plus the built-in `describe_capabilities`.

## Gotchas

- `get_customer` can return any document. `GET /document/{unid}` returns any document the user can read, whatever its form, so a UNID from an Invoice view returns an Invoice. The REST adapter cannot check the `Form` field. Keep the user's ACL access narrow.
- Some reads write. `markRead=true` and `markUnread=true` change the user's unread marks, and `computeWithForm=true` runs the form's input translation and validation formulas. Fix them to `false` in `path`, as above, and never make them parameters.
- Fix the row count. `count` defaults to 1000, and `-1` returns every entry. Keep it in `path` rather than letting the model choose it.
- Readers fields still apply. DRAPI calls Domino as the token's user, so the database ACL and every Readers field decide what comes back. A document the user cannot read fails with an error. That is the protection, which is why the user must be a dedicated, low-rights one.
- The token is not renewed. With `type: bearer` the REST adapter uses a fixed token. DRAPI tokens last at most the server's `maxJwtDuration`, 24 hours by default and often less. When it expires, log in again and restart the server. The REST adapter's `oauth2` option runs the OAuth client credentials flow, and DRAPI's `/auth` login takes a username and password instead, so that option does not apply to the login in this guide.
- Name endpoints yourself for views like `($All)`. Parentheses and `$` are allowed in the path but not in a tool name.
- The audit log records tool arguments. A UNID identifies a document, and view rows can hold names and email addresses.

## Or use the `domino` adapter

Releases after 0.18.0 include a read-only [`domino` adapter](../adapters/domino.md) for the same API. It has not been tested against a live Domino server either. Compared with the `rest` config above, it:

- checks each document's `Form` field, so `get_customer` refuses an Invoice. The form mode has to make `Form` readable.
- reads a form's fields from the scope's DRAPI schema, and refuses to start if a listed view, form or mode is missing.
- sets `markRead` and `computeWithForm` to `false` in code, where a config edit cannot change them.
- logs in with a password from an environment variable and renews that login.
- refuses to start if the token belongs to anyone but `expected_user`.

See [its setup](../adapters/domino.md#setup) for the config and [its security notes](../adapters/domino.md#security) for what it does not check.

## Open gaps

These remain with the `domino` adapter too:

- View columns are not read from the DRAPI schema, so a list tool does not say which columns its rows have.
- A ready-made token (`type: bearer`) is not renewed. Only the adapter's `type: login` renews.

## Tested vs not tested

Local fixture coverage is reproducible from a development checkout:

```bash
pytest tests/test_domino_docs.py -v
```

- The fixture serves the DRAPI paths above, with responses shaped like the examples in HCL's `openapi.basis.json` 1.3.7 and no real data.
- `init --rest-url` tries the six OpenAPI URLs without a token and writes an empty endpoint list.
- The YAML above is parsed from this guide, with only `base_url` replaced by the fixture's address and audit logging off for the test. Each call is checked for its path, its fixed query parameters, the bearer token and the JSON `Accept` header, and extra arguments are refused.
- Not verified: a real Domino server or DRAPI version, the login and token lifetime, the `scope` limit, view and form names in `demo`, Readers field behaviour, and `discover` on a per-scope OpenAPI document.

## Live server verification checklist

- [ ] Use a test server and record the Domino and DRAPI versions.
- [ ] Log in as the dedicated user and check `sub` with `/userinfo`. Record `expSeconds`, not the token.
- [ ] Run `init --rest-url` and record the probe results without credentials. Try `discover --openapi-file` on the per-scope document and record what it lists.
- [ ] Replace the host, scope, view and form in the reviewed config. Run `inspect` and check that only the stated read tools appear.
- [ ] From an MCP client, call each tool and compare the results with direct `curl` reads. Confirm that unread marks did not change.
- [ ] Read a document protected by a Readers field that excludes the user and confirm it fails.
- [ ] Record the tested versions and limitations; do not report live success until these checks have passed.

## References

- [Domino REST API documentation](https://opensource.hcltechsw.com/Domino-rest-api/), HCL.
- [Enabling a database](https://opensource.hcltechsw.com/Domino-rest-api/howto/database/enablingadb.html), HCL.
- [Authentication](https://opensource.hcltechsw.com/Domino-rest-api/references/security/authentication.html), HCL.
- [`openapi.basis.json`](https://opensource.hcltechsw.com/Domino-rest-api/assets/downloads/openapi.basis.json), version 1.3.7, the DRAPI basis API.

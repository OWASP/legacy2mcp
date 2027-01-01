# Connect openFDA

[openFDA](https://open.fda.gov/) is the US Food and Drug Administration's
public API for drug labels, adverse event reports, recalls and device data.
It is free and needs no key for light use, so it is a simple way to try the
REST adapter against a real API.

openFDA data is not medical advice and is not for clinical decisions, as
openFDA's own disclaimer says. Do not use it to make decisions about
medical care.

## Tested system

This guide was tested on 31 December 2026 against the public API at
`https://api.fda.gov` with legacy2mcp 0.17.0. No API key was used.

## Prerequisites

Install legacy2mcp and check that the API answers:

```bash
pip install legacy2mcp
curl 'https://api.fda.gov/drug/label.json?limit=1'
```

## Try automatic REST discovery

```bash
legacy2mcp init \
  --rest-url 'https://api.fda.gov' \
  --out openfda.yaml \
  --no-html-report \
  --no-chat
```

openFDA does not publish an OpenAPI document at the paths legacy2mcp tries,
so this writes an empty REST scaffold with a TODO. Add the endpoints by hand,
as below. That is the whole job for this API: no new adapter code is needed.

## Add the read-only endpoints

Replace the generated adapter with these four GET endpoints. `search`,
`limit` and `skip` are openFDA's own query parameters.

```yaml
server:
  name: openfda-mcp

adapters:
  - id: openfda
    type: rest
    config:
      base_url: https://api.fda.gov
      allow_write_operations: false
      timeout_seconds: 30
      endpoints:
        - name: search_drug_labels
          method: GET
          path: /drug/label.json
          description: Search FDA drug labels, for example by brand name.
          write: false
          params:
            - {name: search, location: query, type: string, required: false}
            - {name: limit, location: query, type: integer, required: false}
            - {name: skip, location: query, type: integer, required: false}

        - name: search_drug_events
          method: GET
          path: /drug/event.json
          description: Search FDA drug adverse event reports.
          write: false
          params:
            - {name: search, location: query, type: string, required: false}
            - {name: limit, location: query, type: integer, required: false}
            - {name: skip, location: query, type: integer, required: false}

        - name: search_drug_recalls
          method: GET
          path: /drug/enforcement.json
          description: Search FDA drug recall enforcement reports.
          write: false
          params:
            - {name: search, location: query, type: string, required: false}
            - {name: limit, location: query, type: integer, required: false}
            - {name: skip, location: query, type: integer, required: false}

        - name: search_device_recalls
          method: GET
          path: /device/recall.json
          description: Search FDA medical device recalls.
          write: false
          params:
            - {name: search, location: query, type: string, required: false}
            - {name: limit, location: query, type: integer, required: false}
            - {name: skip, location: query, type: integer, required: false}

security:
  audit:
    enabled: true
    path: ./legacy2mcp-audit.log
```

All four tools are read-only. There are no write endpoints to hide, and
`allow_write_operations: false` keeps it that way if the config is edited
later.

Check the tools, then run the server:

```bash
legacy2mcp inspect --config openfda.yaml
legacy2mcp run --config openfda.yaml
```

`inspect` lists `openfda_search_drug_labels`, `openfda_search_drug_events`,
`openfda_search_drug_recalls` and `openfda_search_device_recalls`.

## Example searches

openFDA search uses `field:"value"` terms joined with `AND`. Date ranges
look like `report_date:[20260101 TO 20261231]`.

- Drug labels for a brand: `search_drug_labels` with
  `search` = `openfda.brand_name:"metformin"`, `limit` = 1
- Recalls for metformin in 2026: `search_drug_recalls` with
  `search` = `product_description:"metformin" AND report_date:[20260101 TO 20261231]`,
  `limit` = 1
- Latest device recalls: `search_device_recalls` with `limit` = 1

Each reply has a `meta` block with the total number of matches and a
`results` list. Use `limit` and `skip` to page through results, and keep
`limit` small: label and event records are large.

## Gotchas

- A search that matches nothing is not an empty list. openFDA answers
  HTTP 404 with `{"error": {"code": "NOT_FOUND", "message": "No matches found!"}}`,
  so the tool call fails with that error. Treat it as "no results", not as
  the API being down.
- Without a key, openFDA limits how many requests you can make each day.
  A free API key from openFDA raises that daily limit a lot, so for heavier
  use you would normally keep the key in an environment variable and let
  the adapter read it from there. But note how the key is sent: openFDA
  expects the key as an `api_key` query parameter, while legacy2mcp's
  `api_key` auth sends the key in a header. So today there is no config-only
  way to attach an openFDA key from an environment variable. Do not put a
  key in the YAML or pass it as a tool argument; keep to light, keyless use
  until query-parameter keys are supported.
- Field names differ per endpoint. `openfda.brand_name` works on labels,
  while adverse events nest it under `patient.drug.openfda.brand_name`.
  Check the openFDA field reference for the endpoint you are searching.
- Error messages can contain the full request URL, including the search
  text, and audit logs record tool arguments. That is fine for public drug
  names, but do not put anything private in a search.

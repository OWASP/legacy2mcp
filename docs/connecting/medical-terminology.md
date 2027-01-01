# Look up ICD-10-CM, LOINC, and RxNorm codes via US NLM APIs

You can expose free, public medical terminology lookups as read-only MCP tools
using `legacy2mcp`'s `rest` adapter — with **no API key** and no new adapter
code. This guide covers three US National Library of Medicine (NLM) services:

- **ICD-10-CM** diagnosis codes (`clinicaltables.nlm.nih.gov/api/icd10cm/v3`)
- **LOINC** lab test codes (`clinicaltables.nlm.nih.gov/api/loinc_items/v3`)
- **RxNorm** drug normalization, related products, and NDC lookups
  (`rxnav.nlm.nih.gov/REST`)

These tools pair well with the [FHIR](fhir.md) and HL7 adapters when an agent
needs to translate between clinical terms and standard codes.

## What is free vs. licensed

| Terminology / API | Access | Included in this guide? |
| --- | --- | --- |
| ICD-10-CM via NLM Clinical Tables v3 | Free, public, no key required | Yes |
| LOINC search via NLM Clinical Tables v3 | Free, public, no key required | Yes |
| RxNorm (`rxcui.json`, `drugs.json`, `allrelated.json`, `ndcs.json`) via RxNav REST | Free, public, no key required (optional UMLS key raises rate limits) | Yes |
| RxTerms via NLM Clinical Tables v3 | Free, public, no key required | Mentioned below |
| **SNOMED CT** and restricted **UMLS** vocabularies | Require a UMLS/SNOMED licence agreement | **No** — excluded |
| RxNav Drug-Drug Interaction API (`/REST/interaction/...`) | Discontinued by NLM | **No** — excluded |

> **Data hygiene:** Never send real patient names, dates of birth, medical
> record numbers, or free-text clinical notes to public terminology APIs. Send
> only generic condition, lab, or drug terms.

## Tested system

Verified live on **30 December 2026**:

| Item | Value |
| --- | --- |
| Clinical Tables ICD-10-CM | `https://clinicaltables.nlm.nih.gov/api/icd10cm/v3/search` (HTTP 200) |
| Clinical Tables LOINC | `https://clinicaltables.nlm.nih.gov/api/loinc_items/v3/search` (HTTP 200) |
| Clinical Tables RxTerms | `https://clinicaltables.nlm.nih.gov/api/rxterms/v3/search` (HTTP 200) |
| RxNav REST API | `https://rxnav.nlm.nih.gov/REST` — `/version.json` reported `version: 07-Dec-2026`, `apiVersion: 3.1.359` (HTTP 200) |
| OpenAPI discovery | Neither host serves `/openapi.json` or `/swagger.json` at standard probe paths (HTTP 404) |

## Prerequisites

```bash
pip install legacy2mcp
```

Confirm connectivity with `curl` before running `legacy2mcp`:

```bash
curl -fsS 'https://clinicaltables.nlm.nih.gov/api/icd10cm/v3/search?sf=code,name&terms=type%202%20diabetes%20neuropathy&maxList=3'
curl -fsS 'https://rxnav.nlm.nih.gov/REST/version.json'
```

## Automatic REST discovery (`legacy2mcp init`)

Because neither NLM host publishes an OpenAPI/Swagger document at the standard
probe paths (`/openapi.json`, `/swagger.json`, `/v1/openapi.json`,
`/api/openapi.json`, `/api-docs`, `/v3/api-docs`), `legacy2mcp init --rest-url`
creates an empty REST scaffold:

```bash
legacy2mcp init \
  --rest-url 'https://clinicaltables.nlm.nih.gov' \
  --out medical-terminology.yaml \
  --no-html-report \
  --no-chat
```

For this small, well-defined API surface, replace the empty `adapters` block
with the explicit read-only allowlist below.

## Read-only allowlist configuration

Save this as `medical-terminology.yaml`. Both adapters keep
`allow_write_operations: false`, expose only `GET` endpoints, and cap search
results with `maxList` where supported.

```yaml
server:
  name: medical-terminology-mcp

adapters:
  - id: nlm_tables
    type: rest
    config:
      base_url: https://clinicaltables.nlm.nih.gov
      allow_write_operations: false
      timeout_seconds: 15
      endpoints:
        - name: search_icd10cm
          method: GET
          path: /api/icd10cm/v3/search
          description: Search ICD-10-CM diagnosis codes and descriptions (free US NLM Clinical Tables API).
          write: false
          params:
            - name: terms
              location: query
              type: string
              required: true
              description: Diagnosis search terms, e.g. "type 2 diabetes neuropathy".
            - name: sf
              location: query
              type: string
              required: true
              enum: ["code,name"]
              description: Fields to search ("code,name").
            - name: maxList
              location: query
              type: integer
              required: false
              description: Maximum number of matches to return (e.g. 5 or 10).

        - name: search_loinc
          method: GET
          path: /api/loinc_items/v3/search
          description: Search LOINC laboratory and clinical observation codes.
          write: false
          params:
            - name: terms
              location: query
              type: string
              required: true
              description: Lab test search terms, e.g. "hemoglobin A1c".
            - name: maxList
              location: query
              type: integer
              required: false
              description: Maximum number of matches to return.

        - name: search_rxterms
          method: GET
          path: /api/rxterms/v3/search
          description: Search clinical drug display names and strengths via RxTerms.
          write: false
          params:
            - name: terms
              location: query
              type: string
              required: true
              description: Drug name search terms, e.g. "metformin".
            - name: maxList
              location: query
              type: integer
              required: false
              description: Maximum number of matches to return.

  - id: rxnav
    type: rest
    config:
      base_url: https://rxnav.nlm.nih.gov
      allow_write_operations: false
      timeout_seconds: 15
      endpoints:
        - name: lookup_rxcui
          method: GET
          path: /REST/rxcui.json
          description: Resolve a drug name to its normalized RxNorm identifier (RxCUI).
          write: false
          params:
            - name: name
              location: query
              type: string
              required: true
              description: Ingredient or product name, e.g. "metformin".

        - name: find_drugs
          method: GET
          path: /REST/drugs.json
          description: List clinical and branded RxNorm drug concepts matching a name.
          write: false
          params:
            - name: name
              location: query
              type: string
              required: true
              description: Drug name, e.g. "metformin".

        - name: related_concepts
          method: GET
          path: /REST/rxcui/{rxcui}/allrelated.json
          description: Return related RxNorm concepts (brand names, dose forms, ingredients) for an RxCUI.
          write: false
          params:
            - name: rxcui
              location: path
              type: string
              required: true
              description: RxNorm concept identifier, e.g. "860975" or "6809".

        - name: lookup_ndcs
          method: GET
          path: /REST/rxcui/{rxcui}/ndcs.json
          description: Return National Drug Codes (NDCs) for a clinical or branded product RxCUI.
          write: false
          params:
            - name: rxcui
              location: path
              type: string
              required: true
              description: Product RxCUI (SCD/SBD), e.g. "860975" (ingredient RxCUIs return empty lists).

security:
  audit:
    enabled: true
    path: ./legacy2mcp-audit.log
```

If you later add an authenticated NLM/UMLS endpoint, keep the API key in an
environment variable referenced by `auth:` rather than committing it to YAML.

## Inspect and run

```bash
legacy2mcp inspect --config medical-terminology.yaml
legacy2mcp run --config medical-terminology.yaml
```

All seven tools are **read-only** (`write: false`). No write tools exist in
this configuration.

## Example agent questions

### "What's the ICD-10 code for type 2 diabetes with neuropathy?"

Tool call: `search_icd10cm(terms="type 2 diabetes neuropathy", sf="code,name", maxList=3)`

Observed response snippet (30 December 2026):

```json
[
  2,
  ["E11.40", "E11.43"],
  null,
  [
    ["E11.40", "Type 2 diabetes mellitus with diabetic neuropathy, unspecified"],
    ["E11.43", "Type 2 diabetes mellitus with diabetic autonomic (poly)neuropathy"]
  ]
]
```

### "What's the LOINC code for hemoglobin A1c?"

Tool call: `search_loinc(terms="hemoglobin A1c", maxList=3)`

Observed response snippet:

```json
[
  14,
  ["112870-1", "55454-3", "71875-9"],
  null,
  [
    ["Hemoglobin A1c & estimated average glucose panel"],
    ["Deprecated Hgb A1c Bld"],
    ["HbA1c MFr.DF Bld"]
  ]
]
```

### "Which drugs contain metformin, and what are its NDCs?"

1. `lookup_rxcui(name="metformin")` returned RxCUI `6809` (ingredient `IN`).
2. `find_drugs(name="metformin")` returned ~31 KB of matching `SBD`/`SCD` drug
   products (including `1043567` for *24 HR metformin hydrochloride 1000 MG /
   saxagliptin 2.5 MG Extended Release Oral Tablet*).
3. `related_concepts(rxcui="860975")` (metformin 500 MG oral tablet) returned
   related brand name `Glucophage` (RxCUI `151827`).
4. `lookup_ndcs(rxcui="860975")` returned active NDCs including
   `00185441605`, `00378035205`, `00615828928`.

## Gotchas

- **Ingredient RxCUIs have no NDCs:** Calling `/REST/rxcui/6809/ndcs.json`
  (the `metformin` ingredient concept) returns `{"ndcGroup":{"rxcui":null,"ndcList":{}}}`.
  Resolve to a specific clinical/branded product RxCUI (`SCD`/`SBD`, such as
  `860975`) from `find_drugs` or `allrelated.json` first.
- **Large RxNav payloads:** `drugs.json` (~31 KB for `metformin`) and
  `allrelated.json` (~70 KB for ingredient `6809`) can be large for common
  ingredients. Use `search_rxterms` with `maxList` when you only need a short
  display list, or narrow by product RxCUI before calling `allrelated.json`.
- **No OpenAPI spec for auto-discovery:** Because neither host serves
  OpenAPI/Swagger JSON at standard paths, endpoints must be declared explicitly
  as shown above.
- **Legacy `Clinical Tables` response shape:** Responses are positional JSON
  arrays `[total_count, codes, extra_fields, display_rows]`, not keyed objects;
  tool descriptions help agents interpret the tuple cleanly.
- **Transient DNS/network errors:** Public government endpoints occasionally
  reset connections or fail DNS briefly; `timeout_seconds: 15` keeps calls
  bounded.
- **Audit logs:** `legacy2mcp` writes tool arguments (including search terms)
  to `security.audit.path`. Keep patient identifiers out of every query.

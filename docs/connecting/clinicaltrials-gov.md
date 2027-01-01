# Connect ClinicalTrials.gov

ClinicalTrials.gov publishes a free public API (v2) for searching clinical
studies. It needs no account and no API key, which makes it a clean read-only
example: study search and single-study lookup, nothing writable anywhere.

## Tested system

| Item | Value |
|---|---|
| System | ClinicalTrials.gov public API v2 |
| Base URL | `https://clinicaltrials.gov/api/v2` |
| OpenAPI document | `https://clinicaltrials.gov/api/oas/v2` |
| Auth | None — public, no account or API key |
| Tested | 2027-01-01, legacy2mcp 0.17.0 |

Tested by hand before writing this guide: a recruiting type 1 diabetes search
returned `totalCount: 420` with a `nextPageToken`; a single-study lookup for
`NCT06524960` returned that study as `RECRUITING`; following the
`nextPageToken` returned the next page of different studies.

## Prerequisites

Install legacy2mcp in a virtual environment (Ubuntu/Debian block system-wide
pip installs):

```bash
python3 -m venv ~/.venvs/legacy2mcp
source ~/.venvs/legacy2mcp/bin/activate
pip install legacy2mcp
```

Quick sanity check that the API answers:

```bash
curl -s "https://clinicaltrials.gov/api/v2/studies?query.cond=type%201%20diabetes&filter.overallStatus=RECRUITING&countTotal=true&pageSize=2&fields=NCTId,BriefTitle,OverallStatus,Phase"
```

## Generate the config

Point `init` at the OpenAPI document, not the API base URL. The base URL
`https://clinicaltrials.gov/api/v2` has no discoverable OpenAPI/Swagger
spec at the usual paths, so `init --rest-url` against it detects zero tools.

The spec lives at `/api/oas/v2`:

```bash
legacy2mcp init "https://clinicaltrials.gov/api/oas/v2" \
  --out clinicaltrials.yaml --no-html-report --no-chat
legacy2mcp inspect --config clinicaltrials.yaml
```

The generated config sets `base_url: https://clinicaltrials.gov/api/v2` and
`allow_write_operations: false`. Every discovered endpoint is a `GET` with
`write: false`.

## Tools you get

`inspect` lists these read-only tools:

- `legacy_listStudies` — `GET /studies`, study search. Useful parameters:
  `query.cond` (condition), `query.locn` (location),
  `filter.overallStatus` (for example `RECRUITING`), `fields`, `pageSize`,
  `countTotal`, `pageToken`.
- `legacy_fetchStudy` — `GET /studies/{nctId}`, single-study lookup.
  `nctId` is required; `fields` trims the record.
- Supporting read-only tools: `legacy_studiesMetadata`,
  `legacy_searchAreas`, `legacy_enums`, `legacy_sizeStats`,
  `legacy_fieldValuesStats`, `legacy_listFieldSizesStats`, `legacy_version`.

For a small agent surface, keep `legacy_listStudies` and
`legacy_fetchStudy` and remove the stats/metadata endpoints from the config
unless you need them. Example agent question: "Find recruiting type 1
diabetes trials and summarise the first two."

## Paging

Search responses include `nextPageToken` when more pages exist. Pass it back
as `pageToken` on the next request, keeping every other parameter identical —
changing parameters mid-paging silently mixes result sets. `pageSize`
defaults to 10 and maxes at 1000. `totalCount` is only returned when
`countTotal=true`, and only on the first page.

## Gotchas

- Always pass `fields=...` (for example
  `fields=NCTId,BriefTitle,OverallStatus`) and keep `pageSize` small. Full study records are very
  large, so untrimmed search results blow up agent context. The REST
  adapter has no generic response-size cap and returns a successful JSON
  response unchanged, so `fields` and a small `pageSize` are the only
  safeguards here; legacy2mcp does not truncate the result.
- Errors are plain text, not JSON. Check the HTTP status code instead of
  looking for an `error` field. A bad `pageToken` returns 400.
- Rate limits: the API documentation and OpenAPI spec publish no formal
  rate limit, and responses carry no rate-limit headers. Pace requests
  (around one per second), cache results, trim with `fields`, and back off
  if you ever receive a 429.
- No credentials exist for this API, so there is nothing secret to put in
  the config. Keep it that way: `allow_write_operations: false` stays.

# DICOMweb (`type: dicomweb`)

Everything about the `dicomweb` adapter on one page. Its code, tests and a short overview are in [`src/legacy2mcp/adapters/dicomweb/`](../../src/legacy2mcp/adapters/dicomweb/), and an example config in [`examples/dicomweb/`](../../examples/dicomweb/). It works with PACS and vendor-neutral archives that speak DICOMweb (Orthanc with its DICOMweb plugin, dcm4chee, Google Cloud Healthcare API, Azure Health Data Services).

[Setup](#setup) · [Config keys](#config-keys) · [Security](#security)

## Setup

### 1. Make the config

```bash
legacy2mcp init https://pacs.example.org/dicom-web --out config.yaml
# Detected: DICOMweb (medical imaging PACS) -- https://pacs.example.org/dicom-web/studies?limit=1 returned application/dicom+json; ...
legacy2mcp inspect --config config.yaml
```

`init` only picks this adapter for a URL that ends in `/dicom-web` or `/dicomweb`, and only after that exact URL's `/studies?limit=1` answers with `application/dicom+json`. It never guesses another host or path.

Or write it by hand:

```yaml
# config.yaml
adapters:
  - id: imaging
    type: dicomweb
    config:
      base_url: https://pacs.internal/dicom-web
      # token_env: PACS_TOKEN
      return_tags: [PatientID, StudyDate, Modality, StudyDescription, SeriesDescription, NumberOfStudyRelatedInstances]
      max_results: 50
```

### 2. Add a token if the PACS needs one

Put a read-only bearer token in an environment variable and name that variable in `token_env`:

```bash
export PACS_TOKEN=...   # never in config.yaml
```

Without `token_env` no `Authorization` header is sent. If the server answers 401 or 403, the error names `token_env`, never the token or the server's response body.

### Tools

| Tool | What it does |
| --- | --- |
| `<id>_search_studies(patient_id?, modality?, date_from?, date_to?, accession?, limit?)` | QIDO-RS `GET /studies`. Filters map to `PatientID`, `ModalitiesInStudy`, `StudyDate` (a `YYYYMMDD` range) and `AccessionNumber`. |
| `<id>_series(study_uid, limit?)` | QIDO-RS `GET /studies/{study_uid}/series`. |
| `<id>_instances(study_uid, series_uid, limit?)` | QIDO-RS `GET /studies/{study_uid}/series/{series_uid}/instances`. |
| `<id>_metadata(study_uid, series_uid?, limit?)` | WADO-RS metadata for the study, or for one series when `series_uid` is given. |

Every result has `results`, `count` and `truncated`; a cut result also has a `note`. Each item carries the UIDs needed to call the next tool (`study_uid`, `series_uid`, `sop_instance_uid`) and a `tags` object containing only the DICOM tags named in `return_tags`. Single values are flattened to a string or number, multi-valued tags become lists, and person names come back as their `Alphabetic` component. Pixel data is never part of a result.

### De-identified views

`return_tags` is the PHI allowlist. For a de-identified view, keep identifying tags out of it: `PatientName`, `PatientID`, `PatientBirthDate`, `AccessionNumber`, `InstitutionName`, free-text descriptions and dates can all identify a patient. The adapter does not rewrite tag values; it only returns the tags you allow and drops everything else. UIDs are returned in the item envelope so the next tool can be called, and can themselves be linkable, so treat a result as sensitive even with a short allowlist.

### Tag names

`return_tags` accepts standard DICOM keywords (`PatientID`, `StudyDescription`, ...) or 8-digit hex tags (`00100020`). A small built-in map covers the common tags. For the full standard dictionary install the optional extra:

```bash
pip install "legacy2mcp[dicomweb]"
```

`PixelData` (`7FE00010`) is refused in `return_tags` and is always stripped from responses, along with any `InlineBinary`, `BulkDataURI` or `DataFragment` value.

## Config keys

| Key | Default | |
| --- | --- | --- |
| `base_url` | required | DICOMweb base URL, e.g. `https://pacs.internal/dicom-web`. `http` and `https` are allowed; no user name, password, query string or fragment. |
| `token_env` | none | The **name** of an environment variable that holds a bearer token. |
| `return_tags` | `[PatientID, StudyDate, Modality, StudyDescription, SeriesDescription, NumberOfStudyRelatedInstances]` | DICOM tags that may come back from any tool. Keywords or 8-digit hex tags; `PixelData` is refused. |
| `max_results` | `50` | Items returned per call (at most 500). QIDO-RS is asked for one extra to detect truncation. |
| `max_response_bytes` | 5 MB | A bigger answer from the server is refused. |
| `max_output_chars` | `100000` | Characters of JSON one call returns. Whole items are dropped from the end to fit, and the result says so. |
| `timeout_seconds` | `15` | For connecting, and for each wait for data. |
| `allow_write_operations` | `false` | There are no write tools, so this adds nothing. |

## Security

- **Read-only:** only `GET` requests are sent. STOW-RS (upload) and delete are not implemented, and `allow_write_operations: true` adds no tool.
- **No pixel data:** `7FE00010` is always dropped, and any `InlineBinary`, `BulkDataURI` or `DataFragment` entry is stripped from every returned tag. Images are large and sensitive; a rendered thumbnail is an opt-in follow-up.
- **Allowlist, not open access:** `return_tags` is the only set of tags that can come back; everything else in a DICOM JSON dataset is discarded. The base URL is fixed in the config and the model never picks a URL.
- **One server, no redirects:** every request goes to `base_url`; redirects are not followed. UIDs are validated as digits-and-dots before they are placed in a path.
- **The token stays out of the config, logs and errors:** the config holds only the environment variable's name, the token is sent only to `base_url`, and errors name the variable, never its value or the server's response body.
- **Audit-logged with redaction:** every call goes to the audit log like any other tool. `patient_id` and `accession` are redacted; other arguments allowed by the tool's schema (modality, dates, UIDs, limit) are kept.
- **Bounded:** response size, items per call and characters per call are capped, and a cut result says so.
- **Synthetic data only in tests:** the in-process fake server answers with made-up studies; the optional Orthanc test is skipped unless `LEGACY2MCP_ORTHANC_URL` is set and should point at synthetic or public sample studies.

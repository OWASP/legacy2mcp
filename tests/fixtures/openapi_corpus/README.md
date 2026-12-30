# OpenAPI / Swagger corpus

This directory contains real-world OpenAPI and Swagger documents used by
`tests/test_openapi_corpus.py` to exercise discovery and config generation
offline.

* `specs/` holds the downloaded documents.
* `manifest.json` is the provenance record: source URL, upstream URL when the
  source declared one, document version, licence, fetch date, byte size, and
  SHA-256 hash for every file.

Only documents whose owning source declares a redistributable licence
(Apache-2.0, MIT, BSD, CC0, CC-BY, or public domain) are included. The test
never fetches URLs; it reads the checked-in files and blocks network access.

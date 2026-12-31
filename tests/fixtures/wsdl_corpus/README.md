# WSDL corpus

This directory contains real-world WSDL 1.1 documents used by
`tests/test_wsdl_corpus.py` to exercise SOAP discovery offline.

* `wsdls/` holds the downloaded WSDL files.
* `manifest.json` is the provenance record: source URL pinned to a commit,
  upstream repository and path, WSDL version, licence, fetch date, byte size,
  and SHA-256 hash for every file.
* Licence files sit next to the corpus in this directory: `LICENSE-dotnet-wcf`
  covers `wcf-*.wsdl` (MIT); `LICENSE-apache-2.0` with `NOTICE-apache-camel` and
  `NOTICE-apache-cxf` covers `camel-*.wsdl` and `cxf-*.wsdl` respectively (Apache-2.0).

Only self-contained WSDLs from repositories whose licence clearly allows
redistribution (Apache-2.0, MIT, or BSD-3-Clause) are included. The test never
fetches URLs; it reads the checked-in files and blocks network access.

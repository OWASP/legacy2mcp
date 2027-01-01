"""Optional live check against an Orthanc DICOMweb server (#616).

Skipped by default. Set LEGACY2MCP_ORTHANC_URL to an Orthanc DICOMweb base URL
(for example http://127.0.0.1:8042/dicom-web) to run it. Use only synthetic or
public sample studies; never real patient data.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from legacy2mcp.adapters.dicomweb.adapter import DicomWebAdapter
from legacy2mcp.adapters.dicomweb.settings import DicomWebAdapterSettings

ORTHANC_URL = os.environ.get("LEGACY2MCP_ORTHANC_URL")

pytestmark = pytest.mark.skipif(
    not ORTHANC_URL,
    reason="set LEGACY2MCP_ORTHANC_URL to run against a live Orthanc DICOMweb server",
)


def test_search_studies_against_orthanc():
    adapter = DicomWebAdapter(
        "imaging", DicomWebAdapterSettings(base_url=ORTHANC_URL, max_results=5)
    )
    try:
        out = asyncio.run(adapter.invoke("imaging_search_studies", {"limit": 1}))
    finally:
        adapter.close()
    assert out["count"] <= 1
    assert isinstance(out["truncated"], bool)

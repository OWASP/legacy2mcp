import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.pdf.settings import PdfAdapterSettings


def test_defaults():
    s = PdfAdapterSettings(root="/tmp/docs")
    assert s.include == ["**/*.[pP][dD][fF]"] and s.timeout_seconds > 0


def test_no_write_flag():
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", allow_write_operations=True)


def test_include_escape():
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", include=["../*.pdf"])


def test_limits_positive():
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", timeout_seconds=0)


def test_max_documents_per_call_bounds():
    assert PdfAdapterSettings(root="/tmp").max_documents_per_call == 20
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", max_documents_per_call=0)
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", max_documents_per_call=201)


def test_byte_limits_have_upper_bounds():
    assert PdfAdapterSettings(root="/tmp", max_file_bytes=200 * 1024 * 1024)
    assert PdfAdapterSettings(root="/tmp", max_bytes_per_call=2_000_000)
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", max_file_bytes=200 * 1024 * 1024 + 1)
    with pytest.raises(ValidationError):
        PdfAdapterSettings(root="/tmp", max_bytes_per_call=2_000_001)

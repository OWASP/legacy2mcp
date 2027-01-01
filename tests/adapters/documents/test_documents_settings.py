import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.documents.settings import DocumentsAdapterSettings


def test_defaults():
    s = DocumentsAdapterSettings(root="/tmp/docs")
    assert s.include == [
        "**/*.[dD][oO][cC][xX]",
        "**/*.[mM][dD]",
        "**/*.[tT][xX][tT]",
    ]
    assert s.max_file_bytes == 50 * 1024 * 1024
    assert s.max_bytes_per_call == 200_000
    assert s.max_documents_per_call == 20
    assert s.max_search_results == 20
    assert s.timeout_seconds == 10


def test_no_write_flag():
    with pytest.raises(ValidationError):
        DocumentsAdapterSettings(root="/tmp", allow_write_operations=True)


def test_unknown_key_rejected():
    with pytest.raises(ValidationError):
        DocumentsAdapterSettings(root="/tmp", nope=1)


def test_blank_root_rejected():
    with pytest.raises(ValidationError):
        DocumentsAdapterSettings(root="  ")


@pytest.mark.parametrize(
    "include",
    [[], [""], ["../*.md"], ["/etc/*.md"], ["**/*.md", "**/*.md"]],
)
def test_include_validation(include):
    with pytest.raises(ValidationError):
        DocumentsAdapterSettings(root="/tmp", include=include)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": 121},
        {"max_file_bytes": 0},
        {"max_file_bytes": 200 * 1024 * 1024 + 1},
        {"max_bytes_per_call": 0},
        {"max_bytes_per_call": 2_000_001},
        {"max_documents_per_call": 0},
        {"max_documents_per_call": 201},
        {"max_search_results": 0},
        {"max_search_results": 201},
    ],
)
def test_limits_have_bounds(kwargs):
    with pytest.raises(ValidationError):
        DocumentsAdapterSettings(root="/tmp", **kwargs)


def test_limits_at_bounds_are_accepted():
    s = DocumentsAdapterSettings(
        root="/tmp",
        timeout_seconds=120,
        max_file_bytes=200 * 1024 * 1024,
        max_bytes_per_call=2_000_000,
        max_documents_per_call=200,
        max_search_results=200,
    )
    assert s.max_search_results == 200

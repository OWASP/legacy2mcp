from __future__ import annotations

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.roku.settings import RokuAdapterSettings


@pytest.mark.parametrize("host", ["127.0.0.1", "2001:db8::1", "roku-living-room", "roku.example.test"])
def test_valid_hosts(host):
    assert RokuAdapterSettings(host=host).host


def test_defaults_and_custom_port():
    assert RokuAdapterSettings(host="roku").port == 8060
    assert RokuAdapterSettings(host="roku", port=8061).port == 8061


@pytest.mark.parametrize("config", [
    {"host": ""}, {"host": "bad host"}, {"host": "http://roku"},
    {"host": "roku/path"}, {"host": "roku?q=x"}, {"host": "roku#fragment"},
    {"host": "user@roku"}, {"host": "user:password@roku"}, {"host": "-invalid"},
    {"host": "roku", "port": 0}, {"host": "roku", "port": 65536},
    {"host": "roku", "timeout_seconds": 0}, {"host": "roku", "timeout_seconds": float("inf")},
    {"host": "roku", "max_response_bytes": 0}, {"host": "roku", "max_response_bytes": 2_000_000},
    {"host": "roku", "allow_write_operations": False}, {"host": "roku", "other": True},
])
def test_invalid_configuration_is_rejected(config):
    with pytest.raises(ValidationError):
        RokuAdapterSettings.model_validate(config)

"""Tests for the read-only Oura API v2 adapter."""

from __future__ import annotations

import asyncio

import pytest
import requests

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.oura.adapter import OuraAdapter
from legacy2mcp.adapters.oura.settings import OuraAdapterSettings

TOKEN_ENV = "TEST_OURA_TOKEN"


class FakeResponse:
    """Small fake HTTP response for testing without network access."""

    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self.payload


@pytest.fixture
def adapter(monkeypatch):
    """Create an adapter with a fake token and close it after the test."""
    monkeypatch.setenv(TOKEN_ENV, "fake-test-token")

    settings = OuraAdapterSettings(token_env=TOKEN_ENV)
    instance = OuraAdapter("oura", settings)

    yield instance
    instance.close()


def test_discovers_six_read_only_tools(adapter):
    tools = adapter.discover_tools()

    assert [tool.name for tool in tools] == [
        "oura_daily_sleep",
        "oura_daily_readiness",
        "oura_daily_activity",
        "oura_workouts",
        "oura_heart_rate",
        "oura_personal_info",
    ]

    for tool in tools:
        assert tool.metadata["side_effect"] == "read"
        assert tool.metadata["write"] is False


def test_date_range_tool_calls_correct_endpoint(adapter, monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse(
            {
                "data": [{"id": "sleep-1"}],
                "next_token": None,
            }
        )

    monkeypatch.setattr(adapter.session, "get", fake_get)

    result = asyncio.run(
        adapter.invoke(
            "oura_daily_sleep",
            {
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
            },
        )
    )

    assert captured["url"].endswith("/daily_sleep")
    assert captured["params"] == {
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
    }
    assert result == {
        "data": [{"id": "sleep-1"}],
        "truncated": False,
    }


def test_authentication_and_user_agent_headers(adapter, monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse({"data": [], "next_token": None})

    monkeypatch.setattr(adapter.session, "get", fake_get)

    asyncio.run(adapter.invoke("oura_daily_activity", {}))

    headers = captured["headers"]
    assert headers["Authorization"] == "Bearer fake-test-token"
    assert headers["Accept"] == "application/json"
    assert headers["User-Agent"] == "legacy2mcp Oura adapter"


def test_pagination_uses_next_token(adapter, monkeypatch):
    calls = []

    responses = [
        FakeResponse(
            {
                "data": [{"id": "one"}],
                "next_token": "page-two",
            }
        ),
        FakeResponse(
            {
                "data": [{"id": "two"}],
                "next_token": None,
            }
        ),
    ]

    def fake_get(url, **kwargs):
        calls.append(kwargs["params"])
        return responses.pop(0)

    monkeypatch.setattr(adapter.session, "get", fake_get)

    result = asyncio.run(adapter.invoke("oura_workouts", {}))

    assert len(calls) == 2
    assert calls[0] == {}
    assert calls[1] == {"next_token": "page-two"}
    assert result["data"] == [{"id": "one"}, {"id": "two"}]
    assert result["truncated"] is False


def test_pagination_respects_max_records(adapter, monkeypatch):
    adapter.settings.max_records = 1

    def fake_get(url, **kwargs):
        return FakeResponse(
            {
                "data": [{"id": "one"}, {"id": "two"}],
                "next_token": "more",
            }
        )

    monkeypatch.setattr(adapter.session, "get", fake_get)

    result = asyncio.run(adapter.invoke("oura_daily_sleep", {}))

    assert result["data"] == [{"id": "one"}]
    assert result["truncated"] is True


def test_personal_info_uses_personal_info_endpoint(adapter, monkeypatch):
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        return FakeResponse({"age": 30})

    monkeypatch.setattr(adapter.session, "get", fake_get)

    result = asyncio.run(adapter.invoke("oura_personal_info", {}))

    assert captured["url"].endswith("/personal_info")
    assert result == {"age": 30}


def test_personal_info_rejects_arguments(adapter):
    with pytest.raises(AdapterError, match="does not accept arguments"):
        asyncio.run(adapter.invoke("oura_personal_info", {"unexpected": "value"}))


def test_invalid_date_is_rejected(adapter):
    with pytest.raises(AdapterError, match="start_date"):
        asyncio.run(
            adapter.invoke(
                "oura_daily_sleep",
                {"start_date": "not-a-date"},
            )
        )


def test_end_date_before_start_date_is_rejected(adapter):
    with pytest.raises(AdapterError, match="end_date"):
        asyncio.run(
            adapter.invoke(
                "oura_daily_sleep",
                {
                    "start_date": "2026-12-10",
                    "end_date": "2026-12-01",
                },
            )
        )


def test_heart_rate_requires_timezone(adapter):
    with pytest.raises(AdapterError, match="timezone"):
        asyncio.run(
            adapter.invoke(
                "oura_heart_rate",
                {
                    "start_datetime": "2026-12-01T10:00:00",
                    "end_datetime": "2026-12-01T11:00:00",
                },
            )
        )


def test_heart_rate_rejects_end_before_start(adapter):
    with pytest.raises(AdapterError, match="later than"):
        asyncio.run(
            adapter.invoke(
                "oura_heart_rate",
                {
                    "start_datetime": "2026-12-01T11:00:00Z",
                    "end_datetime": "2026-12-01T10:00:00Z",
                },
            )
        )


def test_missing_token_is_reported_safely(adapter, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV)

    with pytest.raises(AdapterError, match="is not set"):
        asyncio.run(adapter.invoke("oura_daily_sleep", {}))


def test_http_error_does_not_expose_response_body(adapter, monkeypatch):
    def fake_get(url, **kwargs):
        return FakeResponse(
            {"error": "private server detail"},
            status_code=401,
        )

    monkeypatch.setattr(adapter.session, "get", fake_get)

    with pytest.raises(AdapterError) as exc_info:
        asyncio.run(adapter.invoke("oura_daily_sleep", {}))

    assert "401" in str(exc_info.value)
    assert "private server detail" not in str(exc_info.value)
    assert "fake-test-token" not in str(exc_info.value)


def test_connection_error_is_reported_safely(adapter, monkeypatch):
    def fake_get(url, **kwargs):
        raise requests.ConnectionError("private connection detail")

    monkeypatch.setattr(adapter.session, "get", fake_get)

    with pytest.raises(AdapterError, match="Could not connect"):
        asyncio.run(adapter.invoke("oura_daily_sleep", {}))


def test_invalid_json_response_is_rejected(adapter, monkeypatch):
    def fake_get(url, **kwargs):
        return FakeResponse(None)

    response = FakeResponse(None)

    def invalid_json():
        raise ValueError("invalid JSON")

    response.json = invalid_json
    monkeypatch.setattr(adapter.session, "get", lambda url, **kwargs: response)

    with pytest.raises(AdapterError, match="invalid JSON"):
        asyncio.run(adapter.invoke("oura_daily_sleep", {}))


def test_unknown_tool_is_rejected(adapter):
    with pytest.raises(AdapterError, match="Unknown Oura tool"):
        asyncio.run(adapter.invoke("oura_delete_data", {}))


def test_settings_reject_token_instead_of_environment_name():
    with pytest.raises(ValueError):
        OuraAdapterSettings(token_env="actual-secret-token")


def test_settings_reject_invalid_limits():
    with pytest.raises(ValueError):
        OuraAdapterSettings(token_env=TOKEN_ENV, max_pages=0)

    with pytest.raises(ValueError):
        OuraAdapterSettings(token_env=TOKEN_ENV, max_records=0)


def test_date_rejects_non_standard_iso_format(adapter):
    with pytest.raises(AdapterError, match="YYYY-MM-DD"):
        asyncio.run(
            adapter.invoke(
                "oura_daily_sleep",
                {"start_date": "20270102"},
            )
        )


def test_date_rejects_non_string_value(adapter):
    with pytest.raises(AdapterError, match="YYYY-MM-DD"):
        asyncio.run(
            adapter.invoke(
                "oura_daily_sleep",
                {"start_date": 20270102},
            )
        )


def test_heart_rate_rejects_non_string_datetime(adapter):
    with pytest.raises(AdapterError, match="ISO 8601"):
        asyncio.run(
            adapter.invoke(
                "oura_heart_rate",
                {
                    "start_datetime": 20270102,
                    "end_datetime": "2027-01-02T11:00:00Z",
                },
            )
        )


@pytest.mark.parametrize("invalid_token", ["", "   ", 123, [], {}])
def test_invalid_pagination_token_is_rejected(adapter, monkeypatch, invalid_token):
    def fake_get(url, **kwargs):
        return FakeResponse(
            {
                "data": [{"id": "sleep-1"}],
                "next_token": invalid_token,
            }
        )

    monkeypatch.setattr(adapter.session, "get", fake_get)

    with pytest.raises(AdapterError, match="invalid pagination token"):
        asyncio.run(adapter.invoke("oura_daily_sleep", {}))

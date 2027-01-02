from __future__ import annotations

from pathlib import Path

import pytest
import requests

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.roku.client import ALLOWED_ENDPOINTS, RokuECPClient
from legacy2mcp.adapters.roku.settings import RokuAdapterSettings

FIXTURES = Path(__file__).parent / "fixtures"


class Response:
    def __init__(self, body=b"<device-info />", status=200, headers=None, chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self.body = body
        self.chunks = chunks
        self.was_closed = False

    def iter_content(self, chunk_size):
        if self.chunks is not None:
            yield from self.chunks
        else:
            for start in range(0, len(self.body), max(1, chunk_size // 2)):
                yield self.body[start:start + max(1, chunk_size // 2)]

    def close(self):
        self.was_closed = True


class Session:
    def __init__(self, response=None, error=None):
        self.response = response or Response()
        self.error = error
        self.calls = []
        self.closed = False
        self.close_calls = 0

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response

    def close(self):
        self.close_calls += 1
        self.closed = True


@pytest.mark.parametrize("method,path,fixture", [
    ("get_device_info", "/query/device-info", "device-info.xml"),
    ("get_active_app", "/query/active-app", "active-app.xml"),
    ("get_apps", "/query/apps", "apps.xml"),
    ("get_media_player", "/query/media-player", "media-player.xml"),
])
def test_query_methods_get_only_the_fixed_endpoint(method, path, fixture):
    session = Session(Response((FIXTURES / fixture).read_bytes()))
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), session=session)
    result = getattr(client, method)()
    assert result
    assert session.calls[0][0] == f"http://127.0.0.1:8060{path}"
    assert session.calls[0][1]["allow_redirects"] is False
    assert session.calls[0][1]["stream"] is True


def test_parsers_preserve_attributes_nested_elements_and_optional_values():
    info = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response((FIXTURES / "device-info.xml").read_bytes()))).get_device_info()
    assert info["device-info"]["model-name"] == "Roku Ultra"
    active = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response((FIXTURES / "active-app.xml").read_bytes()))).get_active_app()
    assert active["active-app"]["app"]["id"] == "12"
    apps = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response((FIXTURES / "apps.xml").read_bytes()))).get_apps()
    assert len(apps["apps"]["app"]) == 3
    media = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response((FIXTURES / "media-player.xml").read_bytes()))).get_media_player()
    assert media["player"]["plugin"]["name"] == "Netflix"
    assert media["player"]["format"]["video"] == "h264"


@pytest.mark.parametrize("response", [Response(b"<device-info>"), Response(b"")])
def test_malformed_or_empty_xml_fails_cleanly(response):
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(response))
    with pytest.raises(AdapterError, match="invalid or unsafe XML"):
        client.get_device_info()


def test_oversized_body_without_content_length_is_rejected_incrementally():
    session = Session(Response(chunks=[b"1234", b"5678", b"90"]))
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1", max_response_bytes=8), session)
    with pytest.raises(AdapterError, match="size limit"):
        client.get_device_info()


def test_content_length_is_checked_and_responses_are_closed():
    response = Response(headers={"Content-Length": "9"})
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1", max_response_bytes=8), Session(response))
    with pytest.raises(AdapterError, match="size limit"):
        client.get_device_info()
    assert response.was_closed


def test_invalid_and_understated_content_length_cannot_bypass_body_limit():
    for response in (
        Response(headers={"Content-Length": "not-a-number"}),
        Response(body=b"123456789", headers={"Content-Length": "1"}),
    ):
        client = RokuECPClient(
            RokuAdapterSettings(host="127.0.0.1", max_response_bytes=8), Session(response)
        )
        with pytest.raises(AdapterError):
            client.get_device_info()
        assert response.was_closed


@pytest.mark.parametrize("status", [301, 302, 307, 404, 500])
def test_redirects_and_http_errors_are_rejected(status):
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response(status=status)))
    with pytest.raises(AdapterError):
        client.get_apps()


@pytest.mark.parametrize("error", [requests.ConnectionError(), requests.Timeout()])
def test_network_errors_are_sanitized(error):
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(error=error))
    with pytest.raises(AdapterError):
        client.get_apps()


def test_close_closes_session_once():
    session = Session()
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), session)
    client.close()
    client.close()
    assert session.closed
    assert session.close_calls == 1


def test_allowed_endpoints_cannot_be_modified():
    with pytest.raises(TypeError):
        ALLOWED_ENDPOINTS["keypress"] = "/keypress/Home"


def test_unknown_endpoint_is_rejected_without_http_request():
    session = Session()
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), session)
    with pytest.raises(AdapterError, match="Unknown Roku ECP query endpoint"):
        client._get_xml("keypress")
    assert session.calls == []


def test_requests_after_close_are_rejected_without_http_request():
    session = Session()
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), session)
    client.close()
    with pytest.raises(AdapterError, match="client is closed"):
        client.get_apps()
    assert session.calls == []


def test_falsey_custom_session_is_preserved():
    class FalseySession(Session):
        def __bool__(self):
            return False

    session = FalseySession(Response((FIXTURES / "apps.xml").read_bytes()))
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), session)
    client.get_apps()
    assert len(session.calls) == 1


def test_unexpected_xml_root_is_rejected():
    client = RokuECPClient(
        RokuAdapterSettings(host="127.0.0.1"), Session(Response(b"<apps />"))
    )
    with pytest.raises(AdapterError, match="unexpected XML"):
        client.get_device_info()


def test_entity_expansion_is_rejected_by_defusedxml():
    payload = b'<!DOCTYPE device-info [<!ENTITY x "boom">]><device-info>&x;</device-info>'
    client = RokuECPClient(RokuAdapterSettings(host="127.0.0.1"), Session(Response(payload)))
    with pytest.raises(AdapterError, match="invalid or unsafe XML"):
        client.get_device_info()

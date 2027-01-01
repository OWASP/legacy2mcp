import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.ibmi.adapter import IbmiAdapter
from legacy2mcp.adapters.ibmi.settings import IbmiAdapterSettings


class FakeResponse:
    status_code = 200
    headers = {}

    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


def configured(**extra):
    return IbmiAdapterSettings.model_validate({"endpoint_url": "https://ibmi.invalid/xmlcgi.pgm", "username_env": "IBMI_USER", "password_env": "IBMI_PASS", "programs": [{"name": "read", "library": "DATA", "program": "GET", "read_only": True, "parameters": [{"name": "key", "type": "char(4)"}, {"name": "out", "type": "packed(6,2)", "direction": "out"}]}, {"name": "write", "library": "DATA", "program": "PUT"}], **extra})


def test_discovery_prefixes_names_and_hides_writes():
    tools = IbmiAdapter("ibmi", configured()).discover_tools()
    assert [tool.name for tool in tools] == ["ibmi_read"]
    assert tools[0].input_schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_invocation_rejects_hidden_write():
    adapter = IbmiAdapter("ibmi", configured())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Unknown IBM i tool"):
        await adapter.invoke("ibmi_write", {})


@pytest.mark.asyncio
async def test_post_uses_fixed_control_fields_parses_output_and_closes(monkeypatch):
    import legacy2mcp.adapters.ibmi.adapter as wire

    response = FakeResponse([b'<script><pgm><parm><data>A</data></parm><parm><data>12.30</data></parm></pgm></script>'])
    seen = {}

    def post(url, **kwargs):
        seen.update(kwargs)
        return response

    monkeypatch.setattr(wire.requests, "post", post)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured())
    adapter.discover_tools()
    result = await adapter.invoke("ibmi_read", {"KEY": "A"})
    assert result == {"OUT": "12.30"}
    assert seen["stream"] is True and seen["allow_redirects"] is False
    assert seen["data"]["ctl"] == "*here" and seen["data"]["ipc"] == "*NA"
    assert seen["data"]["pwd"] == "testpass"  # required on the XMLSERVICE form; no logs/errors expose it
    assert response.closed


@pytest.mark.asyncio
async def test_streaming_limit_closes_response(monkeypatch):
    import legacy2mcp.adapters.ibmi.adapter as wire

    response = FakeResponse([b"x" * 900, b"y" * 900])
    monkeypatch.setattr(wire.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    settings = configured(max_response_bytes=1024, xmlout_bytes=1024)
    adapter = IbmiAdapter("ibmi", settings)
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="byte limit"):
        await adapter.invoke("ibmi_read", {"KEY": "A"})
    assert response.closed


@pytest.mark.asyncio
async def test_declared_content_length_over_limit_closes_response(monkeypatch):
    import legacy2mcp.adapters.ibmi.adapter as wire

    response = FakeResponse([])
    response.headers = {"Content-Length": "2048"}
    monkeypatch.setattr(wire.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured(max_response_bytes=1024, xmlout_bytes=1024))
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="byte limit"):
        await adapter.invoke("ibmi_read", {"KEY": "A"})
    assert response.closed


@pytest.mark.asyncio
async def test_post_timeout_reports_uncertain_outcome_without_retry(monkeypatch):
    import requests

    import legacy2mcp.adapters.ibmi.adapter as wire

    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        raise requests.Timeout()

    monkeypatch.setattr(wire.requests, "post", post)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured(allow_write_operations=True))
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="uncertain.*may have taken effect"):
        await adapter.invoke("ibmi_write", {})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_connection_error_after_post_attempt_reports_uncertain_and_does_not_retry(monkeypatch):
    import requests

    import legacy2mcp.adapters.ibmi.adapter as wire

    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        raise requests.ConnectionError()

    monkeypatch.setattr(wire.requests, "post", post)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured(allow_write_operations=True))
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="uncertain.*may have taken effect"):
        await adapter.invoke("ibmi_write", {})
    assert calls == [1]


@pytest.mark.asyncio
async def test_read_connection_error_does_not_claim_write_uncertainty(monkeypatch):
    import requests

    import legacy2mcp.adapters.ibmi.adapter as wire

    monkeypatch.setattr(wire.requests, "post", lambda *args, **kwargs: (_ for _ in ()).throw(requests.ConnectionError()))
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="request attempt failed.*read result is unavailable") as exc:
        await adapter.invoke("ibmi_read", {"KEY": "A"})
    assert "write outcome" not in str(exc.value)


@pytest.mark.asyncio
async def test_generic_request_exception_is_redacted_uncertain_and_not_retried(monkeypatch):
    import requests

    import legacy2mcp.adapters.ibmi.adapter as wire

    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        raise requests.RequestException("backend secret detail")

    monkeypatch.setattr(wire.requests, "post", post)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    adapter = IbmiAdapter("ibmi", configured(allow_write_operations=True))
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="request attempt failed.*write outcome is uncertain") as exc:
        await adapter.invoke("ibmi_write", {})
    assert "backend secret detail" not in str(exc.value)
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "oversized", "malformed_xml"])
async def test_write_http_response_failures_report_uncertain_outcome(monkeypatch, failure):
    import legacy2mcp.adapters.ibmi.adapter as wire

    if failure == "http":
        response = FakeResponse([])
        response.status_code = 503
        match = "HTTP error.*uncertain.*may have taken effect"
    elif failure == "oversized":
        response = FakeResponse([b"z" * 2048])
        match = "byte limit.*uncertain.*may have taken effect"
    else:
        response = FakeResponse([b"<script>"])
        match = "malformed or unsafe XML.*uncertain.*may have taken effect"

    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        return response

    monkeypatch.setattr(wire.requests, "post", post)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    settings = configured(allow_write_operations=True, max_response_bytes=1024, xmlout_bytes=1024)
    adapter = IbmiAdapter("ibmi", settings)
    adapter.discover_tools()
    with pytest.raises(AdapterError, match=match):
        await adapter.invoke("ibmi_write", {})
    assert calls == [1]
    assert response.closed


@pytest.mark.asyncio
async def test_server_dispatch_audits_ibmi_call_and_uses_registry(monkeypatch, tmp_path):
    import legacy2mcp.adapters.ibmi.adapter as wire
    from legacy2mcp.config import (
        AdapterConfig,
        AuditConfig,
        Legacy2McpConfig,
        SecurityConfig,
        ServerConfig,
    )
    from legacy2mcp.server import Legacy2McpApp

    response = FakeResponse([b'<script><pgm><parm><data>A</data></parm><parm><data>12.30</data></parm></pgm></script>'])
    monkeypatch.setattr(wire.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setenv("IBMI_USER", "testuser")
    monkeypatch.setenv("IBMI_PASS", "testpass")
    config = Legacy2McpConfig(
        server=ServerConfig(name="ibmi-test"),
        adapters=[AdapterConfig(id="ibmi", type="ibmi", config={
            "endpoint_url": "http://127.0.0.1:1234/xmlcgi.pgm",
            "username_env": "IBMI_USER", "password_env": "IBMI_PASS",
            "programs": [{"name": "read", "library": "DATA", "program": "GET", "read_only": True,
                "parameters": [{"name": "key", "type": "char(4)"}, {"name": "out", "type": "packed(6,2)", "direction": "out"}]}],
        })],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    app = Legacy2McpApp(config)
    try:
        assert "ibmi_read" in app._tools
        result = await app._dispatch("ibmi_read", {"KEY": "A"})
        assert result[0].text == '{"OUT": "12.30"}'
        audit = (tmp_path / "audit.log").read_text()
        assert '"tool": "ibmi_read"' in audit
        assert "testpass" not in audit and '"KEY": "A"' not in audit
    finally:
        app.close()

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.roku.adapter import RokuAdapter
from legacy2mcp.adapters.roku.client import ALLOWED_ENDPOINTS
from legacy2mcp.adapters.roku.settings import RokuAdapterSettings

FIXTURES = Path(__file__).parent / "fixtures"
ALLOWED_PATHS = set(ALLOWED_ENDPOINTS.values())


@pytest.fixture
def ecp_server():
    received: list[tuple[str, str]] = []
    state = {"redirect_active": False}

    class Handler(BaseHTTPRequestHandler):
        def _reply(self):
            received.append((self.command, self.path))
            if self.path == "/query/active-app" and state["redirect_active"]:
                self.send_response(302)
                self.send_header("Location", "/keypress/Home")
                self.end_headers()
                return
            fixture_by_path = {
                "/query/device-info": "device-info.xml",
                "/query/active-app": "active-app.xml",
                "/query/apps": "apps.xml",
                "/query/media-player": "media-player.xml",
            }
            fixture = fixture_by_path.get(self.path)
            body = (FIXTURES / fixture).read_bytes() if fixture else b"not allowed"
            self.send_response(200 if fixture else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _reply
        do_POST = _reply
        do_PUT = _reply
        do_PATCH = _reply
        do_DELETE = _reply

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], received, state
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


async def test_actual_http_traffic_is_only_approved_gets(ecp_server):
    port, received, state = ecp_server
    adapter = RokuAdapter("roku", RokuAdapterSettings(host="127.0.0.1", port=port))
    try:
        names = [tool.name for tool in adapter.discover_tools()]
        for name in names:
            await adapter.invoke(name, {})
        # A real server redirect is rejected, and its Location is never fetched.
        state["redirect_active"] = True
        with pytest.raises(AdapterError, match="redirect"):
            await adapter.invoke("roku_tv_active_app", {})
        # Attempts to smuggle a method, URL, path, or endpoint through tool args
        # are refused before the client can make another request.
        for args in (
            {"method": "POST"}, {"url": "http://127.0.0.1/key"},
            {"path": "/keypress/Home"}, {"endpoint": "/launch/12"},
        ):
            with pytest.raises(AdapterError):
                await adapter.invoke("roku_tv_apps", args)
    finally:
        adapter.close()

    assert len(received) == 5
    assert all(method == "GET" for method, _ in received)
    assert {path for _, path in received} == ALLOWED_PATHS
    assert received.count(("GET", "/query/active-app")) == 2
    assert not any(method in {"POST", "PUT", "PATCH", "DELETE"} for method, _ in received)
    assert not any(path.startswith(("/keypress", "/launch", "/install")) for _, path in received)

"""Check docs/connecting/zos-connect.md against synthetic specs and a loopback API."""

import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from legacy2mcp.cli import main
from legacy2mcp.config import load_config
from legacy2mcp.server import Legacy2McpApp

ROOT = Path(__file__).resolve().parents[1]
SPECS = ROOT / "tests/fixtures/zos_connect"
BASE_PATH = "/catalogManager"
READS = {"legacy_getInquireCatalog", "legacy_getInquireSingle"}


@pytest.fixture
def zos_connect():
    """Serves the OpenAPI 2 document at /<basePath>/api-docs and echoes other calls."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def _echo(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Authorization"), json.loads(raw) if raw else None))
            self._reply(200, b'{"ok": true}')

        def do_GET(self):
            if self.path == BASE_PATH + "/api-docs":
                self._reply(200, (SPECS / "catalog-openapi2.json").read_bytes())
            elif self.path.startswith(BASE_PATH + "/items"):
                self._echo()
            else:
                self._reply(404, b"{}")

        do_POST = _echo

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{BASE_PATH}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _guide_config():
    guide = (ROOT / "docs/connecting/zos-connect.md").read_text(encoding="utf-8")
    [block] = re.findall(r"```yaml\n(.*?)```", guide, re.S)
    return yaml.safe_load(block)


def _load(config, path):
    config["security"] = {"audit": {"enabled": False}}
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return load_config(str(path))


def _tool_names(config_path, capsys):
    capsys.readouterr()
    main(["inspect", "--config", str(config_path)])
    return {tool["name"] for tool in json.loads(capsys.readouterr().out)} - {"describe_capabilities"}


@pytest.mark.parametrize("spec", ["catalog-openapi2.json", "catalog-openapi3.yaml"])
def test_file_discovery_hides_every_post(spec, tmp_path, capsys):
    contract, out = tmp_path / "contract.yaml", tmp_path / "config.yaml"
    main(["discover", "--openapi-file", str(SPECS / spec), "--out", str(contract), "--no-chat", "--no-write-config"])
    main(["init", "--from-contract", str(contract), "--out", str(out), "--no-html-report", "--no-chat"])

    settings = load_config(str(out)).adapters[0].rest_settings()
    assert settings.base_url == "REPLACE_ME_BASE_URL"
    endpoints = {endpoint.name: endpoint for endpoint in settings.endpoints}
    assert {name for name, endpoint in endpoints.items() if endpoint.write} == {"postInquireStock", "postPlaceOrder"}
    assert [(p.name, p.location, p.type) for p in endpoints["postInquireStock"].params] == [
        ("itemRef", "body", "integer"),
        ("department", "body", "integer"),
    ]
    # The guide warns that a nested body object is flattened to one string.
    assert [(p.name, p.type) for p in endpoints["postPlaceOrder"].params] == [("orderRequest", "string")]
    assert "Review field 'orderRequest'" in out.read_text(encoding="utf-8")
    assert _tool_names(out, capsys) == READS


def test_url_discovery_finds_api_docs_under_the_base_path(zos_connect, tmp_path, capsys):
    url, _ = zos_connect
    out = tmp_path / "config.yaml"
    main(["init", "--rest-url", url, "--out", str(out), "--no-html-report", "--no-chat"])
    assert load_config(str(out)).adapters[0].rest_settings().base_url == url
    assert _tool_names(out, capsys) == READS


def test_write_false_does_not_expose_a_post(tmp_path, capsys):
    config = _guide_config()
    inquiry = config["adapters"][1]["config"]
    inquiry["allow_write_operations"] = False
    inquiry["endpoints"][0]["write"] = False
    out = tmp_path / "config.yaml"
    _load(config, out)
    assert _tool_names(out, capsys) == {"catalog_getInquireCatalog", "catalog_getInquireSingle"}


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_type", ["basic", "bearer"])
async def test_documented_config(auth_type, zos_connect, tmp_path, monkeypatch):
    url, seen = zos_connect
    monkeypatch.setenv("ZOSCONNECT_PASSWORD", "fixture-password")
    monkeypatch.setenv("ZOSCONNECT_TOKEN", "fixture-token")
    config = _guide_config()
    for adapter in config["adapters"]:
        adapter["config"]["base_url"] = url
        if auth_type == "bearer":
            adapter["config"]["auth"] = {"type": "bearer", "token_env": "ZOSCONNECT_TOKEN"}
    expected = {
        "basic": "Basic " + base64.b64encode(b"MCPUSER:fixture-password").decode(),
        "bearer": "Bearer fixture-token",
    }[auth_type]

    app = Legacy2McpApp(_load(config, tmp_path / "config.yaml"))
    try:
        await app._dispatch("catalog_getInquireCatalog", {"startItemID": "0010"})
        await app._dispatch("catalog_getInquireSingle", {"itemID": "0010"})
        await app._dispatch("catalog_inquiry_postInquireStock", {"itemRef": 10})
    finally:
        app.close()
    assert seen == [
        ("GET", f"{BASE_PATH}/items?startItemID=0010", expected, None),
        ("GET", f"{BASE_PATH}/items/0010", expected, None),
        ("POST", f"{BASE_PATH}/itemInquiry", expected, {"itemRef": 10}),
    ]

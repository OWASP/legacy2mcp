"""Exercise the documented Domino allowlist against a synthetic loopback Domino REST API."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

from legacy2mcp.cli import main
from legacy2mcp.config import load_config
from legacy2mcp.server import Legacy2McpApp

ROOT = "/api/v1"
TOKEN = "fixture-domino"
UNID = "B66880940B8DDC12802585180049E945"
PROBES = ["/openapi.json", "/swagger.json", "/v1/openapi.json", "/api/openapi.json", "/api-docs", "/v3/api-docs"]
USER = {"sub": "CN=MCP Reader/O=Example", "scope": "demo"}
ROWS = [
    {"@unid": UNID, "@noteid": 82542, "@index": "1", "LastName": "Example", "City": "Example City"},
    {"@unid": "A1B2C3D4E5F60718293A4B5C6D7E8F90", "@noteid": 82546, "@index": "2", "LastName": "Sample", "City": "Sample Town"},
]
DOCUMENT = {"@meta": {"unid": UNID, "noteid": 82542}, "Form": "Customer", "LastName": "Example"}
LIST_QUERY = {"dataSource": ["demo"], "documents": ["false"], "markRead": ["false"], "count": ["50"]}
DOCUMENT_QUERY = {"dataSource": ["demo"], "mode": ["default"], "markRead": ["false"], "computeWithForm": ["false"]}
# (tool, arguments, path, query, response)
CALLS = [
    ("crm_who_am_i", {}, "/userinfo", {}, USER),
    ("crm_list_customers", {"start": 5}, "/lists/Customers", {**LIST_QUERY, "start": ["5"]}, ROWS),
    ("crm_list_customers", {}, "/lists/Customers", LIST_QUERY, ROWS),
    ("crm_get_customer", {"unid": UNID}, f"/document/{UNID}", DOCUMENT_QUERY, DOCUMENT),
]


@pytest.fixture
def domino(monkeypatch):
    monkeypatch.setenv("DOMINO_TOKEN", TOKEN)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query, keep_blank_values=True)
            auth = self.headers.get("Authorization")
            seen.append((url.path, query, auth, self.headers.get("Accept")))
            if auth != f"Bearer {TOKEN}":
                self.send_error(401)
                return
            for _, _, path, expected_query, response in CALLS:
                if url.path == ROOT + path and query == expected_query:
                    break
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{ROOT}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def reviewed(domino, tmp_path):
    """The guide's own YAML, pointed at the fixture."""
    url, _ = domino
    guide = Path(__file__).resolve().parents[1] / "docs/connecting/domino.md"
    config = yaml.safe_load(re.search(r"```yaml\n(.*?)```", guide.read_text(encoding="utf-8"), re.S).group(1))
    config["adapters"][0]["config"]["base_url"] = url
    config["security"] = {"audit": {"enabled": False}}
    out = tmp_path / "reviewed.yaml"
    out.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(out)


def test_rest_url_probe_finds_nothing(domino, tmp_path, capsys):
    url, seen = domino
    out = tmp_path / "generated.yaml"
    main(["init", "--rest-url", url, "--out", str(out), "--no-html-report", "--no-chat"])
    assert "No OpenAPI/Swagger spec found" in capsys.readouterr().err
    settings = load_config(str(out)).adapters[0].rest_settings()
    assert settings.base_url == url
    assert settings.endpoints == []
    assert not settings.allow_write_operations
    assert [(path, auth) for path, _, auth, _ in seen] == [(ROOT + suffix, None) for suffix in PROBES]


@pytest.mark.asyncio
async def test_documented_allowlist(domino, reviewed, capsys):
    _, seen = domino
    main(["inspect", "--config", reviewed])
    tools = json.loads(capsys.readouterr().out)
    assert sorted(tool["name"] for tool in tools) == [
        "crm_get_customer", "crm_list_customers", "crm_who_am_i", "describe_capabilities",
    ]
    app = Legacy2McpApp(load_config(reviewed))
    try:
        for name, arguments, path, query, expected in CALLS:
            [result] = await app._dispatch(name, arguments)
            assert json.loads(result.text) == expected
            assert seen[-1] == (ROOT + path, query, f"Bearer {TOKEN}", "application/json")
        for name, arguments in [
            ("crm_get_customer", {"unid": UNID, "markRead": True}),
            ("crm_list_customers", {"start": 0, "count": 500}),
        ]:
            with pytest.raises(ValueError, match="Additional properties"):
                await app._dispatch(name, arguments)
        assert len(seen) == len(CALLS)
    finally:
        app.close()


@pytest.mark.asyncio
async def test_no_request_writes(domino, reviewed):
    _, seen = domino
    app = Legacy2McpApp(load_config(reviewed))
    try:
        for name, arguments, *_ in CALLS:
            await app._dispatch(name, arguments)
    finally:
        app.close()
    assert len(seen) == len(CALLS)
    for path, query, _, _ in seen:
        assert not path.startswith(ROOT + "/run/")
        for flag in ("markRead", "markUnread", "computeWithForm"):
            assert query.get(flag, ["false"]) == ["false"]

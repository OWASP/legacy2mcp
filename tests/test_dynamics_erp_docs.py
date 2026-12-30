"""Exercise the documented ERP allowlists against synthetic loopback OData services."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import yaml

from legacy2mcp.cli import main
from legacy2mcp.config import load_config
from legacy2mcp.server import Legacy2McpApp

GUID = "11111111-1111-1111-1111-111111111111"
BC_ROOT = "/v2.0/test-tenant/Sandbox/api/v2.0"
FO_ROOT = "/data"
PROBES = ["/openapi.json", "/swagger.json", "/v1/openapi.json", "/api/openapi.json", "/api-docs", "/v3/api-docs"]
CASES = {
    "bc": (
        BC_ROOT,
        "BC_ACCESS_TOKEN",
        {
            "bc_list_companies": (
                "/companies", {"$select": ["id,name"], "$top": ["10"]},
                {"value": [{"id": GUID, "name": "Sandbox"}]},
            ),
            "bc_list_customers": (
                f"/companies({GUID})/customers", {"$select": ["id,number,displayName"], "$top": ["10"]},
                {"value": [{"id": GUID, "number": "C001", "displayName": "Example"}]},
            ),
        },
        "companies",
    ),
    "fo": (
        FO_ROOT,
        "FO_ACCESS_TOKEN",
        {
            "fo_list_customers": (
                "/CustomersV3", {"$select": ["dataAreaId,CustomerAccount,OrganizationName"], "$top": ["10"]},
                {"value": [{"dataAreaId": "usmf", "CustomerAccount": "C001", "OrganizationName": "Example"}]},
            ),
        },
        "CustomersV3",
    ),
}


@pytest.fixture(params=["bc", "fo"])
def odata(request, monkeypatch):
    root, token_env, endpoints, entity_set = CASES[request.param]
    token = f"fixture-{request.param}"
    monkeypatch.setenv(token_env, token)
    metadata = f"""<edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
      <edmx:DataServices>
        <Schema Namespace="Fixture" xmlns="http://docs.oasis-open.org/odata/ns/edm">
          <EntityType Name="Record"><Key><PropertyRef Name="id"/></Key>
            <Property Name="id" Type="Edm.String" Nullable="false"/>
          </EntityType>
          <EntityContainer Name="Container">
            <EntitySet Name="{entity_set}" EntityType="Fixture.Record"/>
          </EntityContainer>
        </Schema>
      </edmx:DataServices>
    </edmx:Edmx>"""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            auth = self.headers.get("Authorization")
            accept = self.headers.get("Accept")
            seen.append((url.path, query, auth, accept))
            if auth != f"Bearer {token}":
                self.send_error(401)
                return
            if url.path == root + "/$metadata":
                body, content_type = metadata.encode(), "application/xml"
            else:
                for path, expected_query, response in endpoints.values():
                    if url.path == root + path and query == expected_query and accept == "application/json":
                        body, content_type = json.dumps(response).encode(), "application/json"
                        break
                else:
                    self.send_error(404)
                    return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield request.param, f"http://127.0.0.1:{server.server_port}{root}", root, token, endpoints, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_odata_metadata_is_not_openapi(odata, tmp_path, capsys):
    _, url, root, token, _, seen = odata
    response = requests.get(url + "/$metadata", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    assert response.status_code == 200
    assert "edmx:Edmx" in response.text
    seen.clear()

    out = tmp_path / "generated.yaml"
    main(["init", "--rest-url", url, "--out", str(out), "--no-html-report", "--no-chat"])
    assert "No OpenAPI/Swagger spec found" in capsys.readouterr().err
    settings = load_config(str(out)).adapters[0].rest_settings()
    assert settings.base_url == url
    assert settings.endpoints == []
    assert not settings.allow_write_operations
    assert [(path, auth) for path, _, auth, _ in seen] == [(root + suffix, None) for suffix in PROBES]


@pytest.mark.asyncio
async def test_documented_allowlist(odata, tmp_path, capsys):
    product, url, root, token, endpoints, seen = odata
    guide = Path(__file__).resolve().parents[1] / "docs/connecting/dynamics-erp.md"
    examples = [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", guide.read_text(encoding="utf-8"), re.S)]
    config = next(example for example in examples if example["adapters"][0]["id"] == product)
    config["adapters"][0]["config"]["base_url"] = url
    config["security"] = {"audit": {"enabled": False}}
    out = tmp_path / "reviewed.yaml"
    out.write_text(yaml.safe_dump(config), encoding="utf-8")

    main(["inspect", "--config", str(out)])
    tools = json.loads(capsys.readouterr().out)
    assert {tool["name"] for tool in tools} == set(endpoints) | {"describe_capabilities"}
    app = Legacy2McpApp(load_config(str(out)))
    try:
        for name, (path, query, expected) in endpoints.items():
            [result] = await app._dispatch(name, {})
            assert json.loads(result.text) == expected
            assert seen[-1] == (root + path, query, f"Bearer {token}", "application/json")
            with pytest.raises(ValueError, match="Additional properties"):
                await app._dispatch(name, {"$expand": "anything"})
        assert len(seen) == len(endpoints)
    finally:
        app.close()

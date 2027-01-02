"""`legacy2mcp init <target>`: the technology is detected, not chosen (#510)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from flask import Flask, Response, request

from legacy2mcp import detect
from legacy2mcp.cli import main
from tests.live_server import serve_app

ROOT = Path(__file__).resolve().parents[1]
WSDL = (ROOT / "examples/soap/orders.wsdl").read_text(encoding="utf-8")
SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "servers": [{"url": "/api"}],
    "paths": {"/orders/{id}": {"get": {"operationId": "getOrder", "parameters": [
        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}]}}},
}
HTML = "<!doctype html><html><body><form action='/search'><input name='q'></form></body></html>"


def _app() -> Flask:
    app = Flask(__name__)

    @app.get("/soap/Orders.asmx")
    def soap():
        if "wsdl" in {k.lower() for k in request.args}:
            return Response(WSDL, mimetype="text/xml")
        return Response("<html><body>Orders service</body></html>", mimetype="text/html")

    @app.get("/rest/")
    def rest_home():
        return Response(HTML, mimetype="text/html")

    @app.get("/rest/openapi.json")
    def rest_spec():
        return SPEC

    @app.get("/spec.yaml")
    def spec_yaml():
        return Response(json.dumps(SPEC), mimetype="application/json")

    @app.get("/site/")
    def site():
        return Response(HTML, mimetype="text/html")

    @app.get("/blob")
    def blob():
        return Response(b"\x00\x01binary", mimetype="application/octet-stream")

    return app


@pytest.fixture(scope="module")
def base():
    with serve_app(_app(), 0) as port:
        yield f"http://127.0.0.1:{port}"


# --- URLs -------------------------------------------------------------------


def test_url_with_wsdl_query_is_soap_without_fetching():
    calls = []
    found = detect.detect("https://example.invalid/Svc.svc?wsdl", fetch=lambda u: calls.append(u))
    assert (found.kind, found.value) == ("wsdl", "https://example.invalid/Svc.svc?wsdl")
    assert calls == []


def test_soap_endpoint_without_wsdl_suffix_is_found_by_probing(base):
    found = detect.detect(f"{base}/soap/Orders.asmx")
    assert found.kind == "wsdl"
    assert found.value == f"{base}/soap/Orders.asmx?wsdl"
    assert "returned a WSDL" in found.reason


def test_rest_api_is_found_by_its_openapi_spec(base):
    found = detect.detect(f"{base}/rest/")
    assert (found.kind, found.value) == ("rest", f"{base}/rest")


def test_spec_url_itself_is_rest_with_its_servers_base(base):
    found = detect.detect(f"{base}/spec.yaml")
    assert found.kind == "openapi_url" and found.spec == SPEC
    assert detect.spec_base_url(found.spec, found.value) == f"{base}/api"


def test_site_without_api_docs_is_crawled_and_says_needs_review(base):
    found = detect.detect(f"{base}/site/")
    assert found.kind == "webpage"
    assert "needs review" in found.reason


def test_url_that_is_none_of_these_is_an_error(base):
    with pytest.raises(detect.DetectError, match="Pass the source explicitly"):
        detect.detect(f"{base}/blob")


def test_unreachable_url_is_an_error():
    with pytest.raises(detect.DetectError, match="Couldn't reach"):
        detect.detect("https://example.invalid/x", fetch=lambda u: None)


def test_userinfo_never_appears_in_the_reason():
    page = detect.Response(200, "text/xml", WSDL.encode())
    found = detect.detect("https://bob:s3cret@example.invalid/svc", fetch=lambda u: page)
    assert "s3cret" not in found.reason


@pytest.mark.parametrize(
    "url",
    ["https://github.com/OWASP/legacy2mcp", "https://gitlab.com/a/b", "https://example.com/x/y.git", "git@github.com:a/b.git"],
)
def test_git_repo_urls_are_cloned(url):
    assert detect.detect(url, fetch=lambda u: pytest.fail("must not fetch")).kind == "github_url"


def test_github_profile_page_is_not_a_repo():
    page = detect.Response(200, "text/html", HTML.encode())
    assert detect.detect("https://github.com/OWASP", fetch=lambda u: page).kind == "webpage"


# --- connection strings -----------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kind", "dialect"),
    [
        ("postgresql://u:p@h/db", "db", "postgres"),
        ("postgresql+psycopg://u:p@h/db", "db", "postgres"),
        ("mysql://u:p@h/db", "db", "mysql"),
        ("snowflake://u:p@acct/db", "db", "snowflake"),
        ("mssql://u:p@h/db", "db", "mssql"),
        ("Driver={ODBC Driver 18 for SQL Server};Server=h;", "db", "mssql"),
        ("oracle://u:p@h/xe", "db", "oracle"),
        ("sqlite:///tmp/x.db", "db", "sqlite"),
        ("/var/data/app.sqlite", "db", "sqlite"),
        ("db2://u:p@h:50000/x", "db", "db2"),
        ("mongodb+srv://u:p@cluster/x", "mongodb", None),
    ],
)
def test_env_var_name_is_detected_by_scheme_and_secret_is_never_shown(value, kind, dialect):
    found = detect.detect("LEGACY_DSN", environ={"LEGACY_DSN": value})
    assert found.kind == kind
    if kind == "db":
        assert (found.value, found.db_dsn_env) == (dialect, "LEGACY_DSN")
    else:
        assert found.value == "LEGACY_DSN"
    assert ":p@" not in found.reason and "u:p" not in found.reason


def test_unrecognised_env_value_asks_for_the_dialect():
    with pytest.raises(detect.DetectError, match="--db-dialect"):
        detect.detect("LEGACY_DSN", environ={"LEGACY_DSN": "host=h dbname=x"})


@pytest.mark.parametrize(
    ("value", "adapter", "docs"),
    [
        ("ldaps://cn=admin:secret@directory.example.com:636", "ldap", "docs/adapters/ldap.md"),
        ("ldap://directory.example.com", "ldap", "docs/adapters/ldap.md"),
        ("redis://user:secret@cache:6379/0", "redis", "docs/adapters/redis.md"),
        ("rediss://cache:6380", "redis", "docs/adapters/redis.md"),
        ("amqp://guest:secret@broker/vhost", "queue", "docs/adapters/queue.md"),
        ("amqps://broker", "queue", "docs/adapters/queue.md"),
        ("sftp://partner:secret@files.example:22", "file_drop", "docs/adapters/file_drop.md"),
        ("ftp://files.example", "file_drop", "docs/adapters/file_drop.md"),
    ],
)
def test_env_var_holding_a_non_database_url_names_the_adapter(value, adapter, docs):
    with pytest.raises(detect.DetectError) as err:
        detect.detect("SERVICE_URL", environ={"SERVICE_URL": value})
    message = str(err.value)
    assert f"type: {adapter}" in message
    assert "url_env: SERVICE_URL" in message
    assert "under its `config:` block" in message
    assert docs in message
    assert "--db-dialect" not in message
    assert "secret" not in message and "@" not in message


def test_the_config_shape_the_message_describes_keeps_url_env():
    from legacy2mcp.config import Legacy2McpConfig

    cfg = Legacy2McpConfig.model_validate(
        {"adapters": [{"id": "dir", "type": "ldap", "config": {"url_env": "SERVICE_URL"}}]}
    )
    assert cfg.adapters[0].config["url_env"] == "SERVICE_URL"


def test_every_secret_scheme_is_either_a_database_or_a_named_adapter():
    database = {s for s, _ in detect._DSN_SCHEMES}
    assert detect._SECRET_SCHEMES == database | set(detect._ADAPTER_SCHEMES)
    assert not database & set(detect._ADAPTER_SCHEMES)


@pytest.mark.parametrize("raw", ["postgres://u:pw@h/db", "mongodb://u:pw@h", "amqp://guest:guest@h"])
def test_raw_connection_string_on_the_command_line_is_refused(raw):
    with pytest.raises(detect.DetectError, match="environment variable"):
        detect.detect(raw, environ={})


def test_unknown_bare_name_says_to_export_it():
    with pytest.raises(detect.DetectError, match="export it"):
        detect.detect("NOT_SET_ANYWHERE", environ={})


# --- files and folders ------------------------------------------------------


def test_folder_is_scanned_as_source():
    assert detect.detect(str(ROOT / "tests/fixtures/analyze")).kind == "local_path"


def test_wsdl_file():
    found = detect.detect(str(ROOT / "examples/soap/orders.wsdl"))
    assert found.kind == "wsdl" and Path(found.value).is_absolute()


def test_saved_html_page():
    assert detect.detect(str(ROOT / "tests/fixtures/webpage/saved_page.html")).kind == "html_file"


@pytest.mark.parametrize(
    ("name", "body", "kind"),
    [
        ("api.yaml", "openapi: 3.0.0\ninfo: {title: t, version: '1'}\npaths: {}\n", "openapi_file"),
        ("swagger.json", json.dumps({"swagger": "2.0", "paths": {}}), "openapi_file"),
        ("coll.json", json.dumps({"info": {"_postman_id": "x", "name": "c"}, "item": []}), "postman"),
        ("traffic.json", json.dumps({"log": {"entries": []}}), "har"),
        ("capture.har", "{}", "har"),
        ("contract.yaml", "source_label: x\ngenerated_at: now\noperations: []\n", "from_contract"),
        ("svc.xml", WSDL, "wsdl"),
    ],
)
def test_files_are_recognised_by_content(tmp_path, name, body, kind):
    f = tmp_path / name
    f.write_text(body, encoding="utf-8")
    assert detect.detect(str(f)).kind == kind


def test_unknown_file_is_an_error(tmp_path):
    f = tmp_path / "notes.xyz"
    f.write_text("hello", encoding="utf-8")
    with pytest.raises(detect.DetectError, match="not one this recognises"):
        detect.detect(str(f))


# --- through the CLI --------------------------------------------------------


def _init(tmp_path, *argv):
    out = tmp_path / "config.yaml"
    main(["init", *argv, "--out", str(out), "--no-html-report", "--no-chat"])
    return out.read_text(encoding="utf-8")


def test_cli_init_detects_a_soap_endpoint(base, tmp_path, capsys):
    text = _init(tmp_path, f"{base}/soap/Orders.asmx")
    assert "type: soap" in text and "Orders.asmx?wsdl" in text
    assert "Detected: SOAP service" in capsys.readouterr().err


def test_cli_init_detects_a_rest_api(base, tmp_path):
    text = _init(tmp_path, f"{base}/rest/")
    assert "type: rest" in text and "/orders/{id}" in text


def test_cli_init_from_spec_url_uses_the_spec_servers_base(base, tmp_path):
    text = _init(tmp_path, f"{base}/spec.yaml")
    assert "type: rest" in text and f"{base}/api" in text


def test_cli_init_detects_a_postman_collection(tmp_path):
    coll = tmp_path / "c.json"
    coll.write_text(json.dumps({
        "info": {"_postman_id": "x", "name": "c"},
        "item": [{"name": "Get order", "request": {"method": "GET", "url": {"raw": "https://api.example.com/orders/1",
                                                                          "host": ["api", "example", "com"],
                                                                          "path": ["orders", "1"]}}}],
    }), encoding="utf-8")
    assert "type: rest" in _init(tmp_path, str(coll))


def test_cli_init_db_env_var_records_only_the_name(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LEGACY_DSN", "postgresql://u:topsecret@127.0.0.1:1/x")
    with pytest.raises(SystemExit):
        _init(tmp_path, "LEGACY_DSN")  # nothing listens on :1; detection still has to happen first
    err = capsys.readouterr().err
    assert "Detected: postgres database" in err
    assert "topsecret" not in err


def test_cli_target_and_flag_together_is_an_error(tmp_path, capsys):
    with pytest.raises(SystemExit):
        _init(tmp_path, "https://example.invalid/x", "--rest-url", "https://example.invalid/x")
    assert "not both" in capsys.readouterr().err


def test_cli_undetectable_target_exits_with_the_reason(tmp_path, capsys):
    with pytest.raises(SystemExit):
        _init(tmp_path, str(tmp_path / "missing-thing"))
    assert "Couldn't tell what" in capsys.readouterr().err

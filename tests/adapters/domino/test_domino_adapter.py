"""The domino adapter against a fake Domino REST API (tests/mock_domino_service.py)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import requests
from pydantic import ValidationError as ConfigValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.domino import adapter as domino_module
from legacy2mcp.adapters.domino.adapter import DominoAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    DominoAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.security.validation import ValidationError, validate_arguments
from legacy2mcp.server import Legacy2McpApp
from tests.live_server import serve_app
from tests.mock_domino_service import (
    ADMIN,
    ALIAS_UNID,
    CUSTOMER_UNID,
    INVOICE_UNID,
    OTHER,
    PROTECTED_UNID,
    READER,
    create_app,
)

# Test-only values. The quote and the "&" are escaped in JSON and in a URL.
PASSWORD = 'synthetic-"reader&pass'
PASSWORDS = {
    "MCP Reader/Example": PASSWORD,
    "Other User/Example": "synthetic-other",
    "Domino Admin/Example": "synthetic-admin",
}
UNKNOWN_UNID = "F" * 32


@pytest.fixture
def domino(monkeypatch):
    """Starts a fake server and returns it with its base URL: `domino(token_seconds=2)`."""
    monkeypatch.setenv("DOMINO_PASSWORD", PASSWORD)
    servers = []

    def start(**options) -> SimpleNamespace:
        app = create_app(PASSWORDS, **options)
        server = serve_app(app, 0)
        port = server.__enter__()
        servers.append(server)
        return SimpleNamespace(
            url=f"http://127.0.0.1:{port}/api/v1",
            requests=app.config["REQUESTS"],
            tokens=app.config["TOKENS"],
            fail=app.config["FAIL"],
        )

    yield start
    for server in servers:
        server.__exit__(None, None, None)


def _config(url: str, **overrides) -> dict:
    return {
        "base_url": url,
        "auth": {"type": "login", "username": "MCP Reader/Example", "password_env": "DOMINO_PASSWORD"},
        "expected_user": READER,
        "allow_insecure_credentials": True,
        "timeout_seconds": 10,
        "scopes": [
            {
                "name": "demo",
                "views": [
                    {"name": "Customers", "max_count": 2},
                    {"name": "($All)", "tool_name": "everything"},
                ],
                "forms": [{"name": "Customer"}, {"name": "Invoice", "tool_name": "Bill"}],
            }
        ],
        **overrides,
    }


def _adapter(url: str, **overrides) -> DominoAdapter:
    return DominoAdapter("crm", DominoAdapterSettings.model_validate(_config(url, **overrides)))


def _started(url: str, **overrides) -> DominoAdapter:
    adapter = _adapter(url, **overrides)
    adapter.discover_tools()
    return adapter


def _token_for(server: SimpleNamespace, username: str) -> str:
    login = {"username": username, "password": PASSWORDS[username]}
    return requests.post(f"{server.url}/auth", json=login, timeout=10).json()["bearer"]


def _logins(server: SimpleNamespace) -> int:
    return sum(r["path"].endswith("/auth") for r in server.requests)


# --- config -------------------------------------------------------------------


@pytest.mark.parametrize(
    "change, message",
    [
        ({"allow_insecure_credentials": False}, "must be https://"),
        ({"base_url": "https://user:pw@domino.example.com/api/v1"}, "must not contain a user name"),
        ({"base_url": "https://domino.example.com/api/v1?x=1"}, "query string"),
        ({"base_url": "ftp://domino.example.com"}, "must be an https:// URL"),
        ({"expected_user": ""}, "expected_user"),
        ({"scopes": []}, "scopes"),
        ({"scopes": [{"name": "demo"}]}, "lists no views and no forms"),
        ({"scopes": [{"name": "de mo", "views": [{"name": "A"}]}]}, "pattern"),
        ({"scopes": [{"name": "demo", "views": [{"name": "($All)"}]}]}, "needs a tool_name"),
        ({"scopes": [{"name": "demo", "views": [{"name": "A", "tool_name": "a b"}]}]}, "pattern"),
        ({"scopes": [{"name": "demo", "views": [{"name": "A", "max_count": 1001}]}]}, "1000"),
        ({"scopes": [{"name": "demo", "views": [{"name": "A"}, {"name": "B", "tool_name": "a"}]}]}, "demo_list_a"),
        # Different scopes, same tool name.
        (
            {"scopes": [{"name": "a", "views": [{"name": "get_x"}]}, {"name": "a_list", "forms": [{"name": "x"}]}]},
            "a_list_get_x",
        ),
        ({"auth": {"type": "login", "username": "x", "password": "in-the-yaml"}}, "password"),
        ({"run_agent": "Nightly"}, "Extra inputs"),
    ],
)
def test_bad_config_is_refused(change, message):
    with pytest.raises(ConfigValidationError, match=message):
        DominoAdapterSettings.model_validate(_config("http://127.0.0.1:1/api/v1", **change))


def test_expected_user_is_required_for_a_bearer_token_too():
    config = _config("https://domino.example.com/api/v1", auth={"type": "bearer", "token_env": "T"})
    del config["expected_user"]
    with pytest.raises(ConfigValidationError, match="expected_user"):
        DominoAdapterSettings.model_validate(config)


# --- tools --------------------------------------------------------------------


def test_tools_and_schemas(domino):
    tools = {t.name: t for t in _adapter(domino().url).discover_tools()}
    assert set(tools) == {
        "crm_demo_list_customers",
        "crm_demo_list_everything",
        "crm_demo_get_customer",
        "crm_demo_get_bill",
    }
    for tool in tools.values():
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["adapter_type"] == "domino"
        assert tool.metadata["side_effect"] == "read"
        assert tool.metadata["write"] is False
        assert tool.metadata["audit_log_arguments"] == ["unid", "start", "count"]

    listing = tools["crm_demo_list_customers"].input_schema
    assert set(listing["properties"]) == {"start", "count", "key"}
    for good in ({}, {"start": 0, "count": 1}, {"count": 2, "key": "Ada Example"}):
        validate_arguments(good, listing, "t")
    for bad in ({"start": -1}, {"count": 0}, {"count": 3}, {"key": "x" * 257}, {"ftSearchQuery": "x"}):
        with pytest.raises(ValidationError):
            validate_arguments(bad, listing, "t")
    # Not set in config, so the default of 50.
    assert tools["crm_demo_list_everything"].input_schema["properties"]["count"]["maximum"] == 50

    reading = tools["crm_demo_get_customer"].input_schema
    validate_arguments({"unid": CUSTOMER_UNID}, reading, "t")
    validate_arguments({"unid": CUSTOMER_UNID.lower()}, reading, "t")
    for bad in ({}, {"unid": "1234"}, {"unid": "G" * 32}, {"unid": CUSTOMER_UNID, "mode": "admin"}):
        with pytest.raises(ValidationError):
            validate_arguments(bad, reading, "t")


def test_get_tools_describe_the_fields_the_mode_makes_readable(domino):
    tools = {t.name: t for t in _adapter(domino().url).discover_tools()}
    customer = tools["crm_demo_get_customer"]
    assert "Form, Name, Color, Hobbies" in customer.description
    assert "Secret" not in customer.description
    assert customer.output_schema["properties"] == {
        "Form": {"type": "string"},
        "Name": {"type": "string"},
        "Color": {"type": "string"},
        "Hobbies": {"type": "array", "items": {"type": "string"}},
    }
    # No readAccessFields: falls back to `fields`, without the write-only one.
    assert set(tools["crm_demo_get_bill"].output_schema["properties"]) == {"Form", "Number"}


def test_allowing_writes_adds_no_tool_and_says_so(domino, caplog):
    url = domino().url
    by_default = [t.name for t in _adapter(url).discover_tools()]
    assert "no write tools" not in caplog.text
    assert [t.name for t in _adapter(url, allow_write_operations=True).discover_tools()] == by_default
    assert "no write tools" in caplog.text


# --- startup checks -----------------------------------------------------------


@pytest.mark.parametrize(
    "scope, message",
    [
        ({"name": "demo", "views": [{"name": "Orders"}]}, "no view 'Orders'"),
        ({"name": "demo", "forms": [{"name": "Order"}]}, "no form 'Order'"),
        ({"name": "demo", "forms": [{"name": "Customer", "mode": "approver"}]}, "no mode 'approver'"),
        ({"name": "nope", "views": [{"name": "Customers"}]}, "HTTP 404 listing the views of scope 'nope'"),
    ],
)
def test_a_missing_view_form_mode_or_scope_fails_at_startup(domino, scope, message):
    with pytest.raises(AdapterError, match=message):
        _adapter(domino().url, scopes=[scope]).discover_tools()


@pytest.mark.parametrize("key", ["aliases", "alias"])
def test_a_view_is_found_by_its_alias(domino, key):
    server = domino()
    answer = json.dumps([{"title": "Customers", "isFolder": False, key: ["CustomersByName"]}])
    server.fail["/api/v1/lists"] = (200, answer, {"Content-Type": "application/json"})
    scopes = [{"name": "demo", "views": [{"name": "CustomersByName"}]}]
    assert [t.name for t in _adapter(server.url, scopes=scopes).discover_tools()] == ["crm_demo_list_customersbyname"]


@pytest.mark.parametrize("username, owner", [("Domino Admin/Example", ADMIN), ("Other User/Example", OTHER)])
def test_a_token_of_someone_else_stops_startup(domino, monkeypatch, username, owner):
    server = domino()
    monkeypatch.setenv("DOMINO_TOKEN", _token_for(server, username))
    server.requests.clear()
    with pytest.raises(AdapterError) as error:
        _adapter(server.url, auth={"type": "bearer", "token_env": "DOMINO_TOKEN"}).discover_tools()
    assert owner in str(error.value) and READER in str(error.value)
    assert [r["path"] for r in server.requests] == ["/api/v1/userinfo"]


def test_a_login_as_someone_else_stops_startup(domino, monkeypatch):
    monkeypatch.setenv("DOMINO_PASSWORD", PASSWORDS["Domino Admin/Example"])
    auth = {"type": "login", "username": "Domino Admin/Example", "password_env": "DOMINO_PASSWORD"}
    with pytest.raises(AdapterError, match="belongs to someone else"):
        _adapter(domino().url, auth=auth).discover_tools()


def test_expected_user_ignores_case(domino):
    assert _adapter(domino().url, expected_user=READER.upper()).discover_tools()


async def test_a_bearer_token_of_the_expected_user_works(domino, monkeypatch):
    server = domino()
    monkeypatch.setenv("DOMINO_TOKEN", _token_for(server, "MCP Reader/Example"))
    adapter = _started(server.url, auth={"type": "bearer", "token_env": "DOMINO_TOKEN"})
    assert (await adapter.invoke("crm_demo_get_customer", {"unid": CUSTOMER_UNID}))["Name"] == "Ada Example"


@pytest.mark.parametrize(
    "auth", [_config("")["auth"], {"type": "bearer", "token_env": "DOMINO_TOKEN"}], ids=["login", "bearer"]
)
def test_a_missing_secret_is_a_clean_error_naming_the_variable(domino, monkeypatch, auth):
    monkeypatch.delenv("DOMINO_PASSWORD")
    with pytest.raises(AdapterError, match="DOMINO_(PASSWORD|TOKEN)' is not set"):
        _adapter(domino().url, auth=auth).discover_tools()


# --- calls --------------------------------------------------------------------


async def test_listing_a_view(domino):
    server = domino()
    adapter = _started(server.url)
    entries = await adapter.invoke("crm_demo_list_customers", {})
    assert [e["@unid"] for e in entries] == [CUSTOMER_UNID, ALIAS_UNID]
    assert await adapter.invoke("crm_demo_list_customers", {"start": 1, "count": 1}) == entries[1:]
    assert await adapter.invoke("crm_demo_list_customers", {"key": "Ada Example"}) == entries[:1]

    first, _, keyed = (parse_qs(r["query"]) for r in server.requests[-3:])
    pinned = {"dataSource": ["demo"], "documents": ["false"], "markRead": ["false"], "start": ["0"]}
    # max_count is sent even when the model gives no count: DRAPI's default is 1000.
    assert first == {**pinned, "count": ["2"]}
    assert keyed == {**pinned, "count": ["2"], "key": ["Ada Example"], "keyAllowPartial": ["false"]}


async def test_a_view_name_is_one_encoded_path_segment(domino):
    server = domino()
    await _started(server.url).invoke("crm_demo_list_everything", {})
    assert server.requests[-1]["raw_path"] == "/api/v1/lists/%28%24All%29"


async def test_reading_a_document(domino):
    server = domino()
    adapter = _started(server.url)
    document = await adapter.invoke("crm_demo_get_customer", {"unid": CUSTOMER_UNID})
    assert document["Form"] == "Customer" and document["Color"] == "Red"
    assert parse_qs(server.requests[-1]["query"]) == {
        "dataSource": ["demo"],
        "mode": ["default"],
        "markRead": ["false"],
        "computeWithForm": ["false"],
    }
    # A document saved under the form's alias is still that form.
    assert (await adapter.invoke("crm_demo_get_customer", {"unid": ALIAS_UNID}))["Form"] == "Cust"


async def test_another_forms_document_is_refused(domino):
    adapter = _started(domino().url)
    with pytest.raises(AdapterError) as error:
        await adapter.invoke("crm_demo_get_customer", {"unid": INVOICE_UNID})
    assert str(error.value) == "The document is not a Customer."
    assert (await adapter.invoke("crm_demo_get_bill", {"unid": INVOICE_UNID}))["Number"] == 7


async def test_a_protected_document_looks_like_one_that_does_not_exist(domino):
    server = domino()
    adapter = _started(server.url)
    errors = []
    for unid in (PROTECTED_UNID, UNKNOWN_UNID):
        with pytest.raises(AdapterError) as error:
            await adapter.invoke("crm_demo_get_customer", {"unid": unid})
        errors.append(error.value)
    assert str(errors[0]) == str(errors[1]) == "Customer document not found."
    # The operator can still tell them apart.
    assert ["HTTP 403" in errors[0].audit_message, "HTTP 404" in errors[1].audit_message] == [True, True]
    # Nothing fell back to another identity. "" is the login itself, which has no token yet.
    assert {r["user"] for r in server.requests} == {"", READER}
    assert all(r["path"].endswith("/auth") for r in server.requests if not r["user"])


async def test_unknown_tool(domino):
    with pytest.raises(AdapterError, match="Unknown tool"):
        await _started(domino().url).invoke("crm_demo_delete_customer", {})


# --- login renewal ------------------------------------------------------------


async def test_an_expired_login_is_renewed(domino):
    server = domino(token_seconds=1)
    adapter = _started(server.url)
    time.sleep(1.1)
    server.requests.clear()
    assert await adapter.invoke("crm_demo_get_customer", {"unid": CUSTOMER_UNID})
    # Renewed beforehand, not after a refused call.
    assert [r["path"].rsplit("/", 1)[1] for r in server.requests] == ["auth", CUSTOMER_UNID]


@pytest.mark.parametrize("leeway, margin", [(5, 60), (300, 300)])
async def test_a_login_is_reused_until_its_margin(domino, monkeypatch, leeway, margin):
    server = domino(token_seconds=3600, leeway=leeway)
    now = 1000.0
    monkeypatch.setattr(domino_module, "time", SimpleNamespace(monotonic=lambda: now))
    adapter = _started(server.url)
    now += 3600 - margin - 1
    await adapter.invoke("crm_demo_list_customers", {})
    assert _logins(server) == 1
    now += 1
    await adapter.invoke("crm_demo_list_customers", {})
    assert _logins(server) == 2


async def test_a_revoked_login_is_renewed_once(domino):
    server = domino()
    adapter = _started(server.url)
    server.tokens.clear()
    assert await adapter.invoke("crm_demo_list_customers", {})
    assert _logins(server) == 2

    # Still 401 with a new token: one more login, then a clean error.
    server.fail["/api/v1/lists/Customers"] = (401, "", {})
    with pytest.raises(AdapterError, match="HTTP 401"):
        await adapter.invoke("crm_demo_list_customers", {})
    assert _logins(server) == 3


async def test_a_rejected_login_is_a_clean_error(domino, monkeypatch):
    server = domino()
    adapter = _started(server.url)
    monkeypatch.setenv("DOMINO_PASSWORD", "synthetic-wrong")
    server.tokens.clear()
    with pytest.raises(AdapterError, match="HTTP 401 signing in as 'MCP Reader/Example'.*account locked") as error:
        await adapter.invoke("crm_demo_list_customers", {})
    assert "synthetic-wrong" not in str(error.value)


async def test_a_rejected_bearer_token_is_not_renewed(domino, monkeypatch):
    server = domino()
    monkeypatch.setenv("DOMINO_TOKEN", _token_for(server, "MCP Reader/Example"))
    adapter = _started(server.url, auth={"type": "bearer", "token_env": "DOMINO_TOKEN"})
    server.tokens.clear()
    server.requests.clear()
    with pytest.raises(AdapterError, match="rejected the token in DOMINO_TOKEN: it expired or is not valid"):
        await adapter.invoke("crm_demo_list_customers", {})
    assert len(server.requests) == 1


# --- failures -----------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 406, 500])
@pytest.mark.parametrize(
    "tool, arguments, path",
    [
        ("crm_demo_list_customers", {}, "/api/v1/lists/Customers"),
        ("crm_demo_get_customer", {"unid": CUSTOMER_UNID}, f"/api/v1/document/{CUSTOMER_UNID}"),
    ],
)
async def test_http_errors_are_adapter_errors(domino, status, tool, arguments, path):
    server = domino()
    adapter = _started(server.url)
    server.fail[path] = (status, '{"message": "synthetic failure"}', {"Content-Type": "application/json"})
    with pytest.raises(AdapterError) as error:
        await adapter.invoke(tool, arguments)
    if "get" in tool and status in (403, 404):
        assert str(error.value) == "Customer document not found."
    else:
        assert f"HTTP {status} calling '{tool}'" in str(error.value)
        assert "synthetic failure" not in error.value.audit_message


async def test_a_redirect_is_refused(domino):
    server, elsewhere = domino(), domino()
    adapter = _started(server.url)
    location = f"{elsewhere.url}/lists/Customers"
    server.fail["/api/v1/lists/Customers"] = (302, "", {"Location": location})
    with pytest.raises(AdapterError, match="redirect"):
        await adapter.invoke("crm_demo_list_customers", {})
    assert elsewhere.requests == []


@pytest.mark.parametrize("body", ["<html>login</html>", '{"not": "a list"}'])
async def test_an_answer_of_the_wrong_shape_is_an_adapter_error(domino, body):
    server = domino()
    adapter = _started(server.url)
    server.fail["/api/v1/lists/Customers"] = (200, body, {})
    with pytest.raises(AdapterError, match="Unexpected answer"):
        await adapter.invoke("crm_demo_list_customers", {})


async def test_an_unreachable_server_is_an_adapter_error_without_the_key(domino, monkeypatch):
    adapter = _started(domino().url)
    adapter.settings.base_url = "http://127.0.0.1:1/api/v1"
    with pytest.raises(AdapterError, match="ConnectionError") as error:
        await adapter.invoke("crm_demo_list_customers", {"key": "Ada Example"})
    assert "Ada" not in str(error.value)


# --- safety -------------------------------------------------------------------


async def test_nothing_that_writes_is_ever_sent(domino):
    server = domino()
    adapter = _adapter(server.url, allow_write_operations=True)
    for tool in adapter.discover_tools():
        arguments = {"unid": CUSTOMER_UNID} if "_get_" in tool.name else {"key": "Ada Example"}
        try:
            await adapter.invoke(tool.name, arguments)
        except AdapterError:
            assert tool.name == "crm_demo_get_bill"  # the Customer document is not an Invoice
    assert len(server.requests) > 8
    for request in server.requests:
        assert request["method"] == "GET" or (request["method"], request["path"]) == ("POST", "/api/v1/auth")
        assert not any(part in request["path"] for part in ("/run/", "/query", "/bulk", "/admin", "/setup"))
        query = parse_qs(request["query"])
        assert "runAsServer" not in query
        for name in ("markRead", "markUnread", "computeWithForm"):
            assert query.get(name, ["false"]) == ["false"]


async def test_a_netrc_entry_does_not_replace_the_token(domino, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login someone password synthetic-netrc\n")
    monkeypatch.setenv("NETRC", str(netrc))
    server = domino()
    await _started(server.url).invoke("crm_demo_list_customers", {})
    assert {r["user"] for r in server.requests} == {"", READER}


async def test_secrets_never_reach_an_error(domino):
    server = domino()
    adapter = _started(server.url)
    [token] = server.tokens
    echo = json.dumps({"message": f"{token} {PASSWORD}"})
    server.fail["/api/v1/lists/Customers"] = (500, echo, {"Content-Type": "application/json"})
    with pytest.raises(AdapterError) as error:
        await adapter.invoke("crm_demo_list_customers", {})
    assert str(error.value).count("[redacted]") == 2
    for secret in (token, PASSWORD, json.dumps(PASSWORD)[1:-1]):
        assert secret not in str(error.value)


# --- through the server -------------------------------------------------------


async def test_calls_through_the_server_are_audit_logged_without_secrets(domino, tmp_path, caplog):
    caplog.set_level("DEBUG")
    server = domino()
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="test"),
            adapters=[AdapterConfig(id="crm", type="domino", config=_config(server.url))],
            security=SecurityConfig(audit=AuditConfig(path=str(tmp_path / "audit.log"))),
        )
    )
    try:
        [content] = await app._dispatch("crm_demo_list_customers", {"start": 0, "count": 1, "key": "Ada Example"})
        assert json.loads(content.text)[0]["@unid"] == CUSTOMER_UNID
        await app._dispatch("crm_demo_get_customer", {"unid": CUSTOMER_UNID})
        [token] = server.tokens
        for path, arguments in (("lists/Customers", {"key": "Ada Example"}), (f"document/{CUSTOMER_UNID}", None)):
            server.fail[f"/api/v1/{path}"] = (500, f"{token} {PASSWORD} Ada Example", {})
            tool = "crm_demo_list_customers" if arguments else "crm_demo_get_customer"
            with pytest.raises(ValueError, match=r"HTTP 500.*\[redacted\] \[redacted\]"):
                await app._dispatch(tool, arguments or {"unid": CUSTOMER_UNID})
    finally:
        app.close()

    log = app.audit.path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.splitlines()]
    started = [e for e in events if e["event"] == "tool_call_start"]
    assert [e["event"] for e in events].count("tool_call_success") == 2
    assert [e["event"] for e in events].count("tool_call_error") == 2
    assert started[0]["arguments"] == {"start": 0, "count": 1, "key": "[redacted]"}
    assert started[1]["arguments"] == {"unid": CUSTOMER_UNID}
    assert "Ada Example" not in log
    for secret in (token, PASSWORD):
        assert secret not in log
        assert secret not in caplog.text

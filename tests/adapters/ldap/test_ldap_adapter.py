"""
LDAP adapter tests. No directory server needed: the adapter runs against
ldap3's own mock server (MOCK_SYNC), injected in place of a real connection.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

ldap3 = pytest.importorskip("ldap3")

from legacy2mcp.adapters.base import AdapterError  # noqa: E402
from legacy2mcp.adapters.ldap import adapter as ldap_adapter  # noqa: E402
from legacy2mcp.adapters.ldap.adapter import (  # noqa: E402
    LdapAdapter,
    build_connection,
    escape_filter_value,
)
from legacy2mcp.config import (  # noqa: E402
    AdapterConfig,
    AuditConfig,
    LdapAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter  # noqa: E402

BASE = "dc=corp,dc=example"
READER = f"cn=reader,{BASE}"
ADMINS = f"cn=Admins,ou=groups,{BASE}"
STAFF = f"cn=Staff,ou=groups,{BASE}"


def _user(uid: str, **extra) -> tuple[str, dict]:
    attributes = {
        "objectClass": ["top", "person", "user"],
        "sAMAccountName": uid,
        "mail": f"{uid}@corp.example",
        "displayName": uid.title(),
        "telephoneNumber": "555-0100",
        "userPassword": f"{uid}-secret",
        "unicodePwd": f"{uid}-hash",
    }
    attributes.update(extra)
    return f"cn={uid},ou=people,{BASE}", attributes


USERS = [
    _user("alice", memberOf=[ADMINS, STAFF], sn="Liddell"),
    _user("bob", memberOf=[STAFF], sn="Smith"),
    _user("carol", memberOf=[STAFF], sn="Smith"),
    _user("dave", memberOf=[STAFF], sn="Jones"),
    _user("erin", memberOf=[STAFF], sn="Jones"),
    _user("fr*nk", memberOf=[STAFF], sn="Star"),
]
GROUPS = [
    (ADMINS, {"objectClass": ["top", "group"], "cn": "Admins", "description": "Domain admins",
              "member": [USERS[0][0]]}),
    (STAFF, {"objectClass": ["top", "group"], "cn": "Staff", "description": "Everyone",
             "member": [dn for dn, _ in USERS]}),
    (f"cn=Empty,ou=groups,{BASE}", {"objectClass": ["top", "group"], "cn": "Empty"}),
]


def _mock_connection():
    server = ldap3.Server("mock_directory", get_info=ldap3.NONE)
    connection = ldap3.Connection(
        server, user=READER, password="reader-pw", client_strategy=ldap3.MOCK_SYNC
    )
    connection.strategy.add_entry(READER, {"objectClass": ["person"], "userPassword": "reader-pw"})
    for dn, attributes in USERS + GROUPS:
        connection.strategy.add_entry(dn, attributes)
    assert connection.bind()
    return connection


def _config(**overrides) -> dict:
    config = {
        "url_env": "CORP_LDAP_URL",
        "bind_dn_env": "CORP_LDAP_BIND_DN",
        "bind_password_env": "CORP_LDAP_PASSWORD",
        "base_dn": BASE,
        "operations": ["find_user", "find_group", "user_groups", "group_members"],
        "user_object_class": "user",
        "group_object_class": "group",
        "search_attributes": ["sAMAccountName", "mail", "sn", "cn"],
        "return_attributes": ["sAMAccountName", "mail", "displayName", "description", "cn"],
    }
    config.update(overrides)
    return config


def _adapter(connection=None, **overrides) -> LdapAdapter:
    adapter = LdapAdapter(
        "corp",
        LdapAdapterSettings.model_validate(_config(**overrides)),
        connection=connection or _mock_connection(),
    )
    adapter.discover_tools()
    return adapter


def _app(tmp_path, monkeypatch, connection, **overrides) -> Legacy2McpApp:
    monkeypatch.setattr(ldap_adapter, "build_connection", lambda settings: connection)
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="corp"),
            adapters=[AdapterConfig(id="corp", type="ldap", config=_config(**overrides))],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- tools/list ---------------------------------------------------------------


def test_only_allowlisted_operations_become_tools():
    names = [t.name for t in _adapter(operations=["find_user", "user_groups"]).discover_tools()]
    assert names == ["corp_find_user", "corp_user_groups"]


def test_schema_is_strict_and_takes_only_search_attributes():
    tools = {t.name: t for t in _adapter().discover_tools()}
    schema = tools["corp_find_user"].input_schema
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"sAMAccountName", "mail", "sn", "cn", "limit"}
    assert schema["properties"]["mail"]["type"] == "string"
    assert schema["properties"]["limit"] == {"type": "integer", "minimum": 1, "maximum": 50}
    assert "anyOf" not in schema
    members = tools["corp_group_members"].input_schema["properties"]["limit"]
    assert members["maximum"] == 200
    assert all(t.metadata["side_effect"] == "read" for t in tools.values())


def test_no_write_tools_by_default_or_even_with_writes_on():
    for allow in (False, True):
        names = {t.name for t in _adapter(allow_write_operations=allow).discover_tools()}
        assert names == {"corp_find_user", "corp_find_group", "corp_user_groups", "corp_group_members"}


def test_secret_attributes_are_dropped_from_both_lists(caplog):
    adapter = _adapter(
        search_attributes=["mail", "userPassword"],
        return_attributes=["mail", "unicodePwd", "UserPassword"],
    )
    [tool] = [t for t in adapter.discover_tools() if t.name == "corp_find_user"]
    assert set(tool.input_schema["properties"]) == {"mail", "limit"}
    assert set(tool.output_schema["properties"]["entries"]["items"]["properties"]) == {"dn", "mail"}
    assert "ignoring secret attribute" in caplog.text


# --- config validation --------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"search_attributes": ["mail)(cn=*"]},
        {"return_attributes": ["mail", "MAIL"]},
        {"search_attributes": ["limit"]},
        {"search_attributes": ["userPassword"]},
        {"search_attributes": []},
        {"operations": []},
        {"operations": ["reset_password"]},
        {"bind_password_env": None},
        {"user_object_class": "user)(x=1"},
        {"filter": "(objectClass=*)"},
    ],
)
def test_bad_config_is_rejected(overrides):
    with pytest.raises(ValidationError):
        LdapAdapterSettings.model_validate(_config(**overrides))


def test_writes_default_to_off_and_anonymous_bind_is_allowed():
    settings = LdapAdapterSettings.model_validate(
        _config(bind_dn_env=None, bind_password_env=None)
    )
    assert settings.allow_write_operations is False
    assert settings.resolve_bind() is None


# --- find_user / find_group ---------------------------------------------------


async def test_find_user_returns_only_allowlisted_attributes():
    result = await _adapter().invoke("corp_find_user", {"sAMAccountName": "alice"})
    assert result["count"] == 1
    [entry] = result["entries"]
    assert entry["dn"] == USERS[0][0]
    assert entry["mail"] == ["alice@corp.example"]
    assert entry["displayName"] == ["Alice"]
    assert "telephoneNumber" not in entry
    assert "userPassword" not in entry and "unicodePwd" not in entry
    json.dumps(result)


async def test_secret_attributes_never_come_back_even_if_listed():
    adapter = _adapter(return_attributes=["mail", "userPassword", "unicodePwd"])
    result = await adapter.invoke("corp_find_user", {"sAMAccountName": "bob"})
    [entry] = result["entries"]
    assert set(entry) == {"dn", "mail"}


async def test_several_attributes_are_combined_with_and():
    result = await _adapter().invoke("corp_find_user", {"sn": "Smith", "mail": "carol@corp.example"})
    assert [e["dn"] for e in result["entries"]] == [USERS[2][0]]


async def test_find_group():
    result = await _adapter().invoke("corp_find_group", {"cn": "Admins"})
    [entry] = result["entries"]
    assert entry["description"] == ["Domain admins"]
    assert "member" not in entry


async def test_limit_is_capped_and_truncation_is_reported():
    adapter = _adapter(max_results=2)
    result = await adapter.invoke("corp_find_user", {"sn": "Jones", "limit": 500})
    assert result["count"] == 2
    assert result["truncated"] is False
    result = await adapter.invoke("corp_find_user", {"sn": "Smith", "limit": 1})
    assert result["count"] == 1
    assert result["truncated"] is True


# --- filter injection ---------------------------------------------------------


def test_escape_filter_value():
    assert escape_filter_value("a*b(c)d\\e\x00") == "a\\2ab\\28c\\29d\\5ce\\00"
    assert escape_filter_value("José") == "José"


@pytest.mark.parametrize("value", ["*", "a*", ")(objectClass=*", "*)(|(sAMAccountName=*"])
async def test_wildcards_and_filter_text_match_only_literally(value):
    result = await _adapter().invoke("corp_find_user", {"sAMAccountName": value})
    assert result["count"] == 0


async def test_a_literal_asterisk_still_matches_itself():
    result = await _adapter().invoke("corp_find_user", {"sAMAccountName": "fr*nk"})
    assert [e["sAMAccountName"] for e in result["entries"]] == [["fr*nk"]]


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"limit": 3},
        {"telephoneNumber": "555-0100"},
        {"userPassword": "alice-secret"},
        {"mail": ["a", "b"]},
        {"mail": ""},
        {"mail": "x" * 300},
    ],
)
async def test_adapter_refuses_unlisted_or_malformed_arguments(arguments):
    with pytest.raises(AdapterError):
        await _adapter().invoke("corp_find_user", arguments)


async def test_filter_text_is_refused_through_the_server(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, _mock_connection())
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "corp_find_user", {"filter": "(objectClass=*)"})
    with pytest.raises(ValueError, match="not of type 'string'"):
        await _call(app, "corp_find_user", {"mail": {"$ne": None}})


# --- user_groups / group_members ----------------------------------------------


async def test_user_groups():
    result = await _adapter().invoke("corp_user_groups", {"sAMAccountName": "alice"})
    assert result["found"] is True
    assert result["user"] == USERS[0][0]
    assert sorted(g["cn"][0] for g in result["groups"]) == ["Admins", "Staff"]


async def test_user_groups_for_an_unknown_user_is_empty_not_an_error():
    result = await _adapter().invoke("corp_user_groups", {"sAMAccountName": "nobody"})
    assert result == {"found": False, "groups": [], "count": 0, "truncated": False}


async def test_user_groups_needs_exactly_one_user():
    with pytest.raises(AdapterError, match="More than one user"):
        await _adapter().invoke("corp_user_groups", {"sn": "Smith"})


async def test_group_members_are_read_in_pages_and_capped():
    adapter = _adapter(page_size=2)
    result = await adapter.invoke("corp_group_members", {"cn": "Staff", "limit": 4})
    assert result["found"] is True
    assert result["group"] == STAFF
    assert result["count"] == 4
    assert result["truncated"] is True

    result = await adapter.invoke("corp_group_members", {"cn": "Staff"})
    assert result["count"] == len(USERS)
    assert result["truncated"] is False
    assert {m["dn"] for m in result["members"]} == {dn for dn, _ in USERS}
    assert all("userPassword" not in m for m in result["members"])


async def test_group_members_of_an_empty_group():
    result = await _adapter().invoke("corp_group_members", {"cn": "Empty"})
    assert result["found"] is True
    assert result["members"] == []


# --- bounds and errors --------------------------------------------------------


class _RecordingConnection:
    """Answers every search with one entry and records the arguments."""

    closed = False

    def __init__(self, fail_with: Exception | None = None, result: dict | None = None):
        self.calls: list[dict] = []
        self.fail_with = fail_with
        self.result = result or {"result": 0, "description": "success"}
        self.response = [
            {"type": "searchResEntry", "dn": USERS[0][0], "attributes": {"mail": ["a@corp.example"]}}
        ]

    def search(self, **kwargs):
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append(kwargs)
        return self.result["result"] == 0

    def unbind(self):
        self.closed = True


async def test_every_search_has_a_size_and_time_limit():
    connection = _RecordingConnection()
    adapter = _adapter(connection=connection, timeout_seconds=2.5, max_results=7)
    await adapter.invoke("corp_find_user", {"mail": "a@corp.example"})
    [call] = connection.calls
    assert call["size_limit"] == 8
    assert call["time_limit"] == 3
    assert call["search_base"] == BASE
    assert call["search_filter"] == "(&(objectClass=user)(mail=a@corp.example))"
    assert call["attributes"] == ["sAMAccountName", "mail", "displayName", "description", "cn"]


async def test_a_library_failure_is_a_clean_adapter_error_without_secrets():
    connection = _RecordingConnection(fail_with=RuntimeError("ldap://admin:s3cret@dc1.corp.example"))
    with pytest.raises(AdapterError) as excinfo:
        await _adapter(connection=connection).invoke("corp_find_user", {"mail": "x"})
    assert "s3cret" not in str(excinfo.value)
    assert "RuntimeError" in str(excinfo.value)


async def test_a_failed_search_reports_the_result_code_name_only():
    connection = _RecordingConnection(
        result={"result": 32, "description": "noSuchObject", "message": f"no {BASE}"}
    )
    with pytest.raises(AdapterError, match="noSuchObject") as excinfo:
        await _adapter(connection=connection).invoke("corp_find_user", {"mail": "x"})
    assert BASE not in str(excinfo.value)


async def test_unknown_tool_is_an_adapter_error():
    with pytest.raises(AdapterError, match="Unknown tool"):
        await _adapter().invoke("corp_reset_password", {"mail": "x"})


# --- connecting -----------------------------------------------------------------


def _settings(**overrides) -> LdapAdapterSettings:
    return LdapAdapterSettings.model_validate(_config(**overrides))


def _env(monkeypatch, url):
    monkeypatch.setenv("CORP_LDAP_URL", url)
    monkeypatch.setenv("CORP_LDAP_BIND_DN", READER)
    monkeypatch.setenv("CORP_LDAP_PASSWORD", "reader-pw")


def test_password_bind_over_plain_ldap_is_refused(monkeypatch):
    _env(monkeypatch, "ldap://dc1.corp.example:389")
    with pytest.raises(AdapterError, match="unencrypted") as excinfo:
        build_connection(_settings())
    assert "reader-pw" not in str(excinfo.value)


def test_start_tls_is_only_for_plain_ldap_urls(monkeypatch):
    _env(monkeypatch, "ldaps://dc1.corp.example:636")
    with pytest.raises(AdapterError, match="start_tls"):
        build_connection(_settings(start_tls=True))


def test_other_url_schemes_are_refused(monkeypatch):
    _env(monkeypatch, "http://dc1.corp.example")
    with pytest.raises(AdapterError, match="ldap:// or ldaps://"):
        build_connection(_settings())


def test_missing_environment_variables_are_clean_adapter_errors(monkeypatch):
    monkeypatch.delenv("CORP_LDAP_URL", raising=False)
    with pytest.raises(AdapterError, match="CORP_LDAP_URL"):
        build_connection(_settings())
    monkeypatch.setenv("CORP_LDAP_URL", "ldaps://dc1.corp.example")
    monkeypatch.delenv("CORP_LDAP_BIND_DN", raising=False)
    with pytest.raises(AdapterError, match="CORP_LDAP_BIND_DN"):
        build_connection(_settings())
    monkeypatch.setenv("CORP_LDAP_BIND_DN", READER)
    monkeypatch.delenv("CORP_LDAP_PASSWORD", raising=False)
    with pytest.raises(AdapterError, match="CORP_LDAP_PASSWORD"):
        build_connection(_settings())


def test_tools_list_without_a_url(monkeypatch):
    monkeypatch.delenv("CORP_LDAP_URL", raising=False)
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="corp"),
            adapters=[AdapterConfig(id="corp", type="ldap", config=_config())],
            security=SecurityConfig(audit=AuditConfig(enabled=False)),
        )
    )
    assert "corp_find_user" in app._tools


# --- server wiring --------------------------------------------------------------


def test_build_adapter_makes_an_ldap_adapter():
    adapter = build_adapter(AdapterConfig(id="corp", type="ldap", config=_config()))
    assert isinstance(adapter, LdapAdapter)


async def test_end_to_end_call_is_audit_logged(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, _mock_connection())
    result = await _call(app, "corp_find_user", {"sAMAccountName": "alice"})
    assert result["count"] == 1
    with pytest.raises(ValueError):
        await _call(app, "corp_find_user", {"telephoneNumber": "555-0100"})

    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert [e.get("tool") for e in events].count("corp_find_user") >= 2

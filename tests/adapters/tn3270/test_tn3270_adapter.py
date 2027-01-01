"""The TN3270 adapter against an in-process host (fake_host.py): no mainframe, offline."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import importlib
import inspect
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import time

import jsonschema
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from tnz import tnz

import legacy2mcp.adapters.tn3270 as tn3270_package
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.tn3270 import adapter as tn3270_adapter
from legacy2mcp.adapters.tn3270 import session as tn3270_session
from legacy2mcp.adapters.tn3270.adapter import Tn3270Adapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    Tn3270AdapterSettings,
)
from legacy2mcp.server import Legacy2McpApp
from tests.adapters.tn3270.fake_host import ENTER, PF3, FakeHost, position

USER, PASSWORD = "ALICE01", "pw-77XQ"
TOOL = "bank_look"


def type_(row, col, **source):
    return {"type": {"row": row, "col": col, **source}}


LOGON_STEPS = [
    {"wait": "FAKEBANK LOGON"},
    type_(5, 24, env="BANK_USER"),
    type_(7, 25, env="BANK_PASSWORD"),
    {"press": "enter"},
    {"wait": "ACCOUNT INQUIRY"},
]
LOGOFF = [{"press": "pf3"}, {"wait": "READY"}, type_(2, 2, text="LOGOFF"), {"press": "enter"}]
FLOW = {
    "name": "look",
    "read_only": True,
    "params": [{"name": "account", "max_length": 8, "pattern": "[0-9]+"}],
    "steps": [*LOGON_STEPS, type_(4, 19, param="account"), {"press": "enter"}, {"wait": "BALANCE"}],
    "outputs": [
        {"name": "name", "row": 6, "col": 15, "length": 14},
        {"name": "balance", "row": 7, "col": 15, "length": 12},
    ],
    "logoff": LOGOFF,
}
RESULT = {"name": "JANE EXAMPLE", "balance": "1,234.56"}


@pytest.fixture(autouse=True)
def _credentials(monkeypatch):
    monkeypatch.setenv("BANK_USER", USER)
    monkeypatch.setenv("BANK_PASSWORD", PASSWORD)


def flow(**changes):
    return {**copy.deepcopy(FLOW), **changes}


def typing_flow(*steps, **changes):
    """A flow that only reaches the logon screen and then does `steps`."""
    steps = [{"wait": "FAKEBANK LOGON"}, *steps]
    return flow(**{"params": [], "steps": steps, "outputs": [], "logoff": [], **changes})


def options(port, *flows, **changes):
    return {
        "host": "127.0.0.1",
        "port": port,
        "tls": False,
        "allow_insecure_credentials": True,
        "settle_ms": 50,
        "timeout_seconds": 5,
        "flows": list(flows) or [flow()],
        **changes,
    }


def adapter(port, *flows, **changes):
    made = Tn3270Adapter("bank", Tn3270AdapterSettings(**options(port, *flows, **changes)))
    made.tools = {tool.name: tool for tool in made.discover_tools()}
    return made


def call(made, arguments=None, tool=TOOL):
    return asyncio.run(made.invoke(tool, {"account": "12"} if arguments is None else arguments))


def failure(made, arguments=None, tool=TOOL) -> str:
    with pytest.raises(AdapterError) as error:
        call(made, arguments, tool)
    message = str(error.value)
    for secret in (USER, PASSWORD, "TOPSECRET"):
        assert secret not in message
    # No chained exception: its text could quote the screen.
    assert error.value.__cause__ is None
    assert error.value.__context__ is None or error.value.__suppress_context__
    return message


def keys(host):
    return [key for key, _ in host.records]


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def settled(host):
    """Wait until the host has handled everything the client sent before hanging up."""
    end = time.monotonic() + 2
    while host.active and time.monotonic() < end:
        time.sleep(0.01)


# -- a whole flow ---------------------------------------------------------------


def test_a_flow_through_the_server_is_audited_and_leaks_no_secret(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    audit = tmp_path / "audit.jsonl"
    with FakeHost() as host:
        app = Legacy2McpApp(
            Legacy2McpConfig(
                server=ServerConfig(name="t"),
                adapters=[AdapterConfig(id="bank", type="tn3270", config=options(host.port))],
                security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit))),
            )
        )
        content = asyncio.run(app._dispatch(TOOL, {"account": "12"}))
        with pytest.raises(ValueError, match="schema validation"):
            asyncio.run(app._dispatch(TOOL, {"account": "12\n"}))
        with pytest.raises(ValueError, match="schema validation"):
            asyncio.run(app._dispatch(TOOL, {"account": "12", "more": "x"}))
        settled(host)

    assert json.loads(content[0].text) == RESULT
    assert keys(host) == [ENTER, ENTER, PF3, ENTER]
    assert host.records[0][1] == {position(5, 24): USER, position(7, 25): PASSWORD}
    # The field arrived holding 99999999: nothing of it is left.
    assert host.records[1][1] == {position(4, 19): "12"}
    assert host.records[3][1] == {position(2, 2): "LOGOFF"}

    log = audit.read_text(encoding="utf-8")
    events = [json.loads(line) for line in log.splitlines()]
    assert [e["event"] for e in events[:2]] == ["tool_call_start", "tool_call_success"]
    assert events[0]["arguments"] == {"account": "12"}
    for secret in (USER, PASSWORD, "TOPSECRET"):
        assert secret not in log and secret not in caplog.text and secret not in content[0].text


def test_the_schema_is_closed_and_the_pattern_covers_the_whole_value():
    made = adapter(1, flow(description="Look up an account."))
    tool = made.tools[TOOL]
    assert tool.description == "Look up an account."
    assert tool.metadata["side_effect"] == "read" and tool.metadata["write"] is False
    jsonschema.validate({"account": "123"}, tool.input_schema)
    for bad in ({}, {"account": ""}, {"account": "123456789"}, {"account": "1a"}, {"account": "1\n"}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, tool.input_schema)


def test_the_captured_tk4_menu_replays_and_reads_at_coordinates():
    menu = {
        "name": "look",
        "read_only": True,
        "steps": [{"wait": "TSO Applications"}],
        "outputs": [
            {"name": "system", "row": 2, "col": 12, "length": 8},
            {"name": "user", "row": 3, "col": 12, "length": 8},
        ],
    }
    with FakeHost("replay") as host:
        assert call(adapter(host.port, menu, settle_ms=200), {}) == {"system": "TK4-", "user": "USER01"}


def test_a_screen_painted_in_several_records_is_read_only_once_complete():
    with FakeHost("split") as host:
        assert call(adapter(host.port, settle_ms=300)) == RESULT


# -- typing and reading ---------------------------------------------------------


@pytest.mark.parametrize(
    "step, value, problem",
    [
        (type_(1, 30, text="X"), None, "the field is protected"),
        (type_(5, 23, text="X"), None, "the position is a field attribute"),
        (type_(5, 24, env="BANK_LONG"), "123456789", "doesn't fit in the field"),
        (type_(5, 30, env="BANK_LONG"), "XYZ", "doesn't fit in the field"),
        (type_(5, 24, env="BANK_LONG"), "\u20acuro", "code page lacks"),
        (type_(5, 24, env="BANK_LONG"), "a\tb", "isn't printable"),
    ],
)
def test_typing_that_cannot_work_is_refused(monkeypatch, step, value, problem):
    if value:
        monkeypatch.setenv("BANK_LONG", value)
    with FakeHost() as host:
        message = failure(adapter(host.port, typing_flow(step)), {})
    assert problem in message and "step 2 (type" in message
    assert not value or value not in message
    assert host.records == []


def test_a_param_outside_the_code_page_is_refused():
    look = flow(params=[{"name": "account", "max_length": 8}])
    with FakeHost() as host:
        message = failure(adapter(host.port, look), {"account": "\u20ac1"})
    assert "step 6 (type param 'account'): the value has a character the code page lacks" in message
    assert "\u20ac" not in message


def test_a_screen_without_fields_is_typed_within_the_row(monkeypatch):
    monkeypatch.setenv("BANK_LONG", "1234567890")
    look = typing_flow(type_(2, 75, env="BANK_LONG"))
    look["steps"][0] = {"wait": "PLAIN SCREEN"}
    with FakeHost("unformatted") as host:
        assert "doesn't fit" in failure(adapter(host.port, look), {})


def test_an_output_over_a_hidden_field_is_refused(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    look = flow(outputs=[{"name": "peek", "row": 9, "col": 1, "length": 40}])
    with FakeHost() as host:
        message = failure(adapter(host.port, look))
    assert "output 'peek': the region overlaps a hidden field" in message
    assert "TOPSECRET" not in caplog.text


# -- limits ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode, problem",
    [
        ("silent", "timed out"),
        ("slow", "timed out"),
        ("drip", "timed out"),
        ("flood", "more than 1 MiB"),
        ("garbage", "isn't valid TN3270"),
        ("noise", ""),
        ("hangup", "the host closed the connection"),
        ("refused", "the connection failed"),
    ],
)
def test_a_misbehaving_host_gives_a_clean_error_within_the_deadline(mode, problem, capfd):
    with FakeHost(mode) as host:
        port = closed_port() if mode == "refused" else host.port
        started = time.monotonic()
        # Windows takes about 2 s to report a refused connection.
        limit = 5 if mode == "refused" else 1
        # A settle period far longer than the drip's gaps, so no jitter can satisfy it.
        message = failure(adapter(port, timeout_seconds=limit, settle_ms=300))
        elapsed = time.monotonic() - started
    assert message.startswith(f"Tool '{TOOL}': 127.0.0.1:{port}: step ")
    assert problem in message and elapsed < limit + 1.5
    assert "TOPSECRET" not in capfd.readouterr().err


# -- logoff ---------------------------------------------------------------------


def test_logoff_runs_after_a_failure():
    look = flow(steps=[*LOGON_STEPS, {"wait": "NEVER SHOWN"}], params=[], outputs=[])
    with FakeHost() as host:
        message = failure(adapter(host.port, look, timeout_seconds=1), {})
        settled(host)
    assert "step 6 (wait for 'NEVER SHOWN'): timed out" in message
    assert keys(host) == [ENTER, PF3, ENTER]


def test_no_logoff_before_the_first_wait_succeeded():
    look = flow(steps=[{"wait": "NEVER SHOWN"}], params=[], outputs=[])
    with FakeHost() as host:
        failure(adapter(host.port, look, timeout_seconds=0.5), {})
        settled(host)
    assert host.records == []


@pytest.mark.parametrize("fails", [False, True])
def test_a_logoff_problem_changes_neither_result_nor_error(monkeypatch, caplog, fails):
    monkeypatch.setattr(tn3270_adapter, "LOGOFF_SECONDS", 0.5)
    stuck = [{"press": "pf3"}, {"wait": "NOT THERE"}]
    look = flow(logoff=stuck)
    if fails:
        look["outputs"] = [{"name": "peek", "row": 9, "col": 15, "length": 9}]
    with FakeHost() as host:
        made = adapter(host.port, look)
        if fails:
            assert "hidden field" in failure(made)
        else:
            assert call(made) == RESULT
    assert "logoff step 2 (wait for 'NOT THERE') failed: timed out" in caplog.text


# -- writes ---------------------------------------------------------------------


def test_writes_are_hidden_until_allowed(caplog):
    caplog.set_level(logging.INFO)
    flows = [flow(), flow(name="pay", read_only=False)]
    hidden = adapter(1, *flows)
    assert list(hidden.tools) == [TOOL]
    assert "Skipping TN3270 flow pay" in caplog.text
    with pytest.raises(AdapterError, match="Unknown tool"):
        asyncio.run(hidden.invoke("bank_pay", {"account": "1"}))
    allowed = adapter(1, *flows, allow_write_operations=True)
    assert list(allowed.tools) == [TOOL, "bank_pay"]
    assert allowed.tools["bank_pay"].metadata["side_effect"] == "write"


def test_warnings_for_plain_tcp_and_a_read_only_write_name(caplog):
    adapter(1, flow(name="delete_account"))
    assert "neither encrypted nor authenticated" in caplog.text
    assert "looks like a write" in caplog.text


@pytest.mark.parametrize(
    "read_only, last_wait, doubt",
    [
        (False, "NEVER SHOWN", True),
        (True, "NEVER SHOWN", False),
        (False, None, False),  # fails at the first wait, before any press
    ],
)
def test_only_a_write_that_pressed_a_key_may_have_taken_effect(read_only, last_wait, doubt):
    steps = [*LOGON_STEPS, {"wait": last_wait}] if last_wait else [{"wait": "NEVER SHOWN"}]
    look = flow(steps=steps, params=[], outputs=[], read_only=read_only)
    with FakeHost() as host:
        made = adapter(host.port, look, timeout_seconds=0.5, allow_write_operations=True)
        assert ("may have taken effect" in failure(made, {})) is doubt


def test_one_flow_at_a_time_per_adapter():
    with FakeHost("busy") as host:
        made = adapter(host.port)

        async def twice():
            return await asyncio.gather(*[made.invoke(TOOL, {"account": "1"}) for _ in range(2)])

        assert asyncio.run(twice()) == [RESULT, RESULT]
        assert host.most_active == 1
        with made._busy:
            made.settings.timeout_seconds = 0.2
            assert "waiting for another flow" in failure(made)


# -- TLS ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    folder = tmp_path_factory.mktemp("certs")
    now, day = dt.datetime.now(dt.timezone.utc), dt.timedelta(days=1)

    def name(common):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])

    def issue(common, key, issuer, issuer_key, ca=False, ends=30, san=None):
        builder = (
            x509.CertificateBuilder()
            .subject_name(name(common))
            .issuer_name(name(issuer))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - 30 * day)
            .not_valid_after(now + ends * day)
            .add_extension(x509.BasicConstraints(ca, None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False
            )
        )
        if ca:
            usage = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
            builder = builder.add_extension(usage, True)
        if san:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), False)
        return builder.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_file = folder / "ca.pem"
    ca_file.write_bytes(issue("test ca", ca_key, "test ca", ca_key, ca=True))
    servers = {}
    for label, san, ends, signed in (
        ("good", "localhost", 30, True),
        ("wrong name", "other.example", 30, True),
        ("expired", "localhost", -1, True),
        ("untrusted", "localhost", 30, False),
    ):
        key = ec.generate_private_key(ec.SECP256R1())
        issuer, issuer_key = ("test ca", ca_key) if signed else (label, key)
        pem = folder / f"{label}.pem"
        pem.write_bytes(
            issue(label, key, issuer, issuer_key, ends=ends, san=san)
            + key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        servers[label] = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        servers[label].load_cert_chain(pem)
    return ca_file, servers


def tls_adapter(port):
    return adapter(port, host="localhost", tls=True, ca_file_env="BANK_CA", allow_insecure_credentials=False)


def test_a_trusted_certificate_is_accepted(certificates, monkeypatch):
    ca_file, servers = certificates
    monkeypatch.setenv("BANK_CA", str(ca_file))
    with FakeHost(tls=servers["good"]) as host:
        assert call(tls_adapter(host.port)) == RESULT


@pytest.mark.parametrize("label", ["wrong name", "untrusted", "expired"])
def test_a_bad_certificate_is_refused_before_anything_is_sent(certificates, monkeypatch, label):
    ca_file, servers = certificates
    monkeypatch.setenv("BANK_CA", str(ca_file))
    with FakeHost(tls=servers[label]) as host:
        message = failure(tls_adapter(host.port))
    assert "the host's TLS certificate was not accepted" in message
    assert bytes(host.received) == b""


def test_a_ca_file_that_cannot_be_loaded(tmp_path, monkeypatch):
    monkeypatch.setenv("BANK_CA", str(tmp_path / "missing.pem"))
    message = failure(tls_adapter(1))
    assert "connecting: could not load the CA file" in message and "missing.pem" not in message


def test_a_starttls_request_on_a_plain_connection_is_refused():
    with FakeHost("starttls") as host:
        message = failure(adapter(host.port))
    assert "asked for STARTTLS" in message
    assert host.records == []


# -- tnz ------------------------------------------------------------------------


def test_guard_the_tnz_internals_the_adapter_overrides_are_unchanged():
    """If this fails after a tnz upgrade, TLS verification or the byte limit may be gone."""
    context = inspect.signature(tnz.Tnz._Tnz__create_context)
    assert str(context) == "(self, verifycert=None)"
    assert str(inspect.signature(tnz.Tnz._data_received)) == "(self, buff)"
    assert hasattr(tnz.Tnz, "_Tnz__logger")
    session = tn3270_session.Session("cp037", True)
    try:
        session.connect("127.0.0.1", closed_port(), secure=True)
        assert session._context_used, "connect() no longer uses the adapter's TLS context"
    finally:
        session.shutdown()


def test_a_tls_connection_without_the_adapters_context_does_not_start(monkeypatch):
    monkeypatch.setattr(tnz.Tnz, "connect", lambda *args, **kwargs: None)
    assert "doesn't use the adapter's TLS settings" in failure(adapter(1, tls=True))


def test_a_plain_connection_does_not_look_up_the_host_name(monkeypatch):
    # tnz's lookup is outside the deadline and can stall for a minute on macOS.
    looked_up = []
    monkeypatch.setattr(socket, "getfqdn", lambda name="": looked_up.append(name) or name)
    with FakeHost() as host:
        assert call(adapter(host.port), {"account": "12"})
    assert looked_up == []


def test_tnz_logging_stays_off_even_with_tnz_logging_set(tmp_path):
    log = tmp_path / "from-tnz.log"
    config = tmp_path / "logging.json"
    handler = {"class": "logging.FileHandler", "filename": str(log)}
    config.write_text(
        json.dumps(
            {"version": 1, "handlers": {"f": handler}, "loggers": {"tnz": {"handlers": ["f"], "level": "DEBUG"}}}
        )
    )
    script = (
        "import asyncio, sys\n"
        "from legacy2mcp.adapters.tn3270.adapter import Tn3270Adapter\n"
        "from legacy2mcp.config import Tn3270AdapterSettings\n"
        "made = Tn3270Adapter('bank', Tn3270AdapterSettings.model_validate_json(sys.argv[1]))\n"
        "made.discover_tools()\n"
        "print(asyncio.run(made.invoke('bank_look', {'account': '12'})))\n"
    )
    with FakeHost() as host:
        done = subprocess.run(
            [sys.executable, "-c", script, json.dumps(options(host.port))],
            cwd=tmp_path,
            env={**os.environ, "TNZ_LOGGING": str(config)},
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert done.returncode == 0, done.stderr
    assert PASSWORD not in done.stdout + done.stderr
    assert not log.exists() and not (tmp_path / "tnz.log").exists()


def test_the_screen_stays_24_by_80(monkeypatch):
    monkeypatch.setenv("SESSION_PS_SIZE", "62x160")
    session = tn3270_session.Session("cp037", False)
    try:
        assert (session.amaxrow, session.amaxcol, session.maxrow, session.maxcol) == (24, 80, 24, 80)
    finally:
        session.shutdown()


# -- configuration and environment ----------------------------------------------


def test_missing_tnz_says_how_to_install_it(monkeypatch):
    monkeypatch.delitem(sys.modules, "legacy2mcp.adapters.tn3270.session")
    monkeypatch.delattr(tn3270_package, "session")
    monkeypatch.setitem(sys.modules, "tnz", None)
    made = adapter(1)  # listing tools needs no tnz
    assert "pip install 'legacy2mcp[tn3270]'" in failure(made)
    with pytest.raises(ImportError):
        importlib.import_module("legacy2mcp.adapters.tn3270.session")


@pytest.mark.parametrize("missing", ["BANK_PASSWORD", "BANK_CA"])
def test_a_missing_environment_variable_is_named(monkeypatch, missing):
    monkeypatch.setenv("BANK_CA", "ca.pem")
    monkeypatch.setenv(missing, "")
    assert f"environment variable {missing} is not set" in failure(tls_adapter(1))


def first(options_):
    return options_["flows"][0]


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: c.update(allow_insecure_credentials=False), "flow 'look', step 2: typing BANK_USER without TLS"),
        (lambda c: c.update(ca_file_env="BANK_CA"), "ca_file_env only applies with tls"),
        (lambda c: c.update(host="tn3270://mainframe"), "without a URL scheme"),
        (lambda c: c.update(host="main\nframe"), "without a URL scheme"),
        (lambda c: c.update(host=""), "without a URL scheme"),
        (lambda c: c.pop("port"), "Field required"),
        (lambda c: c.update(port=65536), "less than or equal to 65535"),
        (lambda c: c.update(code_page="utf-8"), "single-byte EBCDIC"),
        (lambda c: c.update(code_page="cp437"), "single-byte EBCDIC"),
        (lambda c: c.update(code_page="cp9999"), "single-byte EBCDIC"),
        (lambda c: c.update(timeout_seconds=float("inf")), "finite number"),
        (lambda c: c.update(timeout_seconds=301), "less than or equal to 300"),
        (lambda c: c.update(settle_ms=49), "greater than or equal to 50"),
        (lambda c: c.update(unknown=1), "Extra inputs"),
        (lambda c: c["flows"].append(flow()), "flows: 'look' is listed twice"),
        (lambda c: first(c).update(name="1st"), "should match pattern"),
        (lambda c: first(c).update(steps=[]), "at least 1 item"),
        (lambda c: first(c)["steps"][1]["type"].update(row=25), "flow 'look', step 2: row 25, col 24 is outside"),
        (lambda c: first(c)["logoff"][2]["type"].update(col=0), "flow 'look', logoff step 3: row 2, col 0 is outside"),
        (lambda c: first(c)["logoff"][2]["type"].update(col=76), "logoff step 3: 6 characters from col 76"),
        (lambda c: first(c)["steps"][5]["type"].update(col=74), "step 6: 8 characters from col 74"),
        (lambda c: first(c)["outputs"][0].update(col=68), "output 'name': 14 characters from col 68"),
        (lambda c: first(c)["outputs"][0].update(length=0), "output 'name': 0 characters"),
        (lambda c: first(c)["steps"][5]["type"].update(param="other"), "step 6: param 'other' is not declared"),
        (lambda c: first(c)["logoff"][2].update(type_(2, 2, param="x")), "logoff step 3: param 'x' is not declared"),
        (lambda c: first(c)["params"].append({"name": "spare", "max_length": 1}), "param 'spare': is not used"),
        (lambda c: first(c)["params"].append({"name": "account", "max_length": 1}), "param 'account': is listed twice"),
        (lambda c: first(c)["outputs"].append(dict(first(c)["outputs"][0])), "output 'name': is listed twice"),
        (lambda c: first(c)["params"][0].update(pattern="a)|(b"), "not a valid regular expression"),
        (lambda c: first(c)["params"][0].update(max_length=81), "less than or equal to 80"),
        (lambda c: first(c)["steps"][0].update(press="enter"), "step 1: needs exactly one of wait, type or press"),
        (lambda c: first(c)["logoff"].append({}), "logoff step 5: needs exactly one of"),
        (lambda c: first(c)["steps"][1]["type"].update(text="x"), "step 2: type needs exactly one of"),
        (lambda c: first(c)["steps"][3].update(press="pf25"), "should match pattern"),
        (lambda c: first(c)["steps"].pop(0), "step 1: steps must start with a wait"),
        (lambda c: first(c)["steps"].pop(4), "step 4: a press must be followed by a wait"),
        (lambda c: first(c)["steps"].pop(), "step 7: a press must be followed by a wait"),
        (lambda c: first(c)["logoff"].pop(1), "logoff step 1: a press must be followed by a wait"),
        (lambda c: first(c).update(logoff=[{"press": "enter"}]), "logoff step 1: press: enter needs an earlier wait"),
        (lambda c: first(c)["steps"][0].update(wait="a\tb"), "step 1: 'a\\tb' has a character"),
        (lambda c: first(c)["logoff"][2]["type"].update(text="\u20ac"), "logoff step 3: '\u20ac' has a character"),
        (lambda c: first(c)["steps"].append(type_(7, 20, env="P")), "output 'balance': covers the value typed from env in step 9"),
    ],
)  # fmt: skip
def test_bad_config_is_refused_at_load(change, message):
    config = options(992)
    change(config)
    with pytest.raises(ValidationError) as error:
        AdapterConfig(id="bank", type="tn3270", config=config).tn3270_settings()
    assert message in error.value.errors()[0]["msg"]


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(code_page="IBM037"),
        lambda c: c.update(code_page="cp1140"),
        lambda c: c.update(flows=[]),
        # An env value beside an output, and one typed before the last press, are fine.
        lambda c: first(c)["steps"].append(type_(7, 27, env="P")),
        lambda c: first(c).update(logoff=[{"wait": "x"}, {"press": "enter"}]),
    ],
)
def test_good_config_loads(change):
    config = options(992)
    change(config)
    AdapterConfig(id="bank", type="tn3270", config=config).tn3270_settings()

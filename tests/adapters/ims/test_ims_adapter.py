"""Offline integration tests for the IBM IMS Connect adapter (`type: ims`).

Uses an in-process fake TCP/TLS IMS Connect listener; tests are not run
against a live mainframe z/OS IMS Connect instance.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import ssl
import struct
import threading
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.ims.adapter import ImsAdapter
from legacy2mcp.adapters.ims.wire import EOM_MARKER, IRM_F2_CM0, IRM_F2_CM1
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    ImsAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp


def _recv_exact(conn: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("unexpected EOF")
        buf += chunk
    return bytes(buf)


class FakeImsConnectServer:
    """Minimal in-process IMS Connect responder verifying framing & serving replies."""

    def __init__(self, handler, *, ssl_context: ssl.SSLContext | None = None):
        self._handler = handler
        self._ssl_context = ssl_context
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.host = "127.0.0.1"
        self.port = self._sock.getsockname()[1]
        self.received_frames: list[bytes] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                if self._ssl_context is not None:
                    conn = self._ssl_context.wrap_socket(conn, server_side=True)
                with conn:
                    llll = _recv_exact(conn, 4)
                    (total_len,) = struct.unpack(">I", llll)
                    body = _recv_exact(conn, total_len - 4)
                    frame = llll + body
                    self.received_frames.append(frame)
                    reply = self._handler(frame)
                    if reply is not None:
                        conn.sendall(reply)
            except OSError:
                pass

    def __enter__(self) -> FakeImsConnectServer:
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2)


def _csm(codepage: str = "cp037") -> bytes:
    return struct.pack(">HBB", 12, 0x00, 0x01) + "*CSMOKY*".encode(codepage)


def _rsm(retcod: int, rsncod: int, codepage: str = "cp037") -> bytes:
    return struct.pack(">HBB", 20, 0x00, 0x00) + "*REQSTS*".encode(codepage) + struct.pack(">II", retcod, rsncod)


def _wrap_reply(*parts: bytes) -> bytes:
    body = b"".join(parts) + EOM_MARKER
    return struct.pack(">I", 4 + len(body)) + body


def _llzz(data: bytes) -> bytes:
    return struct.pack(">HH", 4 + len(data), 0) + data


def _settings(port: int, **overrides) -> ImsAdapterSettings:
    cfg = {
        "host": "127.0.0.1",
        "port": port,
        "datastore": "IMS1",
        "client_id": "LEG2MCP",
        "transactions": [
            {
                "name": "get_balance",
                "code": "GETBAL",
                "read_only": True,
                "fields": [{"name": "account", "type": "string", "length": 8}],
                "response_fields": [
                    {"name": "status", "type": "string", "length": 4},
                    {"name": "cents", "type": "integer", "length": 6},
                ],
            },
            {
                # Starts with 'inq' but lacks read_only=True -> must be treated as a write.
                "name": "inq_side_effect",
                "code": "INQADJ",
                "fields": [{"name": "account", "type": "string", "length": 8}],
            },
            {
                "name": "post_credit",
                "code": "CRED01",
                "commit_mode": "CM0",
                "fields": [
                    {"name": "account", "type": "string", "length": 8},
                    {"name": "amount", "type": "integer", "length": 5},
                ],
            },
        ],
    }
    cfg.update(overrides)
    return ImsAdapterSettings.model_validate(cfg)


def _call(adapter: ImsAdapter, tool_name: str, args: dict):
    return asyncio.run(adapter.invoke(tool_name, args))


def test_writes_are_hidden_by_default_without_guessing_from_names():
    adapter = ImsAdapter("ims", _settings(9999))
    tools = adapter.discover_tools()

    assert [t.name for t in tools] == ["ims_get_balance"]
    schema = tools[0].input_schema
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["account"]
    assert tools[0].metadata["side_effect"] == "read"

    with pytest.raises(AdapterError, match="Unknown tool"):
        _call(adapter, "ims_inq_side_effect", {"account": "A1"})

    adapter_rw = ImsAdapter("ims", _settings(9999, allow_write_operations=True))
    tools_rw = adapter_rw.discover_tools()
    assert [t.name for t in tools_rw] == ["ims_get_balance", "ims_inq_side_effect", "ims_post_credit"]
    assert tools_rw[1].metadata["write"] is True
    assert tools_rw[2].metadata["write"] is True


def test_invoke_encodes_ebcdic_and_parses_structured_reply(monkeypatch):
    monkeypatch.setenv("IMS_RACF_USER", "MAINUSR")
    monkeypatch.setenv("IMS_RACF_PASS", "SUPERSECRET99")
    # RACF password > 8 bytes must be rejected before connecting, never echoed.
    with pytest.raises(AdapterError) as exc_info:
        a = ImsAdapter(
            "ims",
            _settings(
                9999,
                racf_userid_env="IMS_RACF_USER",
                racf_password_env="IMS_RACF_PASS",
                allow_plaintext_racf_password=True,
            ),
        )
        a.discover_tools()
        _call(a, "ims_get_balance", {"account": "ACC1"})
    assert "SUPERSECRET99" not in str(exc_info.value)

    monkeypatch.setenv("IMS_RACF_PASS", "PASS12")

    def handle(frame: bytes) -> bytes:
        assert frame[0x24:0x2C] == "GETBAL  ".encode("cp037")
        assert frame[0x21] == IRM_F2_CM1
        assert frame[0x4C:0x54] == "PASS12  ".encode("cp037")
        return _wrap_reply(_llzz("OK  001250".encode("cp037")), _csm("cp037"))

    with FakeImsConnectServer(handle) as srv:
        adapter = ImsAdapter(
            "ims",
            _settings(
                srv.port,
                racf_userid_env="IMS_RACF_USER",
                racf_password_env="IMS_RACF_PASS",
                allow_plaintext_racf_password=True,
            ),
        )
        adapter.discover_tools()
        res = _call(adapter, "ims_get_balance", {"account": "ACC1"})

    assert res["transaction_code"] == "GETBAL"
    assert res["datastore"] == "IMS1"
    assert res["segments"] == ["OK  001250"]
    assert res["fields"] == {"status": "OK", "cents": 1250}
    assert res["csm_flags"] == 0x00


def test_write_uses_cm0_and_overflow_is_refused_without_truncation():
    def handle(frame: bytes) -> bytes:
        assert frame[0x21] == IRM_F2_CM0
        return _wrap_reply(_llzz("POSTED".encode("cp037")), _csm("cp037"))

    with FakeImsConnectServer(handle) as srv:
        adapter = ImsAdapter("ims", _settings(srv.port, allow_write_operations=True))
        adapter.discover_tools()
        res = _call(adapter, "ims_post_credit", {"account": "ACC1", "amount": 250})
        assert res["segments"] == ["POSTED"]

        with pytest.raises(AdapterError, match="exceeds the 8-byte field limit"):
            _call(adapter, "ims_post_credit", {"account": "TOO_LONG_ACCOUNT", "amount": 10})
        assert len(srv.received_frames) == 1  # rejected locally before sending


def test_timeout_warns_that_a_write_may_have_taken_effect():
    done = threading.Event()

    def stall(_frame: bytes) -> None:
        done.wait(2.0)
        return None

    with FakeImsConnectServer(stall) as srv:
        try:
            adapter = ImsAdapter(
                "ims", _settings(srv.port, timeout_seconds=0.2, allow_write_operations=True)
            )
            adapter.discover_tools()
            with pytest.raises(AdapterError, match="a write may have taken effect"):
                _call(adapter, "ims_post_credit", {"account": "ACC1", "amount": 10})
        finally:
            done.set()


def test_rsm_and_caps_raise_clean_adapter_errors():
    with FakeImsConnectServer(lambda _f: _wrap_reply(_rsm(0x08, 0x06))) as srv:
        adapter = ImsAdapter("ims", _settings(srv.port))
        adapter.discover_tools()
        with pytest.raises(AdapterError, match="retcode=0x00000008, rsncode=0x00000006"):
            _call(adapter, "ims_get_balance", {"account": "ACC1"})

    big_reply = _wrap_reply(_llzz(("X" * 2048).encode("cp037")))
    with FakeImsConnectServer(lambda _f: big_reply) as srv:
        adapter = ImsAdapter("ims", _settings(srv.port, max_response_bytes=1024))
        adapter.discover_tools()
        with pytest.raises(AdapterError, match="max_response_bytes"):
            _call(adapter, "ims_get_balance", {"account": "ACC1"})

    many_segs = _wrap_reply(*(_llzz("A".encode("cp037")) for _ in range(5)))
    with FakeImsConnectServer(lambda _f: many_segs) as srv:
        adapter = ImsAdapter("ims", _settings(srv.port, max_segments=3))
        adapter.discover_tools()
        with pytest.raises(AdapterError, match="max_segments"):
            _call(adapter, "ims_get_balance", {"account": "ACC1"})


def _write_tls_pki(tmp_path, *, include_ca_key_usage: bool = True):
    """Issue a throwaway CA + server cert for 127.0.0.1 and return (ca_path, server_ssl)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ims-ca")])
    ca_builder = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
            critical=False,
        )
    )
    if include_ca_key_usage:
        ca_builder = ca_builder.add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
    ca = ca_builder.sign(key, hashes.SHA256())

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    ca_path = tmp_path / "ca.pem"
    cert_path = tmp_path / "srv.pem"
    key_path = tmp_path / "srv.key"
    ca_path.write_bytes(ca.public_bytes(Encoding.PEM))
    cert_path.write_bytes(srv_cert.public_bytes(Encoding.PEM))
    key_path.write_bytes(srv_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))

    srv_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ssl.load_cert_chain(str(cert_path), str(key_path))
    return ca_path, srv_ssl


def test_tls_connection_and_server_audit_redaction(tmp_path, monkeypatch):
    ca_path, srv_ssl = _write_tls_pki(tmp_path)
    monkeypatch.setenv("IMS_CA", str(ca_path))

    with FakeImsConnectServer(
        lambda _f: _wrap_reply(_llzz("OK  000042".encode("cp037")), _csm("cp037")),
        ssl_context=srv_ssl,
    ) as srv:
        audit_path = tmp_path / "audit.log"
        cfg = Legacy2McpConfig(
            server=ServerConfig(name="ims-test"),
            adapters=[
                AdapterConfig(
                    id="mainframe",
                    type="ims",
                    config={
                        "host": "127.0.0.1",
                        "port": srv.port,
                        "datastore": "IMS1",
                        "tls": True,
                        "tls_ca_file_env": "IMS_CA",
                        "transactions": [
                            {
                                "name": "get_balance",
                                "code": "GETBAL",
                                "read_only": True,
                                "fields": [{"name": "account", "type": "string", "length": 8}],
                            }
                        ],
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit_path))),
        )
        app = Legacy2McpApp(cfg)
        result = asyncio.run(app._dispatch("mainframe_get_balance", {"account": "ACCT9999"}))
        app.close()

    assert json.loads(result[0].text)["segments"] == ["OK  000042"]
    audit_text = audit_path.read_text(encoding="utf-8")
    assert "ACCT9999" not in audit_text  # redacted by redact_audit_arguments=True
    events = [json.loads(line)["event"] for line in audit_text.strip().splitlines()]
    assert events == ["tool_call_start", "tool_call_success"]


def test_tls_explains_private_ca_without_key_usage_extension(tmp_path, monkeypatch):
    ca_path, srv_ssl = _write_tls_pki(tmp_path, include_ca_key_usage=False)
    real_create_default_context = ssl.create_default_context

    def strict_context(*args, **kwargs):
        ctx = real_create_default_context(*args, **kwargs)
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
        return ctx

    monkeypatch.setattr(ssl, "create_default_context", strict_context)
    monkeypatch.setenv("IMS_CA", str(ca_path))

    with FakeImsConnectServer(
        lambda _f: _wrap_reply(_llzz("OK".encode("cp037")), _csm("cp037")),
        ssl_context=srv_ssl,
    ) as srv:
        adapter = ImsAdapter(
            "ims",
            _settings(srv.port, tls=True, tls_ca_file_env="IMS_CA"),
        )
        adapter.discover_tools()
        with pytest.raises(AdapterError) as err:
            _call(adapter, "ims_get_balance", {"account": "A1"})

    msg = str(err.value)
    assert "keyUsage" in msg
    assert "keyUsage = critical, keyCertSign, cRLSign" in msg
    assert ".pem" not in msg
    assert srv.received_frames == []


def test_missing_racf_env_raises_adapter_error_and_cp500_roundtrip(monkeypatch):
    monkeypatch.delenv("IMS_RACF_USER", raising=False)
    adapter = ImsAdapter(
        "ims",
        ImsAdapterSettings.model_validate(
            {
                "host": "127.0.0.1",
                "port": 9999,
                "datastore": "IMS1",
                "racf_userid_env": "IMS_RACF_USER",
                "transactions": [
                    {
                        "name": "get_balance",
                        "code": "GETBAL",
                        "read_only": True,
                        "fields": [{"name": "account", "type": "string", "length": 8}],
                    }
                ],
            }
        ),
    )
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="IMS_RACF_USER"):
        _call(adapter, "ims_get_balance", {"account": "A1"})

    with FakeImsConnectServer(
        lambda frame: _wrap_reply(
            _llzz("A[1]000042".encode("cp500")),
            _csm("cp500"),
        )
    ) as srv:
        cp500_adapter = ImsAdapter("ims", _settings(srv.port, codepage="cp500"))
        cp500_adapter.discover_tools()
        res = _call(cp500_adapter, "ims_get_balance", {"account": "A[1]"})

    assert res["segments"] == ["A[1]000042"]
    assert res["fields"] == {"status": "A[1]", "cents": 42}
    assert "A[1]    ".encode("cp500") in srv.received_frames[0]
    assert "A[1]    ".encode("cp037") not in srv.received_frames[0]


def test_racf_password_requires_tls_unless_plaintext_explicitly_allowed(caplog):
    with pytest.raises(ValidationError, match="allow_plaintext_racf_password"):
        _settings(
            9999,
            tls=False,
            racf_userid_env="IMS_RACF_USER",
            racf_password_env="IMS_RACF_PASS",
        )

    tls_settings = _settings(
        9999,
        tls=True,
        racf_userid_env="IMS_RACF_USER",
        racf_password_env="IMS_RACF_PASS",
    )
    assert tls_settings.allow_plaintext_racf_password is False

    opt_out = _settings(
        9999,
        tls=False,
        racf_userid_env="IMS_RACF_USER",
        racf_password_env="IMS_RACF_PASS",
        allow_plaintext_racf_password=True,
    )
    adapter = ImsAdapter("ims", opt_out)
    with caplog.at_level("WARNING"):
        adapter.discover_tools()
    assert "allow_plaintext_racf_password" in caplog.text
    assert "AT-TLS" in caplog.text

"""File drop adapter tests: real paramiko and ftplib clients against the
in-process servers in tests/file_drop_servers.py. No network, no real server."""

from __future__ import annotations

import asyncio
import datetime
import ftplib
import ipaddress
import json
import logging
import os
import socket
import ssl
import threading
import time
import traceback
import types

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.file_drop import adapter as file_drop_adapter
from legacy2mcp.adapters.file_drop.adapter import FileDropAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    FileDropAdapterSettings,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

paramiko = pytest.importorskip("paramiko")

from tests.file_drop_servers import FtpTestServer, SftpTestServer  # noqa: E402

PASSWORD = "s3cret-pass"
ORDERS = {
    "name": "orders",
    "folder": "/out/orders",
    "patterns": ["*.csv"],
    "format": "csv",
    "columns": [{"name": "id"}, {"name": "item"}],
}
STOCK = {
    "name": "daily-stock",
    "folder": "/out/stock",
    "format": "fixed_width",
    "columns": [
        {"name": "sku", "start": 1, "width": 6},
        {"name": "qty", "start": 8, "width": 4},
    ],
}
ROWS = [{"id": "1", "item": "bolt, M4"}, {"id": "2", "item": 'the "big" one'}]


@pytest.fixture()
def root(tmp_path):
    root = tmp_path / "server"
    (root / "out/orders").mkdir(parents=True)
    (root / "out/stock").mkdir()
    (root / "out/orders/a.csv").write_bytes(b"id,item\r\n1,bolt\r\n2,nut\r\n3,\r\n")
    (root / "out/secret.csv").write_bytes(b"id,item\n9,secret\n")
    return root


@pytest.fixture()
def sftp(root, monkeypatch):
    server = SftpTestServer(root)
    monkeypatch.setenv("DROP_URL", server.url)
    monkeypatch.setenv("DROP_HOST_KEY", server.host_key_line)
    yield server
    server.stop()


@pytest.fixture()
def ftp(root, monkeypatch):
    server = FtpTestServer(root)
    monkeypatch.setenv("DROP_URL", f"ftp://agent:{PASSWORD}@127.0.0.1:{server.port}")
    yield server
    server.stop()


@pytest.fixture(params=["sftp", "ftp"])
def server(request):
    """Either server, so that both protocols are held to the same behaviour."""
    return request.getfixturevalue(request.param)


def _settings(protocol="sftp", drops=(ORDERS, STOCK), **overrides) -> FileDropAdapterSettings:
    config = {"protocol": protocol, "url_env": "DROP_URL", "drops": list(drops), "timeout_seconds": 10}
    if protocol == "sftp":
        config["host_key_env"] = "DROP_HOST_KEY"
    if protocol == "ftp":
        config["allow_insecure_credentials"] = True
    return FileDropAdapterSettings.model_validate({**config, **overrides})


def _adapter(protocol="sftp", **overrides) -> FileDropAdapter:
    adapter = FileDropAdapter("files", _settings(protocol, **overrides))
    adapter.discover_tools()
    return adapter


def _for(server, drop=None, **overrides) -> FileDropAdapter:
    protocol = "sftp" if isinstance(server, SftpTestServer) else "ftp"
    if drop is not None:
        overrides["drops"] = [{**ORDERS, **drop}]
    return _adapter(protocol, **overrides)


def _writable(server, drop=None, **overrides) -> FileDropAdapter:
    return _for(server, {"write": True, **(drop or {})}, allow_write_operations=True, **overrides)


def _names(folder) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


# --- config ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"folder": "/out/../etc"}, "must not contain"),
        ({"folder": "out\r\nDELE x"}, "control"),
        ({"folder": "C:\\out"}, "'/' separators"),
        ({"patterns": ["../*.csv"]}, "slash"),
        ({"patterns": []}, "at least 1"),
        ({"encoding": "nope"}, "encoding"),
        ({"encoding": "hex"}, "encoding"),
        ({"delimiter": "ab"}, "single character"),
        ({"columns": [{"name": "a"}, {"name": "a"}]}, "unique"),
        ({"columns": [{"name": "a", "start": 1, "width": 2}]}, "fixed_width"),
        ({"columns": [], "has_header": False}, "needs columns"),
        ({"columns": [], "write": True}, "needs columns"),
        ({"format": "fixed_width"}, "start and width"),
        ({"format": "fixed_width", "delimiter": ";"}, "for csv"),
        ({"path": "/x"}, "Extra inputs"),
    ],
)
def test_a_wrong_drop_is_a_config_error(change, message):
    with pytest.raises(ValidationError, match=message):
        _settings(drops=[{**ORDERS, **change}])


def test_overlapping_columns_are_a_config_error():
    columns = [{"name": "a", "start": 5, "width": 2}, {"name": "b", "start": 1, "width": 5}]
    with pytest.raises(ValidationError, match="'a' overlaps"):
        _settings(drops=[{**STOCK, "columns": columns}])


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"host_key_env": None}, "exactly one of known_hosts_env and host_key_env"),
        ({"known_hosts_env": "KNOWN"}, "exactly one of"),
        ({"private_key_passphrase_env": "P"}, "needs private_key_env"),
        ({"tls_ca_file_env": "CA"}, "for protocol 'ftps'"),
        ({"allow_insecure_credentials": True}, "for protocol 'ftp'"),
        ({"protocol": "ftps", "host_key_env": "K"}, "host_key_env is for protocol 'sftp'"),
        ({"password": "x"}, "Extra inputs"),
        ({"drops": []}, "at least 1"),
        ({"drops": [{**ORDERS, "name": "a-b"}, {**ORDERS, "name": "a_b"}]}, "same tool name"),
    ],
)
def test_wrong_settings_are_a_config_error(overrides, message):
    with pytest.raises(ValidationError, match=message):
        _settings(**overrides)


# --- discovery ---------------------------------------------------------------


def test_listing_tools_is_read_only_and_needs_no_server_or_secrets():
    adapter = FileDropAdapter("files", _settings(drops=[{**ORDERS, "write": True}, STOCK]))
    tools = adapter.discover_tools()
    assert [tool.name for tool in tools] == [
        "files_list_orders",
        "files_read_orders",
        "files_list_daily_stock",
        "files_read_daily_stock",
    ]
    for tool in tools:
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"


def test_put_needs_both_switches():
    def names(write, allow):
        adapter = FileDropAdapter(
            "files", _settings(drops=[{**ORDERS, "write": write}], allow_write_operations=allow)
        )
        return {tool.name: tool for tool in adapter.discover_tools()}

    assert "files_put_orders" not in names(True, False)
    assert "files_put_orders" not in names(False, True)
    put = names(True, True)["files_put_orders"]
    assert put.metadata["side_effect"] == "write"
    assert put.metadata["audit_log_arguments"] == ["filename"]
    row = put.input_schema["properties"]["rows"]["items"]
    assert row["required"] == ["id", "item"]
    assert row["additionalProperties"] is False


def test_only_plain_ftp_warns_when_tools_are_listed(caplog):
    caplog.set_level(logging.WARNING)
    _adapter("sftp")
    _adapter("ftps")
    assert not caplog.records
    _adapter("ftp")
    assert "unencrypted" in caplog.text


# --- both protocols ----------------------------------------------------------


async def test_list_shows_only_matching_regular_files_newest_first(server, root):
    folder = root / "out/orders"
    (folder / "b.csv").write_bytes(b"id,item\n")
    (folder / "notes.txt").write_text("x")
    (folder / ".hidden.csv").write_text("x")
    (folder / "sub.csv").mkdir()
    server.links["link.csv"] = root / "out/secret.csv"
    os.utime(folder / "a.csv", (1_700_000_000, 1_700_000_000))
    result = await _for(server).invoke("files_list_orders", {})
    assert [f["filename"] for f in result["files"]] == ["b.csv", "a.csv"]
    assert result["files"][1] == {
        "filename": "a.csv",
        "size_bytes": 28,
        "modified": "2023-11-14T22:13:20+00:00",
    }
    assert (result["total_files"], result["truncated"]) == (2, False)
    result = await _for(server).invoke("files_list_orders", {"limit": 1.0})
    assert [f["filename"] for f in result["files"]] == ["b.csv"]
    assert (result["total_files"], result["truncated"]) == (2, True)


async def test_read_returns_rows_a_page_at_a_time(server):
    adapter = _for(server)
    result = await adapter.invoke("files_read_orders", {"filename": "a.csv", "limit": 2})
    assert result == {
        "drop": "orders",
        "filename": "a.csv",
        "columns": ["id", "item"],
        "rows": [{"id": "1", "item": "bolt"}, {"id": "2", "item": "nut"}],
        "offset": 0,
        "total_rows": 3,
        "truncated": True,
    }
    rest = await adapter.invoke("files_read_orders", {"filename": "a.csv", "offset": 2.0})
    assert rest["rows"] == [{"id": "3", "item": ""}]
    assert (rest["offset"], rest["truncated"]) == (2, False)


@pytest.mark.parametrize(
    "filename",
    [
        "../secret.csv",
        "/out/secret.csv",
        "..\\secret.csv",
        "..",
        "sub/a.csv",
        ".hidden.csv",
        "notes.txt",
        "a.csv\r\nDELE a.csv",
        "a\x00.csv",
        "a\u202evsc.csv",
        "a\udce9.csv",
        "",
    ],
)
async def test_a_name_outside_the_drop_never_reaches_the_server(server, filename):
    adapter = _writable(server)
    for tool, extra in (("read", {}), ("put", {"rows": ROWS})):
        with pytest.raises(AdapterError, match="Invalid file name"):
            await adapter.invoke(f"files_{tool}_orders", {"filename": filename, **extra})
    if isinstance(server, SftpTestServer):
        assert server.passwords_seen == [] and server.calls == []
    else:
        assert server.commands == []


async def test_links_folders_and_missing_files_are_not_read(server, root):
    server.links["link.csv"] = root / "out/secret.csv"
    (root / "out/orders/sub.csv").mkdir()
    adapter = _for(server)
    for name in ("link.csv", "sub.csv"):
        with pytest.raises(AdapterError, match="not a regular file"):
            await adapter.invoke("files_read_orders", {"filename": name})
    with pytest.raises(AdapterError, match="no file 'gone.csv'"):
        await adapter.invoke("files_read_orders", {"filename": "gone.csv"})


async def test_the_size_cap_is_exact(server):
    assert await _for(server, {"max_file_bytes": 28}).invoke(
        "files_read_orders", {"filename": "a.csv"}
    )
    with pytest.raises(AdapterError, match=r"max_file_bytes \(27\)"):
        await _for(server, {"max_file_bytes": 27}).invoke("files_read_orders", {"filename": "a.csv"})


async def test_put_writes_a_file_that_read_returns_unchanged(server, root):
    adapter = _writable(server)
    result = await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    data = (root / "out/orders/new.csv").read_bytes()
    assert data == b'id,item\n1,"bolt, M4"\n2,"the ""big"" one"\n'
    assert result == {
        "drop": "orders",
        "filename": "new.csv",
        "rows": 2,
        "size_bytes": len(data),
        "delivered": True,
    }
    assert _names(root / "out/orders") == ["a.csv", "new.csv"]
    back = await adapter.invoke("files_read_orders", {"filename": "new.csv"})
    assert back["rows"] == ROWS


async def test_put_never_replaces_a_file(server, root):
    before = (root / "out/orders/a.csv").read_bytes()
    with pytest.raises(AdapterError, match="already exists"):
        await _writable(server).invoke("files_put_orders", {"filename": "a.csv", "rows": ROWS})
    assert (root / "out/orders/a.csv").read_bytes() == before
    assert _names(root / "out/orders") == ["a.csv"]


async def test_put_does_not_replace_a_link(server, root):
    server.links["link.csv"] = root / "out/secret.csv"
    with pytest.raises(AdapterError, match="already exists"):
        await _writable(server).invoke("files_put_orders", {"filename": "link.csv", "rows": ROWS})


async def test_put_over_the_size_cap_sends_nothing(server, root):
    with pytest.raises(AdapterError, match="max_file_bytes"):
        await _writable(server, {"max_file_bytes": 10}).invoke(
            "files_put_orders", {"filename": "new.csv", "rows": ROWS}
        )
    assert _names(root / "out/orders") == ["a.csv"]


async def test_a_folder_relative_to_the_login_folder(server, root):
    adapter = _writable(server, {"folder": "out/orders/"})
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    result = await adapter.invoke("files_list_orders", {})
    assert result["total_files"] == 2


@pytest.mark.parametrize(
    "name", ["bestellung \u00fc.csv", "\u6ce8\u6587\u3000\u4e00\u89a7.csv", "rapport\u00a02026.csv"]
)
async def test_names_outside_ascii(server, root, name):
    (root / "out/orders" / name).write_bytes(b"id,item\n1,x\n")
    adapter = _for(server)
    listed = await adapter.invoke("files_list_orders", {})
    assert name in [f["filename"] for f in listed["files"]]
    assert (await adapter.invoke("files_read_orders", {"filename": name}))["total_rows"] == 1


async def test_a_wrong_password_is_refused_without_showing_it(server, monkeypatch):
    scheme = os.environ["DROP_URL"].split(":")[0]
    monkeypatch.setenv("DROP_URL", f"{scheme}://agent:wr0ng@127.0.0.1:{server.port}")
    with pytest.raises(AdapterError, match="refused the login") as info:
        await _for(server).invoke("files_list_orders", {})
    shown = "".join(traceback.format_exception(info.value))
    assert "wr0ng" not in shown and "agent" not in str(info.value)


async def test_a_missing_folder_is_an_adapter_error(server):
    with pytest.raises(AdapterError, match="Check that the folder exists"):
        await _for(server, {"folder": "/nope"}).invoke("files_list_orders", {})


async def test_calls_close_their_connection(server, root):
    adapter = _writable(server)
    await adapter.invoke("files_list_orders", {})
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    with pytest.raises(AdapterError):
        await adapter.invoke("files_read_orders", {"filename": "gone.csv"})
    until = time.monotonic() + 3
    while server.open_connections and time.monotonic() < until:
        time.sleep(0.02)
    assert server.open_connections == 0


async def test_default_limits(server, root):
    folder = root / "out/orders"
    for number in range(100):
        (folder / f"f{number}.csv").write_bytes(b"id,item\n")
    (folder / "long.csv").write_bytes(b"id,item\n" + b"1,x\n" * 201 + b"bad\n" * 201)
    adapter = _for(server)
    listed = await adapter.invoke("files_list_orders", {})
    assert (len(listed["files"]), listed["total_files"], listed["truncated"]) == (100, 102, True)
    read = await adapter.invoke("files_read_orders", {"filename": "long.csv"})
    assert (len(read["rows"]), read["total_rows"], read["truncated"]) == (200, 201, True)
    assert (len(read["bad_rows"]), read["total_bad_rows"]) == (200, 201)


async def test_a_name_that_differs_only_in_case(server, root):
    """A server on Windows opens SECRET.CSV when asked for secret.csv."""
    folder = root / "out/orders"
    (folder / "SECRET.CSV").write_bytes(b"id,item\n9,secret\n")
    adapter = _writable(server)
    with pytest.raises(AdapterError, match="no file 'secret.csv'"):
        await adapter.invoke("files_read_orders", {"filename": "secret.csv"})
    with pytest.raises(AdapterError, match="already exists"):
        await adapter.invoke("files_put_orders", {"filename": "secret.csv", "rows": ROWS})
    assert (folder / "SECRET.CSV").read_bytes() == b"id,item\n9,secret\n"


@pytest.mark.parametrize("name", ["NUL.csv", "com1.csv", "aux.x.csv", "a .csv.", "-x.csv"])
async def test_names_a_put_does_not_create(server, name):
    adapter = _writable(server, {"patterns": ["*"]})
    with pytest.raises(AdapterError, match="can create"):
        await adapter.invoke("files_put_orders", {"filename": name, "rows": ROWS})


async def test_a_stalled_server_ends_at_the_timeout(server):
    server.stall.set()
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out after 1s"):
        await _for(server, timeout_seconds=1).invoke("files_read_orders", {"filename": "a.csv"})
    assert time.monotonic() - started < 2.5


@pytest.mark.parametrize("protocol", ["sftp", "ftp", "ftps"])
async def test_a_server_that_never_answers_ends_at_the_timeout(protocol, monkeypatch):
    monkeypatch.setenv("DROP_HOST_KEY", f"ssh-ed25519 {_ED25519}")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        monkeypatch.setenv(
            "DROP_URL", f"{protocol}://a:b@127.0.0.1:{listener.getsockname()[1]}"
        )
        started = time.monotonic()
        with pytest.raises(AdapterError, match="timed out after 0.5s"):
            await _adapter(protocol, timeout_seconds=0.5).invoke("files_list_orders", {})
        assert time.monotonic() - started < 3


@pytest.mark.parametrize("protocol", ["sftp", "ftp"])
async def test_several_dead_addresses_share_one_timeout(protocol, monkeypatch):
    monkeypatch.setenv("DROP_HOST_KEY", f"ssh-ed25519 {_ED25519}")
    monkeypatch.setenv("DROP_URL", f"{protocol}://a:b@files.example")
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{n}", 22)) for n in (1, 2, 3)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: addresses)

    def dead(address, timeout=None, **_):
        time.sleep(timeout)
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", dead)
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _adapter(protocol, timeout_seconds=0.5).invoke("files_list_orders", {})
    assert time.monotonic() - started < 0.9


async def test_a_silent_address_leaves_time_for_the_next_one(server, monkeypatch):
    lookup = socket.getaddrinfo
    connect = socket.create_connection
    tried = []

    def two(host, port, *args, **kwargs):
        kind = (socket.AF_INET6, socket.SOCK_STREAM, 6, "")
        return [(*kind, ("fe80::1", port, 0, 7)), *lookup("127.0.0.1", port, type=socket.SOCK_STREAM)]

    def first_is_silent(address, timeout=None, *args, **kwargs):
        tried.append(address[0])
        if address[0] != "127.0.0.1":
            time.sleep(timeout)
            raise TimeoutError
        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        return connect(address, timeout, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", two)
    monkeypatch.setattr(socket, "create_connection", first_is_silent)
    result = await _for(server, timeout_seconds=3).invoke("files_list_orders", {})
    assert result["total_files"] == 1
    assert tried[:2] == ["fe80::1%7", "127.0.0.1"]


@pytest.mark.parametrize("after", [-0.01, 0.1])
async def test_an_error_around_the_deadline_is_a_timeout(sftp, monkeypatch, after):
    def connect(self, *args, **kwargs):  # what paramiko does when a handshake takes too long
        time.sleep(0.2 + after)
        raise paramiko.SSHException("No existing session")

    monkeypatch.setattr(paramiko.SSHClient, "connect", connect)
    with pytest.raises(AdapterError, match="timed out after 0.2s"):
        await _adapter(timeout_seconds=0.2).invoke("files_list_orders", {})


async def test_a_folder_with_too_many_entries_is_an_error(server, monkeypatch, root):
    monkeypatch.setattr(file_drop_adapter, "_MAX_ENTRIES", 2)
    for name in ("b.csv", "c.txt"):
        (root / "out/orders" / name).write_text("x")
    with pytest.raises(AdapterError, match="more than 2 entries"):
        await _for(server).invoke("files_list_orders", {})


# --- SFTP --------------------------------------------------------------------

_ED25519 = "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


@pytest.fixture()
def known_hosts(tmp_path, monkeypatch):
    path = tmp_path / "known_hosts"
    monkeypatch.setenv("KNOWN_HOSTS", str(path))
    return path


def _with_known_hosts() -> FileDropAdapter:
    return _adapter(host_key_env=None, known_hosts_env="KNOWN_HOSTS")


async def test_a_known_hosts_file_pins_the_server(sftp, known_hosts):
    known_hosts.write_text(f"# ours\n[127.0.0.1]:{sftp.port} {sftp.host_key_line}\n")
    assert (await _with_known_hosts().invoke("files_list_orders", {}))["total_files"] == 1


@pytest.mark.parametrize("name", ["other.example", "127.0.0.1"])
async def test_a_server_missing_from_known_hosts_is_refused(sftp, known_hosts, name):
    # A key for port 22 says nothing about another port.
    known_hosts.write_text(f"{name} {sftp.host_key_line}\n")
    with pytest.raises(AdapterError, match="has no key for"):
        await _with_known_hosts().invoke("files_list_orders", {})
    assert sftp.passwords_seen == []


@pytest.mark.parametrize("marker", ["@revoked", "@cert-authority"])
async def test_a_known_hosts_file_with_markers_is_refused(sftp, known_hosts, marker):
    line = f"[127.0.0.1]:{sftp.port} {sftp.host_key_line}"
    known_hosts.write_text(f"{line}\n{marker} {line}\n")
    with pytest.raises(AdapterError, match="not supported"):
        await _with_known_hosts().invoke("files_list_orders", {})
    assert sftp.passwords_seen == []


@pytest.mark.parametrize("same_type", [True, False])
async def test_a_changed_host_key_is_refused_before_login(sftp, monkeypatch, same_type):
    other = paramiko.ECDSAKey.generate()
    line = f"{other.get_name()} {other.get_base64()}" if same_type else f"ssh-ed25519 {_ED25519}"
    monkeypatch.setenv("DROP_HOST_KEY", line)
    message = "different host key" if same_type else "no host key of the configured type"
    with pytest.raises(AdapterError, match=message):
        await _adapter().invoke("files_list_orders", {})
    assert sftp.passwords_seen == []


async def test_known_hosts_with_other_keys_and_damaged_lines(sftp, known_hosts):
    name = f"[127.0.0.1]:{sftp.port}"
    old = paramiko.ECDSAKey.generate()
    lines = [
        "\ufeff# caf\u00e9 \u0141",
        f"{name} ssh-ed25519 {_ED25519}",
        f"{name} {old.get_name()} {old.get_base64()}",
        "other ssh-rsa AAAAB",
        "other 2048 35 123456",
        f"|1|abc {sftp.host_key_line}",
        f"|1|AAAA|BBBB {sftp.host_key_line}",
        f"{name}  {sftp.host_key_line}",
    ]
    known_hosts.write_text("\r\n".join(lines), encoding="utf-8")
    assert (await _with_known_hosts().invoke("files_list_orders", {}))["total_files"] == 1


async def test_an_rsa_host_key_among_others(sftp, monkeypatch):
    key = paramiko.RSAKey.generate(2048)
    sftp.more_host_keys = [key]
    monkeypatch.setenv("DROP_HOST_KEY", f"ssh-rsa {key.get_base64()} files.example")
    assert (await _adapter().invoke("files_list_orders", {}))["total_files"] == 1


async def test_keys_found_on_this_machine_are_not_tried(sftp, monkeypatch):
    options = {}
    connect = paramiko.SSHClient.connect

    def spy(self, *args, **kwargs):
        options.update(kwargs)
        return connect(self, *args, **kwargs)

    monkeypatch.setattr(paramiko.SSHClient, "connect", spy)
    await _adapter().invoke("files_list_orders", {})
    assert options["allow_agent"] is False
    assert options["look_for_keys"] is False


async def test_sftp_put_creates_its_temporary_file_exclusively(sftp):
    await _writable(sftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert sftp.open_flags[0] & os.O_EXCL


@pytest.mark.parametrize("value", ["SHA256:abc", "ssh-ed25519 not-base64!", "ssh-foo AAAA", "a b c"])
async def test_a_malformed_host_key_is_refused(sftp, monkeypatch, value):
    monkeypatch.setenv("DROP_HOST_KEY", value)
    with pytest.raises(AdapterError, match="must hold an SSH public key"):
        await _adapter().invoke("files_list_orders", {})
    assert sftp.passwords_seen == []


@pytest.mark.parametrize("passphrase", [None, "open sesame"])
@pytest.mark.parametrize("key_type", [paramiko.ECDSAKey, paramiko.RSAKey])
async def test_login_with_a_private_key(sftp, monkeypatch, tmp_path, passphrase, key_type):
    sftp.client_key = key_type.generate(*([2048] if key_type is paramiko.RSAKey else []))
    sftp.client_key.write_private_key_file(str(tmp_path / "id"), password=passphrase)
    monkeypatch.setenv("DROP_URL", f"sftp://agent@127.0.0.1:{sftp.port}")
    monkeypatch.setenv("DROP_KEY", str(tmp_path / "id"))
    monkeypatch.setenv("DROP_PASSPHRASE", passphrase or "unused")
    extra = {"private_key_passphrase_env": "DROP_PASSPHRASE"} if passphrase else {}
    adapter = _adapter(private_key_env="DROP_KEY", **extra)
    assert (await adapter.invoke("files_list_orders", {}))["total_files"] == 1
    if passphrase:
        with pytest.raises(AdapterError, match="set private_key_passphrase_env"):
            await _adapter(private_key_env="DROP_KEY").invoke("files_list_orders", {})
        monkeypatch.setenv("DROP_PASSPHRASE", "wrong")
        with pytest.raises(AdapterError, match="'DROP_KEY' could not be loaded"):
            await adapter.invoke("files_list_orders", {})


async def test_a_known_host_in_capitals(sftp, known_hosts, monkeypatch):
    monkeypatch.setenv("DROP_URL", f"sftp://agent:{PASSWORD}@LocalHost:{sftp.port}")
    known_hosts.write_text(f"[LOCALHOST]:{sftp.port} {sftp.host_key_line}\n")
    assert (await _with_known_hosts().invoke("files_list_orders", {}))["total_files"] == 1


async def test_a_session_that_ends_unnoticed_does_not_hang(sftp, monkeypatch):
    open_channel = paramiko.Transport.open_channel

    def unnoticed(self, *args, **kwargs):
        # paramiko's thread can fail while a channel opens, and still count as active.
        self.stop_thread()
        self.join(5)
        self.active = True
        monkeypatch.setattr(self, "_send_user_message", lambda message: None)
        rescue.append(threading.Timer(5, self.stop_thread))  # so that a hang fails the test
        rescue[0].start()
        return open_channel(self, *args, **kwargs)

    rescue = []

    monkeypatch.setattr(paramiko.Transport, "open_channel", unnoticed)
    call = asyncio.create_task(_adapter(timeout_seconds=0.5).invoke("files_list_orders", {}))
    done, _ = await asyncio.wait({call}, timeout=3)
    if not done:
        await asyncio.wait({call}, timeout=10)
    rescue[0].cancel()
    assert done
    with pytest.raises(AdapterError, match="timed out"):
        call.result()


async def test_a_connection_lost_after_the_login_is_not_called_a_second_factor(sftp, monkeypatch):
    connect = paramiko.SSHClient.connect

    def lost(self, *args, **kwargs):
        connect(self, *args, **kwargs)
        self.get_transport().stop_thread()

    monkeypatch.setattr(paramiko.SSHClient, "connect", lost)
    with pytest.raises(AdapterError, match="Could not connect"):
        await _adapter().invoke("files_list_orders", {})


async def test_a_connection_lost_during_login_is_not_called_a_refusal(sftp):
    sftp.drop_at_login = True
    with pytest.raises(AdapterError, match="closed the connection during the login"):
        await _adapter().invoke("files_list_orders", {})


@pytest.mark.parametrize("greeting", [b"SSH-2.0-stalled\r\n", b"Welcome\r\n"])
async def test_a_handshake_that_stalls_leaves_no_timer_behind(monkeypatch, greeting):
    monkeypatch.setenv("DROP_HOST_KEY", f"ssh-ed25519 {_ED25519}")
    before = set(threading.enumerate())
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def greet():
            conn, _ = listener.accept()
            conn.sendall(greeting)
            kept.append(conn)
            time.sleep(0.1)
            # The clock is set forward, which must not end the wait early.
            monkeypatch.setattr(time, "time", lambda: wall_clock() + 60)

        kept = []
        wall_clock = time.time
        threading.Thread(target=greet, daemon=True).start()
        monkeypatch.setenv("DROP_URL", f"sftp://a:b@127.0.0.1:{listener.getsockname()[1]}")
        with pytest.raises(AdapterError, match="timed out"):
            await _adapter(timeout_seconds=0.5).invoke("files_list_orders", {})
        time.sleep(0.1)
        new = set(threading.enumerate()) - before
        assert not [thread for thread in new if isinstance(thread, threading.Timer)]
        kept[0].close()


async def test_a_handshake_may_take_the_whole_timeout(sftp, monkeypatch):
    limits = []
    monkeypatch.setattr(
        paramiko.packet.Packetizer, "start_handshake", lambda self, timeout: limits.append(timeout)
    )
    await _adapter(timeout_seconds=20).invoke("files_list_orders", {})
    assert 20 in limits  # the test server has its own


async def test_a_server_silent_after_the_login_ends_at_the_timeout(sftp, monkeypatch):
    # On Windows a shutdown doesn't wake the thread that waits.
    monkeypatch.setattr(file_drop_adapter, "_shut_down", lambda sock: None)
    sftp.start_delay = 3
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _adapter(timeout_seconds=0.5).invoke("files_list_orders", {})
    assert time.monotonic() - started < 2


async def test_a_second_factor_after_the_key_is_named_without_asking_on_the_console(
    sftp, monkeypatch, tmp_path
):
    sftp.client_key, sftp.second_factor = paramiko.ECDSAKey.generate(), True
    sftp.client_key.write_private_key_file(str(tmp_path / "id"))
    monkeypatch.setenv("DROP_URL", f"sftp://agent@127.0.0.1:{sftp.port}")
    monkeypatch.setenv("DROP_KEY", str(tmp_path / "id"))
    with pytest.raises(AdapterError, match="wants a second factor"):
        await _adapter(private_key_env="DROP_KEY").invoke("files_list_orders", {})
    assert sftp.calls == []


async def test_a_second_factor_after_the_password_is_named(sftp):
    sftp.second_factor = True
    with pytest.raises(AdapterError, match="wants a second factor"):
        await _adapter().invoke("files_list_orders", {})


async def test_a_damaged_private_key_is_named(sftp, monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    whole = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    lines = whole.splitlines()
    monkeypatch.setenv("DROP_URL", f"sftp://agent@127.0.0.1:{sftp.port}")
    monkeypatch.setenv("DROP_KEY", str(tmp_path / "id"))
    for kept in range(1, len(lines)):
        (tmp_path / "id").write_bytes(b"\n".join(lines[:kept]) + b"\n")
        with pytest.raises(AdapterError, match="'DROP_KEY' could not be loaded"):
            await _adapter(private_key_env="DROP_KEY").invoke("files_list_orders", {})


def test_sftp_attributes_are_read_to_their_end():
    def block(flags, *numbers):
        message = paramiko.Message()
        message.add_int(flags)
        for add, number in numbers:
            getattr(message, add)(number)
        return message

    read = file_drop_adapter._SftpSession._attributes
    message = block(
        0x8000000F,
        ("add_int64", 5_000_000_000),
        *[("add_int", n) for n in (1000, 1000, 0o100644, 7, 8, 1)],
        *[("add_string", text) for text in ("name", "value", "next")],
    )
    message.rewind()
    assert read(message) == (5_000_000_000, 0o100644, 8)
    assert message.get_text() == "next"
    message = block(0x80000000, ("add_int", 0xFFFFFFFF))
    message.rewind()
    with pytest.raises(ValueError):  # at once, not after four billion rounds
        read(message)
    message = block(0x80000000, ("add_int", 200_000))
    message.add_bytes(bytes(8 * 200_000))
    message.rewind()
    started = time.monotonic()
    assert read(message) == (None, None, None)
    message = paramiko.Message()
    for _ in range(40_000):  # files in one reply
        message.add_int(0x80000000)
        message.add_int(1)
        message.add_int64(0)
    message.add_bytes(bytes(4_000_000))
    message.rewind()
    for _ in range(40_000):
        read(message)
    assert time.monotonic() - started < 5  # half a minute if each step copies the rest


def test_sftp_reads_a_long_reply_only_until_the_deadline():
    message = paramiko.Message()
    message.add_int(1000)
    for _ in range(1000):
        message.add_string(".")
        message.add_string("")
        message.add_int(0)
    replies = {
        paramiko.sftp.CMD_CLOSE: (paramiko.sftp.CMD_STATUS, b""),
        paramiko.sftp.CMD_OPENDIR: (paramiko.sftp.CMD_HANDLE, b"h"),
        paramiko.sftp.CMD_READDIR: (paramiko.sftp.CMD_NAME, None),
    }

    reads = []

    def request(kind, *_):
        reply, handle = replies[kind]
        if handle is None:
            if reads:
                raise EOFError
            reads.append(1)
            message.rewind()
            return reply, message
        opened = paramiko.Message()
        opened.add_string(handle)
        opened.rewind()
        return reply, opened

    calls = []

    def time_left():
        calls.append(1)
        if len(calls) == 10:
            raise TimeoutError
        return 1.0

    session = object.__new__(file_drop_adapter._SftpSession)
    session._sftp = types.SimpleNamespace(_request=request)
    session.time_left = time_left
    with pytest.raises(TimeoutError):
        list(session.entries("out"))


def test_ftp_data_connections_keep_the_zone_of_the_address():
    ftp = file_drop_adapter._Ftp()
    ftp.af, ftp.address, ftp.time_left = socket.AF_INET6, "fe80::1%7", lambda: 3.0
    ftp.sock = types.SimpleNamespace(getpeername=lambda: ("fe80::1", 21, 0, 7))
    ftp.sendcmd = lambda _: "229 passive (|||4242|)"
    assert ftp.makepasv() == ("fe80::1%7", 4242)
    assert ftp.timeout == 3.0


async def test_a_private_key_that_cannot_be_read_is_named(sftp, monkeypatch, tmp_path):
    def denied(*_, **__):
        raise PermissionError

    (tmp_path / "id").write_text("key")
    monkeypatch.setenv("DROP_URL", f"sftp://agent@127.0.0.1:{sftp.port}")
    monkeypatch.setenv("DROP_KEY", str(tmp_path / "id"))
    for kind in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        monkeypatch.setattr(kind, "from_private_key_file", denied)
    with pytest.raises(AdapterError, match="'DROP_KEY' could not be read: PermissionError"):
        await _adapter(private_key_env="DROP_KEY").invoke("files_list_orders", {})


async def test_sftp_needs_one_way_to_log_in(sftp, monkeypatch):
    with pytest.raises(AdapterError, match="not both"):
        await _adapter(private_key_env="DROP_KEY").invoke("files_list_orders", {})
    monkeypatch.setenv("DROP_URL", f"sftp://agent@127.0.0.1:{sftp.port}")
    with pytest.raises(AdapterError, match="either a password"):
        await _adapter().invoke("files_list_orders", {})
    monkeypatch.setenv("DROP_URL", f"sftp://127.0.0.1:{sftp.port}")
    with pytest.raises(AdapterError, match="username"):
        await _adapter().invoke("files_list_orders", {})


async def test_a_file_bigger_than_the_server_says_is_still_capped(sftp):
    sftp.wrong_sizes["a.csv"] = 1
    with pytest.raises(AdapterError, match="max_file_bytes"):
        await _for(sftp, {"max_file_bytes": 10}).invoke("files_read_orders", {"filename": "a.csv"})


async def test_sftp_name_that_is_not_utf8_does_not_hide_the_others(sftp):
    sftp.raw_name = b"caf\xe9.csv"
    adapter = _writable(sftp)
    listed = await adapter.invoke("files_list_orders", {})
    assert [f["filename"] for f in listed["files"]] == ["a.csv"]
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert (await adapter.invoke("files_read_orders", {"filename": "new.csv"}))["rows"] == ROWS


async def test_a_server_that_leaves_out_attributes(sftp):
    sftp.withheld = ("st_size",)
    adapter = _adapter()
    result = await adapter.invoke("files_list_orders", {})
    assert result["files"][0]["size_bytes"] is None
    assert (await adapter.invoke("files_read_orders", {"filename": "a.csv"}))["total_rows"] == 3
    sftp.withheld = ("st_mode",)
    with pytest.raises(AdapterError, match="which entries are regular files"):
        await adapter.invoke("files_list_orders", {})


async def test_sftp_put_notices_an_upload_that_was_not_stored(sftp, root):
    sftp.disk_full = True
    with pytest.raises(AdapterError, match="stored 0 of"):
        await _writable(sftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert _names(root / "out/orders") == ["a.csv"]


async def test_sftp_put_loses_a_race_for_the_name_cleanly(sftp, root):
    target = root / "out/orders/new.csv"
    sftp.on_rename = lambda _: target.write_text("theirs") and None
    with pytest.raises(AdapterError, match="refused to give the upload its final name"):
        await _writable(sftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert target.read_text() == "theirs"
    assert _names(root / "out/orders") == ["a.csv", "new.csv"]


async def test_sftp_connection_lost_during_the_rename_is_reported_as_unknown(sftp):
    sftp.on_rename = lambda _: "drop"
    with pytest.raises(AdapterError, match="may or may not have been delivered"):
        await _writable(sftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})


# --- FTP and FTPS --------------------------------------------------------------


async def test_ftp_credentials_are_refused_unless_allowed(ftp):
    adapter = _adapter("ftp", allow_insecure_credentials=False)
    with pytest.raises(AdapterError, match="allow_insecure_credentials"):
        await adapter.invoke("files_list_orders", {})
    assert ftp.commands == []


async def test_anonymous_ftp_needs_no_switch(ftp, monkeypatch):
    monkeypatch.setenv("DROP_URL", f"ftp://127.0.0.1:{ftp.port}")
    adapter = _adapter("ftp", allow_insecure_credentials=False)
    assert (await adapter.invoke("files_list_orders", {}))["total_files"] == 1


async def test_servers_without_mlsd(ftp, root):
    ftp.unsupported = {"MLSD"}
    ftp.links["link.csv"] = root / "out/secret.csv"
    (root / "out/orders/b c.csv").write_bytes(b"id,item\n")
    adapter = _writable(ftp)
    result = await adapter.invoke("files_list_orders", {})
    assert result["files"] == [
        {"filename": "a.csv", "size_bytes": 28, "modified": None},
        {"filename": "b c.csv", "size_bytes": 8, "modified": None},
    ]
    with pytest.raises(AdapterError, match="not a regular file"):
        await adapter.invoke("files_read_orders", {"filename": "link.csv"})
    with pytest.raises(AdapterError, match="already exists"):
        await adapter.invoke("files_put_orders", {"filename": "link.csv", "rows": ROWS})
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})


async def test_a_refused_mlsd_is_an_error_not_a_reason_to_try_list(ftp):
    ftp.mlsd_reply = "550 permission denied"
    with pytest.raises(AdapterError, match="failed on drop"):
        await _for(ftp).invoke("files_list_orders", {})
    assert "LIST" not in ftp.commands


async def test_mlsd_facts_can_contain_spaces(ftp, root):
    ftp.mlsd_lines = [
        "type=OS.unix=slink:/my docs/x.csv;size=1; n.csv",
        "Type=File;Size=28;Modify=20261224010203.123; b c; d.csv",
    ]
    adapter = _writable(ftp)
    with pytest.raises(AdapterError, match="already exists"):
        await adapter.invoke("files_put_orders", {"filename": "n.csv", "rows": ROWS})
    result = await adapter.invoke("files_list_orders", {})
    assert result["files"] == [
        {"filename": "b c; d.csv", "size_bytes": 28, "modified": "2026-12-24T01:02:03+00:00"}
    ]


@pytest.mark.parametrize("line", ["size=5;modify=20260101000000; a.csv", " a.csv", "a.csv"])
async def test_mlsd_without_types_is_an_error_not_an_empty_folder(ftp, line):
    ftp.mlsd_lines = [line]
    with pytest.raises(AdapterError, match="format this adapter doesn't know"):
        await _for(ftp).invoke("files_list_orders", {})


async def test_too_many_lines_are_refused_before_they_are_parsed(ftp, monkeypatch):
    monkeypatch.setattr(file_drop_adapter, "_MAX_ENTRIES", 5)
    ftp.mlsd_lines = ["x"] * 20
    with pytest.raises(AdapterError, match="more than 5 entries"):
        await _for(ftp).invoke("files_list_orders", {})


async def test_a_listing_that_is_too_long_is_an_error(ftp, monkeypatch):
    monkeypatch.setattr(file_drop_adapter, "_MAX_LISTING_BYTES", 20)
    with pytest.raises(AdapterError, match="too many to list"):
        await _for(ftp).invoke("files_list_orders", {})


async def test_iis_style_listing(ftp):
    ftp.unsupported = {"MLSD"}
    ftp.listing = [
        "12-23-26  09:15AM       <DIR>          sub.csv",
        "12-23-2026  21:15                   30 a.csv",
        "12-23-26  09:15AM                    7 two  words.csv",
    ]
    result = await _for(ftp).invoke("files_list_orders", {})
    assert [(f["filename"], f["size_bytes"]) for f in result["files"]] == [
        ("a.csv", 30),
        ("two  words.csv", 7),
    ]


@pytest.mark.parametrize("known", [[], ["-rw-r--r-- 1 0 0 30 Dec 23 12:00 b.csv"]])
async def test_a_listing_line_in_an_unknown_format_is_an_error(ftp, known):
    ftp.unsupported = {"MLSD"}
    ftp.listing = [*known, "ORDERS   PS  FB  80  27920  A.CSV"]
    with pytest.raises(AdapterError, match="format this adapter doesn't know"):
        await _for(ftp).invoke("files_list_orders", {})


async def test_owners_with_spaces_and_devices_in_a_listing(ftp):
    ftp.unsupported = {"MLSD"}
    ftp.listing = [
        "-rw-r--r--   1 bob Domain Users   30 Dec 23 12:00 a.csv",
        "crw-rw-rw- 1 root root 1, 3 Dec 23 12:00 null.csv",
        "-rw-r--r-- 1 501 1000 7 23 Dec 2025 b 12 Dec 23 12:00 c.csv",
    ]
    result = await _for(ftp).invoke("files_list_orders", {})
    assert [(f["filename"], f["size_bytes"]) for f in result["files"]] == [
        ("a.csv", 30),
        ("b 12 Dec 23 12:00 c.csv", 7),
    ]


@pytest.mark.parametrize("greeting_delay", [0.0, 0.7])
async def test_a_listing_that_trickles_in_ends_at_the_timeout(ftp, greeting_delay):
    ftp.unsupported, ftp.drip, ftp.greeting_delay = {"MLSD"}, True, greeting_delay
    before = threading.active_count()
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out after 1s"):
        await _for(ftp, timeout_seconds=1).invoke("files_list_orders", {})
    assert time.monotonic() - started < 2
    # The server's thread and the pool's may stay, and the adapter's must end.
    until = time.monotonic() + 5
    while threading.active_count() > before + 2 and time.monotonic() < until:
        time.sleep(0.02)
    assert threading.active_count() <= before + 2


async def test_a_connection_lost_as_sftp_starts_ends_at_the_timeout(sftp, monkeypatch):
    pending = paramiko.Channel._event_pending
    channels = []

    def lost_just_before(channel):
        channels.append(channel)
        sftp.drop_connections()
        channel.transport.join(5)
        pending(channel)  # forgets that the channel was closed

    monkeypatch.setattr(paramiko.Channel, "_event_pending", lost_just_before)
    rescue = threading.Timer(5, lambda: channels[0].event.set())  # or a failure would hang
    rescue.start()
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _adapter(timeout_seconds=1).invoke("files_list_orders", {})
    rescue.cancel()
    assert time.monotonic() - started < 4


async def test_a_channel_paramiko_leaves_open_ends_at_the_timeout(sftp, monkeypatch):
    receive, unlink, channels = paramiko.Channel.recv, paramiko.Channel._unlink, []

    def left_open(self, size):
        if not channels and not self.transport.server_mode:  # the test server uses paramiko too
            channels.append(self)
            self.transport.stop_thread()
            self.transport.join(5)
        return receive(self, size)

    monkeypatch.setattr(
        paramiko.Channel, "_unlink", lambda self: unlink(self) if self.transport.server_mode else None
    )
    monkeypatch.setattr(paramiko.Channel, "recv", left_open)
    rescue = threading.Timer(5, lambda: channels[0].in_buffer.close())  # or a failure would hang
    rescue.start()
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _adapter(timeout_seconds=1).invoke("files_list_orders", {})
    rescue.cancel()
    assert time.monotonic() - started < 4


async def test_a_put_that_is_late_before_the_rename_delivers_nothing(server, root, monkeypatch):
    request, sendcmd = paramiko.SFTPClient._request, ftplib.FTP.sendcmd

    def slow_request(self, kind, *args):
        reply = request(self, kind, *args)
        if kind == paramiko.sftp.CMD_LSTAT:
            time.sleep(2)
        return reply

    def slow_sendcmd(self, command):
        reply = sendcmd(self, command)
        if command.startswith("RNFR"):
            time.sleep(2)
        return reply

    monkeypatch.setattr(paramiko.SFTPClient, "_request", slow_request)
    monkeypatch.setattr(ftplib.FTP, "sendcmd", slow_sendcmd)
    # As in the moment before the connection is cut.
    for session in (file_drop_adapter._SftpSession, file_drop_adapter._FtpSession):
        monkeypatch.setattr(session, "abort", lambda self: None)
    with pytest.raises(AdapterError, match="timed out after 2s"):
        await _writable(server, timeout_seconds=2).invoke(
            "files_put_orders", {"filename": "n.csv", "rows": ROWS}
        )
    until = time.monotonic() + 5
    while _names(root / "out/orders") != ["a.csv"] and time.monotonic() < until:
        time.sleep(0.02)
    assert _names(root / "out/orders") == ["a.csv"]


@pytest.mark.parametrize("silent", ["login", "reply", "listing"])
async def test_an_ftp_server_that_goes_silent_late_ends_at_the_timeout(ftp, monkeypatch, silent):
    def slow_user(handler, name):
        time.sleep(1.5)
        handler.reply("331 password please")

    def half_a_reply(handler, name):
        time.sleep(1.5)
        handler.wfile.write(b"331 pass")
        time.sleep(3)

    def slow_listing(handler, _):
        handler._transfer(lambda conn: (time.sleep(1.5), conn.sendall(b"\r\n"), time.sleep(3)))

    handler = ftp.RequestHandlerClass
    if silent == "login":
        monkeypatch.setattr(handler, "do_user", slow_user)
        monkeypatch.setattr(handler, "do_pass", lambda *_: time.sleep(3))
    elif silent == "reply":
        monkeypatch.setattr(handler, "do_user", half_a_reply)
    else:
        monkeypatch.setattr(handler, "do_mlsd", slow_listing)
    # On Windows a shutdown doesn't wake the thread that waits.
    monkeypatch.setattr(file_drop_adapter, "_shut_down", lambda sock: None)
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _for(ftp, timeout_seconds=2).invoke("files_list_orders", {})
    assert time.monotonic() - started < 3


async def test_the_timeout_covers_the_name_lookup(server, monkeypatch):
    lookup = socket.getaddrinfo

    def slow_lookup(*args, **kwargs):
        time.sleep(1.5)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", slow_lookup)
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _for(server, timeout_seconds=0.5).invoke("files_list_orders", {})
    assert time.monotonic() - started < 1


async def test_an_unknown_host_is_an_adapter_error(server, monkeypatch):
    def unknown(*_, **__):
        raise socket.gaierror("unknown host")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    with pytest.raises(AdapterError, match="Could not connect to 127.0.0.1:.*gaierror"):
        await _for(server).invoke("files_list_orders", {})


async def test_a_dead_data_port_gets_only_the_time_that_is_left(ftp, monkeypatch):
    ftp.dead_data_port = True
    connect = socket.create_connection

    def dead(address, timeout=None, *args, **kwargs):
        if address[1] == ftp.port:
            return connect(address, timeout, *args, **kwargs)
        time.sleep(timeout)
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", dead)
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await _for(ftp, timeout_seconds=0.6).invoke("files_list_orders", {})
    assert time.monotonic() - started < 0.9


async def test_a_login_error_after_the_timeout_does_not_carry_the_password(ftp, monkeypatch):
    def login(self, user="", passwd="", acct=""):
        time.sleep(0.5)
        raise ftplib.error_temp(f"421 not you, {passwd}")

    monkeypatch.setattr(ftplib.FTP, "login", login)
    with pytest.raises(AdapterError, match="timed out") as info:
        await _for(ftp, timeout_seconds=0.3).invoke("files_list_orders", {})
    assert PASSWORD not in "".join(traceback.format_exception(info.value))


async def test_only_one_of_two_ftp_puts_of_a_name_wins(ftp, root):
    ftp.rename_delay = 0.3
    adapter = _writable(ftp)
    results = await asyncio.gather(
        *(
            adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
            for _ in range(3)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, dict) for result in results) == 1
    assert _names(root / "out/orders") == ["a.csv", "new.csv"]


async def test_a_name_that_is_not_utf8_does_not_hide_the_others(ftp):
    ftp.unsupported = {"MLSD"}
    line = "-rw-r--r-- 1 0 0 30 Dec 23 12:00 "
    ftp.listing = [line + "caf\udce9.csv", line + "a.csv"]
    result = await _for(ftp).invoke("files_list_orders", {})
    assert [f["filename"] for f in result["files"]] == ["a.csv"]


async def test_a_transfer_the_server_did_not_finish_is_an_error(ftp):
    ftp.cut_short = True
    with pytest.raises(AdapterError, match="failed on drop 'orders'"):
        await _for(ftp).invoke("files_read_orders", {"filename": "a.csv"})


async def test_ftp_put_checks_the_name_again_before_the_rename(ftp, root):
    target = root / "out/orders/new.csv"
    ftp.after_stor = lambda: target.write_text("theirs")
    with pytest.raises(AdapterError, match="already exists"):
        await _writable(ftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert target.read_text() == "theirs"
    assert _names(root / "out/orders") == ["a.csv", "new.csv"]


@pytest.mark.parametrize(
    "reply, error", [("421 closing", "Nothing was delivered"), ("200 what?", "failed on drop")]
)
async def test_a_rename_that_never_started_is_not_called_uncertain(ftp, root, monkeypatch, reply, error):
    monkeypatch.setattr(ftp.RequestHandlerClass, "do_rnfr", lambda handler, name: handler.reply(reply))
    monkeypatch.setattr(ftp.RequestHandlerClass, "do_rnto", lambda handler, name: renamed.append(name))
    renamed = []
    with pytest.raises(AdapterError, match=error):
        await _writable(ftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert renamed == [] and _names(root / "out/orders") == ["a.csv"]


@pytest.mark.parametrize("reply", ["553 no", "450 busy"])
async def test_ftp_rename_refused_or_cut_off(ftp, root, reply):
    ftp.refuse_rename = reply
    with pytest.raises(AdapterError, match="Nothing was delivered"):
        await _writable(ftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert _names(root / "out/orders") == ["a.csv"]
    ftp.refuse_rename = "421 closing"
    with pytest.raises(AdapterError, match="may or may not have been delivered"):
        await _writable(ftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    ftp.refuse_rename, ftp.drop_on_rename = "", True
    with pytest.raises(AdapterError, match="may or may not have been delivered"):
        await _writable(ftp).invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A throwaway self-signed certificate for 127.0.0.1, as (cert, key) paths."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("tls")
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(folder / "cert.pem"), str(folder / "key.pem")


@pytest.fixture()
def ftps(root, certificate, monkeypatch):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    server = FtpTestServer(root, tls=context)
    monkeypatch.setenv("DROP_URL", f"ftps://agent:{PASSWORD}@127.0.0.1:{server.port}")
    monkeypatch.setenv("DROP_CA", certificate[0])
    yield server
    server.stop()


async def test_ftps_encrypts_the_login_and_the_data(ftps):
    adapter = _writable_ftps()
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    result = await adapter.invoke("files_read_orders", {"filename": "new.csv"})
    assert result["rows"] == ROWS
    assert ftps.commands[0].startswith("AUTH TLS")
    assert ftps.commands.index("PROT P") < ftps.commands.index("MLSD")
    # vsftpd refuses data connections that don't resume the TLS session.
    assert ftps.sessions_reused and all(ftps.sessions_reused)


async def test_ftps_server_that_closes_the_data_connection_abruptly(ftps):
    ftps.abrupt_close = True
    adapter = _writable_ftps()
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": ROWS})
    assert (await adapter.invoke("files_read_orders", {"filename": "new.csv"}))["rows"] == ROWS


def _writable_ftps() -> FileDropAdapter:
    drops = [{**ORDERS, "write": True}]
    return _adapter("ftps", drops=drops, allow_write_operations=True, tls_ca_file_env="DROP_CA")


@pytest.mark.parametrize("silent", ["handshake", "handshake at the deadline", "close"])
async def test_an_ftps_server_that_goes_silent_late_ends_at_the_timeout(ftps, monkeypatch, silent):
    size = 16_000_000  # more than the sockets buffer

    def slow_auth(handler, _):
        time.sleep(1.5)
        handler.reply("234 go ahead")
        time.sleep(3)

    def slow_stor(handler, _):
        def receive(conn):
            time.sleep(1.5)
            left = size
            while left > 0 and (data := conn.recv(65536)):
                left -= len(data)
            time.sleep(3)

        handler._transfer(receive)

    getline = ftplib.FTP.getline

    def slow_getline(self):
        line = getline(self)
        if line.startswith("234"):
            time.sleep(0.6)
        return line

    if silent == "close":
        monkeypatch.setattr(ftps.RequestHandlerClass, "do_stor", slow_stor)
    else:
        monkeypatch.setattr(ftps.RequestHandlerClass, "do_auth", slow_auth)
    if silent == "handshake at the deadline":
        monkeypatch.setattr(ftplib.FTP, "getline", slow_getline)
    monkeypatch.setattr(file_drop_adapter, "_build_file", lambda *_: bytes(size))
    # On Windows a shutdown doesn't wake the thread that waits.
    monkeypatch.setattr(file_drop_adapter, "_shut_down", lambda sock: None)
    drop = {**ORDERS, "write": True, "max_file_bytes": size}
    adapter = _adapter(
        "ftps", drops=[drop], allow_write_operations=True, tls_ca_file_env="DROP_CA", timeout_seconds=2
    )
    started = time.monotonic()
    with pytest.raises(AdapterError, match="timed out"):
        await adapter.invoke("files_put_orders", {"filename": "n.csv", "rows": ROWS})
    assert time.monotonic() - started < 3


async def test_ftps_refuses_an_untrusted_certificate_before_login(ftps):
    with pytest.raises(AdapterError, match="could not be verified"):
        await _adapter("ftps").invoke("files_list_orders", {})
    assert ftps.commands == ["AUTH TLS"]


async def test_ftps_refuses_a_certificate_for_another_name(ftps, monkeypatch):
    monkeypatch.setenv("DROP_URL", f"ftps://agent:{PASSWORD}@localhost:{ftps.port}")
    with pytest.raises(AdapterError, match="could not be verified"):
        await _writable_ftps().invoke("files_list_orders", {})
    assert ftps.commands == ["AUTH TLS"]


async def test_ftps_explains_private_ca_without_key_usage_extension(root, tmp_path, monkeypatch):
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "legacy CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    srv_key = ec.generate_private_key(ec.SECP256R1())
    srv_name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(srv_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=False,
                crl_sign=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    ca_path = tmp_path / "ca.pem"
    srv_path = tmp_path / "server.pem"
    key_path = tmp_path / "server.key"
    ca_path.write_bytes(ca_cert.public_bytes(pem))
    srv_path.write_bytes(srv_cert.public_bytes(pem))
    key_path.write_bytes(
        srv_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(srv_path), str(key_path))
    server = FtpTestServer(root, tls=server_ctx)
    try:
        real_create_default_context = ssl.create_default_context
        seen_contexts: list[ssl.SSLContext] = []

        def strict_context(*args, **kwargs):
            ctx = real_create_default_context(*args, **kwargs)
            ctx.verify_flags |= ssl.VERIFY_X509_STRICT
            seen_contexts.append(ctx)
            return ctx

        monkeypatch.setattr(ssl, "create_default_context", strict_context)
        monkeypatch.setenv("DROP_URL", f"ftps://agent:{PASSWORD}@127.0.0.1:{server.port}")
        monkeypatch.setenv("DROP_CA", str(ca_path))

        with pytest.raises(AdapterError) as err:
            await _writable_ftps().invoke("files_list_orders", {})
        msg = str(err.value)
        assert "keyUsage" in msg
        assert "keyUsage = critical, keyCertSign, cRLSign" in msg
        assert ".pem" not in msg
        assert server.commands == ["AUTH TLS"]
        assert seen_contexts and (seen_contexts[-1].verify_flags & ssl.VERIFY_X509_STRICT)
    finally:
        server.stop()


async def test_ftps_never_falls_back_to_plain_ftp(ftp, monkeypatch):
    monkeypatch.setenv("DROP_URL", f"ftps://agent:{PASSWORD}@127.0.0.1:{ftp.port}")
    with pytest.raises(AdapterError, match="does not offer TLS"):
        await _adapter("ftps").invoke("files_list_orders", {})
    assert ftp.commands == ["AUTH TLS"]


# --- file formats --------------------------------------------------------------


async def _read(server, root, data: bytes, drop: dict) -> dict:
    (root / "out/orders/x.csv").write_bytes(data)
    return await _for(server, drop).invoke("files_read_orders", {"filename": "x.csv"})


async def test_csv_options(sftp, root):
    drop = {"delimiter": ";", "has_header": False, "encoding": "cp1252"}
    result = await _read(sftp, root, "1;f\u00fcr\n\n2;\"a\n;b\"\n".encode("cp1252"), drop)
    assert result["rows"] == [{"id": "1", "item": "f\u00fcr"}, {"id": "2", "item": "a\n;b"}]


async def test_csv_without_columns_uses_the_files_own_header(sftp, root):
    result = await _read(sftp, root, b"\xef\xbb\xbfa,b\n1,2\n", {"columns": []})
    assert (result["columns"], result["rows"]) == (["a", "b"], [{"a": "1", "b": "2"}])


async def test_csv_lines_that_do_not_fit_are_reported(sftp, root):
    result = await _read(sftp, root, b"id,item\n1,x\nTRAILER,1,30.00\n", {})
    assert (result["rows"], result["total_rows"]) == ([{"id": "1", "item": "x"}], 1)
    assert result["bad_rows"] == [{"line": 3, "values": ["TRAILER", "1", "30.00"]}]
    assert result["total_bad_rows"] == 1


@pytest.mark.parametrize(
    ("data", "drop", "message"),
    [
        (b'id,item\n1,"never closed\n2,x\n', {}, "not valid CSV"),
        (b"item,id\nx,1\n", {}, "doesn't match the configured columns"),
        (b"a,a\n1,2\n", {"columns": []}, "same column name twice"),
        (b"id,item\n1,caf\xe9\n", {}, "not valid utf-8"),
    ],
)
async def test_a_file_that_cannot_be_read_for_certain_is_refused(sftp, root, data, drop, message):
    with pytest.raises(AdapterError, match=message):
        await _read(sftp, root, data, drop)


async def test_csv_values_survive_a_round_trip(sftp):
    values = ["", " x ", "a,b", '"', 'a"b', "a\rb", "a\nb", "a\r\nb", "\t", "\u20ac", "v" * 200_000]
    adapter = _writable(sftp, {"columns": [{"name": "only"}]})
    rows = [{"only": value} for value in values]
    await adapter.invoke("files_put_orders", {"filename": "new.csv", "rows": rows})
    result = await adapter.invoke("files_read_orders", {"filename": "new.csv"})
    assert result["rows"] == rows


@pytest.mark.parametrize("value", ["a\0", "\x85", "\ufeffa"])
async def test_characters_that_would_not_survive_are_refused(value):
    drops = [{**ORDERS, "write": True}, {**STOCK, "write": True}]
    adapter = _adapter(drops=drops, allow_write_operations=True)
    for tool, row in (("orders", {"id": value, "item": ""}), ("daily_stock", {"sku": value, "qty": ""})):
        with pytest.raises(AdapterError, match="unsupported character"):
            await adapter.invoke(f"files_put_{tool}", {"filename": "n.csv", "rows": [row]})


async def test_ebcdic_lines_end_with_nel(sftp, root):
    (root / "out/stock/s.dat").write_bytes("BOLT   0042\x85NUT    0007\x85".encode("cp037"))
    adapter = _adapter(drops=[{**STOCK, "encoding": "cp037"}])
    result = await adapter.invoke("files_read_daily_stock", {"filename": "s.dat"})
    assert result["rows"] == [{"sku": "BOLT", "qty": "0042"}, {"sku": "NUT", "qty": "0007"}]


async def test_nel_is_an_ordinary_character_outside_ebcdic(sftp, root):
    result = await _read(sftp, root, "id,item\n1,a\x85b\n".encode(), {})
    assert result["rows"] == [{"id": "1", "item": "a\x85b"}]


async def test_fixed_width_round_trip(sftp, root):
    drops = [{**STOCK, "write": True, "line_ending": "crlf"}]
    adapter = _adapter(drops=drops, allow_write_operations=True)
    rows = [{"sku": "BOLT", "qty": "0042"}, {"sku": "", "qty": ""}, {"sku": "NUT M4", "qty": "7"}]
    await adapter.invoke("files_put_daily_stock", {"filename": "s.dat", "rows": rows})
    assert (root / "out/stock/s.dat").read_bytes() == b"BOLT   0042\r\n" + b" " * 11 + b"\r\nNUT M4 7   \r\n"
    result = await adapter.invoke("files_read_daily_stock", {"filename": "s.dat"})
    assert result["rows"] == rows
    assert "bad_rows" not in result


async def test_fixed_width_keeps_unusual_characters_inside_a_line(sftp, root):
    (root / "out/stock/s.dat").write_bytes(b"A\x0cB    0001\nSHORT\n\n")
    result = await _adapter().invoke("files_read_daily_stock", {"filename": "s.dat"})
    assert result["rows"] == [{"sku": "A\x0cB", "qty": "0001"}, {"sku": "SHORT", "qty": ""}]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"sku": "TOO LONG", "qty": "1"}, "Row 1: 'sku' is longer than its 6"),
        ({"sku": "A\nB", "qty": "1"}, "line break"),
    ],
)
async def test_fixed_width_values_that_would_shift_the_layout_are_refused(row, message):
    adapter = _adapter(drops=[{**STOCK, "write": True}], allow_write_operations=True)
    with pytest.raises(AdapterError, match=message):
        await adapter.invoke("files_put_daily_stock", {"filename": "s.dat", "rows": [row]})


@pytest.mark.parametrize(
    ("encoding", "value"),
    [("ascii", "\u20ac"), ("shift_jis", "\xa5100"), ("cp932", "\xa3100"), ("euc_kr", "\u3164")],
)
async def test_a_value_the_encoding_lacks_is_refused(encoding, value):
    """Shift JIS turns a yen sign into a backslash instead of failing."""
    drops = [{**ORDERS, "write": True, "encoding": encoding}]
    adapter = _adapter(drops=drops, allow_write_operations=True)
    with pytest.raises(AdapterError, match=f"can't be written as {encoding}"):
        await adapter.invoke(
            "files_put_orders", {"filename": "n.csv", "rows": [{"id": "1", "item": value}]}
        )


# --- errors and audit log --------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://a:b@host",
        "sftp://",
        "sftp://a:pw/x@host",
        "sftp://a:pw@host/folder",
        "sftp://a:pw@host:port",
        "sftp://a:pw@host:0",
        "sftp://a:pw#x@host",
        "sftp://a:pw\u2100@host",
        "sftp://a:pw@host?x",
    ],
)
async def test_a_bad_url_is_an_adapter_error_that_does_not_show_it(url, monkeypatch):
    monkeypatch.setenv("DROP_URL", url)
    with pytest.raises(AdapterError, match="DROP_URL") as info:
        await _adapter().invoke("files_list_orders", {})
    assert info.value.__context__ is None
    assert "pw" not in str(info.value)


@pytest.mark.parametrize("password", ["pw%0D%0Ax", "pw\udce9"])
async def test_a_password_that_cannot_be_sent_is_not_shown(ftp, monkeypatch, password):
    monkeypatch.setattr(
        FileDropAdapterSettings,
        "resolve_env",
        lambda *_: f"ftp://agent:{password}@127.0.0.1:{ftp.port}",
    )
    with pytest.raises(AdapterError, match="Could not connect to 127.0.0.1") as info:
        await _adapter("ftp").invoke("files_list_orders", {})
    assert "pw" not in "".join(traceback.format_exception(info.value))
    assert "codec" not in str(info.value)


async def test_unset_variables_and_unknown_tools_are_adapter_errors(sftp, monkeypatch):
    with pytest.raises(AdapterError, match="Unknown tool"):
        await _adapter().invoke("files_delete_orders", {})
    monkeypatch.delenv("DROP_HOST_KEY")
    with pytest.raises(AdapterError, match="'DROP_HOST_KEY' is not set"):
        await _adapter().invoke("files_list_orders", {})
    monkeypatch.delenv("DROP_URL")
    with pytest.raises(AdapterError, match="'DROP_URL' is not set"):
        await _adapter().invoke("files_list_orders", {})


async def test_nothing_listening_is_an_adapter_error(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    monkeypatch.setenv("DROP_URL", f"ftps://a:hidden@127.0.0.1:{port}")
    with pytest.raises(AdapterError, match=f"127.0.0.1:{port}") as info:
        await _adapter("ftps", timeout_seconds=5).invoke("files_list_orders", {})
    assert "hidden" not in str(info.value)


async def test_calls_through_the_server_are_audited_without_file_contents(sftp, tmp_path):
    audit = tmp_path / "audit.jsonl"
    config = {
        "url_env": "DROP_URL",
        "host_key_env": "DROP_HOST_KEY",
        "allow_write_operations": True,
        "drops": [{**ORDERS, "write": True}],
    }
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="file-drop-test"),
            adapters=[AdapterConfig(id="files", type="file_drop", config=config)],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit))),
        )
    )
    try:
        await app._dispatch("files_put_orders", {"filename": "new.csv", "rows": ROWS})
        content = await app._dispatch("files_read_orders", {"filename": "new.csv"})
        assert json.loads(content[0].text)["rows"] == ROWS
        for bad in ({"id": "1"}, {"id": "1", "item": 2}, {"id": "1", "item": "x", "extra": "y"}):
            with pytest.raises(ValueError):
                await app._dispatch("files_put_orders", {"filename": "n.csv", "rows": [bad]})
    finally:
        app.close()
    log = audit.read_text(encoding="utf-8")
    assert "tool_call_success" in log and "new.csv" in log
    assert "bolt" not in log and PASSWORD not in log

"""Loopback-only handshake stalls followed by a healthy backend on the same adapter."""

import asyncio
import select
import socket
import socketserver
import threading
import time
from contextlib import contextmanager

import pytest

from legacy2mcp.adapters.base import AdapterError


@contextmanager
def gated_backend(target):
    """Keep the first connection silent; relay subsequent connections after release."""
    healthy = threading.Event()
    received = threading.Event()
    stopping = threading.Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            if not healthy.is_set():
                received.set()
                stopping.wait(5)
                return
            try:
                with socket.create_connection(target, timeout=2) as upstream:
                    upstream.settimeout(1)
                    self.request.settimeout(1)
                    while not stopping.is_set():
                        ready, _, _ = select.select([self.request, upstream], [], [], 0.1)
                        for source in ready:
                            data = source.recv(65536)
                            if not data:
                                return
                            (upstream if source is self.request else self.request).sendall(data)
            except OSError:
                return

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        block_on_close = False

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], received, healthy
    finally:
        stopping.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def assert_stalled_then_recovers(adapter, tool, received, healthy):
    adapter.discover_tools()
    start = time.monotonic()
    with pytest.raises(AdapterError, match=r"(?i)timed out|timeout|could not connect"):
        asyncio.run(adapter.invoke(tool, {}))
    assert received.is_set()
    assert time.monotonic() - start < 3
    healthy.set()
    return asyncio.run(adapter.invoke(tool, {}))


def test_mqtt_silent_handshake_then_recovers(monkeypatch):
    pytest.importorskip("paho.mqtt")
    from legacy2mcp.adapters.mqtt_adapter import MqttAdapter
    from legacy2mcp.config import MqttAdapterSettings
    from tests.mock_mqtt_broker import MqttTestBroker

    broker = MqttTestBroker().start()
    broker.retained["plant/temp"] = b"71"
    try:
        with gated_backend(("127.0.0.1", broker.port)) as (port, received, healthy):
            monkeypatch.setenv("TEST_MQTT_URL", f"mqtt://127.0.0.1:{port}")
            settings = MqttAdapterSettings.model_validate({
                "url_env": "TEST_MQTT_URL", "timeout_seconds": 0.5, "wait_seconds": 0.5,
                "topics": [{"name": "temp", "topic": "plant/temp"}],
            })
            adapter = MqttAdapter("plant", settings)
            try:
                result = assert_stalled_then_recovers(adapter, "plant_latest_temp", received, healthy)
                assert result["count"] == 1
            finally:
                adapter.close()
    finally:
        broker.stop()


def test_opcua_silent_handshake_then_recovers(monkeypatch):
    pytest.importorskip("asyncua")
    from legacy2mcp.adapters.opcua_adapter import OpcUaAdapter
    from legacy2mcp.config import OpcUaAdapterSettings
    from tests.opcua_test_server import OpcUaTestServer

    backend = OpcUaTestServer().start()
    try:
        with gated_backend(("127.0.0.1", backend.port)) as (port, received, healthy):
            monkeypatch.setenv("TEST_OPCUA_URL", f"opc.tcp://127.0.0.1:{port}/test/")
            settings = OpcUaAdapterSettings.model_validate({
                "url_env": "TEST_OPCUA_URL", "timeout_seconds": 2,
                "nodes": [{"name": "temp", "node_id": "ns=2;s=Boiler.Temperature"}],
            })
            adapter = OpcUaAdapter("plant", settings)
            try:
                result = assert_stalled_then_recovers(adapter, "plant_read_temp", received, healthy)
                assert result["value"] == 71.5
            finally:
                adapter.close()
    finally:
        backend.stop()


@pytest.mark.parametrize("protocol", ["ftp", "sftp"])
def test_file_drop_silent_handshake_then_recovers(protocol, monkeypatch, tmp_path):
    pytest.importorskip("paramiko")
    from legacy2mcp.adapters.file_drop_adapter import FileDropAdapter
    from legacy2mcp.config import FileDropAdapterSettings
    from tests.file_drop_servers import FtpTestServer, SftpTestServer

    folder = tmp_path / "out" / "orders"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id,item\n1,bolt\n", encoding="utf-8")
    backend = FtpTestServer(tmp_path) if protocol == "ftp" else SftpTestServer(tmp_path)
    try:
        with gated_backend(("127.0.0.1", backend.port)) as (port, received, healthy):
            monkeypatch.setenv("TEST_DROP_URL", f"{protocol}://agent:s3cret-pass@127.0.0.1:{port}")
            options = {}
            if protocol == "ftp":
                options["allow_insecure_credentials"] = True
            else:
                monkeypatch.setenv("TEST_DROP_HOST_KEY", backend.host_key_line)
                options["host_key_env"] = "TEST_DROP_HOST_KEY"
            settings = FileDropAdapterSettings.model_validate({
                "protocol": protocol, "url_env": "TEST_DROP_URL", "timeout_seconds": 1,
                "drops": [{"name": "orders", "folder": "/out/orders", "patterns": ["*.csv"],
                           "format": "csv", "columns": [{"name": "id"}, {"name": "item"}]}],
                **options,
            })
            adapter = FileDropAdapter("files", settings)
            try:
                result = assert_stalled_then_recovers(adapter, "files_list_orders", received, healthy)
                assert result["total_files"] == 1
                assert result["files"][0]["filename"] == "a.csv"
            finally:
                adapter.close()
    finally:
        backend.stop()

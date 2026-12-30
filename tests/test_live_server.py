"""`serve_app` must be listening as soon as it returns, however slow the server's
name lookup is -- the race that made macOS CI time out (see tests/live_server.py)."""

from __future__ import annotations

import socket
import time

import requests
from flask import Flask

from tests.live_server import serve_app


def _app() -> Flask:
    app = Flask(__name__)
    app.add_url_rule("/ping", "ping", lambda: "pong")
    return app


def test_a_request_right_after_start_is_answered_even_with_a_slow_name_lookup(monkeypatch):
    real_getfqdn = socket.getfqdn

    def slow_getfqdn(name=""):
        time.sleep(1.5)  # a CI runner whose reverse DNS for 127.0.0.1 is slow
        return real_getfqdn(name)

    monkeypatch.setattr(socket, "getfqdn", slow_getfqdn)
    with serve_app(_app(), 0) as port:
        monkeypatch.setattr(socket, "getfqdn", real_getfqdn)
        response = requests.get(f"http://127.0.0.1:{port}/ping", timeout=1)
    assert response.text == "pong"


def test_the_port_is_released_afterwards():
    with serve_app(_app(), 0) as port:
        pass
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))

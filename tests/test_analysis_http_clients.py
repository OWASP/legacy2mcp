"""A request sent through a client object is the request it would be from the module function.

`session.post(...)` sends the same request as `requests.post(...)`, so a route that
writes through a client object has to be rated the way the direct call is, not as an
outbound call with an unknown method.
"""

from __future__ import annotations

import textwrap

from legacy2mcp.analysis.pipeline import run_analysis


def analyze(tmp_path, source):
    (tmp_path / "app.py").write_text(textwrap.dedent(source), encoding="utf-8")
    return run_analysis(tmp_path)


def risks(analysis):
    return {flow.name: flow.risk for flow in analysis.flows}


def test_session_post_is_a_write(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import requests

        app = Flask(__name__)

        @app.route("/sync", methods=["GET"])
        def sync():
            session = requests.Session()
            session.post("https://api.example.com/orders", json={})
            return "ok"
    ''')
    assert risks(analysis) == {"GET /sync": "high_risk"}


def test_client_delete_is_a_write(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import httpx

        app = Flask(__name__)

        @app.route("/purge", methods=["GET"])
        def purge():
            with httpx.Client() as client:
                client.delete("https://api.example.com/orders/1")
            return "ok"
    ''')
    assert risks(analysis) == {"GET /purge": "high_risk"}


def test_async_session_patch_is_a_write(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import aiohttp

        app = Flask(__name__)

        @app.route("/rename", methods=["GET"])
        async def rename():
            async with aiohttp.ClientSession() as session:
                await session.patch("https://api.example.com/orders/1")
            return "ok"
    ''')
    assert risks(analysis) == {"GET /rename": "high_risk"}


def test_reading_through_a_client_is_still_a_read(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import requests

        app = Flask(__name__)

        @app.route("/lookup", methods=["GET"])
        def lookup():
            session = requests.Session()
            return session.get("https://api.example.com/orders").text
    ''')
    assert risks(analysis) == {"GET /lookup": "read_only"}


def test_building_a_client_is_not_an_outbound_call(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import requests

        app = Flask(__name__)

        @app.route("/status", methods=["GET"])
        def status():
            session = requests.Session()
            return str(bool(session))
    ''')
    assert analysis.to_dict()["summary"]["side_effects"].get("http_out", 0) == 0
    assert risks(analysis) == {"GET /status": "read_only"}


def test_client_kept_on_an_attribute_is_still_a_client(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import requests

        app = Flask(__name__)


        class Store:
            def __init__(self):
                self.session = requests.Session()


        store = Store()


        @app.route("/purge", methods=["GET"])
        def purge():
            store.session.delete("https://api.example.com/orders/1")
            return "ok"
    ''')
    assert risks(analysis) == {"GET /purge": "high_risk"}
    assert analysis.to_dict()["summary"]["side_effects"] == {"http_out": 1}


def test_verb_in_a_keyword_is_read_like_a_positional_one(tmp_path):
    analysis = analyze(tmp_path, '''
        from flask import Flask
        import requests

        app = Flask(__name__)


        @app.route("/purge", methods=["GET"])
        def purge():
            requests.request(method="DELETE", url="https://api.example.com/orders/1")
            return "ok"
    ''')
    assert risks(analysis) == {"GET /purge": "high_risk"}

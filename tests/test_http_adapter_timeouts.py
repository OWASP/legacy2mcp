"""A stalled HTTP backend must not prevent the next call on the same adapter."""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from requests.exceptions import ConnectionError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.graphql_adapter import GraphQLAdapter
from legacy2mcp.adapters.rest_adapter import RestAdapter
from legacy2mcp.adapters.soap_adapter import SoapAdapter
from legacy2mcp.config import GraphQLAdapterSettings, RestAdapterSettings, SoapAdapterSettings

TIMEOUT = 0.25
# Release a broken client even if it ignores the configured timeout.
WATCHDOG = 5

WSDL = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
  xmlns:s="http://schemas.xmlsoap.org/wsdl/soap/" xmlns:t="urn:timeout-test"
  xmlns:x="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:timeout-test">
<types><x:schema targetNamespace="urn:timeout-test" elementFormDefault="qualified">
  <x:element name="Find"><x:complexType><x:sequence/></x:complexType></x:element>
  <x:element name="FindResponse"><x:complexType><x:sequence>
    <x:element name="found" type="x:string"/>
  </x:sequence></x:complexType></x:element>
</x:schema></types>
<message name="i"><part name="parameters" element="t:Find"/></message>
<message name="o"><part name="parameters" element="t:FindResponse"/></message>
<portType name="P"><operation name="Find"><input message="t:i"/>
  <output message="t:o"/></operation></portType>
<binding name="B" type="t:P"><s:binding transport="http://schemas.xmlsoap.org/soap/http"/>
  <operation name="Find"><s:operation soapAction=""/>
    <input><s:body use="literal"/></input><output><s:body use="literal"/></output>
  </operation></binding>
<service name="S"><port name="Po" binding="t:B"><s:address location="{url}"/>
  </port></service></definitions>"""

SOAP_RESPONSE = b"""<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/">
<e:Body><FindResponse xmlns="urn:timeout-test"><found>yes</found></FindResponse></e:Body>
</e:Envelope>"""


@pytest.fixture
def stalled_backend():
    received = threading.Event()
    healthy = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.respond()

        def respond(self):
            if not healthy.is_set():
                received.set()
                # Accept and read the request but send no HTTP response.
                release.wait(WATCHDOG)
                self.close_connection = True
                return
            if self.path == "/soap":
                body, content_type = SOAP_RESPONSE, "text/xml"
            elif self.path == "/graphql":
                body, content_type = b'{"data":{"found":"yes"}}', "application/json"
            else:
                body, content_type = b'{"found":"yes"}', "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received, healthy
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize("kind", [
    pytest.param(
        "soap",
        marks=pytest.mark.xfail(
            strict=True,
            raises=ConnectionError,
            reason="SOAP operation_timeout is not set; the bounded fixture closes the silent peer.",
        ),
    ),
    "rest",
    "graphql",
])
def test_http_timeout_then_same_adapter_recovers(kind, stalled_backend, tmp_path):
    base_url, received, healthy = stalled_backend
    if kind == "soap":
        wsdl = tmp_path / "service.wsdl"
        wsdl.write_text(WSDL.format(url=f"{base_url}/soap"), encoding="utf-8")
        adapter = SoapAdapter(
            "test", SoapAdapterSettings(wsdl_url=str(wsdl), timeout_seconds=TIMEOUT)
        )
        tool, expected = "test_Find", {"found": "yes"}
    elif kind == "rest":
        adapter = RestAdapter("test", RestAdapterSettings(
            base_url=base_url, timeout_seconds=TIMEOUT,
            endpoints=[{"name": "find", "method": "GET", "path": "/rest"}],
        ))
        tool, expected = "test_find", {"found": "yes"}
    else:
        pytest.importorskip("graphql")
        adapter = GraphQLAdapter("test", GraphQLAdapterSettings(
            url=f"{base_url}/graphql", timeout_seconds=TIMEOUT,
            operations=[{"name": "find", "query": "query Find { found }"}],
        ))
        tool, expected = "test_find", {"found": "yes"}

    try:
        adapter.discover_tools()
        started = time.monotonic()
        with pytest.raises(AdapterError, match=r"(?i)tim(?:e|ed)[ -]?out|timeout"):
            asyncio.run(adapter.invoke(tool, {}))
        elapsed = time.monotonic() - started
        assert received.is_set(), "the backend must have received the stalled request"
        assert elapsed < 2, f"configured timeout was not respected: {elapsed:.2f}s"
        healthy.set()
        assert asyncio.run(adapter.invoke(tool, {})) == expected
    finally:
        adapter.close()

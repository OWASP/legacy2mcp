"""Offline tests for XML attributes in SOAP tools (#572)."""

from __future__ import annotations

import asyncio
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import jsonschema
import pytest
from lxml import etree

from legacy2mcp.adapters.soap.adapter import SoapAdapter
from legacy2mcp.cli import main
from legacy2mcp.config import SoapAdapterSettings, load_config

WSDL = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/" xmlns:t="urn:t"
  xmlns:x="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:t">
<types><x:schema targetNamespace="urn:t" elementFormDefault="qualified">
<x:complexType name="Money"><x:simpleContent><x:extension base="x:decimal">
  <x:attribute name="currency" type="x:string" use="required"/>
</x:extension></x:simpleContent></x:complexType>
{types}
<x:element name="Find"><x:complexType><x:sequence>{fields}</x:sequence>{attributes}</x:complexType></x:element>
<x:element name="FindResponse"><x:complexType><x:sequence>
  <x:element name="total" type="t:Money"/><x:element name="note" type="x:string"/>
</x:sequence><x:attribute name="status" type="x:int"/></x:complexType></x:element>
</x:schema></types>
<message name="i"><part name="parameters" element="t:Find"/></message>
<message name="o"><part name="parameters" element="t:FindResponse"/></message>
<portType name="P"><operation name="Find">
  <input message="t:i"/><output message="t:o"/></operation></portType>
<binding name="B" type="t:P"><soap:binding transport="http://schemas.xmlsoap.org/soap/http"/>
<operation name="Find"><soap:operation soapAction=""/><input><soap:body use="literal"/></input>
<output><soap:body use="literal"/></output></operation></binding>
<service name="S"><port name="Po" binding="t:B"><soap:address location="{url}"/></port></service>
</definitions>"""

RESPONSE = b"""<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body>
<FindResponse xmlns="urn:t" status="7"><total currency="EUR">5</total><note>ok</note></FindResponse>
</e:Body></e:Envelope>"""

AMOUNT = '<x:element name="amount" type="t:Money"/>'
UNSENDABLE = "gr\u00f6\u00dfe"


@pytest.fixture
def service():
    """A local SOAP endpoint that records the XML of every request it's sent."""
    received: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
            body = etree.fromstring(self.rfile.read(int(self.headers["Content-Length"])), parser)
            text = etree.tostring(body.find(".//{urn:t}Find"), encoding="unicode")
            # Drop the namespace noise from elements; a prefix on an attribute stays.
            text = re.sub(r' xmlns:[\w-]+="[^"]*"', "", text)
            text = re.sub(r"(</?)ns0:", r"\1", text)
            received.append(text)
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(RESPONSE)))
            self.end_headers()
            self.wfile.write(RESPONSE)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/", received
    server.shutdown()
    server.server_close()


@pytest.fixture
def wsdl(tmp_path):
    def _write(fields="", types="", attributes="", url="http://127.0.0.1:9/"):
        path = tmp_path / "service.wsdl"
        path.write_text(WSDL.format(fields=fields, types=types, attributes=attributes, url=url), encoding="utf-8")
        return str(path)

    return _write


@pytest.fixture
def make(wsdl):
    adapters = []

    def _make(*args, **kwargs):
        adapter = SoapAdapter("s", SoapAdapterSettings(wsdl_url=wsdl(*args, **kwargs)))
        adapters.append(adapter)
        return adapter

    yield _make
    for adapter in adapters:
        adapter.close()


def input_schema(adapter: SoapAdapter) -> dict:
    (tool,) = adapter.discover_tools()
    return tool.input_schema


def call(adapter: SoapAdapter, schema: dict, arguments: dict) -> dict:
    jsonschema.validate(arguments, schema)
    return asyncio.run(adapter.invoke("s_Find", arguments))


def test_amount_with_a_currency_round_trip(make, service):
    url, received = service
    adapter = make(AMOUNT, url=url)
    schema = input_schema(adapter)
    amount = schema["properties"]["amount"]
    assert amount == {
        "type": "object",
        "properties": {"_value_1": {"type": "number"}, "currency": {"type": "string"}},
        "required": ["_value_1", "currency"],
        "additionalProperties": False,
    }
    with pytest.raises(jsonschema.ValidationError, match="'currency' is a required property"):
        jsonschema.validate({"_value_1": 5}, amount)

    result = call(adapter, schema, {"amount": {"_value_1": 5, "currency": "EUR"}})
    assert received == ['<Find><amount currency="EUR">5</amount></Find>']
    # Attributes of the reply come back too, on the root and on a field.
    assert result["status"] == 7
    assert result["total"] == {"_value_1": 5, "currency": "EUR"}


def test_output_schema_lists_attributes(make):
    (tool,) = make(AMOUNT).discover_tools()
    assert tool.output_schema["properties"]["status"] == {"type": "integer"}
    assert "currency" in tool.output_schema["properties"]["total"]["properties"]


def test_attribute_that_shares_an_element_name(make, service):
    url, received = service
    adapter = make(
        '<x:element name="currency" type="x:string"/>',
        attributes='<x:attribute name="currency" type="x:string"/>',
        url=url,
    )
    schema = input_schema(adapter)
    assert set(schema["properties"]) == {"currency", "attr__currency"}
    call(adapter, schema, {"currency": "element", "attr__currency": "attribute"})
    assert received == ['<Find currency="attribute"><currency>element</currency></Find>']


def test_optional_default_and_prohibited(make, service):
    url, received = service
    adapter = make(
        attributes='<x:attribute name="opt" type="x:int"/>'
        '<x:attribute name="unit" type="x:string" default="kg"/>'
        '<x:attribute name="old" type="x:string" use="prohibited"/>',
        url=url,
    )
    schema = input_schema(adapter)
    assert set(schema["properties"]) == {"opt", "unit"}
    assert "required" not in schema
    call(adapter, schema, {"opt": 3, "unit": "lb"})
    assert received == ['<Find opt="3" unit="lb"/>']


def test_fixed_is_sent_only_when_required(make, service):
    url, received = service
    types = (
        '<x:complexType name="Line"><x:sequence><x:element name="sku" type="x:string"/></x:sequence>'
        '<x:attribute name="active" type="x:boolean" use="required" fixed="false"/></x:complexType>'
    )
    adapter = make(
        '<x:element name="line" type="t:Line" maxOccurs="unbounded"/>'
        '<x:element name="extra" type="t:Line" minOccurs="0"/>',
        types,
        '<x:attribute name="version" type="x:string" use="required" fixed="1.0"/>'
        '<x:attribute name="hint" type="x:string" fixed="h"/>',
        url,
    )
    schema = input_schema(adapter)
    assert set(schema["properties"]) == {"line", "extra"}
    assert set(schema["properties"]["line"]["items"]["properties"]) == {"sku"}

    arguments = {"line": [{"sku": "a"}, {"sku": "b"}]}
    call(adapter, schema, arguments)
    assert received == [
        '<Find version="1.0"><line active="false"><sku>a</sku></line><line active="false"><sku>b</sku></line></Find>'
    ]
    assert arguments == {"line": [{"sku": "a"}, {"sku": "b"}]}  # the caller's dict is left alone


def test_complex_content_groups_refs_and_any_attribute(make, service):
    url, received = service
    types = """
    <x:attribute name="trace" type="x:string"/>
    <x:attributeGroup name="Inner"><x:attribute name="inner" type="x:int" use="required"/></x:attributeGroup>
    <x:attributeGroup name="Outer"><x:attributeGroup ref="t:Inner"/><x:attribute name="outer" type="x:string"/>
      <x:attribute name="v" type="x:string" use="required" fixed="2"/></x:attributeGroup>
    <x:complexType name="Base"><x:sequence><x:element name="id" type="x:string"/></x:sequence>
      <x:attribute name="kept" type="x:string"/><x:attribute name="dropped" type="x:string"/></x:complexType>
    <x:complexType name="Extended"><x:complexContent><x:extension base="t:Base">
      <x:attributeGroup ref="t:Outer"/><x:attribute ref="t:trace" use="required"/><x:anyAttribute/>
    </x:extension></x:complexContent></x:complexType>
    <x:complexType name="Restricted"><x:complexContent><x:restriction base="t:Base">
      <x:sequence><x:element name="id" type="x:string"/></x:sequence>
      <x:attribute name="dropped" type="x:string" use="prohibited"/>
    </x:restriction></x:complexContent></x:complexType>"""
    adapter = make(
        '<x:element name="e" type="t:Extended"/><x:element name="r" type="t:Restricted"/>', types, url=url
    )
    schema = input_schema(adapter)
    properties = schema["properties"]
    assert set(properties["e"]["properties"]) == {"id", "kept", "dropped", "inner", "outer", "trace"}
    assert set(properties["e"]["required"]) == {"id", "inner", "trace"}
    assert properties["e"]["additionalProperties"] is False
    assert set(properties["r"]["properties"]) == {"id", "kept"}

    call(adapter, schema, {"e": {"id": "1", "inner": 4, "trace": "x"}, "r": {"id": "2", "kept": "k"}})
    assert received == [
        '<Find><e inner="4" v="2" ns0:trace="x"><id>1</id></e><r kept="k"><id>2</id></r></Find>'
    ]


def test_inline_types_that_disagree_keep_the_argument(make):
    """zeep names both inline types `code`, so neither `fixed` can be trusted."""

    def code(fixed):
        return (
            '<x:element name="code"><x:complexType><x:attribute name="list" type="x:string" '
            f'use="required" {fixed}/></x:complexType></x:element>'
        )

    types = "".join(
        f'<x:complexType name="{name}"><x:sequence>{code(fixed)}</x:sequence></x:complexType>'
        for name, fixed in (("A", 'fixed="1"'), ("B", ""))
    )
    adapter = make('<x:element name="a" type="t:A"/><x:element name="b" type="t:B"/>', types)
    for field in input_schema(adapter)["properties"].values():
        assert field["properties"]["code"]["required"] == ["list"]


def test_type_that_extends_itself_through_a_group_terminates():
    from legacy2mcp.schema.xsd_attributes import XsdAttributes

    root = etree.fromstring(
        '<x:schema xmlns:x="http://www.w3.org/2001/XMLSchema" xmlns:t="urn:t" targetNamespace="urn:t">'
        '<x:attributeGroup name="G"><x:attributeGroup ref="t:G"/><x:attribute name="a" fixed="1"/></x:attributeGroup>'
        '<x:complexType name="T"><x:attributeGroup ref="t:G"/></x:complexType></x:schema>'
    )
    declared = XsdAttributes([root])
    assert declared.uses(etree.QName("urn:t", "T"))["a"].fixed == "1"
    assert declared.uses(etree.QName("urn:t", "Missing")) == {}
    assert declared.uses(None) == {}


@pytest.mark.parametrize("use", ["optional", "required"])
def test_unsendable_name_is_reported(wsdl, make, tmp_path, capsys, use):
    attributes = f'<x:attribute name="{UNSENDABLE}" type="x:string" use="{use}"/>'
    adapter = make(attributes=attributes)
    tools = adapter.discover_tools()
    report = adapter.operation_report()
    (note,) = report["attribute_notes"]["Find"]
    assert f"'{UNSENDABLE}'" in note
    if use == "required":
        assert tools == []
        assert report["hidden"]["unsupported_attribute"] == ["Find"]
    else:
        assert tools[0].input_schema["properties"] == {}
        assert report["exposed"] == ["Find"]

    out = tmp_path / "config.yaml"
    main(["init", "--wsdl-url", wsdl(attributes=attributes), "--out", str(out), "--no-html-report", "--no-chat"])
    assert f"#   - SOAP operation 'Find': {note}." in out.read_text(encoding="utf-8")
    assert load_config(str(out))
    capsys.readouterr()
    main(["inspect", "--config", str(out)])
    assert f"warning: operation 'Find': {note}." in capsys.readouterr().err


def test_required_fixed_attribute_does_not_need_a_valid_name(make, service):
    url, received = service
    adapter = make(attributes=f'<x:attribute name="{UNSENDABLE}" type="x:string" use="required" fixed="1"/>', url=url)
    call(adapter, input_schema(adapter), {})
    assert received == [f'<Find {UNSENDABLE}="1"/>']

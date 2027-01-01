"""Offline tests for xsd:choice in SOAP tools: the schema, the checks and the XML that is sent."""

from __future__ import annotations

import re

import pytest
import requests
import yaml

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.soap.adapter import SoapAdapter
from legacy2mcp.cli import main
from legacy2mcp.config import SoapAdapterSettings
from legacy2mcp.security.validation import ValidationError, validate_arguments

WSDL = """<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
  xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap/" xmlns:t="urn:t"
  xmlns:x="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:t">
<types><x:schema targetNamespace="urn:t" elementFormDefault="qualified">
<x:group name="Way"><x:choice>{card}{iban}</x:choice></x:group>
<x:element name="Pay"><x:complexType><x:sequence>{fields}</x:sequence></x:complexType></x:element>
<x:element name="PayResponse"><x:complexType><x:sequence>{reply}</x:sequence></x:complexType></x:element>
</x:schema></types>
<message name="i"><part name="parameters" element="t:Pay"/></message>
<message name="o"><part name="parameters" element="t:PayResponse"/></message>
<portType name="P"><operation name="Pay">
  <input message="t:i"/><output message="t:o"/></operation></portType>
<binding name="B" type="t:P"><soap:binding transport="http://schemas.xmlsoap.org/soap/http"/>
<operation name="Pay"><soap:operation soapAction=""/><input><soap:body use="literal"/></input>
<output><soap:body use="literal"/></output></operation></binding>
<service name="S"><port name="Po" binding="t:B"><soap:address location="http://127.0.0.1:9/"/></port></service>
</definitions>"""

RESPONSE = b"""<e:Envelope xmlns:e="http://schemas.xmlsoap.org/soap/envelope/"><e:Body>
<PayResponse xmlns="urn:t"><card>1</card><iban>2</iban></PayResponse></e:Body></e:Envelope>"""


def el(name: str, type_: str = "string", attrs: str = "") -> str:
    return f'<x:element name="{name}" type="x:{type_}" {attrs}/>'


def choice(*options: str, attrs: str = "") -> str:
    return f"<x:choice {attrs}>{''.join(options)}</x:choice>"


def seq(*parts: str, attrs: str = "") -> str:
    return f"<x:sequence {attrs}>{''.join(parts)}</x:sequence>"


def obj(name: str, content: str = "", attrs: str = "") -> str:
    return f'<x:element name="{name}" {attrs}><x:complexType>{content}</x:complexType></x:element>'


CARD_OR_IBAN = choice(el("card"), el("iban"))
REPEATED = choice(el("card"), el("iban"), attrs='maxOccurs="unbounded"')
CARD_CVV_OR_IBAN = choice(seq(el("card"), el("cvv")), el("iban"))
SHARED = (seq(el("card"), el("ref")), seq(el("iban"), el("ref")))


@pytest.fixture
def pay(tmp_path, monkeypatch):
    """Make the tool for `fields`, and a function that calls it and returns the XML it sent."""
    sent: list[bytes] = []

    def send(self, request, **kwargs):
        sent.append(request.body)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/xml"
        response._content = RESPONSE
        return response

    monkeypatch.setattr(requests.Session, "send", send)

    def make(fields: str, reply: str = el("card") + el("iban")):
        path = tmp_path / "pay.wsdl"
        path.write_text(WSDL.format(fields=fields, reply=reply, card=el("card"), iban=el("iban")))
        adapter = SoapAdapter("bank", SoapAdapterSettings(wsdl_url=str(path), allow_write_operations=True))
        [tool] = adapter.discover_tools()

        async def call(**arguments):
            sent.clear()
            validate_arguments(arguments, tool.input_schema, tool.name)
            result = await adapter.invoke(tool.name, arguments)
            xml = re.search(rb"Pay[^>]*?(?:/>|>(.*)</ns0:Pay>)", sent[0], re.S)
            return (xml.group(1) or b"").decode().replace("ns0:", ""), result

        return tool, call

    return make


@pytest.mark.parametrize(
    "fields, arguments, xml",
    [
        (CARD_OR_IBAN, {"card": "1"}, "<card>1</card>"),
        (CARD_OR_IBAN, {"iban": "2"}, "<iban>2</iban>"),
        (el("amount") + CARD_OR_IBAN, {"amount": "5", "iban": "2"}, "<amount>5</amount><iban>2</iban>"),
        ('<x:group ref="t:Way"/>', {"iban": "2"}, "<iban>2</iban>"),
        (CARD_CVV_OR_IBAN, {"card": "1", "cvv": "2"}, "<card>1</card><cvv>2</cvv>"),
        (CARD_CVV_OR_IBAN, {"iban": "3"}, "<iban>3</iban>"),
        (choice(el("cash"), CARD_OR_IBAN), {"iban": "2"}, "<iban>2</iban>"),
        (choice(el("cash"), seq(el("name"), CARD_OR_IBAN)), {"cash": "1"}, "<cash>1</cash>"),
        (choice(el("cash"), seq(el("name"), CARD_OR_IBAN)), {"name": "A", "card": "1"}, "<name>A</name><card>1</card>"),
        (CARD_OR_IBAN + choice(el("eur"), el("usd")), {"card": "1", "usd": "2"}, "<card>1</card><usd>2</usd>"),
        (choice(el("card"), el("iban"), attrs='minOccurs="0"'), {}, ""),
        (REPEATED, {"_value_1": [{"card": "1"}, {"iban": "2"}]}, "<card>1</card><iban>2</iban>"),
        (seq(el("k"), el("v"), attrs='maxOccurs="2"'), {"_value_1": [{"k": "a", "v": "b"}]}, "<k>a</k><v>b</v>"),
        (
            choice(*SHARED, attrs='maxOccurs="2"'),
            {"_value_1": [{"iban": "1", "ref": "r"}]},
            "<iban>1</iban><ref>r</ref>",
        ),
        (
            obj("part", CARD_OR_IBAN, 'maxOccurs="2"'),
            {"part": [{"card": "1"}, {"iban": "2"}]},
            "<part><card>1</card></part><part><iban>2</iban></part>",
        ),
        # Optional groups that are left out.
        (el("k") + seq(el("v"), attrs='minOccurs="0" maxOccurs="2"'), {"k": "a"}, "<k>a</k>"),
        (seq(el("k", attrs='minOccurs="0"'), CARD_OR_IBAN, attrs='minOccurs="0"'), {}, ""),
        # The options share an element, but zeep's pick is the right one.
        (choice(*SHARED), {"card": "1", "ref": "r"}, "<card>1</card><ref>r</ref>"),
        # zeep leaves these out of the request on its own: they are false in Python.
        (choice(el("qty", "int"), el("card")), {"qty": 0}, "<qty>0</qty>"),
        (choice(el("rate", "decimal"), el("card")), {"rate": 0}, "<rate>0</rate>"),
        (choice(el("all", "boolean"), el("card")), {"all": False}, "<all>false</all>"),
        (choice(el("note"), el("card")), {"note": ""}, "<note></note>"),
        (choice(obj("all"), el("card")), {"all": {}}, "<all/>"),
    ],
)
async def test_each_option_is_sent(pay, fields, arguments, xml):
    _, call = pay(fields)
    assert (await call(**arguments))[0] == xml


@pytest.mark.parametrize(
    "fields, arguments, error",
    [
        (CARD_OR_IBAN, {}, "give exactly one of: card; iban. Got: none of them."),
        (CARD_OR_IBAN, {"card": "1", "iban": "2"}, "give exactly one of: card; iban. Got: card, iban."),
        (CARD_CVV_OR_IBAN, {"card": "1"}, "give exactly one of: card and cvv; iban. Got: card."),
        (CARD_OR_IBAN + choice(el("eur"), el("usd")), {"card": "1"}, "give exactly one of: eur; usd."),
        (
            choice(el("card"), el("iban"), attrs='minOccurs="0"'),
            {"card": "1", "iban": "2"},
            "give at most one of: card; iban.",
        ),
        (REPEATED, {"_value_1": [{"card": "1"}, {}]}, "in _value_1[1], give exactly one of: card; iban."),
        (obj("part", CARD_OR_IBAN), {"part": {}}, "in part, give exactly one of: card; iban."),
        # zeep takes the first option that has one of the elements, or in a list, all of them.
        (choice(*SHARED), {"iban": "1", "ref": "r"}, "an earlier one (card and ref) also has ref"),
        (
            choice(el("cash"), seq(el("name"), choice(*SHARED))),
            {"name": "A", "iban": "1", "ref": "r"},
            "an earlier one (card and ref) also has ref",
        ),
        (
            choice(seq(el("card"), el("ref")), choice(el("ref"), el("iban")), attrs='maxOccurs="2"'),
            {"_value_1": [{"ref": "r"}]},
            "an earlier one (card and ref) also has ref",
        ),
    ],
)
async def test_a_choice_that_is_not_met_is_refused(pay, fields, arguments, error):
    _, call = pay(fields)
    with pytest.raises(AdapterError, match=re.escape(error)):
        await call(**arguments)


def test_schema_and_description_name_the_options(pay):
    tool, _ = pay(el("amount") + choice(seq(el("card"), el("cvv", attrs='minOccurs="0"')), el("iban")))
    assert tool.input_schema["required"] == ["amount"]
    assert set(tool.input_schema["properties"]) == {"amount", "card", "cvv", "iban"}
    assert tool.description.endswith("Give exactly one of: card and cvv (optional); iban.")
    # The Anthropic API rejects a tool with one of these at the top level.
    assert not {"oneOf", "anyOf", "allOf"} & set(tool.input_schema)


async def test_repeated_choice_is_a_list_in_the_request_and_the_result(pay):
    tool, call = pay(choice(el("card"), el("iban"), attrs='minOccurs="1" maxOccurs="2"'), reply=REPEATED)
    assert tool.input_schema["required"] == ["_value_1"]
    items = tool.input_schema["properties"]["_value_1"]
    assert (items["type"], items["minItems"], items["maxItems"]) == ("array", 1, 2)
    assert items["items"]["description"] == "Give exactly one of: card; iban."
    # zeep would send the first two and drop the third.
    with pytest.raises(ValidationError):
        await call(_value_1=[{"card": "1"}] * 3)
    _, result = await call(_value_1=[{"card": "1"}])
    assert result == {"_value_1": [{"card": "1"}, {"iban": "2"}]}
    assert tool.output_schema["properties"]["_value_1"]["type"] == "array"


CURRENCY = '<x:attribute name="currency" type="x:string"/>'
VERSION = '<x:attribute name="v" type="x:string" use="required" fixed="1"/>'


@pytest.mark.parametrize(
    "fields, arguments, xml",
    [
        # Elements and an attribute of one type.
        (
            obj("part", seq(CARD_OR_IBAN) + CURRENCY),
            {"part": {"iban": "2", "currency": "EUR"}},
            '<part currency="EUR"><iban>2</iban></part>',
        ),
        # An option that has only an attribute, given and left out.
        (choice(obj("cash", CURRENCY), el("card")), {"cash": {"currency": "EUR"}}, '<cash currency="EUR"/>'),
        (choice(obj("cash", CURRENCY), el("card")), {"cash": {}}, "<cash/>"),
        # A fixed attribute is added, also in an item of a repeated choice.
        (choice(obj("cash", VERSION), el("card")), {"cash": {}}, '<cash v="1"/>'),
        (
            choice(obj("cash", VERSION), el("card"), attrs='maxOccurs="2"'),
            {"_value_1": [{"card": "1"}, {"cash": {}}]},
            '<card>1</card><cash v="1"/>',
        ),
    ],
)
async def test_choice_works_together_with_attributes(pay, fields, arguments, xml):
    _, call = pay(fields)
    assert (await call(**arguments))[0] == xml


def shared_note(option: str, earlier: str, shared: str) -> str:
    return (
        f"the xsd:choice option '{option}' may not be sendable: zeep picks "
        f"the earlier option '{earlier}', which also has {shared}"
    )


SKIPPED = "not exposed, zeep can't reliably send an xsd:choice with a repeated group (card; iban) as an option"


@pytest.mark.parametrize(
    "fields, note",
    [
        (CARD_OR_IBAN, None),
        (choice(*SHARED), shared_note("iban and ref", "card and ref", "ref")),
        # In a list zeep picks the option with the most elements, so this one works.
        (choice(*SHARED, attrs='maxOccurs="2"'), None),
        (obj("part", choice(*SHARED), 'minOccurs="0"'), shared_note("iban and ref", "card and ref", "ref")),
        (choice(REPEATED, el("cash")), SKIPPED),
    ],
)
def test_unsendable_choice_is_reported(pay, tmp_path, capsys, fields, note):
    path = tmp_path / "pay.wsdl"
    path.write_text(WSDL.format(fields=fields, reply=el("ok"), card=el("card"), iban=el("iban")))
    adapter = SoapAdapter("bank", SoapAdapterSettings(wsdl_url=str(path), allow_write_operations=True))
    tools = adapter.discover_tools()
    report = adapter.operation_report()
    assert report["input_notes"] == adapter.input_notes() == ({"Pay": [note]} if note else {})
    assert len(tools) == (note != SKIPPED)
    assert report["hidden"]["unsupported_choice"] == (["Pay"] if note == SKIPPED else [])

    out = tmp_path / "config.yaml"
    main(["init", "--wsdl-url", str(path), "--out", str(out), "--no-html-report", "--no-chat"])
    todo = f"#   - SOAP operation 'Pay': {note}."
    assert (todo in out.read_text(encoding="utf-8")) == bool(note)
    settings = {"wsdl_url": str(path), "allow_write_operations": True}
    out.write_text(yaml.safe_dump({"adapters": [{"id": "bank", "type": "soap", "config": settings}]}), encoding="utf-8")
    capsys.readouterr()
    main(["inspect", "--config", str(out)])
    assert (f"warning: operation 'Pay': {note}." in capsys.readouterr().err) == bool(note)


def test_reply_with_a_repeated_choice_as_an_option_does_not_hide_the_operation(pay):
    tool, _ = pay(CARD_OR_IBAN, reply=choice(REPEATED, el("cash")))
    assert tool.output_schema["properties"]["_value_1"]["type"] == "array"

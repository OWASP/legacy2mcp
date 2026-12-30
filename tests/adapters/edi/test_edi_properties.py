"""Property-based tests for the EDI X12 / UN/EDIFACT parser.

Whatever the delimiters and wherever a file is cut, the parser must return
exactly what was written or raise `AdapterError`: never another exception, and
never part of a document as if it were all of it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.edi.adapter import EdiAdapter, parse_edi_document
from legacy2mcp.config import EdiAdapterSettings

FIXTURES = {
    path.name: path.read_text(encoding="utf-8")
    for path in sorted((Path(__file__).parents[2] / "fixtures" / "edi").iterdir())
}

# The information separators (0x1c-0x1f) are real EDI delimiters, and Python's
# str.strip() treats them as whitespace.
DELIMITERS = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~\x1c\x1d\x1e\x1f"
TEXT = "ABCxyz019 \u00e9\u20ac"
EDIFACT_TAGS = ("BGM", "DTM", "NAD", "LIN", "MOA", "QTY", "FTX")
X12_TAGS = ("BEG", "BIG", "BSN", "TDS", "N1", "PO1", "IT1", "CTT", "REF")
# Listed characters: an open st.text() is slow to start on a fresh checkout.
NOISE = TEXT + DELIMITERS + "\x00\x1a\t\r\n\ufeff\u2028\U0001f600"

Segment = tuple[str, list[Any]]


def _messages(tags: tuple[str, ...], alphabet: str) -> st.SearchStrategy[list[list[Segment]]]:
    """One to three messages of up to five segments, with simple and composite elements."""
    value = st.text(alphabet=alphabet, max_size=6)
    element = st.one_of(value, st.lists(value, min_size=2, max_size=3))
    segment = st.tuples(st.sampled_from(tags), st.lists(element, max_size=5))
    return st.lists(st.lists(segment, max_size=5), min_size=1, max_size=3)


def _without(chars: str) -> str:
    return "".join(ch for ch in TEXT + DELIMITERS if ch not in chars)


@st.composite
def edifact_documents(draw) -> tuple[str, list[list[Segment]]]:
    """An EDIFACT interchange and the segments of each message in it."""
    with_una = draw(st.booleans())
    if with_una:
        component, element, release, terminator = draw(
            st.lists(st.sampled_from(DELIMITERS), min_size=4, max_size=4, unique=True)
        )
        if draw(st.booleans()):
            release = " "  # no release character
    else:
        component, element, release, terminator = ":+?'"
    special = component + element + terminator
    # Without a release character a delimiter cannot appear in the data.
    alphabet = _without(special) if release == " " else TEXT + DELIMITERS
    messages = draw(_messages(EDIFACT_TAGS, alphabet))
    newline = draw(st.sampled_from(("", "\n", "\r\n")))

    def escape(value: str) -> str:
        if release == " ":
            return value
        return "".join(release + ch if ch in special + release else ch for ch in value)

    def write(tag: str, elements: list[Any]) -> str:
        fields = [
            component.join(map(escape, el)) if isinstance(el, list) else escape(el)
            for el in elements
        ]
        return element.join([tag, *fields]) + terminator + newline

    text = f"UNA{component}{element}.{release} {terminator}{newline}" if with_una else ""
    text += write("UNB", [["UNOC", "3"], ["BUYER", "14"], ["SELLER", "14"], ["261201", "1200"], "42"])
    for number, segments in enumerate(messages, 1):
        text += write("UNH", [str(number), ["ORDERS", "D", "96A", "UN"]])
        text += "".join(write(tag, elements) for tag, elements in segments)
        text += write("UNT", [str(len(segments) + 2), str(number)])
    return text + write("UNZ", [str(len(messages)), "42"]), messages


@st.composite
def x12_documents(draw) -> tuple[str, list[list[Segment]]]:
    """An X12 interchange and the segments of each transaction set in it."""
    element, component, terminator = draw(
        st.lists(st.sampled_from(DELIMITERS), min_size=3, max_size=3, unique=True)
    )
    if draw(st.booleans()):
        terminator = "\n"
    # X12 has no release character: a delimiter cannot appear in the data.
    messages = draw(_messages(X12_TAGS, _without(element + component + terminator)))
    newline = "" if terminator == "\n" else draw(st.sampled_from(("", "\n", "\r\n")))

    def write(tag: str, elements: list[Any]) -> str:
        fields = [component.join(el) if isinstance(el, list) else el for el in elements]
        return element.join([tag, *fields]) + terminator + newline

    text = write("ISA", [
        "00", " " * 10, "00", " " * 10, "ZZ", "SENDER".ljust(15), "ZZ", "RECEIVER".ljust(15),
        "261201", "1200", "U", "00401", "000000042", "0", "P", component,
    ])
    text += write("GS", ["PO", "SENDER", "RECEIVER", "20261201", "1200", "1", "X", "004010"])
    for number, segments in enumerate(messages, 1):
        text += write("ST", ["850", str(number)])
        text += "".join(write(tag, elements) for tag, elements in segments)
        text += write("SE", [str(len(segments) + 2), str(number)])
    text += write("GE", [str(len(messages)), "1"])
    return text + write("IEA", ["1", "000000042"]), messages


DOCUMENTS = st.one_of(edifact_documents(), x12_documents())


def _segments(parsed: dict[str, Any]) -> list[list[Segment]]:
    return [
        [(seg["tag"], seg["elements"]) for seg in tx["segments"]]
        for tx in parsed["transaction_sets"]
    ]


def _parse_or_adapter_error(text: str, expected_format: str = "auto") -> dict[str, Any] | None:
    """The parsed document, or None for `AdapterError`; anything else fails the test."""
    try:
        parsed = parse_edi_document(text, expected_format)
    except AdapterError:
        return None
    json.dumps(parsed)
    assert parsed["interchange"] and parsed["transaction_sets"]
    return parsed


@settings(max_examples=50, deadline=1_000)
@given(document=edifact_documents())
def test_edifact_reads_back_what_was_written(document):
    text, messages = document
    parsed = parse_edi_document(text)
    assert _segments(parsed) == messages
    assert parsed["interchange"]["sender_id"] == "BUYER"
    assert parsed["interchange"]["control_reference"] == "42"


@settings(max_examples=50, deadline=1_000)
@given(document=x12_documents())
def test_x12_reads_back_what_was_written(document):
    text, messages = document
    parsed = parse_edi_document(text)
    assert _segments(parsed) == messages
    assert parsed["interchange"]["sender_id"] == "SENDER"
    assert parsed["interchange"]["control_number"] == "000000042"


@settings(max_examples=15, deadline=2_000)
@given(document=DOCUMENTS)
def test_document_cut_at_any_position_is_never_partly_returned(document):
    text, messages = document
    for cut in range(len(text)):
        parsed = _parse_or_adapter_error(text[:cut])
        assert parsed is None or _segments(parsed) == messages, text[:cut]


@pytest.mark.parametrize("name", FIXTURES)
def test_message_without_its_closing_segment_is_rejected(name):
    """The next message or trailer must not silently replace the open one."""
    lines = FIXTURES[name].splitlines(keepends=True)
    opening, closing = ("ST", "SE") if name.endswith(".x12") else ("UNH", "UNT")
    start = next(i for i, line in enumerate(lines) if line.startswith(opening))
    end = next(i for i, line in enumerate(lines) if line.startswith(closing))
    with pytest.raises(AdapterError, match="unclosed"):
        parse_edi_document("".join(lines[:end] + lines[start:]))
    with pytest.raises(AdapterError, match="unclosed"):
        parse_edi_document("".join(lines[:end] + lines[end + 1:]))


@pytest.mark.parametrize("name", FIXTURES)
def test_fixture_cut_at_every_position_is_never_partly_returned(name):
    text = FIXTURES[name]
    complete = _segments(parse_edi_document(text))
    for cut in range(len(text)):
        parsed = _parse_or_adapter_error(text[:cut])
        assert parsed is None or _segments(parsed) == complete, text[:cut]


@pytest.mark.parametrize("name", FIXTURES)
@pytest.mark.parametrize("expected_format", ["auto", "x12", "edifact"])
def test_fixture_without_its_interchange_header_is_rejected(name, expected_format):
    text = FIXTURES[name]
    body = text[text.index("\nGS*" if name.endswith(".x12") else "\nUNH+") + 1:]
    una = text[:9] if text.startswith("UNA") else ""
    for headless in (body, una + body):
        with pytest.raises(AdapterError):
            parse_edi_document(headless, expected_format)


@settings(max_examples=50, deadline=1_000)
@given(document=edifact_documents())
def test_edifact_without_its_una_header_is_rejected_or_complete(document):
    text, messages = document
    una = ""
    if text.startswith("UNA"):
        una = text[3:5] + text[8]
        text = text[9:].lstrip("\r\n")
    # Without UNA the default delimiters apply; other delimiters must not half-parse.
    parsed = _parse_or_adapter_error(text)
    if parsed is not None:
        # Only another release character can go unnoticed: nothing else shows it.
        assert una in ("", ":+'")
        assert len(parsed["transaction_sets"]) == len(messages)


@st.composite
def damaged_documents(draw) -> str:
    """A fixture or generated document with pieces cut out, repeated or inserted."""
    text = draw(st.one_of(st.sampled_from(list(FIXTURES.values())), DOCUMENTS.map(lambda doc: doc[0])))
    for _ in range(draw(st.integers(1, 4))):
        start = draw(st.integers(0, len(text)))
        end = min(len(text), start + draw(st.integers(0, 40)))
        operation = draw(st.sampled_from(("cut", "delete", "repeat", "insert")))
        if operation == "cut":
            text = text[:start]
        elif operation == "delete":
            text = text[:start] + text[end:]
        elif operation == "repeat":
            text = text[:end] + text[start:]
        else:
            text = text[:start] + draw(st.text(alphabet=NOISE, max_size=10)) + text[start:]
    return text


@settings(max_examples=100, deadline=1_000)
@given(text=damaged_documents(), expected_format=st.sampled_from(("auto", "x12", "edifact")))
def test_damaged_document_parses_or_raises_adapter_error(text, expected_format):
    _parse_or_adapter_error(text, expected_format)


@settings(max_examples=50, deadline=1_000)
@given(
    header=st.sampled_from(("", "ISA", "UNA", "UNB", "UNA:+.? '", FIXTURES["po_850.x12"][:106])),
    text=st.one_of(st.text(alphabet=NOISE, max_size=200), st.text(alphabet="UNBHTZSAEIG*~:+?'\n 01", max_size=300)),
    expected_format=st.sampled_from(("auto", "x12", "edifact")),
)
def test_arbitrary_text_parses_or_raises_adapter_error(header, text, expected_format):
    _parse_or_adapter_error(header + text, expected_format)


# ------------------------------------------------------------ fixed examples

PO, INVOICE = FIXTURES["po_850.x12"], FIXTURES["invoice_810.x12"]
ORDERS, INVOIC = FIXTURES["orders.edifact"], FIXTURES["invoic.edifact"]


def _drop(text: str, tag: str) -> str:
    return "".join(line for line in text.splitlines(keepends=True) if not line.startswith(tag))


@pytest.mark.parametrize("name", [name for name in FIXTURES if name.endswith(".x12")])
def test_isa_header_missing_any_one_character_never_gives_wrong_data(name):
    text = FIXTURES[name]
    complete = _segments(parse_edi_document(text))
    for at in range(106):
        parsed = _parse_or_adapter_error(text[:at] + text[at + 1:])
        assert parsed is None or _segments(parsed) == complete, at


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (PO.replace("*", "A"), "malformed ISA"),
        (_drop(PO, "IEA") + INVOICE, "missing IEA"),
        (PO + INVOICE.replace("*", "|"), "outside an ISA/IEA"),
        (PO + INVOICE.replace("*P*:", "*P*>"), "different delimiters"),
        (PO + _drop(INVOICE, "ISA"), "outside an ISA/IEA"),
        (PO + "IS", "outside an ISA/IEA"),
        (PO.replace("SE*8*0001", "SE*8*0002"), "SE control number"),
        (PO.replace("IEA*1*000000001", "IEA*1*000000002"), "IEA control number"),
        (_drop(ORDERS, "UNZ") + INVOIC, "missing UNZ"),
        (ORDERS + "UNA|*.? ~" + INVOIC.translate(str.maketrans(":+'", "|*~")), "different delimiters"),
        (ORDERS + _drop(INVOIC, "UNB"), "missing UNB/UNH"),
        (ORDERS.replace("UNT+8+MSG001", "UNT+8+MSG002"), "UNT reference"),
        (ORDERS.replace("UNZ+1+ORDREF01", "UNZ+1+ORDREF02"), "UNZ reference"),
        (_drop(ORDERS, "UNA").replace(":", "|"), "UNH message identifier"),
        (ORDERS.replace("UNA:+.? '", "UNA:+.?'"), "truncated UNA"),
        (ORDERS.replace("UNA:+.? '", "UNA++.? '"), "repeats a delimiter"),
        *((_drop(PO, "SE").replace("GE*1*1~", f"{tag}*1*1~"), "missing SE")
          for tag in ("ISA", "GS", "ST", "GE", "IEA")),
        *((_drop(ORDERS, "UNT").replace("UNZ+", f"{tag}+"), "missing UNT")
          for tag in ("UNB", "UNG", "UNH", "UNE", "UNZ")),
    ],
)
def test_damaged_envelope_is_rejected(text, error):
    with pytest.raises(AdapterError, match=error):
        parse_edi_document(text)


@pytest.mark.parametrize(
    ("text", "count"),
    [(PO + INVOICE, 2), (ORDERS + ORDERS, 2), (INVOIC + ORDERS, 2),
     (PO + "\x1a", 1), (ORDERS + "\r\n\x00\x00", 1),
     (PO.replace("IEA*1*000000001", "IEA*1*1"), 1)],
)
def test_joined_or_padded_files_are_still_read(text, count):
    assert len(parse_edi_document(text)["transaction_sets"]) == count


def test_control_character_as_edifact_release_character():
    text = ORDERS.replace("UNA:+.? '", "UNA:+.\x1c '").replace("?'", "\x1c'")
    assert _segments(parse_edi_document(text)) == _segments(parse_edi_document(ORDERS))


@pytest.mark.parametrize("encoding", ["hex_codec", "rot_13", "undefined"])
def test_unusable_encoding_is_an_adapter_error(tmp_path, encoding):
    (tmp_path / "po.x12").write_text(PO, encoding="utf-8")
    folder = {"name": "inbound", "path": str(tmp_path), "encoding": encoding}
    adapter = EdiAdapter("edi", EdiAdapterSettings(folders=[folder]))
    with pytest.raises(AdapterError, match="Could not decode"):
        asyncio.run(adapter.invoke("edi_get_document", {"folder": "inbound", "filename": "po.x12"}))

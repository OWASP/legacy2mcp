"""The shared COBOL copybook parser and field codecs (#586).

Known byte patterns are written out in hex, so the decoder is checked against the
format and not only against our own encoder."""

from __future__ import annotations

from decimal import Decimal

import pytest

from legacy2mcp.copybook import (
    CopybookError,
    FieldValueError,
    check_encoding,
    decode_record,
    encode_record,
    parse_copybook,
)

CUSTOMER = """\
000100* A comment line, with the sequence area filled in                CUST0001
000200 01  CUSTOMER-REC.                                                CUST0002
000300     05  CUST-ID             PIC 9(6).                            CUST0003
000400     05  CUST-NAME           PIC X(10).                           CUST0004
000500     05  CUST-ADDR.                                               CUST0005
000600         10  CITY            PIC X(8) VALUE 'N/A. NONE'.          CUST0006
000700         10  FILLER          PIC X(2).                            CUST0007
000800         10  ZIP             PIC 9(5) COMP.                       CUST0008
000900     05  CUST-STATUS         PIC X.                               CUST0009
001000         88  ACTIVE          VALUE 'A'.                           CUST0010
001100         88  CLOSED          VALUES ARE 'C' 'X'.                  CUST0011
001200     05  BALANCE             PIC S9(7)V99 COMP-3.                 CUST0012
001300     05  MONTHLY             PIC S9(3)V99                         CUST0013
001400                             OCCURS 3 TIMES INDEXED BY MX.        CUST0014
001500     05  ORDERS              OCCURS 2 TIMES.                      CUST0015
001600         10  SKU             PIC X(3).                            CUST0016
001700         10  QTY             PIC S9(4) BINARY.                    CUST0017
"""


def one(clause: str, name: str = "F"):
    return parse_copybook(f"01 REC.\n  05 {name} {clause}.\n")


def decode(clause: str, hex_bytes: str, encoding: str = "cp037"):
    values, errors = decode_record(one(clause), bytes.fromhex(hex_bytes), encoding)
    return values["F"], errors


# --- layout -------------------------------------------------------------------


def test_layout_of_a_fixed_format_copybook():
    book = parse_copybook(CUSTOMER)
    assert book.name == "CUSTOMER-REC"
    assert [(f.name, f.kind, f.offset, f.length, f.occurs) for f in book.fields] == [
        ("CUST-ID", "zoned", 0, 6, None),
        ("CUST-NAME", "text", 6, 10, None),
        ("CUST-ADDR.CITY", "text", 16, 8, None),
        ("CUST-ADDR.ZIP", "binary", 26, 4, None),
        ("CUST-STATUS", "text", 30, 1, None),
        ("BALANCE", "packed", 31, 5, None),
        ("MONTHLY", "zoned", 36, 5, 3),
        ("ORDERS", "group", 51, 5, 2),
    ]
    assert [(f.name, f.offset, f.length) for f in book.fields[-1].fields] == [("SKU", 0, 3), ("QTY", 3, 2)]
    assert book.length == 61


@pytest.mark.parametrize(("clause", "length"), [
    ("PIC S9(4) COMP", 2), ("PIC 9(5) COMP-4", 4), ("PIC S9(9) BINARY", 4), ("PIC S9(10) COMP", 8),
    ("PIC S9(18) USAGE IS COMPUTATIONAL", 8), ("PIC S9(5) COMP-3", 3), ("PIC S9(6) PACKED-DECIMAL", 4),
    ("PIC S999V99", 5), ("PICTURE IS X(3)X", 4), ("PIC 9(3) USAGE DISPLAY", 3), ("PIC V99", 2),
    ("COMP-3 PIC S9(7)V99", 5),
])
def test_field_lengths(clause, length):
    assert one(clause).length == length


def test_a_copybook_without_level_01_keeps_its_group_names():
    book = parse_copybook("       05 A.\n          10 B PIC X.\n       05 C PIC X.\n")
    assert [f.name for f in book.fields] == ["A.B", "C"]


def test_a_level_01_that_is_one_field():
    assert [(f.name, f.length) for f in parse_copybook("01 LINE-REC PIC X(80).").fields] == [("LINE-REC", 80)]


def test_usage_on_a_group_applies_to_its_fields():
    book = parse_copybook("01 R.\n 05 AMOUNTS COMP-3.\n  10 A PIC S9(5).\n  10 B PIC S9(3).\n")
    assert [(f.kind, f.length) for f in book.fields] == [("packed", 3), ("packed", 2)]


def test_fields_in_a_filler_group_are_kept():
    book = parse_copybook("01 R.\n 05 A PIC X.\n 05 FILLER.\n  10 B PIC X.\n  10 PIC X(4).\n 05 C PIC X.\n")
    assert [(f.name, f.offset) for f in book.fields] == [("A", 0), ("B", 1), ("C", 6)]


def test_free_format_lower_case_and_inline_comments():
    book = parse_copybook("01 rec. *> the record\n  05 a pic x(2). 05 b pic 9(3)\n     comp-3.\n")
    assert [(f.name, f.kind, f.offset) for f in book.fields] == [("A", "text", 0), ("B", "packed", 2)]


@pytest.mark.parametrize(("text", "message"), [
    ("01 R.\n 05 A PIC X.\n 05 B REDEFINES A PIC 9.", "line 3: REDEFINES on B"),
    ("01 R.\n 05 N PIC 9.\n 05 A PIC X OCCURS 1 TO 5 TIMES DEPENDING ON N.", "line 3: OCCURS DEPENDING ON"),
    ("01 R.\n 05 N PIC 9.\n 05 A PIC X OCCURS 5 DEPENDING ON N.", "OCCURS DEPENDING ON"),
    ("01 R.\n 05 N PIC 9.\n 05 A PIC X OCCURS 5 INDEXED BY I DEPENDING ON N.", "OCCURS DEPENDING ON"),
    ("01 R.\n 05 A PIC X OCCURS 0 TIMES.", "whole number of 1 or more"),
    ("01 R.\n 05 A COMP-1.", "COMP-1 on A"),
    ("01 R.\n 05 A PIC 9 USAGE COMP-5.", "USAGE COMP-5 on A"),
    ("01 R.\n 05 A PIC S9(4) COMP SYNC.", "SYNC on A"),
    ("01 R.\n 05 A PIC S9(4) SIGN LEADING SEPARATE.", "SIGN on A"),
    ("01 R.\n 05 A PIC ZZ9.99.", "PIC ZZ9.99 on A"),
    ("01 R.\n 05 A PIC S9(3)P(2).", r"PIC S9\(3\)P\(2\) on A"),
    ("01 R.\n 05 A PIC S.", "must have 1 to 31 digits"),
    ("01 R.\n 05 A PIC 9(32).", "must have 1 to 31 digits"),
    ("01 R.\n 05 A PIC 9(19) COMP.", "must have 1 to 18 digits"),
    ("01 R.\n 05 A PIC X(0).", "no characters"),
    ("01 R.\n 05 A PIC X COMP-3.", "can't be COMP-3"),
    ("01 R.\n 05 A.", "no PIC and no fields"),
    ("01 R.\n 05 A PIC X.\n  10 B PIC X.", "can't contain other fields"),
    ("01 R.\n 05 A.\n  10 B PIC X.\n  07 C PIC X.", "line 4: level 07 doesn't match"),
    ("01 R.\n 05 A PIC X.\n01 S.\n 05 B PIC X.", r"line 3: a second record \(S\)"),
    ("01 R.\n 05 A PIC X.\n 05 A PIC X.", "two fields named A"),
    ("01 R.\n 05 FILLER OCCURS 2.\n  10 A PIC X.", "a repeated group needs a name"),
    ("01 R.\n 05 G COMP-3.\n  10 A PIC 9 COMP.", "inside a COMP-3 group"),
    ("01 R.\n 05 A PIC X.\n 66 B RENAMES A.", "RENAMES"),
    ("77 A PIC X.", "level 77"),
    ("01 R.\n COPY OTHER.", "COPY isn't expanded"),
    ("01 R.\n 05 :TAG:-A PIC X.", "REPLACING placeholders"),
    ("01 R.\n 05 A PIC X", "doesn't end with a period"),
    ("01 R.\n 05 A PIC X VALUE 'oops.", "isn't closed"),
    ("01 R.\n 05 FILLER PIC X.", "only FILLER"),
    ("       hello world.", "expected a level number"),
    ("", "no fields"),
    ("      *nothing but a comment", "no fields"),
    ("       01 R.\n      -    05 A PIC X.", "line 2: continuation lines"),
    ("       01 R.\n" + "           05 A PIC S9(5)".ljust(66) + "  COMP-3.", "line 2: the text runs past column 72"),
])
def test_what_is_refused(text, message):
    with pytest.raises(CopybookError, match=message):
        parse_copybook(text)


# --- decoding known bytes -----------------------------------------------------


@pytest.mark.parametrize(("clause", "raw", "value"), [
    ("PIC S9(5) COMP-3", "12345C", 12345),
    ("PIC S9(5) COMP-3", "12345D", -12345),
    ("PIC 9(5) COMP-3", "12345F", 12345),
    ("PIC S9(4) COMP-3", "01234C", 1234),
    ("PIC S9(3)V99 COMP-3", "00005D", Decimal("-0.05")),
    ("PIC S9(3)V99 COMP-3", "00000D", Decimal("0.00")),
    ("PIC S9(3)", "F1F2C3", 123),
    ("PIC S9(3)", "F1F2D3", -123),
    ("PIC S9(3)", "F1F2F3", 123),
    ("PIC 9V99", "F1F2F3", Decimal("1.23")),
    ("PIC S9(4) COMP", "FFFE", -2),
    ("PIC 9(4) COMP", "FFFE", 65534),
    ("PIC S9(7)V99 COMP", "FFFFFF85", Decimal("-1.23")),
    ("PIC S9(18) COMP", "0DE0B6B3A763FFFF", 999999999999999999),
    ("PIC X(5)", "C1C2404040", "AB"),
    ("PIC X(3)", "000000", ""),
    ("PIC X(3)", "404040", ""),
])
def test_ebcdic_values(clause, raw, value):
    got, errors = decode(clause, raw)
    assert (got, errors) == (value, [])
    assert type(got) is type(value)
    assert str(got) == str(value)  # the number of decimals too, and no "-0.00"


@pytest.mark.parametrize(("text", "value"), [
    ("12C", 123), ("12L", -123), ("12{", 120), ("12}", -120), ("123", 123), ("12s", -123), ("12p", -120),
])
def test_ascii_overpunch(text, value):
    assert decode("PIC S9(3)", text.encode().hex(), "ascii") == (value, [])


@pytest.mark.parametrize(("clause", "raw", "encoding", "note"), [
    ("PIC S9(5) COMP-3", "404040", "cp037", "F isn't a valid packed decimal (COMP-3)"),
    ("PIC S9(5) COMP-3", "1234AC", "cp037", "F isn't a valid packed decimal (COMP-3)"),
    ("PIC S9(5) COMP-3", "123456", "cp037", "F isn't a valid packed decimal (COMP-3)"),
    ("PIC S9(4) COMP-3", "91234C", "cp037", "F isn't a valid packed decimal (COMP-3)"),
    ("PIC 9(5) COMP-3", "12345D", "cp037", "F has a minus sign, but its PIC has no S"),
    ("PIC 9(3)", "404040", "cp037", "F isn't a valid zoned decimal"),
    ("PIC S9(3)", "F1C2C3", "cp037", "F isn't a valid zoned decimal"),
    ("PIC S9(3)", "F1F2FA", "cp037", "F isn't a valid zoned decimal"),
    ("PIC S9(3)", "202020", "ascii", "F isn't a valid zoned decimal"),
    ("PIC S9(3)", "7B3233", "ascii", "F isn't a valid zoned decimal"),
    ("PIC X(2)", "41E9", "ascii", "F isn't valid ascii text"),
])
def test_invalid_values_become_none_with_a_note(clause, raw, encoding, note):
    assert decode(clause, raw, encoding) == (None, [note])


def test_notes_say_which_occurrence():
    book = parse_copybook("01 R.\n 05 L OCCURS 2.\n  10 Q PIC 9 OCCURS 2.\n")
    values, errors = decode_record(book, bytes.fromhex("F1F240F4"), "cp037")
    assert values == {"L": [{"Q": [1, 2]}, {"Q": [None, 4]}]}
    assert errors == ["L[1].Q[0] isn't a valid zoned decimal"]


def test_a_record_of_another_length_is_refused():
    with pytest.raises(FieldValueError, match="2 bytes, but the copybook describes 3"):
        decode_record(one("PIC X(3)"), b"\x40\x40", "cp037")


# --- encoding and round trips ---------------------------------------------------

VALUES = {
    "CUST-ID": 42, "CUST-NAME": "José", "CUST-ADDR.CITY": "Hyderaba", "CUST-ADDR.ZIP": 50001, "CUST-STATUS": "A",
    "BALANCE": Decimal("-1234567.89"), "MONTHLY": [Decimal("0.01"), Decimal("-999.99"), Decimal("0.00")],
    "ORDERS": [{"SKU": "AB", "QTY": -5}, {"SKU": "", "QTY": 9999}],
}


@pytest.mark.parametrize("encoding", ["cp037", "cp500", "cp1140", "latin-1", "cp1252"])
def test_round_trip(encoding):
    book = parse_copybook(CUSTOMER)
    record = encode_record(book, VALUES, encoding)
    assert len(record) == book.length
    assert decode_record(book, record, encoding) == (VALUES, [])


def test_encoding_writes_the_expected_bytes():
    assert encode_record(one("PIC S9(3)V99"), {"F": "-1.5"}, "cp037").hex() == "f0f0f1f5d0"
    assert encode_record(one("PIC S9(3)V99"), {"F": "-1.5"}, "ascii") == b"0015}"
    assert encode_record(one("PIC S9(4) COMP-3"), {"F": 1234}, "cp037").hex() == "01234c"
    assert encode_record(one("PIC 9(3) COMP-3"), {"F": 1}, "cp037").hex() == "001f"


def test_31_digits_stay_exact():
    value = Decimal("-12345678901234567890123456789.01")
    for clause in ("PIC S9(29)V99", "PIC S9(29)V99 COMP-3"):
        book = one(clause)
        values, _ = decode_record(book, encode_record(book, {"F": value}, "cp037"), "cp037")
        assert str(values["F"]) == str(value)


@pytest.mark.parametrize(("clause", "value", "message"), [
    ("PIC S9(3)V99", 1.5, "never a float"),
    ("PIC S9(3)", True, "never a float"),
    ("PIC S9(3)", "abc", "needs a number"),
    ("PIC S9(3)", "NaN", "needs a number"),
    ("PIC S9(3)", 1000, "more digits"),
    ("PIC S9(3)", "1e999999999", "more digits"),
    ("PIC S9(3)V99", "1.005", "more decimals"),
    ("PIC 9(3)", -1, "can't be negative"),
    ("PIC X(3)", "abcd", "longer than"),
    ("PIC X(3)", 5, "needs text"),
    ("PIC X(3)", "あ", "doesn't have"),
    ("PIC X OCCURS 2", ["a"], "needs a list of 2"),
])
def test_values_that_do_not_fit_are_refused(clause, value, message):
    with pytest.raises(FieldValueError, match=message):
        encode_record(one(clause), {"F": value}, "cp037")


def test_missing_and_unknown_fields_are_refused():
    with pytest.raises(FieldValueError, match="F is missing"):
        encode_record(one("PIC X"), {}, "cp037")
    with pytest.raises(FieldValueError, match="no field G"):
        encode_record(one("PIC X"), {"F": "a", "G": "b"}, "cp037")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "shift_jis", "hex", "nope"])
def test_encodings_that_are_refused(encoding):
    with pytest.raises(ValueError):
        check_encoding(encoding)

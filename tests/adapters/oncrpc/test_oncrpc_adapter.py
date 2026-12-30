"""The ONC RPC adapter, offline: an in-process fake server and the bytes captured
from a real rpcgen C server and client (see fixtures/oncrpc/README.md)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import socket
import struct
import time
import zlib
from pathlib import Path

import jsonschema
import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.oncrpc import adapter as oncrpc_adapter
from legacy2mcp.adapters.oncrpc.adapter import OncRpcAdapter, _result_bytes, is_read
from legacy2mcp.adapters.oncrpc.xdr import Definition, XdrError, decode, encode, json_schema
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    OncRpcAdapterSettings,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter
from tests.mock_oncrpc_service import LAST, FakeRpcServer, accepted, record, with_xid

FIXTURES = Path(__file__).parents[2] / "fixtures" / "oncrpc"
BILLING = str(FIXTURES / "billing.x")
CAPTURED = json.loads((FIXTURES / "captured.json").read_text(encoding="utf-8"))
MULTI = """
struct money { hyper minor; int cur; };
program MULTI_PROG {
    version MULTI_VERS {
        int ADD_CHARGE(string, int, money, bool) = 1;
        int SUM(int, int) = 2;
    } = 1;
} = 0x20000122;
"""
PROCEDURES = [
    "GET_BALANCE", "LOOKUP_ACCOUNT", "LIST_ACCOUNTS", "POST_PAYMENT", "GET_ACCOUNT_COUNT",
    "GET_STATEMENT", "GET_ECHO", "GET_LONG_STATEMENT",
]  # fmt: skip


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def captured(name: str, side: str) -> bytes:
    entry = CAPTURED[name][side]
    if "zlib_base64" in entry:
        return zlib.decompress(base64.b64decode(entry["zlib_base64"]))
    return bytes.fromhex(entry["hex"])


ADDRESS = {"street": "9 Ledger Rd", "city": "Pune", "zip": 411001}
PAYMENT = {
    "id": "ACC-1001", "amount": "2500", "cur": "INR", "ref": b64(b"REF00001"),
    "signature": b64(bytes([1, 2, 3, 4, 5])),
    "method": {"kind": 2, "bank_ref": b64(b"\xaa\xbb\xcc")},
    "memo": "march invoice", "receipt_addr": ADDRESS, "send_receipt": True,
}  # fmt: skip
# The arguments billing_client.c passed, by capture name.
CLIENT_ARGUMENTS = {
    "GET_BALANCE": ("GET_BALANCE", {"arg": "ACC-1001"}),
    "LOOKUP_ACCOUNT": ("LOOKUP_ACCOUNT", {"arg": "ACC-1001"}),
    "LIST_ACCOUNTS": ("LIST_ACCOUNTS", {"limit": 2, "prefix": "ACC"}),
    "POST_PAYMENT": ("POST_PAYMENT", PAYMENT),
    "POST_PAYMENT_void_arm": (
        "POST_PAYMENT",
        {
            "id": "ACC-1001", "amount": "-1", "cur": "INR", "ref": b64(b"REF00001"),
            "signature": PAYMENT["signature"], "method": {"kind": 3}, "memo": None,
            "send_receipt": False,
        },
    ),  # fmt: skip
    "GET_ACCOUNT_COUNT": ("GET_ACCOUNT_COUNT", {}),
    "GET_STATEMENT": ("GET_STATEMENT", {"arg": 40}),
}


def adapter(port: int | None, procedures=PROCEDURES, definition: str = BILLING, **settings):
    listed = [p if isinstance(p, dict) else {"name": p} for p in procedures]
    made = OncRpcAdapter(
        "billing",
        OncRpcAdapterSettings(
            host="127.0.0.1",
            port=port,
            definition=definition,
            procedures=listed,
            **{
                "program": "BILLING_PROG",
                "version": "BILLING_VERS",
                "allow_write_operations": True,
                "timeout_seconds": 3,
                **settings,
            },
        ),
    )
    made.tools = {t.name: t for t in made.discover_tools()}
    return made


def call(made: OncRpcAdapter, procedure: str, arguments: dict):
    return asyncio.run(made.invoke(f"billing_{procedure}", arguments))


def replay(name: str):
    return lambda request: with_xid(captured(name, "reply"), request.xid)


def answer(result: bytes = b"", **reply):
    return lambda request: record(accepted(request.xid, result, **reply))


# -- the captures -------------------------------------------------------------


@pytest.mark.parametrize("name", CLIENT_ARGUMENTS)
def test_requests_match_the_c_client_byte_for_byte_and_replies_decode(name):
    procedure, arguments = CLIENT_ARGUMENTS[name]
    with FakeRpcServer(replay(name)) as server:
        made = adapter(server.port)
        jsonschema.validate(arguments, made.tools[f"billing_{procedure}"].input_schema)
        result = call(made, procedure, arguments)
    assert CAPTURED[name]["request"]["source"] == "C client"
    # All but the record mark and the random transaction id.
    assert server.calls[0].record[4:] == captured(name, "request")[8:]
    assert result is not None


@pytest.mark.parametrize(
    ("name", "procedure", "arguments"),
    [
        ("N_ADD_CHARGE", "ADD_CHARGE",
         {"arg1": "ACC-1001", "arg2": 7, "arg3": {"minor": "500", "cur": 2}, "arg4": True}),
        ("N_SUM", "SUM", {"arg1": 2, "arg2": 3}),
    ],
)  # fmt: skip
def test_several_arguments_go_back_to_back(tmp_path, name, procedure, arguments):
    (tmp_path / "multi.x").write_text(MULTI)
    with FakeRpcServer(replay(name)) as server:
        made = adapter(
            server.port, [{"name": procedure, "write": True}], str(tmp_path / "multi.x"),
            program="MULTI_PROG", version="MULTI_VERS",
        )  # fmt: skip
        assert call(made, procedure, arguments) == {"ADD_CHARGE": 7, "SUM": 5}[procedure]
    assert server.calls[0].record[4:] == captured(name, "request")[8:]


@pytest.mark.parametrize(
    ("name", "procedure", "expected"),
    [
        ("GET_BALANCE", "GET_BALANCE", {"status": "ST_OK", "balance": "125050"}),
        ("GET_BALANCE_not_found_void_arm", "GET_BALANCE", {"status": "ST_NOT_FOUND"}),
        ("GET_BALANCE_default_arm", "GET_BALANCE",
         {"status": "ST_INVALID", "error": "bad account id"}),
        ("LIST_ACCOUNTS", "LIST_ACCOUNTS",
         {"items": [{"id": "ACC-1001", "name": "Asha Rao", "balance": "125050"},
                    {"id": "ACC-1002", "name": "Ben Ortiz", "balance": "-200"}], "total": 2}),
        ("POST_PAYMENT", "POST_PAYMENT",
         {"status": "ST_OK", "receipt": {"txn_id": "900001", "new_balance": "122550",
                                         "ref": b64(b"REF00001"), "fee": 1.25}}),
        ("POST_PAYMENT_void_arm", "POST_PAYMENT",
         {"status": "ST_INVALID", "reason": "amount must be positive"}),
        ("GET_ACCOUNT_COUNT", "GET_ACCOUNT_COUNT", 2),
        ("GET_STATEMENT", "GET_STATEMENT", "abcdefghijklmnopqrstuvwxyzabcdefghijklmn"),
    ],
)  # fmt: skip
def test_captured_replies_decode_to_what_the_c_server_holds(name, procedure, expected):
    with FakeRpcServer(replay(name)) as server:
        made = adapter(server.port)
        arguments = {
            "LIST_ACCOUNTS": {"limit": 2, "prefix": ""},
            "POST_PAYMENT": PAYMENT,
            "GET_ACCOUNT_COUNT": {},
            "GET_STATEMENT": {"arg": 40},
        }.get(procedure, {"arg": "ACC-1001"})
        assert call(made, procedure, arguments) == expected


def test_captured_account_with_every_type_decodes():
    with FakeRpcServer(replay("LOOKUP_ACCOUNT")) as server:
        made = adapter(server.port)
        result = call(made, "LOOKUP_ACCOUNT", {"arg": "ACC-1001"})
    assert result == {
        "status": "ST_OK",
        "acct": {
            "id": "ACC-1001", "name": "Asha Rao", "notes": "", "cur": "INR",
            "balance": "125050", "total_paid": "18000000000000000000",
            "interest_rate": 0.125, "credit_limit": 50000.5, "active": True,
            "risk_score": -3, "open_invoices": 2,
            "addr": {"street": "1 MG Road", "city": "Bengaluru", "zip": 560001},
            "monthly_usage": [i * 10 - 5 for i in range(12)], "tags": [7, 4000000000],
            "billing_addr": ADDRESS, "fingerprint": b64(bytes([1, 2, 3, 4, 5])),
            "signature": b64(b"\xde\xad\xbe"),
        },
    }  # fmt: skip


def test_a_captured_reply_in_two_fragments_is_joined():
    wire = captured("GET_LONG_STATEMENT_70000_multifragment", "reply")
    assert not struct.unpack(">I", wire[:4])[0] & LAST  # really more than one fragment
    with FakeRpcServer(replay("GET_LONG_STATEMENT_70000_multifragment")) as server:
        result = call(adapter(server.port), "GET_LONG_STATEMENT", {"arg": 70000})
    assert result == {"text": ("abcdefghijklmnopqrstuvwxyz" * 2693)[:70000]}


@pytest.mark.parametrize(
    ("name", "message", "may_have_run"),
    [
        ("ERR_wrong_program", "PROG_UNAVAIL", False),
        ("ERR_wrong_version", "PROG_MISMATCH", False),
        ("ERR_unknown_procedure", "PROC_UNAVAIL", False),
        ("ERR_garbage_args_truncated", "GARBAGE_ARGS", False),
        ("AUTH_flavor_99", "AUTH_ERROR", False),
        # A cut-off success followed by SYSTEM_ERR: never a partial result.
        ("GET_STATEMENT_9001_over_string_cap", "cut short", True),
        ("GET_ECHO_non_ascii", "not valid UTF-8", True),
    ],
)
def test_captured_failures_are_clean_errors(name, message, may_have_run):
    with FakeRpcServer(replay(name)) as server:
        made = adapter(server.port)
        procedure = "GET_ECHO" if "ECHO" in name else "GET_STATEMENT"
        with pytest.raises(AdapterError, match=message) as error:
            call(made, procedure, {"arg": "hi" if procedure == "GET_ECHO" else 9001})
    assert ("may still have run" in str(error.value)) is may_have_run
    assert str(error.value).startswith(f"Tool 'billing_{procedure}': 127.0.0.1:{server.port}: ")


# -- the .x parser ------------------------------------------------------------


def resolved(types: str, argument: str = "t"):
    text = f"{types}\nprogram P {{ version V {{ void F({argument}) = 1; }} = 1; }} = 0x20000001;"
    definition = Definition(text)
    _, _, procedures = definition.program("P", "V")
    return definition.resolve(procedures["F"])[0]


def test_every_supported_construct_resolves():
    definition = Definition(
        "%#include <passed/through.h>\n"
        """
        /* a comment
           over two lines */
        const HEX = 0x10; const OCT = 010; const NEG = -1; const SIZE = HEX;
        enum color { RED, GREEN, BLUE = SIZE, PINK };
        typedef string name<SIZE>;
        typedef opaque digest[OCT];
        typedef int pair[2];
        typedef int *maybe;
        typedef struct node node;
        struct node { u_int a; unsigned b; unsigned char c; char d; short e; long f;
                      unsigned hyper g; int64_t h; uint32_t i; bool_t j; float k; };
        union choice switch (color c) {
          case RED: case GREEN: struct node first;
          case BLUE: void;
          default: enum color other;
        };
        union yes switch (bool b) { case TRUE: int n; case FALSE: void; };
        union code switch (unsigned int k) { case 1: quad_t q; default: void; };
        struct all { name n; digest d; pair p; maybe m; node list<>; choice c; yes y;
                     code o; struct node *next; opaque blob<>; };
        program P {
          version V1 { void F(void) = 0; } = 1;
          version V2 { string F(string, all, int) = 1; } = 2;
        } = NEG;
        program Q { version W { void G(all) = 1; } = 1; } = 7;
        """
    )
    number, version, procedures = definition.program("Q", "W")
    assert (number, version) == (7, 1)
    fields = dict(definition.resolve(procedures["G"])[0].fields)
    assert fields["n"].size == 16 and fields["d"].size == 8 and fields["d"].fixed
    assert fields["p"].fixed and fields["m"].kind == "optional"
    node = dict(fields["next"].item.fields)
    assert (node["c"].high, node["d"].low, node["e"].high, node["f"].high) == (
        255, -128, 32767, 2**31 - 1,
    )  # fmt: skip
    assert node["g"].kind == node["h"].kind == "hyper"
    choice = fields["c"]
    assert [values for values, _, _ in choice.arms] == [(0, 1), (16,)]
    assert choice.default[0] == "other"
    assert choice.default[1].members == {"RED": 0, "GREEN": 1, "BLUE": 16, "PINK": 17}
    with pytest.raises(XdrError, match="out of range"):  # program number -1
        definition.program("P", "V2")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('#include "other.x"', "cpp -P"),
        ("struct s { struct { int a; } x; };", "inline struct"),
        ("struct s { enum { A = 1 } x; };", "inline enum"),
        ("struct s { union switch (int k) { case 1: int a; } u; };", "inline union"),
        ("struct s { quadruple q; };", "quadruple"),
        ("struct s { int a; }; struct s { int b; };", "'s' is defined twice"),
        ("struct s { int a; int a; };", "'a' is defined twice"),
        ("enum e { A = 1 }; const A = 2;", "'A' is defined twice"),
        ("program P { version V { void F(void) = 1; void F(int) = 2; } = 1; } = 1;", "twice"),
        ("union u switch (int k) { case 1: int k; };", "discriminant's name"),
        ("struct s { int a; }; junk", "expected a definition"),
        ("struct s { int a; }; // no", "line 1: unexpected character"),
        ("struct s {\n int a;", "line 2: the file ends"),
        ("struct s { string a; };", "needs <>"),
        ("struct s { opaque a; };", "needs <>"),
        ("struct s { void; };", "expected a type"),
    ],
)
def test_parser_rejections(text, message):
    with pytest.raises(XdrError, match=message):
        Definition(text)


@pytest.mark.parametrize(
    ("types", "message"),
    [
        ("typedef int t[0];", "fixed size of 0"),
        ("const N = 0; typedef opaque t[N];", "fixed size of 0"),
        ("union t switch (int k) { case 1: int a; case 0x1: int b; };", "listed twice"),
        ("enum e { A = 1 }; union t switch (e k) { case 2: int a; };", "not a discriminant value"),
        ("union t switch (float k) { case 1: int a; };", "discriminant must be"),
        ("struct t { missing a; };", "unknown type 'missing'"),
        ("typedef int t[NOPE];", "unknown constant 'NOPE'"),
        ("struct t { int v; t *next; };", "'t' is recursive"),
        ("struct a { b x; }; struct b { a *y; }; typedef a t;", "is recursive"),
        ("typedef t *t2; typedef t2 t;", "is recursive"),
        ("".join(f"typedef a{i + 1} a{i}; " for i in range(40)) + "typedef a0 t;", "deeper than 32"),
        # 2**20 leaves out of twenty short lines.
        ("".join(f"struct s{i} {{ s{i + 1} x; s{i + 1} y; }}; " for i in range(20))
         + "typedef int s20; typedef s0 t;", "more than 5000 type nodes"),
    ],
)  # fmt: skip
def test_resolve_rejections(types, message):
    with pytest.raises(XdrError, match=message):
        resolved(types)


def test_only_listed_procedures_types_must_be_usable(tmp_path):
    path = tmp_path / "d.x"
    path.write_text(
        "struct node { int v; node *next; }; struct s { mystery m; };\n"
        "program P { version V { node GET_LIST(void) = 1; int GET_N(s) = 2; "
        "int GET_OK(int) = 3; } = 1; } = 9;\n"
    )
    made = adapter(1, ["GET_OK"], str(path), program="P", version="V")
    assert set(made.tools) == {"billing_GET_OK"}
    # A listed procedure that can't be served fails startup, even a hidden write.
    with pytest.raises(AdapterError, match="procedure 'GET_LIST': type 'node' is recursive"):
        adapter(1, [{"name": "GET_LIST", "write": True}], str(path), program="P", version="V",
                allow_write_operations=False)  # fmt: skip


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"procedures": ["GET_NOTHING"]}, "'GET_NOTHING' is not in version"),
        ({"program": "NOPE"}, "program 'NOPE'"),
        ({"version": "NOPE"}, "version 'NOPE'"),
        ({"definition": "no-such.x"}, "could not be read"),
    ],
)
def test_startup_errors(change, message):
    with pytest.raises(AdapterError, match=message):
        adapter(1, **change)


def test_definition_over_1_mib_is_refused(tmp_path):
    (tmp_path / "big.x").write_bytes(b" " * (1024 * 1024 + 1))
    with pytest.raises(AdapterError, match="larger than 1 MiB"):
        adapter(1, definition=str(tmp_path / "big.x"))


def test_comments_may_be_in_any_encoding(tmp_path):
    path = tmp_path / "latin.x"
    path.write_bytes(b"/* caf\xe9 \xff */\n" + (FIXTURES / "billing.x").read_bytes())
    assert adapter(1, definition=str(path)).tools


# -- schema and encoder -------------------------------------------------------


def _objects(schema):
    if isinstance(schema, dict):
        if "properties" in schema:
            yield schema
        for value in schema.values():
            yield from _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _objects(value)


def test_schemas_are_valid_and_closed_at_every_level():
    for tool in adapter(1).tools.values():
        jsonschema.Draft202012Validator.check_schema(tool.input_schema)
        assert tool.input_schema["type"] == "object" and "oneOf" not in tool.input_schema
        assert all(o["additionalProperties"] is False for o in _objects(tool.input_schema))


UNIONS = """
enum color { RED = 0, GREEN = 1, BLUE = 2 };
union by_enum switch (color c) { case RED: int r; case GREEN: void; default: string s<4>; };
union by_int switch (int k) { case 1: int a; default: bool b; };
union by_bool switch (bool f) { case TRUE: int *n; default: void; };
union full switch (bool f) { case TRUE: void; case FALSE: void; default: int never; };
struct t { by_enum e; by_int i; by_bool b; full z; };
"""
GOOD = {"e": {"c": "RED", "r": 1}, "i": {"k": 1.0, "a": 2}, "b": {"f": True}, "z": {"f": False}}


@pytest.mark.parametrize(
    ("field", "value", "valid"),
    [
        ("e", {"c": "GREEN"}, True),
        ("e", {"c": "BLUE", "s": "ab"}, True),
        ("e", {"c": "RED"}, False),
        ("e", {"c": "GREEN", "r": 1}, False),
        ("e", {"c": "BLUE", "r": 1}, False),
        ("e", {"c": "PINK"}, False),
        ("i", {"k": 7, "b": True}, True),
        ("i", {"k": 1, "b": True}, False),
        ("i", {"k": True, "a": 2}, False),
        ("b", {"f": True, "n": 3}, True),
        ("b", {"f": True, "n": None}, True),
        ("b", {"f": False}, True),
        ("b", {"f": 1}, False),
        ("z", {"f": True, "never": 1}, False),
    ],
)
def test_union_arms_are_checked_by_the_schema_and_the_encoder(field, value, valid):
    xdr = resolved(UNIONS)
    schema = json_schema(xdr)
    jsonschema.Draft202012Validator.check_schema(schema)
    assert all(o["additionalProperties"] is False for o in _objects(schema))
    arguments = {**GOOD, field: value}
    if valid:
        jsonschema.validate(arguments, schema)
        assert decode(xdr, encode(xdr, arguments)).keys() == arguments.keys()
    else:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(arguments, schema)
        with pytest.raises(XdrError):
            encode(xdr, arguments)


def test_a_union_with_no_arm_for_the_discriminant_is_an_error_both_ways():
    xdr = resolved("union u switch (int k) { case 1: int a; }; struct t { u x; };")
    with pytest.raises(XdrError, match="no arm"):
        encode(xdr, {"x": {"k": 2}})
    with pytest.raises(XdrError, match="no arm"):
        decode(xdr, struct.pack(">I", 2))


def test_a_single_argument_that_is_not_a_struct_is_called_arg():
    xdr = resolved("union u switch (int k) { case 1: int a; };", "u")
    assert list(json_schema(xdr)["properties"]) == ["arg"]
    through_typedef = resolved("struct s { int a; }; typedef s s2; typedef s2 t;")
    assert list(json_schema(through_typedef)["properties"]) == ["a"]


@pytest.mark.parametrize(
    ("kind", "value", "expected"),
    [
        ("string v<4>", "éé", b"\0\0\0\4\xc3\xa9\xc3\xa9"),
        ("string v<4>", "ééé", "longer than 4 bytes"),  # 3 characters, 6 bytes
        ("string v<>", "a\0b", "NUL"),
        ("string v<>", "\ud800", "not valid Unicode"),
        ("hyper v", "-9223372036854775808", b"\x80" + bytes(7)),
        ("hyper v", "9223372036854775808", "out of range"),
        ("hyper v", "1\n", "decimal string"),
        ("hyper v", 1, "decimal string"),
        ("unsigned hyper v", "18446744073709551615", b"\xff" * 8),
        ("unsigned hyper v", "18446744073709551616", "out of range"),
        ("unsigned hyper v", "-1", "decimal string"),
        ("int v", 1.0, b"\0\0\0\1"),
        ("int v", 1.5, "integer"),
        ("int v", True, "integer"),
        ("short v", 40000, "out of range"),
        ("float v", 1e39, "too large"),
        ("double v", 10**400, "too large"),
        ("double v", float("nan"), "finite"),
        ("double v", True, "number"),
        ("bool v", 1, "boolean"),
        ("opaque v<3>", "YWI=", b"\0\0\0\2ab\0\0"),
        ("opaque v<3>", "YWJjZA==", "longer than 3 bytes"),
        ("opaque v<3>", "YWI", "base64"),
        ("opaque v<3>", "YW-_", "base64"),
        ("opaque v<3>", "YWI=\n", "base64"),
        ("opaque v[3]", "YWI=", "exactly 3 bytes"),
        ("int v[2]", [1], "number of items"),
        ("int v<1>", [1, 2], "number of items"),
    ],
)
def test_encoder_edges(kind, value, expected):
    xdr = resolved(f"struct t {{ {kind}; }};")
    if isinstance(expected, bytes):
        assert encode(xdr, {"v": value}) == expected
    else:
        with pytest.raises(XdrError, match=expected):
            encode(xdr, {"v": value})


def test_unknown_and_missing_fields_are_errors_that_quote_nothing():
    xdr = resolved("struct t { int v; int *w; };")
    assert encode(xdr, {"v": 1}) == encode(xdr, {"v": 1, "w": None})
    for bad in ({}, {"v": 1, "SECRET": 2}, ["SECRET"]):
        with pytest.raises(XdrError) as error:
            encode(xdr, bad)
        assert "SECRET" not in str(error.value)


def test_non_finite_numbers_in_a_reply_become_strings():
    xdr = resolved("struct t { float a; double b; double c; };")
    data = struct.pack(">fdd", float("nan"), float("inf"), float("-inf"))
    assert decode(xdr, data) == {"a": "NaN", "b": "Infinity", "c": "-Infinity"}


# -- hostile replies ----------------------------------------------------------


@pytest.mark.parametrize(
    ("types", "data", "message"),
    [
        ("struct t { int v<>; };", "ffffffff", "more items than"),
        ("struct t { int v<>; };", "000f4240 00000001", "more items than"),
        ("struct t { int v[1000000]; };", "00000001", "more items than"),
        ("struct t { int v<2>; };", "00000003 00000001 00000002 00000003", "over the definition"),
        ("struct t { string v<2>; };", "00000003 61626300", "over the definition"),
        ("struct t { string v<>; };", "ffffffff", "cut short"),
        ("struct t { opaque v<>; };", "00000001 61", "cut short"),  # padding missing
        ("struct t { bool v; };", "00000002", "boolean"),
        ("struct t { int *v; };", "00000002 00000000", "boolean"),
        ("enum e { A = 1 }; struct t { e v; };", "00000002", "its enum"),
        ("struct t { char v; };", "00000100", "out of its type's range"),
        ("struct t { int v; };", "00000001 00000000", "left over"),
    ],
)
def test_hostile_results(types, data, message):
    with pytest.raises(XdrError, match=message):
        decode(resolved(types), bytes.fromhex(data))


def raw(build):
    return lambda request: build(request.xid)


@pytest.mark.parametrize(
    ("responder", "message"),
    [
        (raw(lambda xid: struct.pack(">I", LAST | 0x7FFFFFFF)), "max_response_bytes"),
        # Each fragment is under the cap; together they are not.
        (raw(lambda xid: record(accepted(xid, bytes(1100)), 400, 400)), "max_response_bytes"),
        (raw(lambda xid: bytes(4) * 5000), "empty fragment"),
        (raw(lambda xid: record(accepted(xid ^ 1, bytes(8)))), "wrong transaction id"),
        (raw(lambda xid: record(struct.pack(">6I", xid, 0, 0, 0, 0, 0))), "not a reply"),
        (raw(lambda xid: record(struct.pack(">6I", xid, 1, 9, 0, 0, 0))), "unknown reply status"),
        (raw(lambda xid: record(struct.pack(">5I", xid, 1, 1, 0, 2))), "RPC_MISMATCH"),
        (raw(lambda xid: record(accepted(xid, verifier=bytes(404)))), "oversized verifier"),
        (raw(lambda xid: record(struct.pack(">5I", xid, 1, 0, 0, 400))), "cut short"),
        (raw(lambda xid: record(accepted(xid, stat=5))), "SYSTEM_ERR"),
        (raw(lambda xid: record(accepted(xid, stat=77))), "did not accept"),
        (raw(lambda xid: record(accepted(xid, bytes(8)))), "left over"),
        (raw(lambda xid: record(accepted(xid))), "cut short"),
        (raw(lambda xid: struct.pack(">I", LAST | 100) + bytes(10)), "dropped the connection"),
        (lambda request: None, "dropped the connection"),
    ],
)
def test_hostile_replies_are_clean_errors(responder, message):
    with FakeRpcServer(responder) as server:
        made = adapter(server.port, max_response_bytes=1024)
        with pytest.raises(AdapterError, match=message):
            call(made, "GET_ACCOUNT_COUNT", {})


def test_a_verifier_and_fragments_within_the_limits_are_accepted():
    def responder(request):
        return record(accepted(request.xid, struct.pack(">I", 5), verifier=b"abc"), 1, 2, 3)

    with FakeRpcServer(responder) as server:
        assert call(adapter(server.port), "GET_ACCOUNT_COUNT", {}) == 5


def test_dripped_bytes_do_not_outlast_the_deadline():
    with FakeRpcServer(answer(bytes(4)), drip=0.1) as server:
        made = adapter(server.port, timeout_seconds=0.4)
        started = time.monotonic()
        with pytest.raises(AdapterError, match="did not answer in time.*may still have run"):
            call(made, "GET_ACCOUNT_COUNT", {})
    assert time.monotonic() - started < 2


def test_a_refused_connection_was_never_sent():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    with pytest.raises(AdapterError, match="could not be reached") as error:
        call(adapter(port), "GET_ACCOUNT_COUNT", {})
    assert "may still have run" not in str(error.value)


def test_fuzzed_replies_raise_only_xdr_errors():
    rng = random.Random(121)
    made = adapter(1)
    results = [rpc.result for rpc in made._tool_index.values()]
    seeds = [
        captured(name, "reply")[4:]
        for name in ("LOOKUP_ACCOUNT", "LIST_ACCOUNTS", "POST_PAYMENT", "GET_BALANCE_default_arm")
    ]
    for case in range(2000):
        data = bytearray(rng.choice(seeds))
        for _ in range(rng.randrange(1, 5)):
            at = rng.randrange(len(data))
            if case % 2:
                data[at] = rng.randrange(256)
            else:
                data[at : at + 4] = rng.choice([b"\xff" * 4, b"\x7f\xff\xff\xff", bytes(4)])
        if case % 5 == 0:
            del data[rng.randrange(1, len(data)) :]
        xid = int.from_bytes(seeds[0][:4], "big")
        for parse in (
            lambda: _result_bytes(bytes(data), xid),
            lambda: decode(rng.choice(results), bytes(data[24:])),
            lambda: decode(rng.choice(results), rng.randbytes(rng.randrange(80))),
        ):
            try:
                parse()
            except XdrError:
                pass


# -- portmapper ---------------------------------------------------------------


def port_reply(port: int):
    return answer(struct.pack(">I", port))


def test_without_a_port_the_hosts_portmapper_is_asked(monkeypatch):
    with FakeRpcServer(answer(struct.pack(">I", 2))) as server:
        with FakeRpcServer(port_reply(server.port)) as portmapper:
            monkeypatch.setattr(oncrpc_adapter, "PORTMAPPER_PORT", portmapper.port)
            assert call(adapter(None), "GET_ACCOUNT_COUNT", {}) == 2
    asked = portmapper.calls[0]
    assert (asked.program, asked.version, asked.procedure) == (100000, 2, 3)
    # The same GETPORT arguments the real rpcbind answered.
    assert asked.arguments == captured("GETPORT_billing", "request")[44:]


def test_a_configured_port_wins_over_the_portmapper(monkeypatch):
    with FakeRpcServer(answer(struct.pack(">I", 2))) as server:
        with FakeRpcServer(port_reply(1)) as portmapper:
            monkeypatch.setattr(oncrpc_adapter, "PORTMAPPER_PORT", portmapper.port)
            assert call(adapter(server.port), "GET_ACCOUNT_COUNT", {}) == 2
    assert portmapper.calls == []


@pytest.mark.parametrize(
    ("responder", "message"),
    [
        (replay("GETPORT_unregistered"), "no TCP port registered"),
        (port_reply(65536), "doesn't exist"),
        (answer(stat=1), "PROG_UNAVAIL"),
        (answer(bytes(8)), "left over"),
        (lambda request: struct.pack(">I", LAST | 5000), "max_response_bytes"),
    ],
)
def test_bad_portmapper_answers(monkeypatch, responder, message):
    with FakeRpcServer(responder) as portmapper:
        monkeypatch.setattr(oncrpc_adapter, "PORTMAPPER_PORT", portmapper.port)
        made = adapter(None, max_response_bytes=1024)
        with pytest.raises(AdapterError, match=f"portmapper at .*{message}") as error:
            call(made, "GET_ACCOUNT_COUNT", {})
    assert "may still have run" not in str(error.value)


def test_lookup_and_call_share_one_deadline(monkeypatch):
    def slow(responder):
        def respond(request):
            time.sleep(0.4)
            return responder(request)

        return respond

    with FakeRpcServer(slow(answer(struct.pack(">I", 2)))) as server:
        with FakeRpcServer(slow(port_reply(server.port))) as portmapper:
            monkeypatch.setattr(oncrpc_adapter, "PORTMAPPER_PORT", portmapper.port)
            made = adapter(None, timeout_seconds=0.6)
            with pytest.raises(AdapterError, match="did not answer in time"):
                call(made, "GET_ACCOUNT_COUNT", {})
    assert len(server.calls) == 1


# -- reads and writes ---------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "read"),
    [
        ("GET_BALANCE", True), ("GET", True), ("READ_X", True), ("get_balance", True),
        ("GetBalance", True), ("LIST_ACCOUNTS", True), ("LISTEN", False), ("GETATTR", False),
        ("READDIR", False), ("POST_X", False), ("LOOKUP_ACCOUNT", False), ("Getaway", False),
        ("LISTENv2", False), ("GETATTRv3", False), ("READDIRplus", False), ("GET_BALANCEv2", True),
    ],
)  # fmt: skip
def test_verb_rule(name, read):
    assert is_read(name) is read


def test_writes_are_hidden_and_not_callable_by_default():
    with FakeRpcServer(answer(bytes(4))) as server:
        made = adapter(server.port, allow_write_operations=False)
        assert "billing_GET_BALANCE" in made.tools
        assert not {"billing_POST_PAYMENT", "billing_LOOKUP_ACCOUNT"} & set(made.tools)
        with pytest.raises(AdapterError, match="Unknown tool"):
            call(made, "POST_PAYMENT", PAYMENT)
    assert server.calls == []


def test_overrides_and_what_a_tool_says_about_itself(caplog):
    listed = [
        {"name": "LOOKUP_ACCOUNT", "read_only": True},
        {"name": "GET_BALANCE", "write": True},
        {"name": "POST_PAYMENT", "read_only": True},
    ]
    with caplog.at_level(logging.WARNING):
        made = adapter(1, listed, allow_write_operations=False)
    assert set(made.tools) == {"billing_LOOKUP_ACCOUNT", "billing_POST_PAYMENT"}
    assert "neither encrypted nor authenticated" in caplog.text
    assert "POST_PAYMENT" in caplog.text and "looks like a write" in caplog.text
    tool = made.tools["billing_LOOKUP_ACCOUNT"]
    assert tool.description == (
        "ONC RPC lookup_result LOOKUP_ACCOUNT(account_id) = 2 (adapter: billing)."
    )
    assert tool.metadata["classification_source"] == "read_only_override"
    assert (
        tool.metadata["oncrpc_program_number"],
        tool.metadata["oncrpc_version_number"],
        tool.metadata["oncrpc_procedure_number"],
    ) == (0x20000121, 1, 2)
    written = adapter(1, listed).tools["billing_GET_BALANCE"].metadata
    assert written["side_effect"] == "write"


def test_a_failed_rediscovery_leaves_nothing_callable(tmp_path):
    path = tmp_path / "billing.x"
    path.write_bytes((FIXTURES / "billing.x").read_bytes())
    made = adapter(1, definition=str(path))
    path.write_text("#broken")
    with pytest.raises(AdapterError, match="cpp -P"):
        made.discover_tools()
    with pytest.raises(AdapterError, match="Unknown tool"):
        call(made, "GET_ACCOUNT_COUNT", {})


# -- through the server, and config -------------------------------------------


def test_end_to_end_calls_are_validated_and_audited(tmp_path):
    audit = tmp_path / "audit.jsonl"
    replies = iter([answer(struct.pack(">I", 2)), answer(stat=4)])
    with FakeRpcServer(lambda request: next(replies)(request)) as server:
        app = Legacy2McpApp(
            Legacy2McpConfig(
                server=ServerConfig(name="t"),
                adapters=[AdapterConfig(id="billing", type="oncrpc", config={
                    "host": server.host, "port": server.port, "definition": BILLING,
                    "program": "BILLING_PROG", "version": "BILLING_VERS",
                    "procedures": [{"name": "GET_ACCOUNT_COUNT"}, {"name": "GET_STATEMENT"},
                                   {"name": "GET_ECHO"}],
                })],
                security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit))),
            )
        )  # fmt: skip
        assert {"billing_GET_ACCOUNT_COUNT", "billing_GET_ECHO"} <= set(app._tools)
        with pytest.raises(ValueError):
            asyncio.run(app._dispatch("billing_GET_STATEMENT", {"arg": -1}))
        with pytest.raises(ValueError):
            asyncio.run(app._dispatch("billing_GET_ECHO", {"arg": "x", "more": 1}))
        assert server.calls == []
        content = asyncio.run(app._dispatch("billing_GET_ACCOUNT_COUNT", {}))
        assert json.loads(content[0].text) == 2
        with pytest.raises(ValueError, match="GARBAGE_ARGS") as error:
            asyncio.run(app._dispatch("billing_GET_ECHO", {"arg": "SECRET-VALUE"}))
        assert "SECRET-VALUE" not in str(error.value)
        # Refused by the encoder: the schema allows a NUL.
        with pytest.raises(ValueError) as error:
            asyncio.run(app._dispatch("billing_GET_ECHO", {"arg": "SECRET\u0000"}))
        assert "NUL" in str(error.value) and "SECRET" not in str(error.value)
        app.close()
    events = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    outcomes = [(e["event"], e["tool"]) for e in events if e["event"] != "tool_call_start"]
    assert ("tool_call_success", "billing_GET_ACCOUNT_COUNT") in outcomes
    assert outcomes.count(("tool_call_error", "billing_GET_ECHO")) == 3
    assert len(server.calls) == 2


@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_ipv6_hosts_are_kept_without_brackets(host):
    settings = OncRpcAdapterSettings(host=host, definition="d.x", program="P", version="V")
    assert settings.host == "::1"


@pytest.mark.parametrize(
    "change",
    [
        {"host": "rpc.example:111"},
        {"host": "tcp://rpc.example"},
        {"host": "fe80::1%eth0"},
        {"host": "[rpc.example]"},
        {"port": 0},
        {"port": 65536},
        {"definition": ""},
        {"definition": "a\x00.x"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 301},
        {"max_response_bytes": 1023},
        {"max_response_bytes": 64 * 1024 * 1024 + 1},
        {"procedures": [{"name": "A"}, {"name": "A"}]},
        {"procedures": [{"name": "A", "read_only": True, "write": True}]},
        {"procedures": [{"name": "A", "extra": 1}]},
        {"extra": 1},
    ],
)
def test_bad_settings_are_refused(change):
    good = {"host": "h", "definition": "d.x", "program": "P", "version": "V"}
    with pytest.raises(ValidationError):
        OncRpcAdapterSettings(**{**good, **change})


def test_a_relative_definition_is_found_next_to_the_config_file(tmp_path, monkeypatch):
    (tmp_path / "billing.x").write_bytes((FIXTURES / "billing.x").read_bytes())
    (tmp_path / "config.yaml").write_text(
        "adapters:\n  - id: billing\n    type: oncrpc\n    config:\n      host: 127.0.0.1\n"
        "      definition: billing.x\n      program: BILLING_PROG\n      version: BILLING_VERS\n"
        "      procedures: [{name: GET_BALANCE}]\n"
    )
    monkeypatch.chdir(Path(__file__).parents[2])
    config = load_config(str(tmp_path / "config.yaml"))
    tools = build_adapter(config.adapters[0]).discover_tools()
    assert [t.name for t in tools] == ["billing_GET_BALANCE"]
    with pytest.raises(ValueError, match="not 'oncrpc'"):
        AdapterConfig(id="x", type="grpc").oncrpc_settings()

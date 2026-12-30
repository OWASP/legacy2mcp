"""
Property tests for the four schema converters.

`xsd_to_jsonschema`, `sql_to_jsonschema`, `protobuf_to_jsonschema` and
`cql_to_jsonschema` build the JSON Schema that every tool call is validated
against (`security/validation.py`), so a fragment that isn't itself a valid
JSON Schema breaks that tool for every caller -- the validator raises before
it can check any argument. The per-converter test modules check the mapping
one hand-picked input at a time; these generate inputs instead, so the
shapes nobody thought to write down are covered too.

Every generated input is held to the same three promises:

  - the output passes `Draft202012Validator.check_schema`, so the meta-schema
    (not just our own tests) accepts it;
  - it survives a JSON round trip unchanged, because the schema is written
    to the tool list and read back by the client as JSON;
  - a sample value built from the schema validates against it, so the
    fragment describes at least one callable value rather than an empty set.
"""

from __future__ import annotations

import importlib.util
import json
import re
from typing import Any

import pytest
import zeep.xsd.types.builtins as b
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator
from zeep.xsd.types import ListType, UnionType

from legacy2mcp.schema.cql_to_jsonschema import cql_type_to_jsonschema
from legacy2mcp.schema.sql_to_jsonschema import param_type_to_jsonschema, sql_type_to_jsonschema
from legacy2mcp.schema.xsd_to_jsonschema import type_to_jsonschema

# Descriptor building is slow next to the other strategies, and the point is
# coverage of shapes rather than thousands of examples of the same one.
_SETTINGS = settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# The grpc extra is optional: without protobuf the protobuf test is skipped.
_HAS_PROTOBUF = importlib.util.find_spec("google.protobuf") is not None


def _sample_value(schema: dict[str, Any], optional: bool = True) -> Any:
    """One value that should validate against `schema`.

    The fragments these converters emit are small (a type, an optional
    format/pattern/enum, array items, object properties), so this walks the
    schema instead of generating from the source type again. For a pattern or
    a format it tries a few candidates and keeps the first that validates,
    which is also how a wrong pattern shows up as a failure here.

    `optional=False` leaves out object properties that are not required, the
    smallest shape a schema accepts. It is the fallback for a protobuf
    message with a real oneof, which forbids two of its members at once.
    """
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        # A union only has to accept the value through one branch, and a
        # branch can be unsampleable on its own (a pattern none of the
        # candidates below match), so try them in turn.
        validator = Draft202012Validator(schema)
        for member in schema["anyOf"]:
            try:
                value = _sample_value(member, optional)
            except AssertionError:
                continue
            if validator.is_valid(value):
                return value
        raise AssertionError(f"no sample value satisfies {schema}")
    json_type = schema.get("type")
    if isinstance(json_type, list):
        json_type = json_type[0]
    if json_type is None or json_type == "null":
        return None
    if json_type == "boolean":
        return True
    candidates: dict[str, list[Any]] = {
        "integer": [0, 1, -1],
        "number": [0.5, 0, 1],
        "string": ["x", "0", "1", "true", "", "AA==", "2020-01-01T00:00:00Z"],
    }
    if json_type in candidates:
        validator = Draft202012Validator(schema)
        for candidate in candidates[json_type]:
            if validator.is_valid(candidate):
                return candidate
        raise AssertionError(f"no sample value satisfies {schema}")
    if json_type == "array":
        items = schema.get("items") or {}
        count = schema.get("minItems", 0)
        if "maxItems" in schema:
            count = min(count, schema["maxItems"])
        return [_sample_value(items, optional) for _ in range(count)]
    if json_type == "object":
        properties = schema.get("properties") or {}
        names = list(properties) if optional else schema.get("required", [])
        value = {name: _sample_value(properties[name], optional) for name in names}
        for pattern, item_schema in (schema.get("patternProperties") or {}).items():
            key = next((k for k in ("x", "0", "1", "true", "a b") if re.search(pattern, k)), None)
            if key is not None:
                value[key] = _sample_value(item_schema, optional)
        return value
    raise AssertionError(f"unhandled schema {schema}")


def _assert_callable_schema(schema: dict[str, Any]) -> None:
    Draft202012Validator.check_schema(schema)
    round_tripped = json.loads(json.dumps(schema))
    assert round_tripped == schema
    validator = Draft202012Validator(round_tripped)
    value = _sample_value(round_tripped)
    if not validator.is_valid(value):
        value = _sample_value(round_tripped, optional=False)
    validator.validate(value)


# --------------------------------------------------------------------------
# SQL column types and named-query param types
# --------------------------------------------------------------------------

_SQL_TYPE_NAMES = [
    "smallint", "integer", "int", "bigint", "numeric", "decimal", "real", "float",
    "double precision", "money", "character varying", "varchar", "nvarchar", "text",
    "clob", "boolean", "bit", "date", "time", "timestamp", "timestamp with time zone",
    "timestamptz", "uuid", "uniqueidentifier", "json", "jsonb",
    # Spellings the map does not know, which fall back to a string schema.
    "character varying(255)", "numeric(10,2)", "timestamp(6) with time zone",
    "geometry", "xml", "year", "enum('a','b')",
]


@_SETTINGS
@given(st.text())
def test_sql_type_to_jsonschema_accepts_any_type_name(sql_type):
    """Column types come from a live catalog, so the input is whatever the
    dialect reports -- including spellings this mapper has never seen."""
    _assert_callable_schema(sql_type_to_jsonschema(sql_type))


@_SETTINGS
@given(st.sampled_from(_SQL_TYPE_NAMES), st.sampled_from(["", " ", "\t"]))
def test_sql_known_types_stay_callable(sql_type, padding):
    _assert_callable_schema(sql_type_to_jsonschema(padding + sql_type + padding))


@_SETTINGS
@given(st.text())
def test_param_type_to_jsonschema_accepts_any_declared_type(param_type):
    _assert_callable_schema(param_type_to_jsonschema(param_type))


# --------------------------------------------------------------------------
# CQL column types
# --------------------------------------------------------------------------

_CQL_TYPE_NAMES = [
    "tinyint", "smallint", "int", "bigint", "varint", "counter", "decimal", "float",
    "double", "ascii", "text", "varchar", "boolean", "timestamp", "date", "time",
    "uuid", "timeuuid", "inet", "blob",
    # Not in the map: a custom type, a duration, and the empty string.
    "duration", "my_custom_type", "",
]


def _cql_type_names() -> st.SearchStrategy[str]:
    """A CQL type as `system_schema.columns.type` reports it: a simple name,
    or a parameterized one nested inside list/set/map/tuple/frozen."""
    return st.recursive(
        st.sampled_from(_CQL_TYPE_NAMES),
        lambda children: st.one_of(
            st.builds(lambda item: f"list<{item}>", children),
            st.builds(lambda item: f"set<{item}>", children),
            st.builds(lambda key, value: f"map<{key}, {value}>", children, children),
            st.builds(lambda first, second: f"tuple<{first}, {second}>", children, children),
            st.builds(lambda inner: f"frozen<{inner}>", children),
        ),
        max_leaves=6,
    )


@_SETTINGS
@given(_cql_type_names())
def test_cql_nested_types_stay_callable(cql_type):
    _assert_callable_schema(cql_type_to_jsonschema(cql_type))


@_SETTINGS
@given(st.text())
def test_cql_type_to_jsonschema_accepts_any_type_name(cql_type):
    """Half a type name, an unbalanced bracket or stray whitespace is not a
    valid CQL type, but the fallback still has to be a usable schema."""
    _assert_callable_schema(cql_type_to_jsonschema(cql_type))


# --------------------------------------------------------------------------
# XSD types
# --------------------------------------------------------------------------

_XSD_BUILTINS = [
    b.String, b.NormalizedString, b.Token, b.Name, b.NCName, b.Language, b.AnyURI,
    b.QName, b.Boolean, b.Int, b.Integer, b.Long, b.Short, b.Byte, b.UnsignedInt,
    b.UnsignedLong, b.UnsignedShort, b.UnsignedByte, b.NonNegativeInteger,
    b.NonPositiveInteger, b.PositiveInteger, b.NegativeInteger, b.Float, b.Double,
    b.Decimal, b.Date, b.DateTime, b.Time, b.Duration, b.Base64Binary, b.HexBinary,
    b.AnyType, b.AnySimpleType,
]


class _FakeElement:
    """What `element_to_jsonschema` reads off a zeep Element."""

    def __init__(self, type_obj: Any, is_optional: bool, max_occurs: Any) -> None:
        self.type = type_obj
        self.is_optional = is_optional
        self.max_occurs = max_occurs


class _FakeComplexType:
    """What `type_to_jsonschema` reads off a zeep ComplexType."""

    def __init__(self, elements: list[tuple[str, _FakeElement]]) -> None:
        self.elements = elements


def _xsd_types() -> st.SearchStrategy[Any]:
    """A zeep type tree: a builtin, a list or union of other types, or a
    complex type of elements that repeat, are optional, or are plain."""
    return st.recursive(
        st.sampled_from(_XSD_BUILTINS).map(lambda builtin: builtin()),
        lambda children: st.one_of(
            children.map(ListType),
            st.builds(UnionType, st.lists(children, min_size=1, max_size=3)),
            st.builds(
                _FakeComplexType,
                st.lists(
                    st.tuples(
                        st.from_regex(r"[a-z][a-z0-9_]{0,6}", fullmatch=True),
                        st.builds(
                            _FakeElement,
                            children,
                            st.booleans(),
                            st.sampled_from([1, 2, "unbounded"]),
                        ),
                    ),
                    max_size=3,
                    # zeep renames a repeated element name (`name__1`) while
                    # parsing, so one complex type never holds two.
                    unique_by=lambda pair: pair[0],
                ),
            ),
        ),
        max_leaves=4,
    )


@_SETTINGS
@given(_xsd_types())
def test_xsd_types_stay_callable(type_obj):
    _assert_callable_schema(type_to_jsonschema(type_obj))


# --------------------------------------------------------------------------
# protobuf request messages
# --------------------------------------------------------------------------

# The key types a protobuf map may use, which the converter turns into typed
# `patternProperties` rather than one open pattern.
_PROTO_MAP_KEYS = [
    "TYPE_STRING", "TYPE_BOOL", "TYPE_INT32", "TYPE_SINT32", "TYPE_SFIXED32",
    "TYPE_INT64", "TYPE_SINT64", "TYPE_SFIXED64", "TYPE_UINT32", "TYPE_FIXED32",
    "TYPE_UINT64", "TYPE_FIXED64",
]

_PROTO_SCALARS = [
    "TYPE_STRING", "TYPE_BOOL", "TYPE_BYTES", "TYPE_DOUBLE", "TYPE_FLOAT",
    "TYPE_INT32", "TYPE_SINT32", "TYPE_SFIXED32", "TYPE_UINT32", "TYPE_FIXED32",
    "TYPE_INT64", "TYPE_SINT64", "TYPE_SFIXED64", "TYPE_UINT64", "TYPE_FIXED64",
]


@st.composite
def _request_messages(draw: st.DrawFn) -> Any:
    """A `t.Req` descriptor drawn from random fields: scalars, enums, nested
    messages and maps, optional or repeated, plus an optional real oneof."""
    enum_values = draw(
        st.lists(st.sampled_from(["A", "B", "C", "D", "F"]), min_size=1, max_size=4, unique=True)
    )
    fields = []
    for _ in range(draw(st.integers(min_value=0, max_value=5))):
        fields.append(
            (
                draw(st.from_regex(r"[a-z][a-z0-9_]{0,8}", fullmatch=True)),
                draw(st.sampled_from(["scalar", "scalar", "enum", "message", "map"])),
                draw(st.sampled_from(["optional", "optional", "repeated"])),
                draw(st.sampled_from(_PROTO_SCALARS)),
                draw(st.sampled_from(_PROTO_MAP_KEYS)),
            )
        )
    return fields, enum_values, draw(st.integers(min_value=0, max_value=3))


def _build_request_message(spec: Any) -> Any:
    from google.protobuf import descriptor_pb2, descriptor_pool

    field_proto = descriptor_pb2.FieldDescriptorProto
    fields, enum_values, oneof_members = spec

    pool = descriptor_pool.DescriptorPool()
    file_proto = descriptor_pb2.FileDescriptorProto(name="t.proto", package="t", syntax="proto3")
    inner = file_proto.message_type.add(name="Inner")
    inner.field.add(name="id", number=1, type=field_proto.TYPE_STRING)
    enum = file_proto.enum_type.add(name="E")
    for number, value in enumerate(enum_values):
        enum.value.add(name=value, number=number)
    request = file_proto.message_type.add(name="Req")

    # Two field names can still collide on json_name (`a` and `a_` both become
    # `a`), which the descriptor pool rejects, so a name is only taken when its
    # underscores are stripped is free too.
    seen: set[str] = set()

    def claim(name: str) -> bool:
        key = name.replace("_", "")
        if key in seen:
            return False
        seen.add(key)
        return True

    number = 1
    for name, kind, label, scalar, key_type in fields:
        if not claim(name):
            continue
        repeated = label == "repeated"
        label_value = field_proto.LABEL_REPEATED if repeated else field_proto.LABEL_OPTIONAL
        if kind == "map":
            entry_name = f"{name[0].upper()}{name[1:]}Entry"
            entry = request.nested_type.add(name=entry_name)
            entry.options.map_entry = True
            entry.field.add(name="key", number=1, type=getattr(field_proto, key_type))
            entry.field.add(name="value", number=2, type=getattr(field_proto, scalar))
            request.field.add(
                name=name,
                number=number,
                type=field_proto.TYPE_MESSAGE,
                label=field_proto.LABEL_REPEATED,
                type_name=f".t.Req.{entry_name}",
            )
        elif kind == "enum":
            request.field.add(
                name=name,
                number=number,
                type=field_proto.TYPE_ENUM,
                label=label_value,
                type_name=".t.E",
            )
        elif kind == "message":
            request.field.add(
                name=name,
                number=number,
                type=field_proto.TYPE_MESSAGE,
                label=label_value,
                type_name=".t.Inner",
            )
        else:
            request.field.add(
                name=name, number=number, type=getattr(field_proto, scalar), label=label_value
            )
        number += 1

    if oneof_members >= 2:
        request.oneof_decl.add(name="choice")
        for index in range(oneof_members):
            # A drawn field can be called o0, so step past any name in use.
            member = f"o{index}"
            while not claim(member):
                member += "x"
            request.field.add(
                name=member,
                number=number,
                type=field_proto.TYPE_STRING,
                label=field_proto.LABEL_OPTIONAL,
                oneof_index=0,
            )
            number += 1

    pool.Add(file_proto)
    return pool.FindMessageTypeByName("t.Req")


@pytest.mark.skipif(not _HAS_PROTOBUF, reason="google.protobuf (grpc extra) is not installed")
@_SETTINGS
@given(_request_messages())
def test_protobuf_request_schemas_stay_callable(spec):
    from legacy2mcp.schema.protobuf_to_jsonschema import ProtobufSchemaError, request_schema

    try:
        schema = request_schema(_build_request_message(spec))
    except ProtobufSchemaError:
        # A shape the converter refuses by design (a recursive message, an
        # unsupported field type) -- it never reaches a tool list.
        return
    _assert_callable_schema(schema)

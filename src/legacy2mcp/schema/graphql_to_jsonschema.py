"""
Parses an allowlisted GraphQL operation document and turns its variable
definitions into JSON Schema -- the GraphQL adapter's counterpart to
xsd_to_jsonschema.py / sql_to_jsonschema.py.

The document is parsed with graphql-core rather than pattern-matched, so
read-vs-write comes from the real operation type (a `mutation` is a write
whatever the config says) and what runs is exactly the one operation a
human reviewed. Unlike the XSD/SQL mappers there is no permissive
fallback: a variable whose type can't be mapped safely (an undeclared
input object or enum, a custom scalar not listed in `scalars:`, or a
recursive input object) is a config error, never a free-form `object`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# GraphQL's built-in scalars. Int is a signed 32-bit integer by spec, so
# the bounds are part of the schema and an out-of-range value is rejected
# before it reaches the backend.
_BUILTIN_SCALARS: dict[str, dict[str, Any]] = {
    "String": {"type": "string"},
    "ID": {"type": "string"},
    "Int": {"type": "integer", "minimum": -(2**31), "maximum": 2**31 - 1},
    "Float": {"type": "number"},
    "Boolean": {"type": "boolean"},
}

_JSON_TYPES = {"string", "integer", "number", "boolean"}
# Bound inline expansion of non-cyclic input graphs (e.g. a deep "diamond"
# where each level references the next multiple times).
_MAX_SCHEMA_DEPTH = 10
_MAX_SCHEMA_NODES = 5000


class GraphQLDocumentError(ValueError):
    """The stored document can't be exposed as a tool as written."""


@dataclass
class ParsedOperation:
    # "query" or "mutation" -- subscriptions are rejected at parse time.
    operation_type: str
    # The operation's own name, or None for an anonymous one.
    operation_name: str | None
    input_schema: dict[str, Any]
    # What gets POSTed: the selected operation plus the document's
    # fragments, nothing else. A mutation stored next to the selected
    # query never leaves this process, so it can't run even on a server
    # that ignores `operationName`.
    document: str


def _graphql() -> Any:
    try:
        import graphql
    except ImportError as exc:
        raise GraphQLDocumentError(
            "The graphql adapter needs graphql-core: pip install 'legacy2mcp[graphql]'"
        ) from exc
    return graphql


def parse_sdl_types(
    schema_sdl: str, scalars: dict[str, str] | None = None
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    """Parse `enum` and `input` definitions from inline GraphQL SDL.

    Only enums and input objects are accepted so config stays small and
    fail-closed; duplicates (types, enum values, input fields), empty
    definitions, and name collisions with built-in or custom scalars are
    rejected up front.
    """
    graphql = _graphql()
    scalars = scalars or {}
    return _parse_sdl_types(schema_sdl, scalars, graphql)


def _parse_sdl_types(
    schema_sdl: str, scalars: dict[str, str], graphql: Any
) -> tuple[dict[str, list[str]], dict[str, Any]]:
    try:
        ast = graphql.parse(schema_sdl)
    except graphql.GraphQLError as exc:
        raise GraphQLDocumentError(f"not a valid GraphQL document: {exc.message}") from exc

    enums: dict[str, list[str]] = {}
    input_types: dict[str, Any] = {}
    for node in ast.definitions:
        if not isinstance(
            node, (graphql.EnumTypeDefinitionNode, graphql.InputObjectTypeDefinitionNode)
        ):
            raise GraphQLDocumentError("may only contain enum and input type definitions.")
        name = node.name.value
        if name in _BUILTIN_SCALARS or name in scalars:
            raise GraphQLDocumentError(
                f"type '{name}' collides with a built-in or configured scalar."
            )
        if name in enums or name in input_types:
            raise GraphQLDocumentError(f"defines type '{name}' more than once.")

        if isinstance(node, graphql.EnumTypeDefinitionNode):
            values = [value.name.value for value in node.values or ()]
            if not values:
                raise GraphQLDocumentError(f"enum '{name}' must define at least one value.")
            seen_values: set[str] = set()
            for value in values:
                if value in seen_values:
                    raise GraphQLDocumentError(f"enum '{name}' defines value '{value}' more than once.")
                seen_values.add(value)
            enums[name] = values
        else:
            fields = list(node.fields or ())
            if not fields:
                raise GraphQLDocumentError(f"input '{name}' must define at least one field.")
            seen_fields: set[str] = set()
            for field in fields:
                field_name = field.name.value
                if field_name in seen_fields:
                    raise GraphQLDocumentError(
                        f"input '{name}' defines field '{field_name}' more than once."
                    )
                seen_fields.add(field_name)
            input_types[name] = node
    for name, node in input_types.items():
        node_budget = [0]
        for field in node.fields or ():
            _type_schema(
                field.type, scalars, graphql, enums, input_types, frozenset({name}), node_budget
            )
    return enums, input_types


def _type_schema(
    type_node: Any,
    scalars: dict[str, str],
    graphql: Any,
    enums: dict[str, list[str]] | None = None,
    input_types: dict[str, Any] | None = None,
    visiting: frozenset[str] = frozenset(),
    node_budget: list[int] | None = None,
) -> dict[str, Any]:
    """JSON Schema for one variable type, ignoring its outer non-null
    (that decides `required`, which the caller handles). An inner non-null
    (`[String!]`) changes nothing here: null is never accepted anyway, an
    omitted variable is how a caller leaves a nullable one unset."""
    if node_budget is None:
        node_budget = [0]
    node_budget[0] += 1
    if node_budget[0] > _MAX_SCHEMA_NODES:
        raise GraphQLDocumentError(
            f"expanded schema exceeds the maximum size ({_MAX_SCHEMA_NODES} nodes); trim schema_sdl."
        )
    if isinstance(type_node, graphql.NonNullTypeNode):
        return _type_schema(
            type_node.type, scalars, graphql, enums, input_types, visiting, node_budget
        )
    if isinstance(type_node, graphql.ListTypeNode):
        return {
            "type": "array",
            "items": _type_schema(
                type_node.type, scalars, graphql, enums, input_types, visiting, node_budget
            ),
        }

    name = type_node.name.value
    if name in _BUILTIN_SCALARS:
        return dict(_BUILTIN_SCALARS[name])
    if name in scalars:
        return {"type": scalars[name]}
    if enums and name in enums:
        return {"type": "string", "enum": list(enums[name])}
    if input_types and name in input_types:
        if name in visiting:
            raise GraphQLDocumentError(f"recursive input object type '{name}' is not supported.")
        if len(visiting) >= _MAX_SCHEMA_DEPTH:
            raise GraphQLDocumentError(
                f"input object nesting exceeds the maximum depth ({_MAX_SCHEMA_DEPTH}); trim schema_sdl."
            )
        node = input_types[name]
        next_visiting = visiting | {name}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in node.fields or ():
            field_name = field.name.value
            properties[field_name] = _type_schema(
                field.type, scalars, graphql, enums, input_types, next_visiting, node_budget
            )
            if isinstance(field.type, graphql.NonNullTypeNode) and field.default_value is None:
                required.append(field_name)
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }
    raise GraphQLDocumentError(
        f"variable type '{name}' is not a built-in scalar. If it is a custom scalar sent as "
        f"plain JSON, map it under `scalars:` (e.g. {name}: string); for an enum or input "
        f"object, define it under `schema_sdl:`."
    )


def parse_operation(
    document: str,
    operation_name: str | None = None,
    scalars: dict[str, str] | None = None,
    sdl_types: tuple[dict[str, list[str]], dict[str, Any]] | None = None,
) -> ParsedOperation:
    """Parse one stored document and pick the operation that will run.

    A document may hold several operations only if `operation_name` names
    one of them, so the server never has to guess which one executes."""
    graphql = _graphql()
    scalars = scalars or {}
    for scalar, json_type in scalars.items():
        if json_type not in _JSON_TYPES:
            raise GraphQLDocumentError(
                f"scalars: '{scalar}' maps to '{json_type}'; use one of {', '.join(sorted(_JSON_TYPES))}."
            )

    enums, input_types = sdl_types if sdl_types is not None else ({}, {})

    try:
        ast = graphql.parse(document)
    except graphql.GraphQLError as exc:
        raise GraphQLDocumentError(f"not a valid GraphQL document: {exc.message}") from exc

    operations = [d for d in ast.definitions if isinstance(d, graphql.OperationDefinitionNode)]
    if not operations:
        raise GraphQLDocumentError("the document has no query or mutation in it.")

    if operation_name is not None:
        matching = [op for op in operations if op.name is not None and op.name.value == operation_name]
        if not matching:
            raise GraphQLDocumentError(f"operation_name '{operation_name}' is not an operation in the document.")
        operation = matching[0]
    elif len(operations) > 1:
        raise GraphQLDocumentError(
            "the document holds more than one operation; set operation_name to the one to run."
        )
    else:
        operation = operations[0]

    operation_type = operation.operation.value
    if operation_type == "subscription":
        raise GraphQLDocumentError("subscriptions are not supported; only queries and mutations.")

    properties: dict[str, Any] = {}
    required: list[str] = []
    for var in operation.variable_definitions or ():
        var_name = var.variable.name.value
        properties[var_name] = _type_schema(var.type, scalars, graphql, enums, input_types)
        # A default value makes a non-null variable optional: the server
        # fills it in when the caller leaves it out.
        if isinstance(var.type, graphql.NonNullTypeNode) and var.default_value is None:
            required.append(var_name)

    fragments = [d for d in ast.definitions if isinstance(d, graphql.FragmentDefinitionNode)]
    sent = graphql.print_ast(graphql.DocumentNode(definitions=(operation, *fragments)))

    return ParsedOperation(
        operation_type=operation_type,
        operation_name=operation.name.value if operation.name else None,
        document=sent,
        input_schema={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    )

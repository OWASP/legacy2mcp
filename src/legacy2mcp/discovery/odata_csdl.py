"""OData v2 (EDMX 1.0) and v4 CSDL ``$metadata`` XML parser.

Every parse goes through ``defusedxml.ElementTree`` with DTDs, entities, and
external references forbidden (no stdlib ``xml.etree`` fallback), rejects
NUL bytes and documents above 25 MiB, and keeps write operations (v4 Actions,
v2 non-GET FunctionImports) out of the exposed read-only function list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

from legacy2mcp.discovery.contract import ContractError

MAX_METADATA_BYTES = 25 * 1024 * 1024

_EDMX_V2_NS = "http://schemas.microsoft.com/ado/2007/06/edmx"
_EDMX_V4_NS = "http://docs.oasis-open.org/odata/ns/edmx"
_M_V2_NS = "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata"

_EDM_TYPE_MAP: dict[str, str] = {
    "Edm.String": "string",
    "Edm.Guid": "string",
    "Edm.DateTime": "string",
    "Edm.DateTimeOffset": "string",
    "Edm.Date": "string",
    "Edm.Time": "string",
    "Edm.TimeOfDay": "string",
    "Edm.Duration": "string",
    "Edm.Boolean": "boolean",
    "Edm.Byte": "integer",
    "Edm.SByte": "integer",
    "Edm.Int16": "integer",
    "Edm.Int32": "integer",
    "Edm.Int64": "integer",
    "Edm.Single": "number",
    "Edm.Double": "number",
    "Edm.Decimal": "number",
}

_DTD_OR_ENTITY_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_MCP_PARAM_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_.-]")
_MCP_PARAM_MAX_LEN = 64


class ODataMetadataError(ContractError):
    """Raised when an OData CSDL/EDMX ``$metadata`` document is invalid or unsafe."""


@dataclass(frozen=True)
class ODataProperty:
    name: str
    edm_type: str
    json_type: str | None
    nullable: bool
    needs_review: bool = False


@dataclass(frozen=True)
class ODataEntityType:
    full_name: str
    name: str
    namespace: str
    keys: tuple[str, ...]
    properties: tuple[ODataProperty, ...]


@dataclass(frozen=True)
class ODataEntitySet:
    name: str
    entity_type_name: str
    entity_type: ODataEntityType | None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ODataParameter:
    name: str
    edm_type: str
    json_type: str | None
    nullable: bool
    needs_review: bool = False


@dataclass(frozen=True)
class ODataFunction:
    name: str
    http_method: str
    is_bound: bool
    binding_type: str | None
    parameters: tuple[ODataParameter, ...]
    return_type: str | None
    needs_review: bool = True
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ODataMetadata:
    version: str
    edmx_version: str | None
    entity_sets: tuple[ODataEntitySet, ...]
    entity_types: dict[str, ODataEntityType]
    functions: tuple[ODataFunction, ...]
    skipped_actions: tuple[str, ...]
    notes: tuple[str, ...]


def _local_name(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def _map_edm_type(edm_type: str) -> tuple[str | None, bool]:
    """Return ``(json_type, needs_review)`` for an EDM type name."""
    if edm_type in _EDM_TYPE_MAP:
        return _EDM_TYPE_MAP[edm_type], False
    return None, True


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() == "true"


def safe_odata_param_name(raw_name: str, used: set[str]) -> str:
    """Sanitize an OData parameter or filter name to match ``^[A-Za-z0-9_.-]{1,64}$``."""
    base = _MCP_PARAM_UNSAFE_RE.sub("_", raw_name).strip("_") or "param"
    base = base[:_MCP_PARAM_MAX_LEN]
    candidate = base
    suffix = 2
    while candidate in used:
        tag = f"_{suffix}"
        candidate = f"{base[: _MCP_PARAM_MAX_LEN - len(tag)]}{tag}"
        suffix += 1
    used.add(candidate)
    return candidate


def _check_raw_bytes(raw: bytes, source_label: str) -> None:
    if len(raw) > MAX_METADATA_BYTES:
        raise ODataMetadataError(
            f"OData metadata '{source_label}' exceeds {MAX_METADATA_BYTES} bytes."
        )
    if b"\x00" in raw:
        raise ODataMetadataError(
            f"OData metadata '{source_label}' contains NUL bytes and was rejected."
        )
    if _DTD_OR_ENTITY_RE.search(raw):
        raise ODataMetadataError(
            f"OData metadata '{source_label}' contains a DTD or ENTITY declaration and was rejected."
        )


def _detect_version(root: Any) -> tuple[str, str | None]:
    edmx_version = root.attrib.get("Version")
    tag = root.tag
    if tag.startswith(f"{{{_EDMX_V4_NS}}}") or (edmx_version or "").startswith("4."):
        return "4.0", edmx_version
    if tag.startswith(f"{{{_EDMX_V2_NS}}}") or (edmx_version or "").startswith(("1.", "2.", "3.")):
        return "2.0", edmx_version
    return "2.0", edmx_version


def _parse_entity_type(elem: Any, namespace: str) -> ODataEntityType:
    name = elem.attrib.get("Name", "")
    full_name = f"{namespace}.{name}" if namespace else name
    keys: list[str] = []
    properties: list[ODataProperty] = []

    for child in elem:
        local = _local_name(child.tag)
        if local == "Key":
            for ref in child:
                if _local_name(ref.tag) == "PropertyRef" and ref.attrib.get("Name"):
                    keys.append(ref.attrib["Name"])
        elif local == "Property":
            prop_name = child.attrib.get("Name", "")
            edm_type = child.attrib.get("Type", "")
            json_type, needs_review = _map_edm_type(edm_type)
            properties.append(
                ODataProperty(
                    name=prop_name,
                    edm_type=edm_type,
                    json_type=json_type,
                    nullable=_parse_bool(child.attrib.get("Nullable"), default=True),
                    needs_review=needs_review,
                )
            )

    return ODataEntityType(
        full_name=full_name,
        name=name,
        namespace=namespace,
        keys=tuple(keys),
        properties=tuple(properties),
    )


def _parse_parameters(elem: Any) -> list[ODataParameter]:
    params: list[ODataParameter] = []
    for child in elem:
        if _local_name(child.tag) != "Parameter":
            continue
        edm_type = child.attrib.get("Type", "")
        json_type, needs_review = _map_edm_type(edm_type)
        params.append(
            ODataParameter(
                name=child.attrib.get("Name", ""),
                edm_type=edm_type,
                json_type=json_type,
                nullable=_parse_bool(child.attrib.get("Nullable"), default=True),
                needs_review=needs_review,
            )
        )
    return params


def _v2_http_method(elem: Any) -> str:
    for key, value in elem.attrib.items():
        if key == f"{{{_M_V2_NS}}}HttpMethod" or _local_name(key) == "HttpMethod":
            return value.strip().upper()
    return ""


def _parse_v4_function(elem: Any, fn_name: str) -> ODataFunction:
    is_bound = _parse_bool(elem.attrib.get("IsBound"), default=False)
    params = _parse_parameters(elem)
    binding_type: str | None = None
    if is_bound and params:
        binding_type = params[0].edm_type
        params = params[1:]
    return_type: str | None = None
    for grand in elem:
        if _local_name(grand.tag) == "ReturnType":
            return_type = grand.attrib.get("Type")
            break
    fn_notes = [
        f"Parameter '{param.name}' has unsupported EDM type '{param.edm_type}'."
        for param in params
        if param.needs_review
    ]
    return ODataFunction(
        name=fn_name,
        http_method="GET",
        is_bound=is_bound,
        binding_type=binding_type,
        parameters=tuple(params),
        return_type=return_type,
        needs_review=True,
        notes=tuple(fn_notes),
    )


def parse_metadata(raw: str | bytes, source_label: str = "<odata $metadata>") -> ODataMetadata:
    """Parse an OData v2 or v4 CSDL/EDMX ``$metadata`` document safely."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    _check_raw_bytes(raw_bytes, source_label)

    try:
        root = DefusedET.fromstring(
            raw_bytes,
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        raise ODataMetadataError(
            f"OData metadata '{source_label}' was rejected by XML safety checks: {exc}"
        ) from exc
    except DefusedET.ParseError as exc:
        raise ODataMetadataError(
            f"OData metadata '{source_label}' is not well-formed XML: {exc}"
        ) from exc

    if _local_name(root.tag) != "Edmx":
        raise ODataMetadataError(
            f"OData metadata '{source_label}' does not have an Edmx root element."
        )

    version, edmx_version = _detect_version(root)
    schemas: list[Any] = []
    for child in root:
        if _local_name(child.tag) == "DataServices":
            for grand in child:
                if _local_name(grand.tag) == "Schema":
                    schemas.append(grand)
    if not schemas:
        raise ODataMetadataError(
            f"OData metadata '{source_label}' contains no DataServices/Schema elements."
        )

    entity_types: dict[str, ODataEntityType] = {}
    unbound_v4_functions: dict[str, ODataFunction] = {}
    alias_map: dict[str, str] = {}
    for schema in schemas:
        namespace = schema.attrib.get("Namespace", "")
        alias = schema.attrib.get("Alias")
        if alias and namespace:
            alias_map[alias] = namespace
        for child in schema:
            local = _local_name(child.tag)
            if local == "EntityType":
                entity_type = _parse_entity_type(child, namespace)
                entity_types[entity_type.full_name] = entity_type
            elif local == "Function" and version == "4.0":
                fn_name = child.attrib.get("Name", "")
                parsed_fn = _parse_v4_function(child, fn_name)
                if not parsed_fn.is_bound:
                    qualified_fn = f"{namespace}.{fn_name}" if namespace else fn_name
                    unbound_v4_functions[qualified_fn] = parsed_fn

    def resolve_qualified(name: str) -> str:
        if "." in name:
            prefix, rest = name.split(".", 1)
            if prefix in alias_map:
                return f"{alias_map[prefix]}.{rest}"
        return name

    def resolve_type(name: str) -> ODataEntityType | None:
        if name in entity_types:
            return entity_types[name]
        return entity_types.get(resolve_qualified(name))

    entity_sets: list[ODataEntitySet] = []
    functions: list[ODataFunction] = []
    skipped_actions: list[str] = []
    skipped_set: set[str] = set()
    notes: list[str] = []

    def record_skipped(name: str) -> None:
        if name not in skipped_set:
            skipped_set.add(name)
            skipped_actions.append(name)

    for schema in schemas:
        namespace = schema.attrib.get("Namespace", "")
        for child in schema:
            local = _local_name(child.tag)
            if local == "Action":
                action_name = child.attrib.get("Name", "")
                qualified = f"{namespace}.{action_name}" if namespace else action_name
                record_skipped(qualified)
                notes.append(f"Skipped OData action '{qualified}' (write operations are hidden).")
            elif local == "Function" and version == "4.0":
                if _parse_bool(child.attrib.get("IsBound"), default=False):
                    # Bound v4 functions hang off an entity set path; unbound
                    # functions are exposed only via a FunctionImport below.
                    functions.append(_parse_v4_function(child, child.attrib.get("Name", "")))
            elif local == "EntityContainer":
                for entry in child:
                    entry_local = _local_name(entry.tag)
                    if entry_local == "EntitySet":
                        es_name = entry.attrib.get("Name", "")
                        et_name = entry.attrib.get("EntityType", "")
                        resolved = resolve_type(et_name)
                        es_notes: list[str] = []
                        if resolved is None:
                            es_notes.append(
                                f"EntitySet '{es_name}' references unresolved EntityType '{et_name}'."
                            )
                        elif not resolved.keys:
                            es_notes.append(
                                f"EntitySet '{es_name}' EntityType '{et_name}' declares no key properties."
                            )
                        entity_sets.append(
                            ODataEntitySet(
                                name=es_name,
                                entity_type_name=et_name,
                                entity_type=resolved,
                                notes=tuple(es_notes),
                            )
                        )
                        notes.extend(es_notes)
                    elif entry_local == "ActionImport":
                        ai_name = entry.attrib.get("Name", "")
                        action_ref = entry.attrib.get("Action", "")
                        target = resolve_qualified(action_ref) if action_ref else ai_name
                        record_skipped(target)
                        notes.append(
                            f"Skipped OData ActionImport '{ai_name}' (write operations are hidden)."
                        )
                    elif entry_local == "FunctionImport" and version == "4.0":
                        fi_name = entry.attrib.get("Name", "")
                        fn_ref = entry.attrib.get("Function", "")
                        resolved_fn = unbound_v4_functions.get(resolve_qualified(fn_ref))
                        if resolved_fn is None:
                            notes.append(
                                f"Skipped OData v4 FunctionImport '{fi_name}' "
                                f"(references unresolved unbound Function '{fn_ref}')."
                            )
                            continue
                        functions.append(
                            ODataFunction(
                                name=fi_name,
                                http_method="GET",
                                is_bound=False,
                                binding_type=None,
                                parameters=resolved_fn.parameters,
                                return_type=resolved_fn.return_type,
                                needs_review=resolved_fn.needs_review,
                                notes=resolved_fn.notes,
                            )
                        )
                    elif entry_local == "FunctionImport" and version != "4.0":
                        fi_name = entry.attrib.get("Name", "")
                        method = _v2_http_method(entry)
                        if method != "GET":
                            record_skipped(fi_name)
                            reason = f"method {method}" if method else "no HttpMethod specified"
                            notes.append(
                                f"Skipped OData v2 FunctionImport '{fi_name}' ({reason}; only GET is exposed)."
                            )
                            continue
                        params = _parse_parameters(entry)
                        fn_notes = [
                            f"Parameter '{p.name}' has unsupported EDM type '{p.edm_type}'."
                            for p in params
                            if p.needs_review
                        ]
                        functions.append(
                            ODataFunction(
                                name=fi_name,
                                http_method="GET",
                                is_bound=False,
                                binding_type=None,
                                parameters=tuple(params),
                                return_type=entry.attrib.get("ReturnType"),
                                needs_review=True,
                                notes=tuple(fn_notes),
                            )
                        )

    return ODataMetadata(
        version=version,
        edmx_version=edmx_version,
        entity_sets=tuple(entity_sets),
        entity_types=entity_types,
        functions=tuple(functions),
        skipped_actions=tuple(skipped_actions),
        notes=tuple(notes),
    )


def load_metadata_file(path: str) -> ODataMetadata:
    """Read and parse a saved OData ``$metadata`` XML file with size and safety limits."""
    source = Path(path)
    try:
        if source.stat().st_size > MAX_METADATA_BYTES:
            raise ODataMetadataError(
                f"OData metadata file '{path}' exceeds {MAX_METADATA_BYTES} bytes."
            )
        raw = source.read_bytes()
    except ODataMetadataError:
        raise
    except OSError as exc:
        raise ODataMetadataError(f"Could not read OData metadata file '{path}': {exc}") from exc
    return parse_metadata(raw, source_label=path)

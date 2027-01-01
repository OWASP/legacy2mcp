"""
Decides which XML attributes of a WSDL type become tool arguments.

zeep parses attributes, but drops `fixed` and `use="prohibited"`, and the
`use` of an attribute given as a `ref`. `XsdAttributes` reads those from the
documents zeep loaded, like `xsd_enumerations` does for enumerations.

A type is looked up by the qualified name zeep gave it. zeep names an inline
(anonymous) type after its element, so one name can stand for several types.
Where those disagree about an attribute, it stays an ordinary argument: the
caller can then still send a value that works.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from zeep.xsd import AnyAttribute
from zeep.xsd.elements.indicators import Indicator

from legacy2mcp.schema.xsd_choices import arguments_of

_XSD_NAMESPACE = "http://www.w3.org/2001/XMLSchema"
_XSD = f"{{{_XSD_NAMESPACE}}}"
_XML_NAMESPACE = "http://www.w3.org/XML/1998/namespace"
_SOAP_ENCODING_NAMESPACES = (
    "http://schemas.xmlsoap.org/soap/encoding/",
    "http://www.w3.org/2003/05/soap-encoding",
)

# What MCP clients accept as a property name.
_PROPERTY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


class UnsupportedAttributeError(Exception):
    """A required attribute can't be offered as a tool argument."""


@dataclass(frozen=True)
class AttributeUse:
    required: bool = False
    prohibited: bool = False
    fixed: str | None = None


_Uses = dict[str, AttributeUse]  # by the attribute's qualified name, as lxml writes it


class XsdAttributes:
    """How each complex type's attributes are declared in the XSD."""

    def __init__(self, documents: Iterable[Any] = ()) -> None:
        # (tag, namespace, name) -> nodes. The namespace is None for a schema
        # without a targetNamespace, which takes the one that includes it.
        self._nodes: dict[tuple[str, str | None, str], list[Any]] = {}
        self._cache: dict[tuple[str, str | None, str], _Uses] = {}
        for root in documents:
            for schema in root.iter(f"{_XSD}schema"):
                namespace = schema.get("targetNamespace")
                for node in schema.iter(f"{_XSD}complexType"):
                    inline = node.get("name") is None
                    name = node.getparent().get("name") if inline else node.get("name")
                    self._add("inlineType" if inline else "complexType", namespace, name, node)
                for tag in ("attributeGroup", "attribute"):
                    for node in schema.findall(f"{_XSD}{tag}"):
                        self._add(tag, namespace, node.get("name"), node)

    def _add(self, tag: str, namespace: str | None, name: str | None, node: Any) -> None:
        if name is not None:
            self._nodes.setdefault((tag, namespace, name.strip()), []).append(node)

    def uses(self, qname: Any) -> _Uses:
        """The attributes declared for the complex type `qname` (an lxml QName)."""
        if qname is None:
            return {}
        named = self._merged("complexType", qname.namespace, qname.localname)
        inline = self._merged("inlineType", qname.namespace, qname.localname)
        return _agreed([named, inline])

    def _find(self, tag: str, namespace: str | None, name: str) -> list[Any]:
        nodes = self._nodes.get((tag, namespace, name), [])
        return nodes if namespace is None else nodes + self._nodes.get((tag, None, name), [])

    def _merged(self, tag: str, namespace: str | None, name: str) -> _Uses:
        key = (tag, namespace, name)
        if key not in self._cache:
            self._cache[key] = {}  # what a type or group that includes itself gets
            self._cache[key] = _agreed(
                [self._declared(node, namespace) for node in self._find(tag, namespace, name)]
            )
        return self._cache[key]

    def _declared(self, node: Any, namespace: str | None) -> _Uses:
        uses: _Uses = {}
        for content in ("simpleContent", "complexContent"):
            for kind in ("extension", "restriction"):
                derived = node.find(f"{_XSD}{content}/{_XSD}{kind}")
                if derived is not None:
                    node = derived
                    base = _reference(derived, "base", namespace)
                    if base is not None:
                        uses.update(self._merged("complexType", *base))
        for child in node:
            if child.tag == f"{_XSD}attributeGroup":
                group = _reference(child, "ref", namespace)
                if group is not None:
                    uses.update(self._merged("attributeGroup", *group))
            elif child.tag == f"{_XSD}attribute":
                uses.update(self._attribute(child, namespace))
        return uses

    def _attribute(self, node: Any, namespace: str | None) -> _Uses:
        fixed = node.get("fixed")
        ref = _reference(node, "ref", namespace)
        if ref is not None:
            attribute_namespace, name = ref
            if fixed is None:
                values = {item.get("fixed") for item in self._find("attribute", *ref)}
                fixed = values.pop() if len(values) == 1 else None
        elif node.get("name") is not None:
            name = node.get("name").strip()
            schema = next(node.iterancestors(f"{_XSD}schema"))
            form = node.get("form", schema.get("attributeFormDefault"))
            attribute_namespace = namespace if form == "qualified" else None
        else:
            return {}
        key = f"{{{attribute_namespace}}}{name}" if attribute_namespace else name
        use = node.get("use")
        return {key: AttributeUse(use == "required", use == "prohibited", fixed)}


def _reference(node: Any, attribute: str, namespace: str | None) -> tuple[str | None, str] | None:
    value = node.get(attribute)
    if value is None:
        return None
    prefix, _, name = value.strip().rpartition(":")
    if prefix == "xml":
        return _XML_NAMESPACE, name
    return node.nsmap.get(prefix or None, namespace), name


def _agreed(candidates: list[_Uses]) -> _Uses:
    """Keep what every type that declares an attribute says about it."""
    merged: _Uses = {}
    for uses in candidates:
        for name, use in uses.items():
            known = merged.get(name, use)
            merged[name] = AttributeUse(
                required=known.required and use.required,
                prohibited=known.prohibited and use.prohibited,
                fixed=use.fixed if known.fixed == use.fixed else None,
            )
    return merged


def sendable_attributes(type_obj: Any) -> Iterator[tuple[str, Any]]:
    """(name, attribute) for a zeep type, using the names zeep accepts: an
    attribute that shares its name with an element is `attr__<name>`.
    `anyAttribute` stays closed, and SOAP encoding is zeep's own business."""
    for name, attribute in getattr(type_obj, "attributes", None) or []:
        if isinstance(attribute, AnyAttribute) or attribute.name is None:
            continue
        if attribute.qname.namespace not in _SOAP_ENCODING_NAMESPACES:
            yield name, attribute


class InputAttributes:
    """Picks the attributes of one operation's input that become arguments.

    `skipped` collects why an optional attribute was left out. A required one
    raises `UnsupportedAttributeError`, as no call could succeed without it."""

    def __init__(self, declared: XsdAttributes) -> None:
        self._declared = declared
        self.skipped: list[str] = []

    def arguments(self, type_obj: Any) -> Iterator[tuple[str, Any, bool]]:
        """(name, attribute, required) for each attribute a caller may set."""
        uses = self._declared.uses(getattr(type_obj, "qname", None))
        attributes = list(sendable_attributes(type_obj))
        names = Counter([name for name, _ in type_obj.elements] + [name for name, _ in attributes])
        for name, attribute in attributes:
            use = uses.get(attribute.qname.text, AttributeUse())
            if use.prohibited or use.fixed is not None:
                continue
            required = attribute.required or use.required
            if not _PROPERTY_NAME.fullmatch(name):
                problem = "its name isn't a valid MCP property name (A-Z, a-z, 0-9, '_', '.', '-', up to 64)"
            elif names[name] > 1:
                problem = "another field of the type has the same name"
            else:
                yield name, attribute, required
                continue
            qname = getattr(type_obj, "qname", None)
            where = f"XML attribute '{name}' of type '{qname.localname if qname is not None else 'anonymous'}'"
            if required:
                raise UnsupportedAttributeError(f"required {where} can't be an argument: {problem}")
            message = f"optional {where} was left out: {problem}"
            if message not in self.skipped:
                self.skipped.append(message)


def fill_fixed(type_obj: Any, value: Any, declared: XsdAttributes) -> Any:
    """A copy of `value` with the required `fixed` attributes added. They have
    one legal value, so they're sent for the caller instead of being arguments."""
    if isinstance(value, list):
        return [fill_fixed(type_obj, item, declared) for item in value]
    if not isinstance(value, dict) or getattr(type_obj, "elements", None) is None:
        return value
    filled = dict(value)
    for name, item in arguments_of(type_obj):
        if name in filled:
            inner = item if isinstance(item, Indicator) else getattr(item, "type", None)
            filled[name] = fill_fixed(inner, filled[name], declared)
    uses = declared.uses(getattr(type_obj, "qname", None))
    for name, attribute in sendable_attributes(type_obj):
        use = uses.get(attribute.qname.text, AttributeUse())
        if use.fixed is not None and not use.prohibited and (attribute.required or use.required):
            filled[name] = _python_value(attribute, use.fixed)
    return filled


def _python_value(attribute: Any, text: str) -> Any:
    try:
        return attribute.type.pythonvalue(text)
    except Exception:  # a type zeep can't read: send the text as it was declared
        return text

"""Closed schemas and matching omniORBpy conversions, used inside the helper."""

import base64
import keyword
import math
from decimal import Decimal

_RANGES = {
    "short": (-(2**15), 2**15 - 1),
    "long": (-(2**31), 2**31 - 1),
    "octet": (0, 255),
    "ushort": (0, 65535),
    "ulong": (0, 2**32 - 1),
    "ulonglong": (0, 2**64 - 1),
    "longlong": (-(2**63), 2**63 - 1),
}


def mapped(name):
    return "_" + name if keyword.iskeyword(name) else name


def closed(fields):
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def schema(t, maximum):
    kind = t["kind"]
    if kind == "boolean":
        return {"type": "boolean"}
    if kind in ("float", "double"):
        return {"type": "number"}
    if kind in ("char", "wchar"):
        return {"type": "string", "minLength": 1, "maxLength": 1}
    if kind in ("string", "wstring"):
        return {"type": "string", **({"maxLength": t["bound"]} if t["bound"] else {})}
    if kind == "enum":
        return {"type": "string", "enum": t["values"]}
    if kind in _RANGES:
        low, high = _RANGES[kind]
        if kind in ("short", "long", "octet"):
            return {"type": "integer", "minimum": low, "maximum": high}
        return {"type": "string", "pattern": r"^-?[0-9]+$" if low else r"^[0-9]+$",
                "maxLength": max(len(str(low)), len(str(high)))}
    if kind == "fixed":
        return {"type": "string", "pattern": r"^-?[0-9]+([.][0-9]+)?$", "maxLength": t["digits"] + 3}
    if kind == "struct":
        return closed({n: schema(f, maximum) for n, f in t["fields"].items()})
    if kind in ("sequence", "array"):
        size = t["bound"] or maximum
        if not size:
            raise ValueError("unbounded sequence")
        if kind == "sequence" and t["item"]["kind"] == "octet":
            return {"type": "string", "contentEncoding": "base64", "maxLength": 4 * ((size + 2) // 3)}
        result = {"type": "array", "items": schema(t["item"], maximum), "maxItems": size}
        if kind == "array":
            result["minItems"] = size
        return result
    raise ValueError("unsupported IDL type")


def describe(op, maximum):
    inputs, outputs = {}, {}
    if op["return"]["kind"] != "void":
        outputs["return_value"] = schema(op["return"], maximum)
    for p in op["params"]:
        field = schema(p["type"], maximum)
        if p["mode"] != "out":
            inputs[p["name"]] = field
        if p["mode"] != "in":
            if p["name"] in outputs:
                raise ValueError("ambiguous result")
            outputs[p["name"]] = field
    return {"input": closed(inputs), "output": closed(outputs)}


def convert(t, value, maximum, *, to_idl):
    kind = t["kind"]
    if kind in _RANGES:
        number = int(value)
        low, high = _RANGES[kind]
        if not low <= number <= high:
            raise ValueError("integer out of range")
        return number if to_idl or kind in ("short", "long", "octet") else str(number)
    if kind == "fixed":
        if not to_idl:
            return format(Decimal(str(value)), "f")
        from omniORB import CORBA

        if len(value.partition(".")[2]) > t["scale"]:
            raise ValueError("fixed scale exceeded")
        return CORBA.fixed(t["digits"], t["scale"], value)
    if kind in ("sequence", "array"):
        size = t["bound"] or maximum
        if kind == "sequence" and t["item"]["kind"] == "octet":
            raw = base64.b64decode(value, validate=True) if to_idl else value
            if len(raw) > size:
                raise ValueError("octet bound exceeded")
            return raw if to_idl else base64.b64encode(raw).decode("ascii")
        if len(value) > size or (kind == "array" and len(value) != size):
            raise ValueError("collection bound exceeded")
        items = [convert(t["item"], v, maximum, to_idl=to_idl) for v in value]
        if to_idl and t["item"]["kind"] == "char":
            return "".join(items)
        if to_idl and t["item"]["kind"] == "octet":
            return bytes(items)
        return items
    if kind in ("enum", "struct"):
        import omniORB

        cls = omniORB.findType(t["id"])
        if kind == "enum":
            return cls[3][t["values"].index(value)] if to_idl else t["values"][value._v]
        fields = {
            name: convert(field, value[name] if to_idl else getattr(value, mapped(name)),
                          maximum, to_idl=to_idl)
            for name, field in t["fields"].items()
        }
        return cls[1](*fields.values()) if to_idl else fields
    if kind in ("float", "double") and not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def call(target, name, op, arguments, maximum):
    args = [convert(p["type"], arguments[p["name"]], maximum, to_idl=True)
            for p in op["params"] if p["mode"] != "out"]
    result = getattr(target, mapped(name))(*args)
    outputs = {}
    if op["return"]["kind"] != "void":
        outputs["return_value"] = op["return"]
    outputs.update({p["name"]: p["type"] for p in op["params"] if p["mode"] != "in"})
    values = () if not outputs else (result,) if len(outputs) == 1 else result
    return {key: convert(t, v, maximum, to_idl=False)
            for (key, t), v in zip(outputs.items(), values, strict=True)}

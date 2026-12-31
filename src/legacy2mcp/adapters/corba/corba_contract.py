"""omniidl backend. Run alongside its Python backend in the helper only."""

import json
import os
from pathlib import Path

from omniidl import idlast, idltype

_KINDS = {code: name[3:] for name, code in vars(idltype).items() if name.startswith("tk_")}


def _type(t, depth=0):
    if depth > 10:
        raise ValueError("recursive type")
    t = t.unalias()
    kind = _KINDS[t.kind()]
    if kind == "alias":  # unalias stops at a typedef with dimensions
        decl = t.decl()
        result = _type(decl.alias().aliasType(), depth + 1)
        for size in reversed(decl.sizes()):
            result = dict(kind="array", bound=size, item=result)
        return result
    if kind == "sequence":
        return dict(kind=kind, bound=t.bound(), item=_type(t.seqType(), depth + 1))
    if kind in ("string", "wstring"):
        return dict(kind=kind, bound=t.bound())
    if kind == "fixed":
        return dict(kind=kind, digits=t.digits(), scale=t.scale())
    if kind == "enum":
        return dict(kind=kind, id=t.decl().repoId(),
                    values=[v.identifier() for v in t.decl().enumerators()])
    if kind == "struct":
        fields = {}
        for member in t.decl().members():
            for decl in member.declarators():
                field = _type(member.memberType(), depth + 1)
                for size in reversed(decl.sizes()):
                    field = dict(kind="array", bound=size, item=field)
                fields[decl.identifier()] = field
        return dict(kind=kind, id=t.decl().repoId(), fields=fields)
    return {"kind": kind}


def _interfaces(nodes):
    for node in nodes:
        if isinstance(node, idlast.Module):
            yield from _interfaces(node.definitions())
        elif isinstance(node, idlast.Interface) and not node.local() and not node.abstract():
            yield node


def run(tree, args):
    target = os.environ["CORBA_INTERFACE_ID"]
    selected = set(json.loads(os.environ["CORBA_OPERATIONS"]))
    api = next(i for i in _interfaces(tree.declarations()) if i.repoId() == target)
    operations = {}
    for op in api.all_callables():
        if not isinstance(op, idlast.Operation) or op.identifier() not in selected:
            continue
        try:
            if op.contexts():
                raise ValueError("context")
            operations[op.identifier()] = {
                "params": [
                    dict(name=p.identifier(), mode=p.dirtext(), type=_type(p.paramType()))
                    for p in op.parameters()
                ],
                "return": _type(op.returnType()),
            }
        except ValueError:
            operations[op.identifier()] = None
    Path("contract.json").write_text(json.dumps(operations), encoding="utf-8")

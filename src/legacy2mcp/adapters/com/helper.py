"""Private JSON lines protocol. Every COM object lives and dies in this process.

Runs as a script, possibly on another Python (a 32-bit one for 32-bit servers), so
it imports nothing from legacy2mcp.
"""

from __future__ import annotations

import base64
import datetime
import decimal
import json
import math
import os
import sys

LIMIT = 1024 * 1024
METHOD, PROPERTY_GET = 1, 2  # DISPATCH_METHOD, DISPATCH_PROPERTYGET
# VARTYPE -> (type, minimum, maximum)
TYPES = {
    2: ("integer", -(2**15), 2**15 - 1),
    3: ("integer", -(2**31), 2**31 - 1),
    4: ("number", None, None),
    5: ("number", None, None),
    6: ("number", None, None),
    7: ("date", None, None),
    8: ("string", None, None),
    11: ("boolean", None, None),
    12: ("any", None, None),
    14: ("number", None, None),
    16: ("integer", -(2**7), 2**7 - 1),
    17: ("integer", 0, 2**8 - 1),
    18: ("integer", 0, 2**16 - 1),
    19: ("integer", 0, 2**32 - 1),
    20: ("integer", -(2**63), 2**63 - 1),
    21: ("integer", 0, 2**64 - 1),
    22: ("integer", -(2**31), 2**31 - 1),
    23: ("integer", 0, 2**32 - 1),
}
VT_PTR, VT_USERDEFINED, VT_BYREF = 26, 29, 0x4000
PARAM_OUT, PARAM_IN, PARAM_OPTIONAL, PARAM_DEFAULT = 0x2, 0x1, 0x10, 0x20
TKIND_ENUM, TKIND_INTERFACE, TKIND_ALIAS = 0, 3, 6
# The server behind the object is gone: RPC unavailable, call failed, disconnected.
DEAD = {0x800706BA, 0x800706BE, 0x80010108, 0x80010007}


class ComFailure(Exception):
    """A message that is safe to show."""


def parameter_type(info, vt):
    """The JSON type of one parameter, or None when it can't be a plain value."""
    if isinstance(vt, tuple):
        if vt[0] == VT_PTR:  # ByRef, the VB6 default
            return parameter_type(info, vt[1])
        if vt[0] == VT_USERDEFINED:
            target = info.GetRefTypeInfo(vt[1])
            attributes = target.GetTypeAttr()
            if attributes.typekind == TKIND_ENUM:
                return TYPES[3]
            if attributes.typekind == TKIND_ALIAS:
                return parameter_type(target, attributes.tdescAlias)
        return None
    return TYPES.get(vt & ~VT_BYREF)


def describe_function(info, function):
    names = info.GetNames(function.memid)
    parameters = []
    for position, element in enumerate(function.args):
        vt, flags = element[0], element[1]
        name = names[position + 1] if position + 1 < len(names) else f"arg{position + 1}"
        required = not flags & (PARAM_OPTIONAL | PARAM_DEFAULT)
        found = parameter_type(info, vt)
        if found is None or (flags & PARAM_OUT and not flags & PARAM_IN):
            if required:
                return {"unsupported": f"parameter '{name}' is not a plain input value"}
            found = (None, None, None)
        parameters.append(
            {"name": name, "type": found[0], "minimum": found[1], "maximum": found[2], "required": required}
        )
    return {"kind": "method" if function.invkind == METHOD else "property", "parameters": parameters}


def dispatch_side(info):
    """The IDispatch view of a dual interface, whose own view lists raw vtable functions."""
    if info.GetTypeAttr().typekind == TKIND_INTERFACE:
        return info.GetRefTypeInfo(info.GetRefTypeOfImplType(-1))
    return info


def describe(info, members):
    """Signatures of the wanted members; a member the object doesn't have maps to None."""
    wanted = {name.lower(): name for name in members}
    result = dict.fromkeys(members)
    for index in range(info.GetTypeAttr().cFuncs):
        function = info.GetFuncDesc(index)
        name = wanted.get(info.GetNames(function.memid)[0].lower())
        if name and (function.invkind == PROPERTY_GET or function.invkind == METHOD and result[name] is None):
            result[name] = describe_function(info, function)
    for index in range(info.GetTypeAttr().cVars):  # plain fields of a dispinterface
        name = wanted.get(info.GetNames(info.GetVarDesc(index).memid)[0].lower())
        if name:
            result[name] = {"kind": "property", "parameters": []}
    return result


def to_com(value, kind):
    if kind == "date":
        try:
            moment = datetime.datetime.fromisoformat(value)
        except ValueError:
            moment = None
        if moment is None or moment.tzinfo is not None or moment.year < 100:
            raise ComFailure("Dates look like 2026-01-31T09:30:00, without an offset, from the year 100 on.")
        # pywin32 shifts a naive datetime from local time to UTC. COM dates have no
        # time zone, so label it as UTC to send the same clock time.
        return moment.replace(tzinfo=datetime.timezone.utc)
    if isinstance(value, int) and not -(2**63) <= value < 2**64:
        raise ComFailure("COM has no integer that large.")  # pywin32 would round it to a double
    return value


def to_json(value, depth=0):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None).isoformat()  # pywin32 labels local times as UTC
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, (list, tuple)):
        if depth == 10:
            raise TypeError("an array nested more than 10 deep")
        return [to_json(item, depth + 1) for item in value]
    raise TypeError("a COM object")


def error_text(exc):
    """The server's own description and the code, on one line."""
    code = exc.hresult & 0xFFFFFFFF
    details = exc.excepinfo
    if details and details[5]:
        code = details[5] & 0xFFFFFFFF
    text = (details and details[2]) or exc.strerror or "COM call failed"
    return f"{' '.join(str(text).split())[:500]} (0x{code:08X})"


class Session:
    """Objects by ProgID, created on first use and kept until the process ends."""

    def __init__(self, create, type_info, com_error, missing):
        self.create, self.type_info = create, type_info
        self.com_error, self.missing = com_error, missing
        self.objects = {}

    def new(self, prog_id):
        try:
            return self.create(prog_id)
        except self.com_error as exc:
            raise ComFailure(f"Could not create {prog_id}: {error_text(exc)}") from None

    def call(self, prog_id, member, kind, arguments):
        values = [self.missing if a is None else to_com(a["value"], a["type"]) for a in arguments]
        while values and values[-1] is self.missing:
            values.pop()
        if prog_id not in self.objects:
            self.objects[prog_id] = self.new(prog_id)
        target = self.objects[prog_id]
        try:
            # The flag keeps a property read from running a method of the same name.
            flag = METHOD if kind == "method" else PROPERTY_GET
            value = target.Invoke(target.GetIDsOfNames(member), 0, flag, True, *values)
        except self.com_error as exc:
            if exc.hresult & 0xFFFFFFFF in DEAD:
                self.objects.pop(prog_id, None)
            raise ComFailure(error_text(exc)) from None
        except (OSError, OverflowError, TypeError, ValueError) as exc:
            # pywin32 converts both the arguments and the result, so the call may have run.
            raise ComFailure(f"A value could not be converted ({type(exc).__name__}). The call may have run.") from None
        try:
            return {"value": to_json(value)}
        except TypeError as exc:
            # The call has already run, so this isn't a failure.
            return {"value": None, "unsupported_result": f"The call returned {exc}, which has no JSON form here."}

    def handle(self, request):
        try:
            if request["op"] == "describe":
                return {"result": describe(self.type_info(request["prog_id"]), request["members"])}
            return {"result": self.call(request["prog_id"], request["member"], request["kind"], request["arguments"])}
        except ComFailure as exc:
            return {"error": str(exc)}
        except self.com_error as exc:
            return {"error": f"{request['prog_id']}: {error_text(exc)}"}


def serve(session, requests, replies):
    for line in requests:
        data = json.dumps(session.handle(json.loads(line))).encode("ascii")
        if len(data) > LIMIT:
            data = b'{"error": "The call ran, but its result is larger than 1 MiB."}'
        replies.write(data + b"\n")
        replies.flush()


def windows_session():
    import winreg

    import pythoncom
    import pywintypes

    # CLSCTX_SERVER would also follow a registration that points at another machine.
    local = pythoncom.CLSCTX_INPROC_SERVER | pythoncom.CLSCTX_LOCAL_SERVER

    def create(prog_id):
        return pythoncom.CoCreateInstance(
            pywintypes.IID(prog_id), None, local, pythoncom.IID_IDispatch
        )

    def registered_type_info(prog_id):
        """The default interface from the registered type library, without starting the server."""
        clsid = pywintypes.IID(prog_id)
        library = winreg.QueryValue(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\TypeLib")
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"TypeLib\{library}") as key:
            versions = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
        major, minor = max(tuple(int(part, 16) for part in v.split(".")) for v in versions)
        coclass = pythoncom.LoadRegTypeLib(library, major, minor, 0).GetTypeInfoOfGuid(clsid)
        for index in range(coclass.GetTypeAttr().cImplTypes):
            if coclass.GetImplTypeFlags(index) & 3 == 1:  # default, and not an event source
                return dispatch_side(coclass.GetRefTypeInfo(coclass.GetRefTypeOfImplType(index)))
        raise ValueError()

    def type_info(prog_id):
        try:
            return registered_type_info(prog_id)
        except (OSError, ValueError, pywintypes.com_error):
            pass
        target = create(prog_id)
        try:
            if target.GetTypeInfoCount():
                return dispatch_side(target.GetTypeInfo())
        except pywintypes.com_error:
            pass
        raise ComFailure(f"{prog_id} has no usable type library. Set kind and parameters for each member.")

    return Session(create, type_info, pywintypes.com_error, pythoncom.ArgNotFound)


def main():
    # A COM server may print. Keep the reply pipe to ourselves.
    replies = os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 1)
    try:
        session = windows_session()
    except ImportError:
        replies.write(b'{"error": "setup"}\n')
        replies.flush()
        return
    replies.write(b'{"result": "ready"}\n')
    replies.flush()
    serve(session, sys.stdin.buffer, replies)


if __name__ == "__main__":
    main()

"""The COM adapter with fake objects on every system, and with real ones on Windows."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import decimal
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.com import helper
from legacy2mcp.adapters.com.adapter import ComAdapter
from legacy2mcp.adapters.com.bridge import Bridge
from legacy2mcp.adapters.com.settings import ComAdapterSettings
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
    load_config,
)
from legacy2mcp.server import Legacy2McpApp

FAKE = Path(__file__).with_name("fake_helper.py")


def member(name, kind="method", *parameters, **extra):
    return {"name": name, "kind": kind, "parameters": [dict(p) for p in parameters], **extra}


def ledger(*members, writes=True, timeout=20):
    settings = ComAdapterSettings(
        allow_write_operations=writes,
        timeout_seconds=timeout,
        objects=[{"name": "ledger", "prog_id": "Acme.Ledger", "members": list(members)}],
    )
    return ComAdapter("erp", settings, bridge=Bridge(sys.executable, timeout, helper=FAKE))


@pytest.fixture
def make():
    made = []

    def build(*members, **options):
        made.append(ledger(*members, **options))
        made[-1].discover_tools()
        return made[-1]

    yield build
    for adapter in made:
        adapter.close()


# ---------- which tools exist ----------


def test_only_plain_properties_are_reads_unless_marked():
    members = [
        member("Post", "method", {"name": "Text"}),
        member("Find", "method", read_only=True),
        member("Count", "property"),
        member("NextNumber", "property", read_only=False),
        member("Item", "property", {"name": "Key"}),
        member("Name", "property", {"name": "Key"}, read_only=True),
    ]
    read_only = {t.name: t.metadata["side_effect"] for t in ledger(*members, writes=False).discover_tools()}
    assert read_only == {"erp_ledger_Find": "read", "erp_ledger_Count": "read", "erp_ledger_Name": "read"}
    everything = {t.name: t.metadata["side_effect"] for t in ledger(*members).discover_tools()}
    assert everything == read_only | {
        "erp_ledger_Post": "write",
        "erp_ledger_NextNumber": "write",
        "erp_ledger_Item": "write",
    }


async def test_a_disabled_write_cannot_be_called(make):
    adapter = make(member("Post"), writes=False)
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("erp_ledger_Post", {})


def test_the_schema_comes_from_the_configured_parameters():
    [tool] = ledger(
        member("Post", "method", {"name": "Amount", "type": "number"}, {"name": "On", "type": "date", "required": False})
    ).discover_tools()
    assert tool.input_schema["properties"]["Amount"] == {"type": "number"}
    assert tool.input_schema["required"] == ["Amount"]
    assert tool.input_schema["additionalProperties"] is False


def test_writes_are_off_by_default_and_the_template_loads():
    assert ComAdapterSettings(objects=[{"name": "a", "prog_id": "A.B", "members": [{"name": "C"}]}]).allow_write_operations is False
    template = Path(__file__).resolve().parents[3] / "examples" / "com" / "config.template.yaml"
    [adapter] = load_config(template).adapters
    assert [o.prog_id for o in adapter.com_settings().objects] == ["Acme.Ledger", "Acme.Rates"]


def test_integer_limits_reach_the_schema():
    signature = helper.describe(TypeInfo([(["Post", "Small"], 1, [(2, 1)])]), ["Post"])
    adapter = ComAdapter(
        "erp",
        ComAdapterSettings(
            allow_write_operations=True,
            objects=[{"name": "ledger", "prog_id": "Acme.Ledger", "members": [{"name": "Post"}]}],
        ),
        bridge=SimpleNamespace(request=lambda message: signature),
    )
    [tool] = adapter.discover_tools()
    assert tool.input_schema["properties"] == {"Small": {"type": "integer", "minimum": -32768, "maximum": 32767}}


def test_an_optional_parameter_without_a_plain_type_is_not_offered():
    signature = {"Save": {"kind": "method", "parameters": [{"name": "Parent", "type": None, "required": False}]}}
    settings = ComAdapterSettings(
        allow_write_operations=True,
        objects=[{"name": "ledger", "prog_id": "Acme.Ledger", "members": [{"name": "Save"}]}],
    )
    [tool] = ComAdapter("erp", settings, bridge=SimpleNamespace(request=lambda message: signature)).discover_tools()
    assert tool.input_schema["properties"] == {}


def test_an_object_without_a_type_library_needs_a_signature(make):
    with pytest.raises(AdapterError, match="Acme.Ledger has no type library"):
        make({"name": "Post"})


@pytest.mark.parametrize(
    "change",
    [
        {"prog_id": "script:http://example.org/a.sct"},
        {"prog_id": "winmgmts:"},
        {"members": []},
        {"members": [{"name": "A.B"}]},
        {"members": [{"name": "Post", "kind": "method"}]},
        {"members": [{"name": "Post", "parameters": []}]},
        {"members": [{"name": "Post"}, {"name": "POST"}]},
        {"members": [member("Post", "method", {"name": "a"}, {"name": "A"})]},
        {"members": [{"name": "Post", "write": True}]},
    ],
)
def test_bad_objects_are_refused_when_the_config_loads(change):
    target = {"name": "ledger", "prog_id": "Acme.Ledger", "members": [{"name": "Post"}]}
    with pytest.raises(ValidationError):
        ComAdapterSettings(objects=[target | change])


# ---------- calls through the helper process ----------


async def test_calls_share_one_object_and_return_plain_values(make):
    adapter = make(member("Post", "method", {"name": "Text"}), member("Count", "property"))
    assert await adapter.invoke("erp_ledger_Post", {"Text": "a"}) == {"value": 1}
    assert await adapter.invoke("erp_ledger_Post", {"Text": "b"}) == {"value": 2}
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 2}


async def test_left_out_arguments_keep_their_position(make):
    names = [{"name": n, "required": False} for n in ("A", "B", "C")]
    adapter = make(member("Echo", "method", *names))
    assert await adapter.invoke("erp_ledger_Echo", {"B": "x"}) == {"value": [None, "x"]}
    assert await adapter.invoke("erp_ledger_Echo", {}) == {"value": []}


async def test_the_objects_own_error_is_shown_and_the_object_survives(make):
    adapter = make(member("Post"), member("Close"), member("Count", "property"))
    await adapter.invoke("erp_ledger_Post", {})
    with pytest.raises(AdapterError, match=r"^Period is closed \(0x800A03EC\)$"):
        await adapter.invoke("erp_ledger_Close", {})
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 1}


async def test_a_property_read_never_runs_a_method(make):
    adapter = make(member("Post", "property"), member("Count", "property"))
    with pytest.raises(AdapterError):
        await adapter.invoke("erp_ledger_Post", {})
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_a_stuck_call_is_stopped_and_the_next_one_works(make):
    adapter = make(member("Hang"), member("Count", "property"), timeout=3)
    await adapter.invoke("erp_ledger_Count", {})
    process = adapter.bridge.process
    with pytest.raises(AdapterError, match="did not finish in 3 seconds.*may still have taken effect"):
        await adapter.invoke("erp_ledger_Hang", {})
    assert process.poll() is not None
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_the_timeout_holds_when_the_object_started_a_program(make):
    adapter = make(member("HangWithChild"), member("Count", "property"), timeout=3)
    await adapter.invoke("erp_ledger_Count", {})
    started = time.monotonic()
    with pytest.raises(AdapterError, match="did not finish in 3 seconds"):
        await adapter.invoke("erp_ledger_HangWithChild", {})
    assert time.monotonic() - started < 8  # the program runs for 12 seconds
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_a_call_is_not_sent_when_close_comes_during_the_start(make, monkeypatch):
    adapter = make(member("Post"))
    start = adapter.bridge._start
    sent = []
    monkeypatch.setattr(adapter.bridge, "_start", lambda: (start(), setattr(adapter.bridge, "closed", True)))
    exchange = adapter.bridge._exchange
    monkeypatch.setattr(adapter.bridge, "_exchange", lambda data, **k: (sent.append(data), exchange(data, **k))[1])
    with pytest.raises(AdapterError, match="closed"):
        await adapter.invoke("erp_ledger_Post", {})
    assert sent == [b""] and adapter.bridge.process is None


async def test_an_error_that_quotes_an_argument_stays_out_of_the_audit_message(make):
    with pytest.raises(AdapterError, match="Bad password hunter2") as caught:
        await make(member("Quote", "method", {"name": "Password"})).invoke("erp_ledger_Quote", {"Password": "hunter2"})
    assert caught.value.audit_message == "COM call failed (0x800A03EC)"


async def test_a_crash_is_reported_and_the_next_call_works(make):
    adapter = make(member("Crash"), member("Count", "property"))
    with pytest.raises(AdapterError, match="helper process stopped"):
        await adapter.invoke("erp_ledger_Crash", {})
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_results_without_a_json_form_are_not_reported_as_failures(make):
    adapter = make(member("Object"), member("Big"))
    result = await adapter.invoke("erp_ledger_Object", {})
    assert result["value"] is None and "COM object" in result["unsupported_result"]
    with pytest.raises(AdapterError, match="The call ran, but its result is larger than 1 MiB"):
        await adapter.invoke("erp_ledger_Big", {})


async def test_dates_need_the_documented_form(make):
    adapter = make(member("Echo", "method", {"name": "On", "type": "date"}))
    assert await adapter.invoke("erp_ledger_Echo", {"On": "2026-01-31T09:30:00"}) == {"value": ["2026-01-31T09:30:00"]}
    for bad in ("2026-01-31T09:30:00+05:30", "tomorrow", "0001-01-01T00:00:00"):
        with pytest.raises(AdapterError, match="Dates look like 2026-01-31T09:30:00"):
            await adapter.invoke("erp_ledger_Echo", {"On": bad})


async def test_the_helper_does_not_get_other_secrets(make, monkeypatch):
    monkeypatch.setenv("OTHER_SECRET", "hunter2")
    assert await make(member("Environment")).invoke("erp_ledger_Environment", {}) == {"value": None}


async def test_a_lost_server_is_replaced_by_a_new_object(make):
    adapter = make(member("Post"), member("Gone"), member("Count", "property"))
    await adapter.invoke("erp_ledger_Post", {})
    process = adapter.bridge.process
    with pytest.raises(AdapterError, match="RPC server is unavailable"):
        await adapter.invoke("erp_ledger_Gone", {})
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}
    assert adapter.bridge.process is process


async def test_a_helper_that_ended_between_calls_is_restarted(make):
    adapter = make(member("Count", "property"))
    await adapter.invoke("erp_ledger_Count", {})
    adapter.bridge.process.kill()
    adapter.bridge.process.wait()
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_a_server_that_prints_does_not_break_the_replies(make):
    adapter = make(member("Print"), member("Count", "property"))
    assert await adapter.invoke("erp_ledger_Print", {}) == {"value": "printed"}
    assert await adapter.invoke("erp_ledger_Count", {}) == {"value": 0}


async def test_a_conversion_error_does_not_claim_the_call_was_not_made(make):
    with pytest.raises(AdapterError, match=r"could not be converted \(TypeError\)\. The call may have run"):
        await make(member("Convert")).invoke("erp_ledger_Convert", {})


async def test_calls_from_two_threads_do_not_mix(make):
    adapter = make(member("Echo", "method", {"name": "Text"}))
    calls = [adapter.invoke("erp_ledger_Echo", {"Text": str(n)}) for n in range(30)]
    assert await asyncio.gather(*calls) == [{"value": [str(n)]} for n in range(30)]


async def test_a_call_does_not_wait_forever_behind_another(make):
    adapter = make(member("Hang"), member("Count", "property"), timeout=3)
    await adapter.invoke("erp_ledger_Count", {})
    stuck = asyncio.create_task(adapter.invoke("erp_ledger_Hang", {}))
    await asyncio.sleep(0.3)
    adapter.bridge.timeout_seconds = 0.2
    with pytest.raises(AdapterError, match="still running. This one was not sent"):
        await adapter.invoke("erp_ledger_Count", {})
    with pytest.raises(AdapterError):
        await stuck


async def test_close_stops_a_stuck_call_and_the_helper(make):
    adapter = make(member("Hang"), member("Count", "property"), timeout=60)
    await adapter.invoke("erp_ledger_Count", {})
    process = adapter.bridge.process
    stuck = asyncio.create_task(adapter.invoke("erp_ledger_Hang", {}))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    await asyncio.to_thread(adapter.close)
    assert time.monotonic() - started < 10 and process.poll() is not None
    with pytest.raises(AdapterError, match="closed during the call"):
        await stuck
    with pytest.raises(AdapterError, match="closed"):
        await adapter.invoke("erp_ledger_Count", {})


def test_close_while_the_helper_starts_does_not_suggest_a_call_ran(tmp_path):
    slow = tmp_path / "slow.py"
    slow.write_text("import time; time.sleep(60)")
    bridge = Bridge(sys.executable, 60, helper=slow)
    errors = []

    def call():
        try:
            bridge.request({"op": "describe"})
        except AdapterError as exc:
            errors.append(str(exc))

    caller = threading.Thread(target=call)
    caller.start()
    while bridge.process is None:
        time.sleep(0.01)
    bridge.close()
    caller.join(timeout=10)
    assert errors == ["The COM adapter is closed."]


def test_close_ends_an_idle_helper(make):
    adapter = make(member("Count", "property"))
    asyncio.run(adapter.invoke("erp_ledger_Count", {}))
    process = adapter.bridge.process
    adapter.close()
    assert process.returncode == 0  # it ended by itself and released its objects


def test_an_unknown_prog_id_is_named_in_the_error():
    bridge = Bridge(sys.executable, 20, helper=FAKE)
    try:
        with pytest.raises(AdapterError, match=r"Could not create Acme\.Missing: Invalid class string \(0x800401F3\)"):
            bridge.request({"op": "call", "prog_id": "Acme.Missing", "member": "Post", "kind": "method", "arguments": []})
    finally:
        bridge.close()


def test_a_missing_or_wrong_python_is_a_clean_error(tmp_path):
    with pytest.raises(AdapterError, match="Could not start the Python"):
        Bridge("no-such-python", 5, helper=FAKE).request({"op": "describe"})
    broken = tmp_path / "broken.py"
    broken.write_text("raise SystemExit(7)")
    with pytest.raises(AdapterError, match=r"did not start \(exit code 7\)\. Is .* a working Python"):
        Bridge(sys.executable, 20, helper=broken).request({"op": "describe"})


def test_a_python_without_pywin32_says_what_to_install(tmp_path):
    script = tmp_path / "no_pywin32.py"
    script.write_text(
        f"import sys; sys.path.insert(0, {str(Path(helper.__file__).parent)!r})\n"
        "import helper\n"
        "def fail(): raise ImportError('pythoncom')\n"
        "helper.windows_session = fail\n"
        "helper.main()\n"
    )
    with pytest.raises(AdapterError, match=r"pip install 'legacy2mcp\[com\]'"):
        Bridge(sys.executable, 20, helper=script).request({"op": "describe"})


@pytest.mark.skipif(sys.platform == "win32", reason="checks the message on other systems")
def test_other_systems_get_a_clear_message():
    with pytest.raises(AdapterError, match="only works on Windows"):
        Bridge(sys.executable, 5).request({"op": "describe"})


# ---------- type libraries and values ----------


class TypeInfo:
    """The parts of ITypeInfo the helper reads."""

    def __init__(self, functions, fields=(), kind=4, alias=None, references=None):
        self.functions, self.fields, self.references = functions, fields, references or {}
        self.attributes = SimpleNamespace(cFuncs=len(functions), cVars=len(fields), typekind=kind, tdescAlias=alias)

    def GetTypeAttr(self):
        return self.attributes

    def GetFuncDesc(self, index):
        return SimpleNamespace(memid=index, invkind=self.functions[index][1], args=self.functions[index][2])

    def GetVarDesc(self, index):
        return SimpleNamespace(memid=1000 + index)

    def GetNames(self, memid):
        return [self.fields[memid - 1000]] if memid >= 1000 else self.functions[memid][0]

    def GetRefTypeInfo(self, handle):
        return self.references[handle]


def test_describe_reads_types_optional_parameters_and_byref():
    references = {1: TypeInfo([], kind=0), 2: TypeInfo([], kind=4), 3: TypeInfo([], kind=6, alias=8)}
    info = TypeInfo(
        [
            (["Post", "Small", "ByRef", "Mode", "Name"], 1, [(2, 1), ((26, 3), 3), ((29, 1), 1), ((29, 3), 0x11)]),
            (["Attach", "Parent"], 1, [((26, (29, 2)), 1)]),
            (["Save", "Parent"], 1, [((26, (29, 2)), 0x11)]),
            (["GetTotal", "Total"], 1, [((26, 5), 2)]),
            (["Owner"], 4, [(8, 1)]),
            (["Count"], 2, []),
        ],
        fields=["Code"],
        references=references,
    )
    found = helper.describe(info, ["post", "Attach", "Save", "GetTotal", "Owner", "Count", "Code", "Nope"])
    assert found["post"]["kind"] == "method"
    assert [(p["name"], p["type"], p["maximum"], p["required"]) for p in found["post"]["parameters"]] == [
        ("Small", "integer", 32767, True),
        ("ByRef", "integer", 2**31 - 1, True),
        ("Mode", "integer", 2**31 - 1, True),
        ("Name", "string", None, False),
    ]
    assert "Parent" in found["Attach"]["unsupported"] and "Total" in found["GetTotal"]["unsupported"]
    assert found["Save"]["parameters"] == [
        {"name": "Parent", "type": None, "minimum": None, "maximum": None, "required": False}
    ]
    assert found["Count"] == found["Code"] == {"kind": "property", "parameters": []}
    assert found["Owner"] is None and found["Nope"] is None  # write-only, and unknown


class Windows:
    """Stands in for winreg, pythoncom and pywintypes, with one registered type library."""

    HKEY_CLASSES_ROOT = "HKCR"
    CLSCTX_INPROC_SERVER, CLSCTX_LOCAL_SERVER, IID_IDispatch, ArgNotFound = 1, 4, "IDispatch", object()

    class com_error(Exception):
        hresult, strerror, excepinfo = -2147319765, "Element not found.", None

    def __init__(self, monkeypatch, interfaces, runtime=None):
        self.interfaces, self.runtime = interfaces, runtime  # [(implementation flags, type info)]
        self.loaded, self.created = [], []
        for name in ("winreg", "pythoncom", "pywintypes"):
            monkeypatch.setitem(sys.modules, name, self)

    def IID(self, prog_id):
        return "{clsid}"

    def QueryValue(self, _root, path):
        if not self.interfaces:
            raise OSError("not registered")
        assert path == r"CLSID\{clsid}\TypeLib"
        return "{library}"

    def OpenKey(self, _root, path):
        return contextlib.nullcontext(path)

    def QueryInfoKey(self, _key):
        return (3, 0, 0)

    def EnumKey(self, _key, index):
        return ["1.9", "1.a", "1.0"][index]

    def LoadRegTypeLib(self, library, major, minor, _lcid):
        self.loaded.append((library, major, minor))
        return SimpleNamespace(GetTypeInfoOfGuid=lambda clsid: self)

    def GetTypeAttr(self):
        return SimpleNamespace(cImplTypes=len(self.interfaces))

    def GetImplTypeFlags(self, index):
        return self.interfaces[index][0]

    def GetRefTypeOfImplType(self, index):
        return index

    def GetRefTypeInfo(self, index):
        return self.interfaces[index][1]

    def CoCreateInstance(self, _clsid, _outer, context, _interface):
        self.created.append(context)
        return SimpleNamespace(GetTypeInfoCount=lambda: int(self.runtime is not None), GetTypeInfo=lambda: self.runtime)


def dual(dispatch):
    """An interface with a dispatch side, or without one."""
    info = TypeInfo([(["Raw", "result"], 2, [((26, 3), 10)])], kind=3)

    def reference(index):
        if dispatch is None:
            raise Windows.com_error()
        return index

    info.GetRefTypeOfImplType = reference
    info.references = {-1: dispatch}
    return info


COUNT = TypeInfo([(["Count"], 2, [])])


def describe_count():
    request = {"op": "describe", "prog_id": "A.B", "members": ["Count"]}
    return helper.windows_session().handle(request)


@pytest.mark.parametrize("interface", [COUNT, dual(COUNT)])
def test_the_registered_library_is_read_without_starting_the_server(monkeypatch, interface):
    events = TypeInfo([(["OnCount"], 1, [])])
    windows = Windows(monkeypatch, [(3, events), (1, interface)])  # the first is the default event source
    assert describe_count() == {"result": {"Count": {"kind": "property", "parameters": []}}}
    assert windows.loaded == [("{library}", 1, 10)]  # the newest version; the numbers are hexadecimal
    assert windows.created == []


@pytest.mark.parametrize("registered", [[], [(1, dual(None))], [(0, COUNT)]])
def test_the_object_is_asked_when_the_registered_library_is_no_use(monkeypatch, registered):
    windows = Windows(monkeypatch, registered, runtime=dual(COUNT))
    assert describe_count() == {"result": {"Count": {"kind": "property", "parameters": []}}}
    assert windows.created == [windows.CLSCTX_INPROC_SERVER | windows.CLSCTX_LOCAL_SERVER]  # never a remote one


@pytest.mark.parametrize("runtime", [None, dual(None)])
def test_an_object_that_knows_nothing_about_itself_says_what_to_do(monkeypatch, runtime):
    Windows(monkeypatch, [], runtime=runtime)
    assert "A.B has no usable type library. Set kind and parameters" in describe_count()["error"]


def test_a_date_is_sent_as_the_same_clock_time():
    # pywin32 would shift a naive datetime by the PC's offset from UTC.
    assert helper.to_com("2026-01-31T09:30:00", "date") == datetime.datetime(
        2026, 1, 31, 9, 30, tzinfo=datetime.timezone.utc
    )


def test_integers_com_cannot_hold_are_refused():
    assert [helper.to_com(n, "any") for n in (-(2**63), 2**64 - 1)] == [-(2**63), 2**64 - 1]
    for n in (-(2**63) - 1, 2**64):
        with pytest.raises(helper.ComFailure, match="no integer that large"):
            helper.to_com(n, "any")


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_a_property_wins_over_a_method_of_the_same_name(order):
    info = TypeInfo([(["Item"], kind, []) for kind in order])
    assert helper.describe(info, ["Item"])["Item"]["kind"] == "property"


def test_values_become_json():
    utc = datetime.timezone.utc
    values = (1, 1.5, float("inf"), decimal.Decimal("1.10"), datetime.datetime(2026, 1, 2, tzinfo=utc), memoryview(b"a"))
    assert helper.to_json(values) == [1, 1.5, "inf", "1.10", "2026-01-02T00:00:00", "YQ=="]
    with pytest.raises(TypeError, match="a COM object"):
        helper.to_json(object())
    nested = 1
    for _ in range(11):
        nested = (nested,)
    assert helper.to_json(nested[0])
    with pytest.raises(TypeError, match="nested more than 10 deep"):
        helper.to_json(nested)


# ---------- through the server, and real objects ----------


def test_a_call_through_the_server_is_validated_and_audited(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "legacy2mcp.adapters.com.adapter.Bridge",
        lambda python, timeout: Bridge(python, timeout, helper=FAKE),
    )
    members = [member("Echo", "method", {"name": "Text"}, read_only=True)]
    app = Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="test"),
            adapters=[
                AdapterConfig(
                    id="erp",
                    type="com",
                    config={"objects": [{"name": "ledger", "prog_id": "Acme.Ledger", "members": members}]},
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )
    try:
        params = SimpleNamespace(name="erp_ledger_Echo", arguments={"Text": "hunter2"})
        assert not asyncio.run(app._on_call_tool(None, params)).is_error
        params.arguments = {"Text": "hunter2", "Extra": 1}
        assert asyncio.run(app._on_call_tool(None, params)).is_error
    finally:
        app.close()
    log = app.audit.path.read_text(encoding="utf-8")
    assert "hunter2" not in log
    lines = [json.loads(line) for line in log.splitlines()]
    assert [line["tool"] for line in lines] == ["erp_ledger_Echo"] * len(lines) and lines


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")


@pytest.fixture
def real():
    pytest.importorskip("pythoncom")
    settings = ComAdapterSettings(
        allow_write_operations=True,
        objects=[
            {"name": "dict", "prog_id": "Scripting.Dictionary", "members": [{"name": n} for n in ("Add", "Count", "Item")]},
            {  # the same object, with Item sent as a date
                "name": "dates",
                "prog_id": "Scripting.Dictionary",
                "members": [
                    member("Add", "method", {"name": "Key"}, {"name": "Item", "type": "date"}),
                    member("Item", "property", {"name": "Key"}),
                ],
            },
            {
                "name": "files",
                "prog_id": "Scripting.FileSystemObject",
                "members": [{"name": n} for n in ("FileExists", "GetFile", "CreateTextFile")],
            },
        ],
    )
    adapter = ComAdapter("win", settings)
    yield adapter
    adapter.close()


@windows_only
async def test_real_objects_describe_themselves_and_answer(real, tmp_path):
    tools = {t.name: t for t in real.discover_tools()}
    assert tools["win_files_FileExists"].input_schema["properties"] == {"FileSpec": {"type": "string"}}
    assert tools["win_files_FileExists"].metadata["side_effect"] == "write"
    assert tools["win_dict_Count"].metadata["side_effect"] == "read"
    assert await real.invoke("win_dict_Add", {"Key": "a", "Item": 5}) == {"value": None}
    assert await real.invoke("win_dict_Item", {"Key": "a"}) == {"value": 5}
    for moment in ("2026-01-31T09:30:00", "2026-07-01T23:59:59", "1899-12-30T00:00:00", "1950-05-05T08:00:00"):
        await real.invoke("win_dates_Add", {"Key": moment, "Item": moment})
        assert await real.invoke("win_dates_Item", {"Key": moment}) == {"value": moment}
    # A gap in the arguments: Overwrite is left out, Unicode is given.
    target = tmp_path / "new.txt"
    result = await real.invoke("win_files_CreateTextFile", {"FileName": str(target), "Unicode": True})
    assert "unsupported_result" in result and target.exists()
    with pytest.raises(AdapterError, match="0x800A0035"):
        await real.invoke("win_files_GetFile", {"FilePath": str(tmp_path / "missing.txt")})


@windows_only
def test_a_member_the_real_object_lacks_is_an_error():
    pytest.importorskip("pythoncom")
    settings = ComAdapterSettings(
        objects=[{"name": "d", "prog_id": "Scripting.Dictionary", "members": [{"name": "Nope"}]}]
    )
    adapter = ComAdapter("win", settings)
    try:
        with pytest.raises(AdapterError, match="no method or readable property 'Nope'"):
            adapter.discover_tools()
    finally:
        adapter.close()

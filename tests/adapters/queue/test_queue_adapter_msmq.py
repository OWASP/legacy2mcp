"""
Microsoft Message Queuing (MSMQ) tests. Runs offline on any OS against fake
`win32com.client` and `pythoncom` modules recording every COM call and holding
messages in an in-memory queue list so peek is verified not to consume them.
"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.queue import adapter as queue_adapter
from legacy2mcp.adapters.queue.adapter import MsmqBroker, QueueAdapter
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    QueueAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter

ORDER_FORMAT = r"DIRECT=OS:mqhost.internal\private$\order-events"
ORDER_PATH = r".\private$\payment-events"

MSMQ_ORDER_EVENTS = {
    "name": "order-events",
    "format_name": ORDER_FORMAT,
    "direction": "both",
    "max_messages": 5,
    "description": "Order status changes.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}

PEEK = "orders_msmq_peek_order_events"
SEND = "orders_msmq_send_order_events"


class FakeComError(Exception):
    def __init__(self, hresult: int, description: str = ""):
        super().__init__(description or hex(hresult & 0xFFFFFFFF))
        self.args = (hresult, "MSMQ", (0, "MSMQQueue", description) if description else None)


class FakeMsmqMessage:
    def __init__(self, com_state):
        self._state = com_state
        self.Id = b""
        self.Label = ""
        self.Body: bytes | str = b""
        self.CorrelationId = b""
        self.SentTime: datetime | None = None
        self.AppSpecific = 0

    def Send(self, destination_queue, transaction=None):
        self._state.calls.append(("Send", destination_queue.target, self.Label, transaction))
        if self._state.send_error is not None:
            raise self._state.send_error
        self.Id = self._state.next_msg_id
        self._state.queues.setdefault(destination_queue.target, []).append(
            _StoredMessage(
                body=self.Body,
                label=self.Label,
                msg_id=self.Id,
                correl_id=self.CorrelationId,
                sent_time=datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc),
                app_specific=self.AppSpecific,
            )
        )


class _StoredMessage:
    def __init__(
        self,
        body: bytes | str,
        label: str = "order-events",
        msg_id: bytes = b"\x01\x02",
        correl_id: bytes = b"",
        sent_time: datetime | None = None,
        app_specific: int = 0,
    ):
        self.Body = body
        self.Label = label
        self.Id = msg_id
        self.CorrelationId = correl_id
        self.SentTime = sent_time
        self.AppSpecific = app_specific


class FakeMsmqQueue:
    def __init__(self, com_state, target: str, access: int, share_mode: int):
        self._state = com_state
        self.target = target
        self.access = access
        self.share_mode = share_mode
        self._cursor = 0
        self.closed = False

    def PeekCurrent(self, want_dest=False, want_body=True, timeout_ms=0):
        self._state.calls.append(("PeekCurrent", self.target, want_dest, want_body, timeout_ms))
        if self._state.peek_error is not None:
            raise self._state.peek_error
        items = self._state.queues.get(self.target, [])
        if not items:
            return None
        self._cursor = 0
        return items[0]

    def PeekNext(self, want_dest=False, want_body=True, timeout_ms=0):
        self._state.calls.append(("PeekNext", self.target, want_dest, want_body, timeout_ms))
        if self._state.peek_error is not None:
            raise self._state.peek_error
        items = self._state.queues.get(self.target, [])
        self._cursor += 1
        if self._cursor >= len(items):
            return None
        return items[self._cursor]

    def Receive(self, *args, **kwargs):  # pragma: no cover - safety guard
        raise AssertionError("MsmqBroker must never call Receive")

    def Close(self):
        self.closed = True
        self._state.calls.append(("Close", self.target))


class FakeMsmqQueueInfo:
    def __init__(self, com_state):
        self._state = com_state
        self.FormatName = ""
        self.PathName = ""

    def Open(self, access: int, share_mode: int):
        target = self.FormatName or self.PathName
        self._state.calls.append(("Open", target, access, share_mode))
        if self._state.open_error is not None:
            raise self._state.open_error
        if target in self._state.missing_queues:
            raise FakeComError(-1072824317, "The queue does not exist.")
        if target in self._state.denied_queues:
            raise FakeComError(-1072824283, "Access is denied.")
        return FakeMsmqQueue(self._state, target, access, share_mode)


@pytest.fixture()
def fake_com(monkeypatch):
    state = types.SimpleNamespace(
        calls=[],
        queues={},
        missing_queues=set(),
        denied_queues=set(),
        open_error=None,
        peek_error=None,
        send_error=None,
        next_msg_id=b"\xaa\xbb\xcc\xdd",
        co_init_calls=0,
        co_uninit_calls=0,
    )

    win32com = types.ModuleType("win32com")
    win32com_client = types.ModuleType("win32com.client")

    def dispatch(prog_id: str):
        state.calls.append(("Dispatch", prog_id))
        if prog_id == "MSMQ.MSMQQueueInfo":
            return FakeMsmqQueueInfo(state)
        if prog_id == "MSMQ.MSMQMessage":
            return FakeMsmqMessage(state)
        raise AssertionError(f"Unexpected Dispatch('{prog_id}')")

    win32com_client.Dispatch = dispatch
    win32com.client = win32com_client

    pythoncom = types.ModuleType("pythoncom")

    def co_init():
        state.co_init_calls += 1

    def co_uninit():
        state.co_uninit_calls += 1

    pythoncom.CoInitialize = co_init
    pythoncom.CoUninitialize = co_uninit

    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", win32com_client)
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)
    return state


def _config(**overrides):
    config = {"broker": "msmq", "queues": [MSMQ_ORDER_EVENTS]}
    config.update(overrides)
    return config


def _settings(**overrides) -> QueueAdapterSettings:
    return QueueAdapterSettings.model_validate(_config(**overrides))


def _app(tmp_path, authorization=None, **overrides) -> Legacy2McpApp:
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="msmq"),
            adapters=[
                AdapterConfig(
                    id="orders_msmq",
                    type="queue",
                    config=_config(**overrides),
                    authorization=authorization,
                )
            ],
            security=SecurityConfig(
                audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))
            ),
        )
    )


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- config -------------------------------------------------------------------


def test_msmq_requires_format_name_or_path_name_exclusively():
    with pytest.raises(ValidationError, match="format_name or path_name"):
        _settings(queues=[{"name": "order-events"}])
    with pytest.raises(ValidationError, match="format_name or path_name"):
        _settings(
            queues=[{"name": "order-events", "format_name": ORDER_FORMAT, "path_name": ORDER_PATH}]
        )
    with pytest.raises(ValidationError, match="non-empty"):
        _settings(queues=[{"name": "order-events", "format_name": "   "}])
    with pytest.raises(ValidationError, match="control characters"):
        _settings(queues=[{"name": "order-events", "path_name": ".\nprivate$\\q"}])
    with pytest.raises(ValidationError, match="after 'FormatName:'"):
        _settings(queues=[{"name": "order-events", "format_name": "FormatName:   "}])

    normalized = _settings(
        queues=[{"name": "order-events", "format_name": f"FormatName:{ORDER_FORMAT}"}]
    )
    assert normalized.queues[0].format_name == ORDER_FORMAT


def test_msmq_and_other_brokers_refuse_stray_keys():
    with pytest.raises(ValidationError, match="url_env only applies to broker 'rabbitmq' or 'kafka'"):
        _settings(url_env="ORDERS_URL")
    with pytest.raises(ValidationError, match="does not apply to broker 'msmq'"):
        _settings(queue_manager="QM1")
    with pytest.raises(ValidationError, match="region only applies to broker 'sqs'"):
        _settings(region="us-east-1")
    with pytest.raises(ValidationError, match="format_name only applies to broker 'msmq'"):
        QueueAdapterSettings.model_validate(
            {
                "broker": "rabbitmq",
                "url_env": "ORDERS_URL",
                "queues": [{"name": "orders", "format_name": ORDER_FORMAT}],
            }
        )
    with pytest.raises(ValidationError, match="path_name only applies to broker 'msmq'"):
        QueueAdapterSettings.model_validate(
            {
                "broker": "rabbitmq",
                "url_env": "ORDERS_URL",
                "queues": [{"name": "orders", "path_name": ORDER_PATH}],
            }
        )


def test_build_broker_returns_msmq_broker():
    assert isinstance(queue_adapter.build_broker(_settings()), MsmqBroker)
    built = build_adapter(AdapterConfig(id="orders_msmq", type="queue", config=_config()))
    assert isinstance(built, QueueAdapter)
    assert isinstance(built.broker, MsmqBroker)


# --- discovery & gating -------------------------------------------------------


def test_writes_off_hides_send_tool_and_uses_additional_properties_false():
    adapter = QueueAdapter("orders_msmq", _settings())
    tools = adapter.discover_tools()
    assert [t.name for t in tools] == [PEEK]
    assert tools[0].metadata["write"] is False
    assert tools[0].input_schema["additionalProperties"] is False
    assert "MQ_PEEK_ACCESS" in tools[0].description

    read_only_no_peek = QueueAdapter(
        "orders_msmq",
        _settings(queues=[{**MSMQ_ORDER_EVENTS, "direction": "read", "peek": False}]),
    )
    assert read_only_no_peek.discover_tools() == []


def test_writes_on_exposes_send_tool_with_queue_fields():
    adapter = QueueAdapter("orders_msmq", _settings(allow_write_operations=True))
    tools = adapter.discover_tools()
    assert [t.name for t in tools] == [PEEK, SEND]
    send_tool = tools[1]
    assert send_tool.metadata["write"] is True
    assert send_tool.metadata["queue_operation"] == "send"
    assert send_tool.input_schema["additionalProperties"] is False
    assert send_tool.input_schema["required"] == ["orderId"]
    assert set(send_tool.input_schema["properties"]) == {"orderId", "status"}


# --- peek & send --------------------------------------------------------------


@pytest.mark.asyncio
async def test_msmq_peek_uses_peek_access_leaves_messages_and_writes_audit_log(tmp_path, fake_com):
    fake_com.queues[ORDER_FORMAT] = [
        _StoredMessage(
            body=json.dumps({"orderId": 42, "status": "shipped"}).encode("utf-8"),
            label="order-42",
            msg_id=b"\x01\x02\x03",
            correl_id=b"\x10\x20",
            sent_time=datetime(2026, 12, 28, 3, 50, tzinfo=timezone.utc),
            app_specific=7,
        ),
        _StoredMessage(body="plain text payload", label="order-raw", msg_id=b"\x04\x05"),
    ]
    app = _app(tmp_path)

    result = await _call(app, PEEK, {"max_messages": 5})

    assert result["count"] == 2
    assert result["truncated"] is False
    assert result["messages"][0]["body"] == {"orderId": 42, "status": "shipped"}
    assert result["messages"][0]["headers"] == {
        "id": "010203",
        "label": "order-42",
        "correlation_id": "1020",
        "sent_time": "2026-12-28T03:50:00+00:00",
        "app_specific": "7",
    }
    assert "redelivered" not in result["messages"][0]
    assert result["messages"][1]["body"] == "plain text payload"
    # Every message stayed in the queue; Open used MQ_PEEK_ACCESS (32) and Close ran.
    assert len(fake_com.queues[ORDER_FORMAT]) == 2
    assert ("Open", ORDER_FORMAT, 32, 0) in fake_com.calls
    assert ("Close", ORDER_FORMAT) in fake_com.calls
    assert fake_com.co_init_calls == 1
    assert fake_com.co_uninit_calls == 1

    audit_events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    assert [entry["event"] for entry in audit_events] == ["tool_call_start", "tool_call_success"]
    assert all(entry["tool"] == PEEK for entry in audit_events)


@pytest.mark.asyncio
async def test_msmq_peek_handles_empty_queue_and_io_timeout_cleanly(tmp_path, fake_com):
    app = _app(tmp_path)
    assert await _call(app, PEEK, {"max_messages": 3}) == {
        "messages": [],
        "count": 0,
        "truncated": False,
    }

    fake_com.peek_error = FakeComError(-1072824293)  # MQ_ERROR_IO_TIMEOUT
    assert await _call(app, PEEK, {"max_messages": 3}) == {
        "messages": [],
        "count": 0,
        "truncated": False,
    }


@pytest.mark.asyncio
async def test_msmq_peek_cuts_long_bodies_and_supports_path_name(tmp_path, fake_com):
    fake_com.queues[ORDER_PATH] = [_StoredMessage(body=b"x" * 20, label="oversized")]
    app = _app(
        tmp_path,
        max_body_bytes=8,
        queues=[{"name": "payment-events", "path_name": ORDER_PATH, "direction": "read"}],
    )

    result = await _call(app, "orders_msmq_peek_payment_events", {"max_messages": 2})

    assert result["count"] == 1
    assert result["messages"][0]["body"] == "x" * 8
    assert result["messages"][0]["body_truncated"] is True
    assert ("Open", ORDER_PATH, 32, 0) in fake_com.calls


@pytest.mark.asyncio
async def test_msmq_send_uses_send_access_no_transaction_and_round_trips(tmp_path, fake_com):
    app = _app(tmp_path, allow_write_operations=True)

    sent = await _call(app, SEND, {"orderId": 1001, "status": "paid"})
    assert sent == {"published": True, "message_id": "aabbccdd"}
    assert ("Open", ORDER_FORMAT, 2, 0) in fake_com.calls
    assert ("Send", ORDER_FORMAT, "order-events", 0) in fake_com.calls

    peeked = await _call(app, PEEK, {"max_messages": 5})
    assert peeked["count"] == 1
    assert peeked["messages"][0]["body"] == {"orderId": 1001, "status": "paid"}


# --- errors & platform guards -------------------------------------------------


def test_msmq_errors_surface_as_adapter_error(fake_com):
    broker = MsmqBroker(_settings())

    fake_com.missing_queues.add(ORDER_FORMAT)
    with pytest.raises(AdapterError, match="does not exist"):
        broker.peek("order-events", 1, 1.0)
    fake_com.missing_queues.clear()

    fake_com.denied_queues.add(ORDER_FORMAT)
    with pytest.raises(AdapterError, match="Not authorized"):
        broker.publish("order-events", b"{}", {})
    fake_com.denied_queues.clear()

    fake_com.send_error = FakeComError(-1072824310, "Queue cannot accept message.")
    with pytest.raises(AdapterError, match="Sending a message to MSMQ queue 'order-events' failed"):
        broker.publish("order-events", b"{}", {})


def test_msmq_missing_pywin32_raises_clear_adapter_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "win32com", None)
    monkeypatch.setitem(sys.modules, "win32com.client", None)
    expected = "legacy2mcp\\[msmq\\]" if sys.platform == "win32" else "only runs on Windows hosts"
    with pytest.raises(AdapterError, match=expected):
        MsmqBroker(_settings()).peek("order-events", 1, 1.0)

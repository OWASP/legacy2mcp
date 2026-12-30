"""
Queue adapter tests. No broker or pika needed: the adapter runs against an
in-memory `QueueBroker`, and `RabbitMqBroker` against a fake `pika` module
that records every channel call. tests/adapters/queue/test_queue_adapter_live.py runs the
same paths against a real RabbitMQ.
"""

from __future__ import annotations

import json
import sys
import types

import pytest
import yaml
from pydantic import ValidationError

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.queue import adapter as queue_adapter
from legacy2mcp.adapters.queue.adapter import QueueAdapter, QueueMessage, RabbitMqBroker
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    QueueAdapterSettings,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp, build_adapter


class FakeBroker:
    """In-memory broker. A peek hands back copies and marks the originals
    redelivered, the way a nack-and-requeue does on RabbitMQ."""

    def __init__(self, queues: dict[str, list[QueueMessage]] | None = None):
        self.queues = queues if queues is not None else {}
        self.published: list[tuple[str, bytes, dict]] = []
        self.peeks: list[tuple[str, int, float]] = []
        self.closed = False

    def publish(self, queue, body, headers):
        self.published.append((queue, body, headers))
        self.queues.setdefault(queue, []).append(QueueMessage(body=body))
        return f"id-{len(self.published)}"

    def peek(self, queue, max_messages, timeout_s):
        self.peeks.append((queue, max_messages, timeout_s))
        taken = self.queues.get(queue, [])[:max_messages]
        out = [QueueMessage(m.body, dict(m.headers), m.redelivered) for m in taken]
        for m in taken:
            m.redelivered = True
        return out

    def close(self):
        self.closed = True


ORDER_EVENTS = {
    "name": "order-events",
    "direction": "both",
    "max_messages": 5,
    "description": "Order status changes.",
    "fields": [
        {"name": "orderId", "type": "integer", "required": True},
        {"name": "status", "type": "string"},
    ],
}


def _settings(**overrides) -> QueueAdapterSettings:
    config = {"url_env": "ORDERS_AMQP_URL", "queues": [ORDER_EVENTS]}
    config.update(overrides)
    return QueueAdapterSettings.model_validate(config)


def _app(tmp_path, broker, authorization=None, **overrides) -> Legacy2McpApp:
    config = {"url_env": "ORDERS_AMQP_URL", "queues": [ORDER_EVENTS]}
    config.update(overrides)
    app_config = Legacy2McpConfig(
        server=ServerConfig(name="queues"),
        adapters=[
            AdapterConfig(id="orders_mq", type="queue", config=config, authorization=authorization)
        ],
        security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
    )
    original = queue_adapter.build_broker
    queue_adapter.build_broker = lambda settings: broker
    try:
        return Legacy2McpApp(app_config)
    finally:
        queue_adapter.build_broker = original


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


# --- tools/list ---------------------------------------------------------------


def test_writes_off_exposes_only_peek():
    adapter = QueueAdapter("orders_mq", _settings(), broker=FakeBroker())
    assert [t.name for t in adapter.discover_tools()] == ["orders_mq_peek_order_events"]


def test_writes_on_adds_publish_for_write_and_both_queues():
    queues = [
        ORDER_EVENTS,
        {"name": "audit.log", "direction": "read"},
        {"name": "commands", "direction": "write"},
    ]
    adapter = QueueAdapter(
        "orders_mq", _settings(allow_write_operations=True, queues=queues), broker=FakeBroker()
    )
    assert [t.name for t in adapter.discover_tools()] == [
        "orders_mq_peek_order_events",
        "orders_mq_publish_order_events",
        "orders_mq_peek_audit_log",
        "orders_mq_publish_commands",
    ]


def test_write_only_queue_has_no_tool_while_writes_are_off():
    adapter = QueueAdapter(
        "orders_mq", _settings(queues=[{"name": "commands", "direction": "write"}]), broker=FakeBroker()
    )
    assert adapter.discover_tools() == []


def test_no_tool_takes_a_queue_name():
    adapter = QueueAdapter("orders_mq", _settings(allow_write_operations=True), broker=FakeBroker())
    peek, publish = adapter.discover_tools()

    assert peek.input_schema == {
        "type": "object",
        "properties": {"max_messages": {"type": "integer", "minimum": 1, "maximum": 5}},
        "additionalProperties": False,
    }
    assert publish.input_schema == {
        "type": "object",
        "properties": {"orderId": {"type": "integer"}, "status": {"type": "string"}},
        "required": ["orderId"],
        "additionalProperties": False,
    }
    assert peek.metadata["side_effect"] == "read" and peek.metadata["write"] is False
    assert publish.metadata["side_effect"] == "write" and publish.metadata["write"] is True


def test_peek_false_drops_the_peek_tool_but_keeps_publish():
    queues = [{**ORDER_EVENTS, "peek": False}, {"name": "audit.log", "direction": "read"}]
    adapter = QueueAdapter(
        "orders_mq", _settings(allow_write_operations=True, queues=queues), broker=FakeBroker()
    )
    assert [t.name for t in adapter.discover_tools()] == [
        "orders_mq_publish_order_events",
        "orders_mq_peek_audit_log",
    ]


def test_peek_description_says_it_requeues():
    [peek] = QueueAdapter("orders_mq", _settings(), broker=FakeBroker()).discover_tools()
    assert "redelivered" in peek.description
    assert "delivery-limit" in peek.description
    assert peek.description.endswith("Order status changes.")


async def test_describe_capabilities_labels_publish_as_a_write(tmp_path):
    app = _app(tmp_path, FakeBroker(), allow_write_operations=True)
    caps = await _call(app, "describe_capabilities", {})
    by_name = {t["name"]: t for t in caps["tools"]}
    assert by_name["orders_mq_publish_order_events"]["side_effect"] == "write"
    assert by_name["orders_mq_peek_order_events"]["side_effect"] == "read"


def test_build_adapter_makes_a_queue_adapter():
    adapter = build_adapter(
        AdapterConfig(id="mq", type="queue", config={"url_env": "X", "queues": [ORDER_EVENTS]})
    )
    assert isinstance(adapter, QueueAdapter)
    assert isinstance(adapter.broker, RabbitMqBroker)


# --- publish ------------------------------------------------------------------


async def test_publish_sends_the_arguments_as_a_json_body(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True)

    result = await _call(app, "orders_mq_publish_order_events", {"orderId": 7, "status": "shipped"})

    assert result == {"published": True, "message_id": "id-1"}
    [(queue, body, headers)] = broker.published
    assert queue == "order-events"
    assert json.loads(body) == {"orderId": 7, "status": "shipped"}
    assert headers == {}


async def test_publish_is_refused_while_writes_are_off(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker)
    with pytest.raises(ValueError, match="Unknown tool"):
        await _call(app, "orders_mq_publish_order_events", {"orderId": 7})
    assert broker.published == []


async def test_publish_rejects_a_smuggled_queue_name_and_missing_fields(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True)
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "orders_mq_publish_order_events", {"orderId": 7, "queue": "payments"})
    with pytest.raises(ValueError, match="'orderId' is a required property"):
        await _call(app, "orders_mq_publish_order_events", {"status": "x"})
    with pytest.raises(ValueError, match="is not of type 'integer'"):
        await _call(app, "orders_mq_publish_order_events", {"orderId": "7"})
    assert broker.published == []


async def test_publish_over_max_body_bytes_is_refused(tmp_path):
    broker = FakeBroker()
    app = _app(tmp_path, broker, allow_write_operations=True, max_body_bytes=30)
    with pytest.raises(ValueError, match="over max_body_bytes"):
        await _call(app, "orders_mq_publish_order_events", {"orderId": 7, "status": "x" * 40})
    assert broker.published == []


# --- peek ---------------------------------------------------------------------


async def test_peek_returns_messages_and_leaves_them_on_the_queue(tmp_path):
    waiting = [QueueMessage(json.dumps({"orderId": i}).encode()) for i in range(3)]
    broker = FakeBroker({"order-events": waiting})
    app = _app(tmp_path, broker)

    first = await _call(app, "orders_mq_peek_order_events", {})
    assert first == {
        "messages": [{"body": {"orderId": i}, "headers": {}, "redelivered": False} for i in range(3)],
        "count": 3,
        "truncated": False,
    }
    assert broker.peeks == [("order-events", 5, 5.0)]
    assert len(broker.queues["order-events"]) == 3

    second = await _call(app, "orders_mq_peek_order_events", {"max_messages": 2})
    assert second["count"] == 2
    assert second["truncated"] is True  # hit the limit: more may be waiting
    assert [m["redelivered"] for m in second["messages"]] == [True, True]


async def test_peek_max_messages_is_capped_by_config(tmp_path):
    app = _app(tmp_path, FakeBroker())
    with pytest.raises(ValueError, match="greater than the maximum of 5"):
        await _call(app, "orders_mq_peek_order_events", {"max_messages": 6})
    with pytest.raises(ValueError, match="Additional properties"):
        await _call(app, "orders_mq_peek_order_events", {"queue": "payments"})


async def test_peek_bodies_that_are_not_json_or_not_utf8_or_too_big(tmp_path):
    broker = FakeBroker(
        {
            "order-events": [
                QueueMessage(b"plain text", {"source": "legacy"}),
                QueueMessage(b"\xff\xfe bad"),
                QueueMessage(b'{"big": "' + b"x" * 100 + b'"}'),
            ]
        }
    )
    app = _app(tmp_path, broker, max_body_bytes=20)

    result = await _call(app, "orders_mq_peek_order_events", {})

    plain, binary, big = result["messages"]
    assert plain == {"body": "plain text", "headers": {"source": "legacy"}, "redelivered": False}
    assert binary["body"] == "�� bad"
    assert big["body"] == '{"big": "xxxxxxxxxxx'
    assert big["body_truncated"] is True
    assert "body_truncated" not in plain


async def test_calls_are_audit_logged(tmp_path):
    app = _app(tmp_path, FakeBroker(), allow_write_operations=True)
    await _call(app, "orders_mq_publish_order_events", {"orderId": 7})
    await _call(app, "orders_mq_peek_order_events", {})

    events = [json.loads(line) for line in (tmp_path / "audit.log").read_text().splitlines()]
    logged = [e.get("tool") for e in events]
    assert "orders_mq_publish_order_events" in logged
    assert "orders_mq_peek_order_events" in logged


async def test_a_broker_failure_is_a_clean_adapter_error():
    class BrokenBroker(FakeBroker):
        def peek(self, queue, max_messages, timeout_s):
            raise RuntimeError("socket reset")

    adapter = QueueAdapter("orders_mq", _settings(), broker=BrokenBroker())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Queue error on tool 'orders_mq_peek_order_events'"):
        await adapter.invoke("orders_mq_peek_order_events", {})


def test_adapter_config_is_stricter_than_a_discover_file():
    # discover --queue-config tolerates an unknown direction or field type
    # (it flags them); a runnable config refuses them instead of guessing.
    with pytest.raises(ValidationError, match="direction"):
        _settings(queues=[{"name": "q", "direction": "publish"}])
    with pytest.raises(ValidationError, match="type"):
        _settings(queues=[{"name": "q", "fields": [{"name": "id", "type": "uuid"}]}])


def test_close_closes_the_broker():
    broker = FakeBroker()
    QueueAdapter("orders_mq", _settings(), broker=broker).close()
    assert broker.closed


async def test_unknown_tool_is_an_adapter_error():
    adapter = QueueAdapter("orders_mq", _settings(), broker=FakeBroker())
    adapter.discover_tools()
    with pytest.raises(AdapterError, match="Unknown tool"):
        await adapter.invoke("orders_mq_peek_payments", {})


# --- config -------------------------------------------------------------------


def test_queue_names_that_collide_as_tool_names_are_refused():
    with pytest.raises(ValidationError, match="same tool name"):
        _settings(queues=[{"name": "order-events"}, {"name": "order.events"}])


def test_a_discover_queue_config_list_validates_as_is():
    # The `queues:` list of a `discover --queue-config` file, untyped field included.
    discover_file = yaml.safe_load(
        """
queues:
  - name: order-events
    direction: write
    description: Published when an order's status changes.
    fields:
      - name: orderId
        type: integer
        required: true
      - name: status
"""
    )
    settings = _settings(queues=discover_file["queues"])
    [queue] = settings.queues
    assert queue.direction == "write"
    assert [(f.name, f.type, f.required) for f in queue.fields] == [
        ("orderId", "integer", True),
        ("status", "string", False),
    ]


def test_defaults():
    settings = QueueAdapterSettings.model_validate({"url_env": "U", "queues": [{"name": "q"}]})
    assert settings.broker == "rabbitmq"
    assert settings.allow_write_operations is False
    assert settings.timeout_seconds == 5.0
    assert settings.max_body_bytes == 65536
    assert settings.queues[0].direction == "both"
    assert settings.queues[0].max_messages == 10
    assert settings.queues[0].peek is True


# --- adapters[].authorization -------------------------------------------------
# Patterns are globs over the tool name without the `orders_mq_` prefix, so
# a queue's tools are `peek_<queue>` and `publish_<queue>`.

QUEUES_WITH_AUDIT = [ORDER_EVENTS, {"name": "audit.log", "direction": "read"}]


def _tool_names(app) -> set[str]:
    return set(app._tools) - {"describe_capabilities"}


def test_a_queue_adapter_accepts_an_authorization_block():
    loaded = Legacy2McpConfig.model_validate(
        {
            "adapters": [
                {
                    "id": "orders_mq",
                    "type": "queue",
                    "config": {"url_env": "ORDERS_AMQP_URL", "queues": [ORDER_EVENTS]},
                    "authorization": {
                        "allowed_tool_patterns": ["peek_*"],
                        "denied_tool_patterns": ["publish_*"],
                    },
                }
            ]
        }
    )
    authorization = loaded.adapters[0].authorization
    assert authorization.allowed_tool_patterns == ["peek_*"]
    assert authorization.denied_tool_patterns == ["publish_*"]


def test_allow_patterns_keep_only_the_matching_queue_tools(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"allowed_tool_patterns": ["peek_order_events", "publish_*"]},
        allow_write_operations=True,
        queues=QUEUES_WITH_AUDIT,
    )
    try:
        assert _tool_names(app) == {
            "orders_mq_peek_order_events",
            "orders_mq_publish_order_events",
        }
    finally:
        app.close()


def test_deny_patterns_hide_publish_and_keep_peek(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"denied_tool_patterns": ["publish_*"]},
        allow_write_operations=True,
        queues=QUEUES_WITH_AUDIT,
    )
    try:
        assert _tool_names(app) == {"orders_mq_peek_order_events", "orders_mq_peek_audit_log"}
    finally:
        app.close()


def test_deny_wins_over_allow_for_a_queue_tool(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"allowed_tool_patterns": ["*"], "denied_tool_patterns": ["peek_audit_*"]},
        queues=QUEUES_WITH_AUDIT,
    )
    try:
        assert _tool_names(app) == {"orders_mq_peek_order_events"}
    finally:
        app.close()


def test_a_pattern_cannot_expose_publish_when_writes_are_off(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"allowed_tool_patterns": ["*", "publish_*", "publish_order_events"]},
        queues=QUEUES_WITH_AUDIT,
    )
    try:
        assert _tool_names(app) == {"orders_mq_peek_order_events", "orders_mq_peek_audit_log"}
    finally:
        app.close()


def test_a_pattern_cannot_bring_back_a_peek_turned_off(tmp_path):
    app = _app(
        tmp_path,
        FakeBroker(),
        authorization={"allowed_tool_patterns": ["peek_*"]},
        queues=[{**ORDER_EVENTS, "peek": False}],
    )
    try:
        assert _tool_names(app) == set()
    finally:
        app.close()


async def test_a_hidden_queue_tool_answers_unknown_tool_and_is_not_described(tmp_path):
    broker = FakeBroker({"order-events": [QueueMessage(body=b'{"orderId": 1}')]})
    app = _app(
        tmp_path,
        broker,
        authorization={"denied_tool_patterns": ["publish_*"]},
        allow_write_operations=True,
    )
    try:
        with pytest.raises(ValueError, match="Unknown tool: 'orders_mq_publish_order_events'"):
            await app._dispatch("orders_mq_publish_order_events", {"orderId": 1})
        assert broker.published == []
        caps = await _call(app, "describe_capabilities", {})
        assert [t["name"] for t in caps["tools"]] == ["orders_mq_peek_order_events"]
        assert (await _call(app, "orders_mq_peek_order_events", {}))["count"] == 1
    finally:
        app.close()


def test_a_publish_pattern_with_writes_off_logs_that_it_matches_nothing(tmp_path, caplog):
    with caplog.at_level("WARNING"):
        app = _app(tmp_path, FakeBroker(), authorization={"allowed_tool_patterns": ["publish_*"]})
    try:
        assert _tool_names(app) == set()
        assert "'publish_*' matches none of its discovered tools" in caplog.text
    finally:
        app.close()


# --- RabbitMqBroker against a fake pika -----------------------------------------


class _FakeExceptions:
    class AMQPError(Exception):
        pass

    class UnroutableError(AMQPError):
        pass

    class ChannelClosedByBroker(AMQPError):
        def __init__(self, reply_code, reply_text):
            super().__init__(reply_code, reply_text)
            self.reply_code = reply_code
            self.reply_text = reply_text

    class AMQPConnectionError(AMQPError):
        pass


class _FakeChannel:
    def __init__(self, pika):
        self.pika = pika
        self.is_open = True

    def confirm_delivery(self):
        self.pika.calls.append(("confirm_delivery",))

    def basic_publish(self, **kwargs):
        self.pika.calls.append(("basic_publish", kwargs))
        if self.pika.unroutable:
            raise _FakeExceptions.UnroutableError([])

    def basic_get(self, queue, auto_ack):
        self.pika.calls.append(("basic_get", queue, auto_ack))
        step = self.pika.gets.pop(0) if self.pika.gets else None
        if isinstance(step, Exception):
            if isinstance(step, _FakeExceptions.ChannelClosedByBroker):
                self.is_open = False
            raise step
        if step is None:
            return None, None, None
        tag, body, redelivered = step
        method = types.SimpleNamespace(delivery_tag=tag, redelivered=redelivered)
        props = types.SimpleNamespace(headers={"h": b"v"})
        return method, props, body

    def basic_nack(self, delivery_tag, multiple, requeue):
        self.pika.calls.append(("basic_nack", delivery_tag, multiple, requeue))


class _FakeConnection:
    def __init__(self, pika, params):
        self.pika = pika
        self.params = params
        self.is_open = True

    def channel(self):
        return _FakeChannel(self.pika)

    def close(self):
        self.is_open = False
        self.pika.calls.append(("connection.close",))


@pytest.fixture()
def fake_pika(monkeypatch):
    pika = types.ModuleType("pika")
    pika.calls = []
    pika.gets = []
    pika.unroutable = False
    pika.connect_error = None
    pika.exceptions = _FakeExceptions
    pika.params = []

    def url_parameters(url):
        params = types.SimpleNamespace(url=url)
        pika.params.append(params)
        return params

    def blocking_connection(params):
        if pika.connect_error:
            raise pika.connect_error
        return _FakeConnection(pika, params)

    pika.URLParameters = url_parameters
    pika.BlockingConnection = blocking_connection
    pika.BasicProperties = lambda **kw: kw
    monkeypatch.setitem(sys.modules, "pika", pika)
    monkeypatch.setenv("ORDERS_AMQP_URL", "amqp://app:s3cret@broker/orders")
    return pika


def test_rabbitmq_peek_gets_without_ack_then_nacks_all_with_requeue(fake_pika):
    fake_pika.gets = [(1, b"a", False), (2, b"b", True), (3, b"c", False)]
    broker = RabbitMqBroker(_settings())

    messages = broker.peek("order-events", 2, 5.0)

    assert [(m.body, m.redelivered, m.headers) for m in messages] == [
        (b"a", False, {"h": "v"}),
        (b"b", True, {"h": "v"}),
    ]
    assert fake_pika.calls == [
        ("basic_get", "order-events", False),
        ("basic_get", "order-events", False),
        ("basic_nack", 2, True, True),
        ("connection.close",),
    ]
    [params] = fake_pika.params
    assert params.url == "amqp://app:s3cret@broker/orders"
    assert (params.socket_timeout, params.stack_timeout, params.connection_attempts) == (5.0, 5.0, 1)


def test_rabbitmq_peek_stops_at_an_empty_queue(fake_pika):
    fake_pika.gets = [(1, b"a", False), None]
    messages = RabbitMqBroker(_settings()).peek("order-events", 10, 5.0)
    assert len(messages) == 1
    assert ("basic_nack", 1, True, True) in fake_pika.calls


def test_rabbitmq_peek_of_an_empty_queue_nacks_nothing(fake_pika):
    assert RabbitMqBroker(_settings()).peek("order-events", 10, 5.0) == []
    assert not any(c[0] == "basic_nack" for c in fake_pika.calls)


def test_rabbitmq_peek_requeues_even_when_a_get_fails_partway(fake_pika):
    fake_pika.gets = [(1, b"a", False), _FakeExceptions.AMQPError("boom")]
    with pytest.raises(AdapterError, match="Peeking at queue 'order-events' failed"):
        RabbitMqBroker(_settings()).peek("order-events", 10, 5.0)
    assert ("basic_nack", 1, True, True) in fake_pika.calls
    assert fake_pika.calls[-1] == ("connection.close",)


def test_rabbitmq_peek_stops_at_the_timeout(fake_pika, monkeypatch):
    fake_pika.gets = [(i, b"m", False) for i in range(1, 11)]
    clock = iter([100.0, 100.5, 101.0, 106.0, 107.0])  # deadline is 105.0
    monkeypatch.setattr(queue_adapter, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))

    messages = RabbitMqBroker(_settings()).peek("order-events", 10, 5.0)

    assert len(messages) == 2
    assert ("basic_nack", 2, True, True) in fake_pika.calls


def test_rabbitmq_peek_of_a_missing_queue(fake_pika):
    fake_pika.gets = [_FakeExceptions.ChannelClosedByBroker(404, "NOT_FOUND")]
    with pytest.raises(AdapterError, match="Queue 'order-events' does not exist"):
        RabbitMqBroker(_settings()).peek("order-events", 10, 5.0)
    assert not any(c[0] == "basic_nack" for c in fake_pika.calls)


def test_rabbitmq_publish_uses_confirms_and_mandatory(fake_pika):
    message_id = RabbitMqBroker(_settings()).publish("order-events", b'{"orderId":1}', {})

    assert fake_pika.calls[0] == ("confirm_delivery",)
    kind, kwargs = fake_pika.calls[1]
    assert kind == "basic_publish"
    assert kwargs["exchange"] == ""
    assert kwargs["routing_key"] == "order-events"
    assert kwargs["body"] == b'{"orderId":1}'
    assert kwargs["mandatory"] is True
    assert kwargs["properties"]["content_type"] == "application/json"
    assert kwargs["properties"]["message_id"] == message_id
    assert fake_pika.calls[-1] == ("connection.close",)


def test_rabbitmq_publish_to_a_missing_queue_is_an_error(fake_pika):
    fake_pika.unroutable = True
    with pytest.raises(AdapterError, match="Queue 'order-events' does not exist"):
        RabbitMqBroker(_settings()).publish("order-events", b"{}", {})


def test_rabbitmq_connect_failure_does_not_echo_the_url(fake_pika):
    fake_pika.connect_error = _FakeExceptions.AMQPConnectionError("amqp://app:s3cret@broker/orders")
    with pytest.raises(AdapterError) as info:
        RabbitMqBroker(_settings()).peek("order-events", 1, 5.0)
    assert "s3cret" not in str(info.value)
    assert "ORDERS_AMQP_URL" in str(info.value)


def test_rabbitmq_needs_the_url_env_var(fake_pika, monkeypatch):
    monkeypatch.delenv("ORDERS_AMQP_URL")
    with pytest.raises(AdapterError, match="'ORDERS_AMQP_URL' is not set"):
        RabbitMqBroker(_settings()).peek("order-events", 1, 5.0)


def test_rabbitmq_without_pika_says_how_to_install_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "pika", None)
    with pytest.raises(AdapterError, match=r"legacy2mcp\[queue\]"):
        RabbitMqBroker(_settings()).publish("order-events", b"{}", {})

"""
Queue tools against a real RabbitMQ, through the same dispatch path an MCP
tools/call takes (argument validation, adapter call, JSON result). Skipped
unless pika is installed and LEGACY2MCP_TEST_AMQP_URL points at a broker
this test may create and delete scratch queues on, e.g.:

    pip install -e ".[dev,queue]"
    docker run -d --rm -p 5672:5672 rabbitmq:3-alpine
    LEGACY2MCP_TEST_AMQP_URL=amqp://guest:guest@localhost:5672/ pytest tests/adapters/queue/test_queue_adapter_live.py
"""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest

from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

pika = pytest.importorskip("pika")

URL_ENV = "LEGACY2MCP_TEST_AMQP_URL"
pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


@pytest.fixture()
def queue_name():
    name = f"l2m-orders-{uuid.uuid4().hex[:8]}"
    with _connection() as conn:
        conn.channel().queue_declare(queue=name)
    yield name
    with _connection() as conn:
        conn.channel().queue_delete(queue=name)


def _connection():
    return pika.BlockingConnection(pika.URLParameters(os.environ[URL_ENV]))


def _ready_count(name: str) -> int:
    with _connection() as conn:
        return conn.channel().queue_declare(queue=name, passive=True).method.message_count


def _wait_for_ready_count(name: str, expected: int) -> int:
    # The ready count catches up with a requeue a moment later.
    count = -1
    for _ in range(50):
        count = _ready_count(name)
        if count == expected:
            break
        time.sleep(0.1)
    return count


def _app(tmp_path, queues, allow_write_operations=True, url_env=URL_ENV, timeout_seconds=5):
    return Legacy2McpApp(
        Legacy2McpConfig(
            server=ServerConfig(name="queues-live"),
            adapters=[
                AdapterConfig(
                    id="orders_mq",
                    type="queue",
                    config={
                        "url_env": url_env,
                        "allow_write_operations": allow_write_operations,
                        "timeout_seconds": timeout_seconds,
                        "queues": queues,
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(tmp_path / "audit.log"))),
        )
    )


def _queue(name, **extra):
    return {
        "name": name,
        "direction": "both",
        "max_messages": 10,
        "fields": [{"name": "orderId", "type": "integer", "required": True}, {"name": "status"}],
        **extra,
    }


def _tool(action, name):
    return f"orders_mq_{action}_{name.replace('-', '_')}"


async def _call(app, name, arguments):
    [content] = await app._dispatch(name, arguments)
    return json.loads(content.text)


@pytest.mark.asyncio
async def test_publish_then_peek_leaves_every_message_on_the_queue(tmp_path, queue_name):
    app = _app(tmp_path, [_queue(queue_name)])
    try:
        ids = []
        for i in range(3):
            result = await _call(app, _tool("publish", queue_name), {"orderId": i, "status": "new"})
            assert result["published"] is True
            ids.append(result["message_id"])
        assert len(set(ids)) == 3
        assert _wait_for_ready_count(queue_name, 3) == 3

        first = await _call(app, _tool("peek", queue_name), {"max_messages": 10})
        assert first["count"] == 3
        assert first["truncated"] is False
        assert [m["body"] for m in first["messages"]] == [{"orderId": i, "status": "new"} for i in range(3)]
        assert [m["redelivered"] for m in first["messages"]] == [False, False, False]
        assert _wait_for_ready_count(queue_name, 3) == 3

        # Same messages, same order; the broker now marks them redelivered.
        second = await _call(app, _tool("peek", queue_name), {"max_messages": 2})
        assert [m["body"]["orderId"] for m in second["messages"]] == [0, 1]
        assert second["truncated"] is True
        assert [m["redelivered"] for m in second["messages"]] == [True, True]
        assert _wait_for_ready_count(queue_name, 3) == 3
    finally:
        app.close()


@pytest.mark.asyncio
async def test_bodies_that_are_not_json_or_not_utf8(tmp_path, queue_name):
    with _connection() as conn:
        channel = conn.channel()
        channel.basic_publish(exchange="", routing_key=queue_name, body=b"plain text")
        channel.basic_publish(exchange="", routing_key=queue_name, body=b"\xff\xfe raw")
    app = _app(tmp_path, [_queue(queue_name)], allow_write_operations=False)
    try:
        assert _wait_for_ready_count(queue_name, 2) == 2
        result = await _call(app, _tool("peek", queue_name), {})
        assert [m["body"] for m in result["messages"]] == ["plain text", "�� raw"]
        assert _wait_for_ready_count(queue_name, 2) == 2
    finally:
        app.close()


@pytest.mark.asyncio
async def test_publish_is_not_a_tool_while_writes_are_off(tmp_path, queue_name):
    app = _app(tmp_path, [_queue(queue_name)], allow_write_operations=False)
    try:
        with pytest.raises(ValueError, match="Unknown tool"):
            await _call(app, _tool("publish", queue_name), {"orderId": 1})
        assert _ready_count(queue_name) == 0
    finally:
        app.close()


@pytest.mark.asyncio
async def test_a_configured_queue_missing_on_the_broker_is_an_error_not_a_silent_drop(tmp_path):
    missing = f"l2m-missing-{uuid.uuid4().hex[:8]}"
    app = _app(tmp_path, [_queue(missing)])
    try:
        with pytest.raises(ValueError, match=f"Queue '{missing}' does not exist"):
            await _call(app, _tool("publish", missing), {"orderId": 1})
        with pytest.raises(ValueError, match=f"Queue '{missing}' does not exist"):
            await _call(app, _tool("peek", missing), {})
    finally:
        app.close()
    # The adapter never declares a queue.
    with _connection() as conn:
        channel = conn.channel()
        with pytest.raises(pika.exceptions.ChannelClosedByBroker):
            channel.queue_declare(queue=missing, passive=True)


@pytest.mark.asyncio
async def test_unreachable_broker_fails_within_the_timeout_without_echoing_the_url(tmp_path, monkeypatch):
    # 10.255.255.1 is non-routable, so the connect attempt can only time out.
    monkeypatch.setenv("L2M_DEAD_AMQP_URL", "amqp://app:s3cret@10.255.255.1:5672/")
    app = _app(tmp_path, [_queue("anything")], url_env="L2M_DEAD_AMQP_URL", timeout_seconds=1)
    try:
        started = time.monotonic()
        with pytest.raises(ValueError, match="Could not connect to the broker") as info:
            await _call(app, _tool("peek", "anything"), {})
        assert time.monotonic() - started < 10
        assert "s3cret" not in str(info.value)
    finally:
        app.close()

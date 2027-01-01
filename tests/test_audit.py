from __future__ import annotations

import builtins
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from legacy2mcp.security.audit import AuditLogger, AuditWriteError


def test_filesystem_error_is_replaced_with_safe_audit_write_error(tmp_path, monkeypatch):
    logger = AuditLogger(str(tmp_path / "audit.log"))
    real_open = builtins.open

    def fail_open(path, *args, **kwargs):
        if path == logger.path:
            raise OSError("Permission denied: /secret/audit.log")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fail_open)

    with pytest.raises(AuditWriteError) as caught:
        logger._write({"event": "tool_call_start"})

    assert str(caught.value) == "Audit log write failed."
    assert "/secret/audit.log" not in str(caught.value)
    assert caught.value.__cause__ is not None



def test_concurrent_start_success_and_error_writes_are_complete_json_lines(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    count = 12
    barrier = threading.Barrier(count)

    def start(index: int) -> tuple[str, str, float]:
        tool = f"tool_{index}"
        identity = f"stdio:role_{index}"
        barrier.wait()
        started_at = audit.log_call_start(tool, {}, identity=identity)
        return tool, identity, started_at

    with ThreadPoolExecutor(max_workers=count) as executor:
        starts = list(executor.map(start, range(count)))

    barrier = threading.Barrier(count)

    def finish(index: int, started: tuple[str, str, float]) -> None:
        tool, identity, started_at = started
        barrier.wait()
        if index % 2:
            audit.log_call_error(tool, started_at, "failure", identity=identity)
        else:
            audit.log_call_success(tool, started_at, identity=identity)

    with ThreadPoolExecutor(max_workers=count) as executor:
        list(executor.map(finish, range(count), starts))

    lines = (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert len(lines) == count * 2
    assert len(records) == count * 2

    expected = {
        tool: (identity, "tool_call_error" if index % 2 else "tool_call_success")
        for index, (tool, identity, _) in enumerate(starts)
    }
    start_records = [record for record in records if record["event"] == "tool_call_start"]
    outcome_records = [
        record for record in records if record["event"] in {"tool_call_success", "tool_call_error"}
    ]
    assert len(start_records) == count
    assert len(outcome_records) == count

    for record in start_records:
        tool = record["tool"]
        identity, _ = expected[tool]
        assert record["identity"] == identity
        assert record["arguments"] == {}

    for record in outcome_records:
        tool = record["tool"]
        identity, event = expected[tool]
        assert record["identity"] == identity
        assert record["event"] == event

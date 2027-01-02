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


def _strict_json_loads(raw: str):
    def reject_constant(constant: str):
        raise ValueError(f"Invalid JSON constant: {constant}")

    return json.loads(raw, parse_constant=reject_constant)


def test_audit_log_serializes_non_finite_floats_as_strings(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    arguments = {
        "nan": float("nan"),
        "pos_inf": float("inf"),
        "neg_inf": float("-inf"),
        "finite": 3.25,
        "flag": True,
        "nested": {
            "items": [
                float("nan"),
                {"deep": (float("inf"), float("-inf"), 0.0)},
            ],
        },
        float("nan"): "nan_key_value",
    }

    audit.log_call_start("calc", arguments, identity="stdio:reader")
    # Ensure caller's input dictionary was not mutated in place.
    assert arguments["finite"] == 3.25
    assert isinstance(arguments["nan"], float)

    raw = (tmp_path / "audit.log").read_text(encoding="utf-8").strip()
    record = _strict_json_loads(raw)
    logged_args = record["arguments"]
    assert logged_args["nan"] == "NaN"
    assert logged_args["pos_inf"] == "Infinity"
    assert logged_args["neg_inf"] == "-Infinity"
    assert logged_args["finite"] == 3.25
    assert logged_args["flag"] is True
    assert logged_args["nested"] == {
        "items": [
            "NaN",
            {"deep": ["Infinity", "-Infinity", 0.0]},
        ],
    }
    assert logged_args["NaN"] == "nan_key_value"


def test_audit_log_preserves_non_finite_dict_keys_colliding_with_strings(tmp_path):
    audit = AuditLogger(str(tmp_path / "audit.log"))
    arguments = {
        float("inf"): "inf_key",
        "Infinity": "orig_inf",
        "Infinity (float)": "already_taken",
        "NaN": "orig_nan",
        float("nan"): "nan_key_1",
        float("nan"): "nan_key_2",
    }

    audit.log_call_start("calc", arguments, identity="stdio:reader")
    raw = (tmp_path / "audit.log").read_text(encoding="utf-8").strip()
    logged_args = _strict_json_loads(raw)["arguments"]

    assert logged_args == {
        "Infinity": "orig_inf",
        "Infinity (float)": "already_taken",
        "Infinity (float 2)": "inf_key",
        "NaN": "orig_nan",
        "NaN (float)": "nan_key_1",
        "NaN (float 2)": "nan_key_2",
    }

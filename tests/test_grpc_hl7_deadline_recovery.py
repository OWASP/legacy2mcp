"""A timed-out read must not be retried implicitly or poison the next read."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.hl7_adapter import Hl7Adapter
from legacy2mcp.config import Hl7AdapterSettings
from tests.mock_mllp_service import FakeMllpEndpoint, rsp_k22


def test_grpc_deadline_then_explicit_read_recovers(tmp_path):
    pytest.importorskip("grpc")
    from legacy2mcp.adapters.grpc_adapter import GrpcAdapter
    from legacy2mcp.config import GrpcAdapterSettings
    from tests.grpc_test_service import AccountServer, SERVICE, write_descriptor_set

    descriptor = write_descriptor_set(tmp_path / "bank.protoset")
    with AccountServer() as server:
        adapter = GrpcAdapter("bank", GrpcAdapterSettings(
            target=server.target, insecure=True, descriptor_set=str(descriptor),
            timeout_seconds=0.3,
            operations=[{"service": SERVICE, "method": "GetAccount"}],
        ))
        try:
            adapter.discover_tools()
            server.delay = 2
            started = time.monotonic()
            with pytest.raises(AdapterError, match="DEADLINE_EXCEEDED"):
                asyncio.run(adapter.invoke("bank_GetAccount", {"accountId": "A-1"}))
            assert time.monotonic() - started < 5
            assert server.calls == 1
            server.delay = 0
            result = asyncio.run(adapter.invoke("bank_GetAccount", {"accountId": "A-2"}))
            assert result["accountId"] == "A-2"
            assert server.calls == 2
        finally:
            adapter.close()


def test_hl7_deadline_then_explicit_read_recovers():
    pytest.importorskip("hl7")
    release = threading.Event()
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            release.wait(3)
            return None
        return rsp_k22(request, [("MRN-2", "DOE^JANE")])

    with FakeMllpEndpoint(respond) as endpoint:
        adapter = Hl7Adapter("hl7", Hl7AdapterSettings(
            host=endpoint.host, port=endpoint.port, timeout_seconds=0.3,
            queries=[{
                "name": "patient", "message_type": "QBP", "trigger_event": "Q22",
                "message_structure": "QBP_Q21", "query_name": "Q22^Find Candidates^HL7",
                "params": [{"name": "patient_id", "field": 3}],
            }],
        ))
        adapter.discover_tools()
        try:
            started = time.monotonic()
            with pytest.raises(AdapterError, match="did not answer in time"):
                asyncio.run(adapter.invoke("hl7_query_patient", {"patient_id": "MRN-1"}))
            assert time.monotonic() - started < 5
            assert len(requests) == 1
            result = asyncio.run(adapter.invoke("hl7_query_patient", {"patient_id": "MRN-2"}))
            assert result["segment_count"] > 0
            assert len(requests) == 2
            assert "MRN-2" in requests[1]
        finally:
            release.set()

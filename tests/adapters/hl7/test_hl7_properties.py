"""Property-based tests for the HL7 v2 adapter's parsing and MLLP framing.

Most cases call ``_parse``, ``_summarize``, ``mllp_frame``, ``_parse_message``,
and ``_read_answer`` directly. Socket-based ``mllp_exchange`` examples stay
deliberately few and fast.
"""

from __future__ import annotations

import json
import queue
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.hl7.adapter import (
    MASKED,
    MLLP_END,
    MLLP_START,
    Hl7Adapter,
    _parse,
    _summarize,
    mllp_exchange,
    mllp_frame,
)
from legacy2mcp.config import Hl7AdapterSettings

# Synthetic sentinel tokens used to verify AdapterError messages never echo PHI.
_PHI_ID = "MRN-SENTINEL-99182"
_PHI_NAME = "DOE^SENTINEL"
_SSN = "999-00-1234"

_BASE_MESSAGE = (
    "MSH|^~\\&|FAKE_EMR|FAKE_HOSP|LEGACY2MCP|LEGACY2MCP|20260101000000||RSP^K22^RSP_K21|CTRL1|P|2.5\r"
    f"MSA|AA|CTRL1\r"
    f"PID|1||{_PHI_ID}^^^FAKE^MR||{_PHI_NAME}"
    + "|" * 14
    + f"{_SSN}\r"
    "OBX|1|NM|GLU||5.4|mmol/L\r"
)

_FIXTURE_MESSAGES = [
    _BASE_MESSAGE,
    _BASE_MESSAGE.replace("\r", "\n"),
    _BASE_MESSAGE.replace("\r", "\r\n"),
    "\x0b" + _BASE_MESSAGE + "\x1c\r",
]


def _make_adapter(**overrides: object) -> Hl7Adapter:
    cfg = {
        "host": "127.0.0.1",
        "port": 1,
        "timeout_seconds": 1.0,
        "queries": [
            {
                "name": "patient",
                "message_type": "QBP",
                "trigger_event": "Q22",
                "query_name": "Q22^Find^HL7",
                "params": [{"name": "patient_id", "field": 3}],
            }
        ],
        **overrides,
    }
    return Hl7Adapter("hl7", Hl7AdapterSettings(**cfg))


# -- hard-timeout guard for fuzzed _parse / _summarize -----------------------

_GUARD_SCRIPT = """\
import json, sys, traceback
sys.path.insert(0, sys.argv[1])
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.hl7.adapter import _parse, _summarize

MASKED_FIELDS = frozenset({"PID-19", "NK1-37", "GT1-12", "IN2-2"})

for line in sys.stdin.buffer:
    item = json.loads(line.decode("utf-8"))
    raw = item["raw"]
    try:
        try:
            message = _parse(raw)
        except AdapterError as exc:
            err = str(exc)
            for secret in item.get("secrets", ()):
                if secret and secret in err:
                    raise AssertionError(f"PHI leaked in AdapterError: {err!r}")
            reply = {"ok": True}
        else:
            summary = _summarize(message, 25, MASKED_FIELDS)
            encoded = json.dumps(summary)
            if len(summary["segments"]) > 25:
                raise AssertionError("max_segments exceeded")
            reply = {"ok": True, "summary": encoded}
    except Exception:
        reply = {"error": traceback.format_exc()}
    sys.stdout.buffer.write(json.dumps(reply).encode("ascii") + b"\\n")
    sys.stdout.buffer.flush()
"""


class _Hl7ParseGuard:
    """Runs fuzzed inputs in a child process with a hard wall-clock timeout."""

    def __init__(self, timeout: float = 2.0):
        self._timeout = timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()

    def __enter__(self) -> _Hl7ParseGuard:
        self._start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _start(self) -> None:
        src_root = str(Path(__file__).resolve().parents[3] / "src")
        self._proc = subprocess.Popen(
            [sys.executable, "-c", _GUARD_SCRIPT, src_root],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        proc, lines = self._proc, queue.Queue[bytes | None]()
        self._lines = lines

        def read() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()

    def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                stream.close()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()

    def check(self, raw: str, secrets: tuple[str, ...] = (), timeout: float | None = None) -> None:
        if self._proc is None or self._proc.poll() is not None:
            self._start()
        assert self._proc is not None and self._proc.stdin is not None
        limit = self._timeout if timeout is None else timeout
        excerpt = raw[:160]
        payload = json.dumps({"raw": raw, "secrets": list(secrets)}) + "\n"
        try:
            self._proc.stdin.write(payload.encode("utf-8"))
            self._proc.stdin.flush()
            line = self._lines.get(timeout=limit)
        except queue.Empty:
            self._stop()
            raise AssertionError(
                f"HL7 parser did not finish within {limit:g}s: {excerpt!r}"
            ) from None
        except OSError:
            self._stop()
            raise AssertionError(
                f"HL7 parser process exited while checking: {excerpt!r}"
            ) from None
        if line is None:
            self._stop()
            raise AssertionError(
                f"HL7 parser process exited without a result: {excerpt!r}"
            )
        reply = json.loads(line)
        if "error" in reply:
            raise AssertionError(
                f"Unexpected exception for {excerpt!r}:\n{reply['error']}"
            )


@pytest.fixture(scope="module")
def hl7_parse_guard():
    with _Hl7ParseGuard(timeout=2.0) as guard:
        # Warm up the child process so first-import latency never trips per-example deadlines.
        guard.check("", timeout=15.0)
        yield guard


# -- local chunked TCP helper (few socket examples) --------------------------


def _exchange_with_raw_reply(
    reply_chunks: list[bytes],
    *,
    max_bytes: int = 4096,
    timeout: float = 1.0,
) -> bytes:
    """Serve exact raw byte chunks over a loopback socket and call mllp_exchange."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(timeout)
                try:
                    # Drain incoming framed request before writing reply.
                    buf = b""
                    while MLLP_END not in buf:
                        got = conn.recv(4096)
                        if not got:
                            break
                        buf += got
                except OSError:
                    return
                for chunk in reply_chunks:
                    if chunk:
                        conn.sendall(chunk)
        except OSError:
            pass
        finally:
            srv.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        return mllp_exchange(
            "127.0.0.1",
            port,
            mllp_frame(_BASE_MESSAGE),
            timeout=timeout,
            max_bytes=max_bytes,
        )
    finally:
        thread.join(timeout=2.0)


def _split_by_sizes(data: bytes, sizes: list[int]) -> list[bytes]:
    chunks: list[bytes] = []
    pos = 0
    for size in sizes:
        if pos >= len(data):
            break
        chunks.append(data[pos : pos + size])
        pos += size
    if pos < len(data):
        chunks.append(data[pos:])
    return chunks


# -- pure framing & decoding properties (no sockets) -------------------------


@settings(max_examples=100, deadline=500)
@given(text=st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=500))
def test_mllp_frame_wraps_utf8_cleanly(text: str) -> None:
    framed = mllp_frame(text)
    assert framed.startswith(MLLP_START)
    assert framed.endswith(MLLP_END)
    inner = framed[len(MLLP_START) : -len(MLLP_END)]
    assert inner == text.encode("utf-8")


@settings(max_examples=120, deadline=1_000)
@given(
    body=st.one_of(
        st.binary(max_size=400),
        st.binary(max_size=80).map(lambda b: b"\x0bMSH|^~\\&|" + _PHI_ID.encode("ascii") + b),
        st.binary(max_size=80).map(lambda b: _PHI_ID.encode("ascii") + b + b"\x00\xff"),
    )
)
def test_read_answer_never_raises_non_adapter_error_or_leaks_phi(body: bytes) -> None:
    adapter = _make_adapter()
    try:
        result = adapter._read_answer(body, "CTRL1")
    except AdapterError as exc:
        assert _PHI_ID not in str(exc)
    else:
        json.dumps(result)


@settings(max_examples=60, deadline=1_000)
@given(
    pad_len=st.integers(min_value=1, max_value=200),
    fill=st.sampled_from(("A", "\u00e9", "\u4e2d")),
)
def test_parse_message_enforces_utf8_byte_limit(pad_len: int, fill: str) -> None:
    max_bytes = 1024
    adapter = _make_adapter(max_response_bytes=max_bytes)
    oversized = _BASE_MESSAGE + "NTE|1||" + (fill * (max_bytes // len(fill.encode("utf-8")) + pad_len))
    with pytest.raises(AdapterError, match="max_response_bytes") as exc_info:
        adapter._parse_message(oversized)
    assert _PHI_ID not in str(exc_info.value)
    assert _PHI_NAME not in str(exc_info.value)


@settings(max_examples=60, deadline=1_000)
@given(
    ack=st.sampled_from(("AA", "CA", "AE", "AR", "CE", "CR", "ZZ", "")),
    qak_status=st.sampled_from(("OK", "NF", "AE", "AR", "ZZ", "")),
    ctrl=st.sampled_from(("CTRL1", "OTHER", "")),
    dup_msa=st.booleans(),
    drop_msa=st.booleans(),
)
def test_read_answer_checks_msa_qak_and_control_id_without_leaking_phi(
    ack: str, qak_status: str, ctrl: str, dup_msa: bool, drop_msa: bool
) -> None:
    adapter = _make_adapter()
    lines = [
        "MSH|^~\\&|FAKE_EMR|FAKE_HOSP|LEGACY2MCP|LEGACY2MCP|20260101000000||RSP^K22^RSP_K21|R1|P|2.5",
    ]
    if not drop_msa:
        lines.append(f"MSA|{ack}|{ctrl}")
        if dup_msa:
            lines.append(f"MSA|AA|{ctrl}")
    lines.append(f"QAK|Q1|{qak_status}")
    lines.append(f"PID|1||{_PHI_ID}^^^FAKE^MR||{_PHI_NAME}" + "|" * 14 + _SSN)
    body = ("\r".join(lines) + "\r").encode("utf-8")
    try:
        result = adapter._read_answer(body, "CTRL1")
    except AdapterError as exc:
        err = str(exc)
        assert _PHI_ID not in err and _PHI_NAME not in err and _SSN not in err
    else:
        assert not drop_msa and not dup_msa
        assert ack in {"AA", "CA"} and ctrl == "CTRL1" and qak_status not in {"AE", "AR"}
        encoded = json.dumps(result)
        assert _SSN not in encoded
        if qak_status == "NF":
            assert result["segments"] == [] and result["segment_count"] == 0


# -- parsing, bad encoding chars & mixed EOL properties ----------------------

_HL7_ALPHABET = "MSHPIDOBXQRPNTE|^~\\&\r\n\x0b\x1c\x00\t 0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyzé"

_PARSE_INPUT = st.one_of(
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=300),
    st.text(alphabet=_HL7_ALPHABET, max_size=600),
    st.text(alphabet=st.characters(min_codepoint=128, blacklist_categories=("Cs",)), min_size=1, max_size=120),
)


@st.composite
def _mutated_hl7_message(draw: st.DrawFn) -> str:
    text = draw(st.sampled_from(_FIXTURE_MESSAGES))
    for _ in range(draw(st.integers(min_value=0, max_value=4))):
        at = draw(st.integers(min_value=0, max_value=len(text)))
        op = draw(
            st.sampled_from(
                ("cut", "delete", "duplicate", "insert", "encoding_chars", "mixed_eol", "segment_name", "mllp")
            )
        )
        if op == "cut":
            text = text[:at]
        elif op == "delete":
            end = draw(st.integers(min_value=at, max_value=len(text)))
            text = text[:at] + text[end:]
        elif op == "duplicate":
            end = draw(st.integers(min_value=at, max_value=len(text)))
            text = text[:at] + text[at:end] + text[at:]
        elif op == "insert":
            text = text[:at] + draw(st.text(alphabet=_HL7_ALPHABET, max_size=24)) + text[at:]
        elif op == "encoding_chars":
            # Replace MSH-1 / MSH-2 with malformed delimiter/encoding characters.
            bad_enc = draw(
                st.sampled_from(
                    ("|||||", "^~\\&|", "MSH", "^", "^^^^", "\x00\x01\x02\x03", "|\x0b\x1c\r", "||||")
                )
            )
            if text.startswith("MSH"):
                text = "MSH" + bad_enc + text[8:]
            else:
                text = bad_enc + text
        elif op == "mixed_eol":
            text = text[:at] + draw(st.sampled_from(("\r", "\n", "\r\n", "\n\r"))) + text[at:]
        elif op == "segment_name":
            text = text + "\r" + draw(st.sampled_from(("123|x", "bad|x", "MS|x", "ZZZ1|x", "|empty", "A\tB|x")))
        else:
            text = draw(st.sampled_from(("\x0b", "\x1c", "\x1c\x0d", "\x00"))) + text
    return text


@settings(max_examples=100, deadline=1_000)
@given(raw=_PARSE_INPUT)
def test_random_text_never_crashes_or_hangs_parse(hl7_parse_guard: _Hl7ParseGuard, raw: str) -> None:
    hl7_parse_guard.check(raw)


@settings(max_examples=150, deadline=1_000)
@given(raw=_mutated_hl7_message())
def test_mutated_hl7_never_crashes_hangs_or_leaks_phi(
    hl7_parse_guard: _Hl7ParseGuard, raw: str
) -> None:
    hl7_parse_guard.check(raw, secrets=(_PHI_ID, _PHI_NAME, _SSN))


@settings(max_examples=40, deadline=500)
@given(
    prefix=st.sampled_from(("MSH|^~\\&|A|B|C|D|2026||ORU^R01|1|P|2.5",)),
    tail=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789|^", min_size=1, max_size=40),
)
def test_mixed_cr_and_lf_segment_ends_always_raise_adapter_error(prefix: str, tail: str) -> None:
    sentinel = f"TAIL-SENTINEL-73104-{tail}"
    mixed = f"{prefix}\rPID|1||{_PHI_ID}\nNTE|1||{sentinel}\r"
    with pytest.raises(AdapterError, match="mixes line feeds") as exc_info:
        _parse(mixed)
    err = str(exc_info.value)
    assert _PHI_ID not in err and sentinel not in err


@settings(max_examples=40, deadline=500)
@given(
    bad_head=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789|^ \t", min_size=0, max_size=24).filter(
        lambda s: not s.lstrip("\x0b\x1c\r\n ").startswith("MSH")
    )
)
def test_non_msh_start_raises_adapter_error_without_echoing(bad_head: str) -> None:
    raw = f"{bad_head}|{_PHI_ID}\rPID|1||{_PHI_ID}\r"
    with pytest.raises(AdapterError, match="start with an MSH") as exc_info:
        _parse(raw)
    assert _PHI_ID not in str(exc_info.value)


@settings(max_examples=30, deadline=500)
@given(
    bad_enc=st.sampled_from(("^", "^^", "^~", "|", "|\r", "\x00\x00\x00\x00", "    ", "|||^")),
)
def test_bad_msh_encoding_chars_only_raise_adapter_error(bad_enc: str) -> None:
    raw = f"MSH{bad_enc}A|B|C|D|2026||ORU^R01|1|P|2.5\rPID|1||{_PHI_ID}\r"
    try:
        parsed = _parse(raw)
    except AdapterError as exc:
        assert _PHI_ID not in str(exc)
    else:
        summary = _summarize(parsed, 10, frozenset({"PID-19"}))
        assert isinstance(summary["segments"], list)
        assert summary["segment_count"] >= 1


def test_parse_and_summarize_masks_ssn_by_default() -> None:
    parsed = _parse(_BASE_MESSAGE)
    summary = _summarize(parsed, 10, frozenset({"PID-19"}))
    pid = next(seg for seg in summary["segments"] if seg["name"] == "PID")
    assert pid["fields"]["19"] == MASKED
    assert _SSN not in json.dumps(summary)


# -- socket-based MLLP framing properties (deliberately few examples) --------


@settings(max_examples=12, deadline=2_000)
@given(
    sizes=st.lists(st.integers(min_value=1, max_value=20), min_size=1, max_size=25),
    extra_utf8=st.text(alphabet="é日本語αβ", min_size=0, max_size=8),
)
def test_mllp_split_frames_round_trip_identically(sizes: list[int], extra_utf8: str) -> None:
    message = _BASE_MESSAGE + f"NTE|1||{extra_utf8}\r"
    framed = mllp_frame(message)
    chunks = _split_by_sizes(framed, sizes)
    # Guarantee we actually split across at least 2 chunks when possible.
    if len(chunks) == 1 and len(framed) > 2:
        chunks = [framed[:-1], framed[-1:]]
    got = _exchange_with_raw_reply(chunks, max_bytes=len(framed) + 64)
    assert got == message.encode("utf-8")


@settings(max_examples=10, deadline=2_000)
@given(
    prefix=st.binary(max_size=12).filter(lambda b: not b.startswith(MLLP_START) and MLLP_END not in b),
    include_end=st.booleans(),
)
def test_mllp_missing_start_or_end_bytes_raise_adapter_error(prefix: bytes, include_end: bool) -> None:
    body = _PHI_ID.encode("ascii")
    if include_end:
        raw = prefix + body + MLLP_END
        expected = "not an MLLP frame"
    else:
        # Either missing end completely or truncated 0x1c without 0x0d.
        raw = MLLP_START + body + (b"\x1c" if len(prefix) % 2 else b"")
        expected = "closed the connection"
    with pytest.raises(AdapterError, match=expected) as exc_info:
        _exchange_with_raw_reply([raw], max_bytes=4096)
    assert _PHI_ID not in str(exc_info.value)


@settings(max_examples=8, deadline=2_000)
@given(
    extra=st.integers(min_value=1, max_value=256),
    chunk_size=st.integers(min_value=16, max_value=128),
)
def test_mllp_oversized_reply_raises_adapter_error(extra: int, chunk_size: int) -> None:
    max_bytes = 256
    raw = MLLP_START + (b"X" * (max_bytes + extra)) + MLLP_END
    chunks = [raw[i : i + chunk_size] for i in range(0, len(raw), chunk_size)]
    with pytest.raises(AdapterError, match="max_response_bytes"):
        _exchange_with_raw_reply(chunks, max_bytes=max_bytes)

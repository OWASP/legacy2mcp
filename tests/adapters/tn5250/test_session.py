"""Wire-level tests for the bounded TN5250 session client."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from legacy2mcp.adapters.tn5250.client import ClientError, ClientErrorReason
from legacy2mcp.adapters.tn5250.session import Session, _gds_record, _parse_gds
from legacy2mcp.config import (
    AdapterConfig,
    AuditConfig,
    Legacy2McpConfig,
    SecurityConfig,
    ServerConfig,
)
from legacy2mcp.server import Legacy2McpApp

IAC, EOR, DO, WILL, SB, SE = 0xFF, 0xEF, 0xFD, 0xFB, 0xFA, 0xF0
BINARY, SGA, TTYPE, EOR_OPTION = 0, 3, 24, 25
FIXTURE = Path(__file__).parent / "fixtures" / "pub400_logon.gds"


def _record_from_wire(data: bytes) -> bytes:
    marker = bytes((IAC, EOR))
    end = data.find(marker)
    if end < 0:
        raise AssertionError("fake host did not receive a complete record")
    type_at = data.find(b"\x12\xa0", 0, end)
    if type_at < 2:
        raise AssertionError("fake host did not receive a GDS record")
    record = bytearray()
    i = type_at - 2
    while i < end:
        if data[i] == IAC and i + 1 < end and data[i + 1] == IAC:
            record.append(IAC)
            i += 2
        else:
            record.append(data[i])
            i += 1
    return bytes(record)


class ReplayHost:
    """Loopback Telnet host which replays the sanitized PUB400 sign-on record."""

    def __init__(self, *, respond: bool = False) -> None:
        self.respond = respond
        self.record = FIXTURE.read_bytes()
        self.input: bytes | None = None
        self.response_sent = False
        self.server_error: str | None = None
        self.done = threading.Event()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(0.1)
        self.port = self.server.getsockname()[1]
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> ReplayHost:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.closed.set()
        self.server.close()
        self.thread.join(timeout=2)

    def _serve(self) -> None:
        conn = None
        try:
            conn, _ = self.server.accept()
            conn.settimeout(5)
            # RFC 1205 negotiation: terminal type, binary and EOR in both directions.
            conn.sendall(
                bytes(
                    (
                        IAC,
                        DO,
                        TTYPE,
                        IAC,
                        DO,
                        BINARY,
                        IAC,
                        WILL,
                        BINARY,
                        IAC,
                        DO,
                        EOR_OPTION,
                        IAC,
                        WILL,
                        EOR_OPTION,
                        IAC,
                        SB,
                        TTYPE,
                        1,
                        IAC,
                        SE,
                    )
                )
            )
            conn.sendall(self.record.replace(bytes((IAC,)), bytes((IAC, IAC))) + bytes((IAC, EOR)))
            received = bytearray()
            while not self.closed.is_set():
                part = conn.recv(4096)
                if not part:
                    break
                received.extend(part)
                if bytes((IAC, EOR)) in received:
                    self.input = _record_from_wire(bytes(received))
                    self.done.set()
                    if self.respond:
                        body = (
                            b"\x04\x40\x04\x11\x00\x08"
                            + bytes((0x11, 7, 5))
                            + "BALANCE".encode("cp037")
                            + bytes((0x11, 8, 16))
                            + "1,234.56".encode("cp037")
                        )
                        conn.sendall(_gds_record(3, body) + bytes((IAC, EOR)))
                        self.response_sent = True
                    break
        except (OSError, TimeoutError) as exc:
            self.server_error = type(exc).__name__
        finally:
            if conn is not None:
                conn.close()


def _client_error(callable_, expected: ClientErrorReason) -> None:
    with pytest.raises(ClientError) as error:
        callable_()
    assert error.value.reason is expected


def test_live_pub400_record_is_replayed_and_input_is_encoded_for_the_fake_host():
    with ReplayHost() as host:
        client = Session("cp037", False, timeout_seconds=2)
        try:
            client.start("127.0.0.1", host.port)
            client.wait_ready("PUB400.COM", time.monotonic() + 2, 0.01)
            assert client.read(5, 1, 15) == "Your user name:"
            _client_error(lambda: client.read(6, 25, 8), ClientErrorReason.FIELD_UNAVAILABLE)

            client.type_text(5, 25, "TESTUSER")
            client.type_text(6, 25, "SYNTHETIC")
            client.press("enter")
            assert host.done.wait(1)
        finally:
            client.shutdown()

    assert host.input is not None
    opcode, _flags, data = _parse_gds(host.input)
    assert opcode == 0
    # Cursor after the typed password, Enter, then only the characters typed.
    assert data == (
        bytes((6, 34, 0xF1))
        + bytes((0x11, 5, 25))
        + "TESTUSER".encode("cp037")
        + bytes((0x11, 6, 25))
        + "SYNTHETIC".encode("cp037")
    )
    assert "ALICE01".encode("cp037") not in data
    assert "pw-77XQ".encode("cp037") not in data


# Orders below follow IBM's 5250 Functions Reference Manual (GA21-9247).
WTD = b"\x04\x11\x00\x08"


def _sba(row: int, col: int) -> bytes:
    return bytes((0x11, row, col))


def _text(value: str) -> bytes:
    return value.encode("cp037")


def _field(length: int, attribute: int = 0x20, *, ffw: int = 0x4000) -> bytes:
    return b"\x1d" + ffw.to_bytes(2, "big") + bytes((attribute,)) + length.to_bytes(2, "big")


def _screen(data: bytes) -> Session:
    client = Session("cp037", False)
    client._alive = True
    client._socket = object()
    client._parse_stream(data)
    return client


def _pressed(client: Session, key: str) -> bytes:
    """The cursor address, AID and field data `key` sends."""
    sent: list[bytes] = []
    client._send_telnet = sent.append
    client.press(key)
    (wire,) = sent
    return _parse_gds(wire[:-2].replace(b"\xff\xff", b"\xff"))[2]


def test_recorded_screen_puts_every_label_in_its_column():
    client = _screen(_parse_gds(FIXTURE.read_bytes())[2])
    assert client.read(1, 10, 22) == "Welcome to PUB400.COM "
    assert client.read(2, 48, 19) == "Server name . . . :"
    assert client.read(4, 70, 10) == "QPADEVTST1"
    assert client.read(4, 80, 1) == " "
    assert client.read(6, 1, 20) == "Password (max. 128):"
    assert client.read(8, 1, 80) == "=" * 79 + " "
    assert client.read(24, 41, 13) == "(C) COPYRIGHT"
    # The host's own "last position" for the password field is where it ends.
    for row, col in ((6, 25), (7, 72)):
        _client_error(
            lambda r=row, c=col: client.read(r, c, 1), ClientErrorReason.FIELD_UNAVAILABLE
        )


def test_an_attribute_takes_up_one_blank_position():
    client = _screen(WTD + _sba(3, 1) + b"\x22" + _text("AB") + b"\x20" + _text("C"))
    assert client.read(3, 1, 6) == " AB C "


def test_repeat_to_address_includes_the_last_position():
    client = _screen(WTD + _sba(3, 2) + b"\x02\x03\x05" + _text("*") + _text("X"))
    assert client.read(3, 1, 7) == " ****X "
    client = _screen(WTD + _sba(3, 2) + b"\x02\x03\x02" + _text("*"))
    assert client.read(3, 1, 4) == " *  "


def test_repeat_to_an_earlier_address_is_refused():
    _client_error(
        lambda: _screen(WTD + _sba(3, 5) + b"\x02\x03\x02" + _text("*")),
        ClientErrorReason.INVALID_DATA,
    )


def test_insert_cursor_reads_its_address_and_places_the_cursor_on_unlock():
    client = _screen(WTD + _sba(3, 1) + _field(4) + b"\x13\x05\x07" + _sba(6, 1) + _text("OK"))
    assert client.read(6, 1, 2) == "OK"
    assert _pressed(client, "enter")[:2] == bytes((5, 7))


def test_cursor_defaults_to_the_first_field():
    client = _screen(WTD + _sba(3, 1) + _field(4))
    assert _pressed(client, "enter") == bytes((3, 2, 0xF1))


def test_hidden_text_stays_hidden_when_a_later_record_writes_into_it():
    client = _screen(WTD + _sba(3, 1) + b"\x27" + _text("OLD") + b"\x20")
    client._parse_stream(WTD + _sba(3, 2) + _text("NEW"))
    _client_error(lambda: client.read(3, 2, 3), ClientErrorReason.FIELD_UNAVAILABLE)
    assert "NEW" not in client._screen_text()


def test_value_typed_into_a_hidden_field_is_not_revealed_by_a_new_attribute():
    client = _screen(WTD + _sba(3, 1) + _field(6, 0x27))
    client.type_text(3, 2, "SECRET")
    client._parse_stream(WTD + _sba(3, 1) + b"\x20")
    assert client.read(3, 2, 6) == " " * 6


def test_a_field_ends_with_a_normal_attribute():
    client = _screen(WTD + _sba(3, 1) + _field(3, 0x27) + _sba(3, 6) + _text("SHOWN"))
    assert client.read(3, 5, 6) == " SHOWN"


def test_fields_without_an_address_between_them_follow_each_other():
    client = _screen(WTD + _sba(3, 1) + _field(3) + _field(4))
    client.type_text(3, 2, "ABC")
    client.type_text(3, 6, "DEFG")
    assert client.read(3, 1, 10) == " ABC DEFG "


def test_overlapping_field_is_refused():
    _client_error(
        lambda: _screen(WTD + _sba(3, 1) + _field(9) + _sba(3, 4) + _field(2)),
        ClientErrorReason.INVALID_DATA,
    )


def test_redefined_field_replaces_the_old_one_and_its_typed_value():
    client = _screen(WTD + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "OLD")
    client._parse_stream(WTD + _sba(3, 1) + _field(3))
    assert len(client._fields) == 1
    assert _pressed(client, "enter") == bytes((3, 2, 0xF1))


def test_only_the_documented_control_bits_lock_the_keyboard():
    client = _screen(WTD + _text("A"))
    client._parse_stream(b"\x04\x11\x00\x00" + _text("B"))
    assert not client._keyboard_locked
    client._parse_stream(b"\x04\x11\x20\x00" + _text("C"))
    assert client._keyboard_locked
    _client_error(lambda: client._parse_stream(b"\x04\x11\x01\x08"), ClientErrorReason.INVALID_DATA)


def test_control_character_after_a_read_command_unlocks_the_keyboard():
    client = _screen(b"\x04\x40\x04\x11\x00\x00" + _text("A"))
    assert client._keyboard_locked
    client._parse_stream(b"\x04\x52\x00\x08")
    assert not client._keyboard_locked


@pytest.mark.parametrize(
    ("cc1", "shown", "sent"),
    [
        (0x00, "ABC", _sba(3, 2) + _text("ABC")),
        (0x20, "ABC", _sba(3, 2) + _text("ABC")),
        (0x40, "ABC", b""),
        (0x60, "ABC", b""),
        (0x80, "   ", _sba(3, 2)),
        (0xA0, "   ", b""),
        (0xC0, "   ", b""),
        (0xE0, "   ", b""),
    ],
)
def test_host_resets_typed_fields_only_when_it_asks_to(cc1, shown, sent):
    client = _screen(WTD + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "ABC")
    assert _pressed(client, "enter")[3:] == _sba(3, 2) + _text("ABC")
    client._parse_stream(bytes((0x04, 0x11, cc1, 0x08)))
    # The keyboard was locked by the key, so 0x08 unlocks it in every case.
    assert client.read(3, 2, 3) == shown
    assert _pressed(client, "enter")[3:] == sent


@pytest.mark.parametrize("key", ["clear", "pa1", "pf3"])
def test_keys_that_carry_no_data_do_not_send_typed_fields(key):
    # Start of Header bytes 5-7: PF3 returns no field data.
    header = b"\x01\x07\x00\x00\x00\x18\x00\x00\x04"
    client = _screen(WTD + header + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "ABC")
    assert len(_pressed(client, key)) == 3


def test_other_function_keys_send_typed_fields():
    header = b"\x01\x07\x00\x00\x00\x18\x00\x00\x04"
    client = _screen(WTD + header + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "ABC")
    assert _pressed(client, "pf4")[2:] == b"\x34" + _sba(3, 2) + _text("ABC")


@pytest.mark.parametrize(
    ("data", "order"),
    [(WTD + b"\x03\x01\x05\x02\xff", "0x03"), (b"\x04\x42\x00\x08", "0x42")],
    ids=["erase to address", "read input fields"],
)
def test_orders_outside_the_subset_are_named(data, order):
    with pytest.raises(ClientError, match=order):
        _screen(data)


def test_unimplemented_wtd_order_fails_closed_and_names_the_order():
    client = Session("cp037", False)
    data = b"\x04\x11\x00\x08\x10\x00\x01X"
    _client_error(lambda: client._parse_stream(data), ClientErrorReason.UNSUPPORTED_ORDER)
    with pytest.raises(ClientError, match="0x10"):
        client._parse_stream(data)


def test_unsupported_field_format_fails_closed_and_names_the_format():
    client = Session("cp037", False)
    data = b"\x04\x11\x00\x08\x11\x01\x01\x1d\x40\x01\x20\x00\x01"
    with pytest.raises(ClientError, match="field format 0x4001"):
        client._parse_stream(data)


PROTECTED, NUMERIC_ONLY, MONOCASE = 0x6000, 0x4300, 0x4020


def test_protected_field_can_be_read_but_not_typed_into():
    client = _screen(
        WTD + _sba(3, 1) + _field(5, ffw=PROTECTED) + _sba(3, 2) + _text("10.50") + _sba(4, 1)
        + _field(3)
    )  # fmt: skip
    assert client.read(3, 2, 5) == "10.50"
    for col in (2, 6):
        _client_error(lambda c=col: client.type_text(3, c, "9"), ClientErrorReason.FIELD_PROTECTED)
    assert client.read(3, 2, 5) == "10.50"
    client.type_text(4, 2, "ABC")
    assert _pressed(client, "enter")[3:] == _sba(4, 2) + _text("ABC")


def test_protected_non_display_field_stays_hidden():
    client = _screen(
        WTD + _sba(3, 1) + _field(6, 0x27, ffw=PROTECTED) + _sba(3, 2) + _text("SECRET")
    )
    _client_error(lambda: client.read(3, 2, 6), ClientErrorReason.FIELD_UNAVAILABLE)
    assert "SECRET" not in client._screen_text()


def test_cursor_defaults_to_the_first_field_that_is_not_protected():
    client = _screen(WTD + _sba(3, 1) + _field(4, ffw=PROTECTED) + _sba(5, 1) + _field(4))
    assert _pressed(client, "enter") == bytes((5, 2, 0xF1))
    client = _screen(WTD + _sba(3, 1) + _field(4, ffw=PROTECTED))
    assert _pressed(client, "enter") == bytes((1, 1, 0xF1))


@pytest.mark.parametrize("cc1", [0x80, 0xA0, 0xC0, 0xE0])
def test_host_clearing_input_fields_keeps_protected_text(cc1):
    client = _screen(
        WTD + _sba(3, 1) + _field(4, ffw=PROTECTED) + _sba(3, 2) + _text("KEEP") + _sba(4, 1)
        + _field(3)
    )  # fmt: skip
    client.type_text(4, 2, "ABC")
    client._parse_stream(bytes((0x04, 0x11, cc1, 0x08)))
    assert client.read(3, 2, 4) == "KEEP"
    assert client.read(4, 2, 3) == "   "


def test_redefining_a_field_as_protected_drops_its_typed_value_and_back_again():
    client = _screen(WTD + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "OLD")
    client._parse_stream(WTD + _sba(3, 1) + _field(3, ffw=PROTECTED))
    _client_error(lambda: client.type_text(3, 2, "NEW"), ClientErrorReason.FIELD_PROTECTED)
    assert _pressed(client, "enter")[3:] == b""
    client._parse_stream(WTD + _sba(3, 1) + _field(3))
    client.type_text(3, 2, "NEW")
    assert _pressed(client, "enter")[3:] == _sba(3, 2) + _text("NEW")


@pytest.mark.parametrize("ffw", [0x6020, 0x6300, 0x6320, 0x6700, 0x7000, 0x6006, 0x6040])
def test_entry_rules_of_a_protected_field_do_not_matter(ffw):
    client = _screen(WTD + _sba(3, 1) + _field(4, ffw=ffw))
    _client_error(lambda: client.type_text(3, 2, "1"), ClientErrorReason.FIELD_PROTECTED)


@pytest.mark.parametrize("value", ["0123456789", "-1,234.50", "+7", "1 2"])
def test_numeric_only_field_sends_digits_and_its_symbols_as_typed(value):
    client = _screen(WTD + _sba(3, 1) + _field(10, ffw=NUMERIC_ONLY))
    client.type_text(3, 2, value)
    assert client.read(3, 2, 10) == value.ljust(10)
    assert _pressed(client, "enter")[3:] == _sba(3, 2) + _text(value)


@pytest.mark.parametrize("value", ["12A", "$5", "1/2", "1e3", "(5)", "\u00b2"])
def test_numeric_only_field_refuses_other_characters_and_keeps_its_value(value):
    client = _screen(WTD + _sba(3, 1) + _field(5, ffw=NUMERIC_ONLY))
    client.type_text(3, 2, "42")
    with pytest.raises(ClientError) as error:
        client.type_text(3, 2, value)
    assert error.value.reason is ClientErrorReason.NOT_NUMERIC
    assert value not in str(error.value)
    assert _pressed(client, "enter")[3:] == _sba(3, 2) + _text("42")


def test_monocase_field_sends_and_shows_uppercase_letters():
    client = _screen(WTD + _sba(3, 1) + _field(8, ffw=MONOCASE) + _sba(4, 1) + _field(8))
    client.type_text(3, 2, "abc\u00e91")
    client.type_text(4, 2, "abc")
    assert client.read(3, 2, 5) == "ABC\u00e91"
    sent = _sba(3, 2) + _text("ABC\u00e91") + _sba(4, 2) + _text("abc")
    assert _pressed(client, "enter")[3:] == sent


@pytest.mark.parametrize(
    "ffw",
    [
        0x4100,  # alphabetic only
        0x4200,  # numeric shift
        0x4700,  # signed numeric
        0x4800,  # modified data tag set by the host
        0x4306,  # numeric only, right adjust
        0x4308,  # numeric only, mandatory enter
        0x4340,  # numeric only, field exit required
        0x6800,  # protected, modified data tag set by the host
        0x6008,  # protected, mandatory enter
        0x6500,  # protected, reserved shift
        0x6010,  # protected, reserved bit
        0x6001,  # protected, reserved adjust
    ],
    ids=hex,
)
def test_other_field_formats_are_refused_and_named(ffw):
    with pytest.raises(ClientError, match=f"field format 0x{ffw:04X}"):
        _screen(WTD + _sba(3, 1) + _field(4, ffw=ffw))


def test_invalid_gds_length_is_rejected():
    with pytest.raises(ClientError) as error:
        _parse_gds(_gds_record(3, b"x")[:-1])
    assert error.value.reason is ClientErrorReason.INVALID_DATA


def test_ccsid_is_fixed_to_the_documented_initial_subset():
    with pytest.raises(ValueError, match="CCSID 37"):
        Session("cp500", False)


def test_complete_adapter_flow_runs_through_the_real_client_and_is_audited(tmp_path, monkeypatch):
    monkeypatch.setenv("TN5250_TEST_USER", "TESTUSER")
    monkeypatch.setenv("TN5250_TEST_PASSWORD", "SYNTHETIC")
    audit = tmp_path / "audit.jsonl"
    flow = {
        "name": "balance_lookup",
        "description": "Read the synthetic balance shown by the loopback host.",
        "read_only": True,
        "params": [],
        "steps": [
            {"wait": "PUB400.COM"},
            {"type": {"row": 5, "col": 25, "env": "TN5250_TEST_USER"}},
            {"type": {"row": 6, "col": 25, "env": "TN5250_TEST_PASSWORD"}},
            {"press": "enter"},
            {"wait": "BALANCE"},
        ],
        "outputs": [{"name": "balance", "row": 8, "col": 16, "length": 8}],
    }
    with ReplayHost(respond=True) as host:
        config = Legacy2McpConfig(
            server=ServerConfig(name="tn5250-test"),
            adapters=[
                AdapterConfig(
                    id="ibmi",
                    type="tn5250",
                    config={
                        "host": "127.0.0.1",
                        "port": host.port,
                        "tls": False,
                        "allow_insecure_credentials": True,
                        "timeout_seconds": 3,
                        "settle_ms": 50,
                        "flows": [flow],
                    },
                )
            ],
            security=SecurityConfig(audit=AuditConfig(enabled=True, path=str(audit))),
        )
        app = Legacy2McpApp(config)
        try:
            result = asyncio.run(app._dispatch("ibmi_balance_lookup", {}))
        except ValueError:
            assert host.response_sent, f"fake host response missing ({host.server_error})"
            raise
        assert host.done.wait(1)

    assert json.loads(result[0].text) == {"balance": "1,234.56"}
    logged = audit.read_text(encoding="utf-8")
    events = [json.loads(line) for line in logged.splitlines()]
    assert [event["event"] for event in events] == ["tool_call_start", "tool_call_success"]
    assert "TESTUSER" not in logged and "SYNTHETIC" not in logged

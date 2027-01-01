"""A deliberately small TN5250 client for a fixed 24x80 / CCSID 37 subset.

This is not a general 5250 emulator. It accepts a short list of GDS operations and
WTD orders, and rejects any order or field format it does not understand.
"""

from __future__ import annotations

import select
import socket
import ssl
import string
import time
from dataclasses import dataclass

from legacy2mcp.adapters.tn5250.client import ClientError, ClientErrorReason
from legacy2mcp.adapters.tn5250.settings import COLS, ROWS

MAX_RECORD_BYTES = 1024 * 1024
TERMINAL_TYPE = b"IBM-5251-11"
_IAC, _DONT, _DO, _WONT, _WILL, _SB, _SE, _EOR = 255, 254, 253, 252, 251, 250, 240, 239
_BINARY, _SGA, _TTYPE, _EOR_OPTION = 0, 3, 24, 25
_SUPPORTED_TELNET_OPTIONS = {_BINARY, _SGA, _TTYPE, _EOR_OPTION}
_GDS_TYPE = 0x12A0
_ESC = 0x04
_CLEAR_UNIT = 0x40
_CLEAR_FORMAT_TABLE = 0x50
_WTD = 0x11
_READ_MDT = 0x52
_SBA, _SF, _RA, _IC, _MC, _SOH = 0x11, 0x1D, 0x02, 0x13, 0x14, 0x01
# Field-format word bits.
_BYPASS, _MDT, _NUMERIC_ONLY, _MONOCASE = 0x2000, 0x0800, 0x0300, 0x0020
_SHIFT_MASK, _MANDATORY_ENTER, _ADJUST_MASK = 0x0700, 0x0008, 0x0007
_RESERVED_SHIFT, _RESERVED_BIT, _RESERVED_ADJUST = 0x0500, 0x0010, {1, 2, 3, 4}
_SUPPORTED_INPUT_FFW = {0x4000, 0x4000 | _MONOCASE}
_SUPPORTED_INPUT_FFW |= {word | _NUMERIC_ONLY for word in _SUPPORTED_INPUT_FFW}
_NUMERIC_ONLY_CHARACTERS = frozenset("0123456789+,.- ")
_TO_UPPERCASE = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_HIDDEN_ATTRIBUTES = {0x27, 0x2F, 0x37, 0x3F}
_NORMAL_ATTRIBUTE = 0x20
_AID_CODES = {
    "enter": 0xF1,
    "clear": 0xBD,
    "pa1": 0x6C,
    "pa2": 0x6E,
    "pa3": 0x6B,
}
_AID_CODES.update({f"pf{n}": 0x30 + n if n <= 12 else 0xB1 + n - 13 for n in range(1, 25)})
# These keys send the cursor and AID only, never field contents.
_KEYS_WITHOUT_DATA = {"clear", "pa1", "pa2", "pa3"}
_QUERY_REPLY = bytes.fromhex(
    "000088003AD97080060001030000000000000000000000000000000000000001"
    "F3F1F8F0F0F0F202000000615000010000001811000000000000000000"
)


@dataclass
class _Field:
    start: int
    length: int
    format_word: int
    # The typed value while the field's modified data tag (MDT) is on.
    modified: str | None = None

    @property
    def protected(self) -> bool:
        return bool(self.format_word & _BYPASS)


def _supported_format(word: int) -> bool:
    if not word & _BYPASS:
        return word in _SUPPORTED_INPUT_FFW
    # Nothing can be typed into a protected (bypass) field, so its entry rules have
    # no effect. A tag set by the host would send it, and is not supported.
    return (
        word & 0xC000 == 0x4000
        and not word & (_MDT | _RESERVED_BIT | _MANDATORY_ENTER)
        and word & _SHIFT_MASK != _RESERVED_SHIFT
        and word & _ADJUST_MASK not in _RESERVED_ADJUST
    )


def _gds_record(opcode: int, data: bytes = b"", flags: int = 0) -> bytes:
    length = 10 + len(data)
    if length > 0xFFFF:
        raise ClientError(ClientErrorReason.INVALID_DATA)
    return (
        length.to_bytes(2, "big")
        + _GDS_TYPE.to_bytes(2, "big")
        + b"\x00\x00\x04"
        + flags.to_bytes(2, "big")
        + bytes((opcode,))
        + data
    )


def _parse_gds(data: bytes) -> tuple[int, int, bytes]:
    if (
        len(data) < 10
        or len(data) > MAX_RECORD_BYTES
        or int.from_bytes(data[:2], "big") != len(data)
        or int.from_bytes(data[2:4], "big") != _GDS_TYPE
        or data[4:6] != b"\x00\x00"
        or data[6] != 4
    ):
        raise ClientError(ClientErrorReason.INVALID_DATA)
    return data[9], int.from_bytes(data[7:9], "big"), data[10:]


def _pos(row: int, col: int) -> int:
    if not 1 <= row <= ROWS or not 1 <= col <= COLS:
        raise ClientError(ClientErrorReason.INVALID_DATA)
    return (row - 1) * COLS + col - 1


def _row_col(address: int) -> tuple[int, int]:
    if not 0 <= address < ROWS * COLS:
        raise ClientError(ClientErrorReason.INVALID_DATA)
    return address // COLS + 1, address % COLS + 1


def _is_attribute(value: int) -> bool:
    return 0x20 <= value <= 0x3F


class Session:
    """One socket-backed terminal session. A Session is used by one flow thread."""

    def __init__(
        self,
        code_page: str,
        tls: bool,
        ca_file: str | None = None,
        *,
        timeout_seconds: float = 30.0,
    ):
        if code_page != "cp037":
            raise ValueError("the initial TN5250 subset supports IBM CCSID 37 (cp037) only")
        self._code_page = code_page
        self._tls = tls
        self._ca_file = ca_file
        self._timeout = timeout_seconds
        self._socket: socket.socket | ssl.SSLSocket | None = None
        self._recv_buffer = bytearray()
        self._screen = [" "] * (ROWS * COLS)
        # The attribute byte held by each position, 0 where there is none.
        self._attributes = bytearray(ROWS * COLS)
        self._fields: list[_Field] = []
        self._cursor = 0
        self._insert_cursor: int | None = None
        self._pf_without_data = 0
        self._keyboard_locked = True
        self._alive = False
        self._last_data_at = 0.0
        self._peer_do: set[int] = set()
        self._peer_will: set[int] = set()
        self._termtype_sent = False

    @property
    def alive(self) -> bool:
        return self._alive and self._socket is not None

    def start(self, host: str, port: int) -> None:
        try:
            sock = socket.create_connection((host, port), timeout=self._timeout)
            sock.settimeout(self._timeout)
            if self._tls:
                context = ssl.create_default_context(cafile=self._ca_file)
                context.minimum_version = ssl.TLSVersion.TLSv1_2  # no TLS 1.0 / 1.1
                sock = context.wrap_socket(sock, server_hostname=host)
                sock.settimeout(self._timeout)
            self._socket = sock
            self._alive = True
        except (OSError, ssl.SSLError, ValueError):
            self.shutdown()
            raise ClientError(ClientErrorReason.CONNECTION_FAILED) from None

    def shutdown(self) -> None:
        self._alive = False
        sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def wait_ready(self, text: str | None, deadline: float, settle: float) -> None:
        encoded = text.encode(self._code_page) if text is not None else None
        del encoded  # Validation is intentional; matching uses the decoded screen.
        while True:
            self._check_alive()
            shown = self._screen_text()
            has_text = text is None or any(
                text in shown[row : row + COLS] for row in range(0, len(shown), COLS)
            )
            now = time.monotonic()
            if not self._keyboard_locked and has_text and now - self._last_data_at >= settle:
                return
            if not self._keyboard_locked and has_text:
                remaining_quiet = settle - (now - self._last_data_at)
                if now + remaining_quiet >= deadline:
                    raise ClientError(ClientErrorReason.TIMED_OUT)
                time.sleep(max(0.0, remaining_quiet))
                if not self._has_input():
                    return
                try:
                    self._receive_and_apply(deadline)
                except ClientError as exc:
                    if exc.reason is ClientErrorReason.HOST_CLOSED:
                        return
                    raise
                continue
            if now >= deadline:
                raise ClientError(ClientErrorReason.TIMED_OUT)
            self._receive_and_apply(deadline)

    def type_text(self, row: int, col: int, value: str) -> None:
        self._check_alive()
        if self._keyboard_locked:
            raise ClientError(ClientErrorReason.KEYBOARD_LOCKED)
        try:
            encoded = value.encode(self._code_page)
        except UnicodeEncodeError:
            raise ClientError(ClientErrorReason.CHARACTER_UNAVAILABLE) from None
        if not value.isprintable():
            raise ClientError(ClientErrorReason.CHARACTER_UNAVAILABLE)
        address = _pos(row, col)
        field = next(
            (item for item in self._fields if item.start <= address < item.start + item.length),
            None,
        )
        if field is None:
            raise ClientError(ClientErrorReason.FIELD_UNAVAILABLE)
        if field.protected:
            raise ClientError(ClientErrorReason.FIELD_PROTECTED)
        if len(encoded) > field.length:
            raise ClientError(ClientErrorReason.VALUE_TOO_LONG)
        if field.format_word & _SHIFT_MASK == _NUMERIC_ONLY and not (
            _NUMERIC_ONLY_CHARACTERS.issuperset(value)
        ):
            raise ClientError(ClientErrorReason.NOT_NUMERIC)
        if field.format_word & _MONOCASE:
            value = value.translate(_TO_UPPERCASE)
        field.modified = value
        # A value typed into a non-display field is never kept on the screen, so
        # a later attribute change cannot reveal it.
        shown = " " * len(value) if self._hidden()[field.start] else value
        end = field.start + field.length
        self._screen[field.start : end] = shown.ljust(field.length)
        self._attributes[field.start : end] = bytes(field.length)
        self._cursor = min(field.start + len(value), end - 1)

    def press(self, key: str) -> None:
        self._check_alive()
        if self._keyboard_locked:
            raise ClientError(ClientErrorReason.KEYBOARD_LOCKED)
        aid = _AID_CODES.get(key)
        if aid is None:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        row, col = _row_col(self._cursor)
        data = bytearray((row, col, aid))
        if not self._sends_no_data(key):
            # Read MDT Fields: the unfilled rest of a field is nulls, which a
            # display strips. The tag stays on until the host resets it.
            for field in self._fields:
                if field.modified is not None:
                    data.extend((_SBA, *_row_col(field.start)))
                    data.extend(field.modified.encode(self._code_page))
        self._send_record(0, bytes(data))
        self._keyboard_locked = True

    def read(self, row: int, col: int, length: int) -> str:
        start = _pos(row, col)
        if (
            length < 1
            or start + length > ROWS * COLS
            or (start // COLS) != ((start + length - 1) // COLS)
        ):
            raise ClientError(ClientErrorReason.INVALID_DATA)
        if any(self._hidden()[start : start + length]):
            raise ClientError(ClientErrorReason.FIELD_UNAVAILABLE)
        return "".join(self._screen[start : start + length])

    def _check_alive(self) -> None:
        if not self.alive:
            raise ClientError(ClientErrorReason.HOST_CLOSED)

    def _hidden(self) -> list[bool]:
        """Which positions are non-display: an attribute applies up to the next one."""
        hidden = []
        current = _NORMAL_ATTRIBUTE
        for attribute in self._attributes:
            current = attribute or current
            hidden.append(current in _HIDDEN_ATTRIBUTES)
        return hidden

    def _screen_text(self) -> str:
        return "".join(
            " " if hidden else char
            for char, hidden in zip(self._screen, self._hidden(), strict=True)
        )

    def _sends_no_data(self, key: str) -> bool:
        if key in _KEYS_WITHOUT_DATA:
            return True
        return key.startswith("pf") and bool(self._pf_without_data >> (int(key[2:]) - 1) & 1)

    def _has_input(self) -> bool:
        if self._recv_buffer:
            return True
        if self._socket is None:
            return False
        if isinstance(self._socket, ssl.SSLSocket) and self._socket.pending():
            return True
        try:
            return bool(select.select([self._socket], [], [], 0)[0])
        except (OSError, ValueError):
            return False

    def _receive_byte(self, deadline: float) -> int:
        self._check_alive()
        if not self._recv_buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ClientError(ClientErrorReason.TIMED_OUT)
            try:
                assert self._socket is not None
                self._socket.settimeout(remaining)
                chunk = self._socket.recv(4096)
            except (TimeoutError, socket.timeout):
                raise ClientError(ClientErrorReason.TIMED_OUT) from None
            except (OSError, ssl.SSLError):
                self._alive = False
                raise ClientError(ClientErrorReason.CONNECTION_FAILED) from None
            if not chunk:
                self._alive = False
                raise ClientError(ClientErrorReason.HOST_CLOSED)
            self._recv_buffer.extend(chunk)
        value = self._recv_buffer[0]
        del self._recv_buffer[0]
        return value

    def _receive_record(self, deadline: float) -> bytes:
        data = bytearray()
        while True:
            value = self._receive_byte(deadline)
            if value != _IAC:
                data.append(value)
            else:
                command = self._receive_byte(deadline)
                if command == _IAC:
                    data.append(_IAC)
                elif command == _EOR:
                    return bytes(data)
                elif command in (_DO, _DONT, _WILL, _WONT):
                    option = self._receive_byte(deadline)
                    self._negotiate(command, option)
                elif command == _SB:
                    self._subnegotiate(deadline)
                else:
                    continue
            if len(data) > MAX_RECORD_BYTES:
                raise ClientError(ClientErrorReason.INVALID_DATA)

    def _send_telnet(self, data: bytes) -> None:
        self._check_alive()
        try:
            assert self._socket is not None
            self._socket.sendall(data)
        except (OSError, ssl.SSLError):
            self._alive = False
            raise ClientError(ClientErrorReason.CONNECTION_FAILED) from None

    def _negotiate(self, command: int, option: int) -> None:
        if command == _DO:
            if option in _SUPPORTED_TELNET_OPTIONS:
                self._peer_do.add(option)
            reply = _WILL if option in _SUPPORTED_TELNET_OPTIONS else _WONT
        elif command == _WILL:
            if option in _SUPPORTED_TELNET_OPTIONS:
                self._peer_will.add(option)
            reply = _DO if option in _SUPPORTED_TELNET_OPTIONS else _DONT
        elif command == _DONT:
            reply = _WONT
        else:
            reply = _DONT
        self._send_telnet(bytes((_IAC, reply, option)))

    def _subnegotiate(self, deadline: float) -> None:
        option = self._receive_byte(deadline)
        payload = bytearray()
        while True:
            value = self._receive_byte(deadline)
            if value == _IAC:
                command = self._receive_byte(deadline)
                if command == _SE:
                    break
                if command == _IAC:
                    payload.append(_IAC)
                else:
                    raise ClientError(ClientErrorReason.INVALID_DATA)
            else:
                payload.append(value)
            if len(payload) > 256:
                raise ClientError(ClientErrorReason.INVALID_DATA)
        if option == _TTYPE and payload[:1] == b"\x01":
            self._send_telnet(bytes((_IAC, _SB, _TTYPE, 0)) + TERMINAL_TYPE + bytes((_IAC, _SE)))
            self._termtype_sent = True

    def _send_record(self, opcode: int, data: bytes = b"", flags: int = 0) -> None:
        record = _gds_record(opcode, data, flags)
        escaped = record.replace(bytes((_IAC,)), bytes((_IAC, _IAC))) + bytes((_IAC, _EOR))
        self._send_telnet(escaped)

    def _receive_and_apply(self, deadline: float) -> None:
        frame = self._receive_record(deadline)
        opcode, flags, data = _parse_gds(frame)
        if flags:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        if (
            not {_BINARY, _EOR_OPTION}.issubset(self._peer_do)
            or not {_BINARY, _EOR_OPTION}.issubset(self._peer_will)
            or _TTYPE not in self._peer_do
            or not self._termtype_sent
        ):
            raise ClientError(ClientErrorReason.INVALID_DATA)
        self._last_data_at = time.monotonic()
        if opcode not in {0x01, 0x02, 0x03, 0x06, 0x08, 0x0A}:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        if opcode == 0x0A:
            self._send_record(0x0A)
            return
        if b"\x04\xf3\x00\x05\xd9\x70" in data:
            self._send_record(0, _QUERY_REPLY)
            return
        self._parse_stream(data)

    def _parse_stream(self, data: bytes) -> None:
        i = 0
        while i < len(data):
            if data[i] != _ESC:
                raise ClientError(ClientErrorReason.INVALID_DATA)
            if i + 1 >= len(data):
                raise ClientError(ClientErrorReason.INVALID_DATA)
            command = data[i + 1]
            i += 2
            if command == _CLEAR_UNIT:
                self._screen = [" "] * (ROWS * COLS)
                self._attributes = bytearray(ROWS * COLS)
                self._clear_format_table()
                self._cursor = 0
            elif command == _CLEAR_FORMAT_TABLE:
                self._clear_format_table()
            elif command in (_WTD, _READ_MDT):
                if i + 2 > len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                cc1, cc2 = data[i], data[i + 1]
                i += 2
                self._apply_cc1(cc1)
                if command == _WTD:
                    i = self._parse_wtd(data, i)
                self._apply_cc2(cc2)
            else:
                raise ClientError(ClientErrorReason.UNSUPPORTED_ORDER, order=command)

    def _clear_format_table(self) -> None:
        self._fields.clear()
        self._insert_cursor = None
        self._pf_without_data = 0
        self._keyboard_locked = True

    def _apply_cc1(self, cc1: int) -> None:
        """Lock the keyboard, null fields and reset MDTs, before the orders run."""
        if cc1 & 0x1F:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        action = cc1 >> 5
        if action:
            self._keyboard_locked = True
        for field in self._fields:
            if field.protected:
                continue  # never holds a typed value, and the host's text stays
            if action in (5, 7) or (action in (4, 6) and field.modified is not None):
                self._screen[field.start : field.start + field.length] = " " * field.length
                if field.modified is not None:
                    field.modified = ""
            if action in (2, 3, 5, 6, 7):
                field.modified = None

    def _apply_cc2(self, cc2: int) -> None:
        """Unlock the keyboard and place the cursor, after the orders ran."""
        if not cc2 & 0x08 or not self._keyboard_locked:
            return
        self._keyboard_locked = False
        if cc2 & 0x40:
            return
        if self._insert_cursor is not None:
            self._cursor = self._insert_cursor
        else:
            self._cursor = next((item.start for item in self._fields if not item.protected), 0)

    def _parse_wtd(self, data: bytes, i: int) -> int:
        address = 0
        # Where the last field's ending attribute is, until an SBA moves away:
        # a field that follows directly starts there.
        after_field: int | None = None
        while i < len(data) and data[i] != _ESC:
            order = data[i]
            if order == _SOH:
                i += 1
                if i >= len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                length = data[i]
                i += 1
                if not 1 <= length <= 254 or i + length > len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                header = data[i : i + length]
                self._clear_format_table()
                # Bytes 5-7 name the PF keys that send no field data, PF24 first.
                self._pf_without_data = int.from_bytes(header[4:7].ljust(3, b"\0"), "big")
                i += length
            elif order == _SBA:
                if i + 2 >= len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                row, col = data[i + 1], data[i + 2]
                if row == 1 and col == 0:
                    address = -1
                else:
                    address = _pos(row, col)
                after_field = None
                i += 3
            elif order == _SF:
                if after_field is not None:
                    address = after_field
                i, address, after_field = self._parse_field(data, i, address)
            elif order == _RA:
                if i + 3 >= len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                # The address names the last position to fill, not the one after it.
                last = _pos(data[i + 1], data[i + 2])
                if last < address:
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                while address <= last:
                    self._write(address, data[i + 3])
                    address += 1
                i += 4
            elif order in (_IC, _MC):
                if i + 2 >= len(data):
                    raise ClientError(ClientErrorReason.INVALID_DATA)
                target = _pos(data[i + 1], data[i + 2])
                if order == _IC:
                    self._insert_cursor = target
                else:
                    self._cursor = target
                i += 3
            else:
                self._write(address, order)
                address += 1
                i += 1
        return i

    def _parse_field(self, data: bytes, i: int, address: int) -> tuple[int, int, int]:
        """Define a field; return the next index, its start and its ending attribute."""
        if address < 0 or i + 5 >= len(data):
            raise ClientError(ClientErrorReason.INVALID_DATA)
        format_word = int.from_bytes(data[i + 1 : i + 3], "big")
        if not _supported_format(format_word):
            raise ClientError(
                ClientErrorReason.UNSUPPORTED_FIELD_FORMAT,
                code=format_word,
            )
        i += 3
        # A field-control word has its top bits set to 10; an attribute never does.
        # Only 0x8000 and 0x80FF are supported.
        if data[i] & 0xC0 == 0x80:
            control_word = int.from_bytes(data[i : i + 2], "big")
            if control_word not in {0x8000, 0x80FF}:
                raise ClientError(
                    ClientErrorReason.UNSUPPORTED_FIELD_CONTROL_WORD,
                    code=control_word,
                )
            i += 2
        if i + 2 >= len(data):
            raise ClientError(ClientErrorReason.INVALID_DATA)
        attribute = data[i]
        length = int.from_bytes(data[i + 1 : i + 3], "big")
        if not _is_attribute(attribute):
            raise ClientError(ClientErrorReason.INVALID_DATA)
        start = address + 1
        self._keyboard_locked = True
        for field in self._fields:
            if field.start == start:
                # Redefining a field replaces its format word (and so its MDT) and
                # attribute. It keeps its length and its ending attribute.
                field.format_word = format_word
                field.modified = None
                self._write(address, attribute)
                return i + 3, start, start + field.length
        if not 1 <= length <= 255 or start + length > ROWS * COLS:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        # The host must define fields in screen order, without overlaps.
        if self._fields and start < self._fields[-1].start + self._fields[-1].length:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        self._write(address, attribute)
        end = start + length
        if end < ROWS * COLS:
            self._write(end, _NORMAL_ATTRIBUTE)
        self._fields.append(_Field(start, length, format_word))
        return i + 3, start, end

    def _decode_byte(self, value: int) -> str:
        if value == 0:
            return " "
        try:
            char = bytes((value,)).decode(self._code_page)
        except UnicodeDecodeError:
            raise ClientError(ClientErrorReason.INVALID_DATA) from None
        if not char.isprintable():
            raise ClientError(ClientErrorReason.UNSUPPORTED_ORDER, order=value)
        return char

    def _write(self, address: int, value: int) -> None:
        """Store one byte. An attribute takes up a position and shows as a blank."""
        if not 0 <= address < ROWS * COLS:
            raise ClientError(ClientErrorReason.INVALID_DATA)
        if _is_attribute(value):
            self._screen[address] = " "
            self._attributes[address] = value
        else:
            self._screen[address] = self._decode_byte(value)
            self._attributes[address] = 0

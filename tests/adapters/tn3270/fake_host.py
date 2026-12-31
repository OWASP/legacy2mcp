"""A small in-process TN3270 host: a logon screen, an account inquiry, a result and a
READY prompt, cp037 at 24x80. Modes make it misbehave; it records what it receives."""

from __future__ import annotations

import json
import random
import socket
import ssl
import threading
import time
from pathlib import Path

IAC, EOR = b"\xff", b"\xff\xef"
REPLAY = Path(__file__).parent / "fixtures" / "tk4_menu.json"
ENTER, PF3 = 0x7D, 0xF3
# The 64 bytes that stand for 0..63 in a 12-bit buffer address.
_CODES = bytes.fromhex(
    "40c1c2c3c4c5c6c7c8c94a4b4c4d4e4f50d1d2d3d4d5d6d7d8d95a5b5c5d5e5f"
    "6061e2e3e4e5e6e7e8e96a6b6c6d6e6ff0f1f2f3f4f5f6f7f8f97a7b7c7d7e7f"
)
PROTECTED, UNPROTECTED, HIDDEN, NUMERIC = 0x60, 0x40, 0x4C, 0x50


def position(row: int, col: int) -> int:
    return (row - 1) * 80 + col - 1


def _sba(row: int, col: int) -> bytes:
    at = position(row, col)
    return b"\x11" + bytes([_CODES[at >> 6], _CODES[at & 63]])


def _address(data: bytes) -> int:
    return ((data[0] & 63) << 6 | (data[1] & 63)) if data[0] & 0xC0 else (data[0] << 8 | data[1])


def text(row: int, col: int, value: str) -> bytes:
    return _sba(row, col) + value.encode("cp037")


def field(row: int, col: int, attribute: int, length: int, value: str = "", cursor: bool = False) -> bytes:
    """Attribute byte just before (row, col), closed by a protected attribute."""
    return (
        _sba(row, col - 1) + b"\x1d" + bytes([attribute]) + (b"\x13" if cursor else b"")
        + value.encode("cp037") + _sba(row, col + length) + b"\x1d" + bytes([PROTECTED])
    )


def screen(*parts: bytes) -> bytes:
    """Erase/Write; the control character unlocks the keyboard."""
    return b"\xf5\xc3" + b"".join(parts) + EOR


def write(*parts: bytes) -> bytes:
    """Add to the screen without erasing it."""
    return b"\xf1\xc3" + b"".join(parts) + EOR


LOGON = screen(
    text(1, 30, "FAKEBANK LOGON"),
    text(5, 10, "USERID  ===>"), field(5, 24, UNPROTECTED, 8, cursor=True),
    text(7, 10, "PASSWORD ===>"), field(7, 25, HIDDEN, 8),
)  # fmt: skip
# The account field arrives filled, so typing must replace all of it.
INQUIRY = screen(
    text(1, 28, "ACCOUNT INQUIRY"),
    text(4, 5, "ACCOUNT ===>"), field(4, 19, NUMERIC, 8, "99999999", cursor=True),
)  # fmt: skip
READY = screen(text(1, 2, "READY"), field(2, 2, UNPROTECTED, 70, cursor=True))
_HEADING = (
    text(1, 28, "ACCOUNT INQUIRY"),
    text(6, 5, "NAME    :"), text(7, 5, "BALANCE :"),
    field(9, 15, HIDDEN, 9, "TOPSECRET"),
)  # fmt: skip
_VALUES = (text(6, 15, "JANE EXAMPLE"), text(7, 15, "1,234.56"))


class _Connection:
    def __init__(self, host: FakeHost, sock: socket.socket):
        self.host, self.sock, self.buffer = host, sock, b""

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read_until(self, end: bytes) -> bytes:
        while end not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError
            self.host.received += chunk
            self.buffer += chunk
        out, self.buffer = self.buffer.split(end, 1)
        return out

    def drain(self) -> None:
        while True:
            self.read_until(EOR)

    def negotiate(self) -> None:
        self.send(b"\xff\xfd\x18")
        self.read_until(b"\xff\xfb\x18")
        self.send(b"\xff\xfa\x18\x01\xff\xf0")
        self.read_until(b"\xff\xf0")
        self.send(b"\xff\xfd\x19\xff\xfb\x19\xff\xfd\x00\xff\xfb\x00")

    def record(self) -> tuple[int, dict[int, str]]:
        """The next 3270 record as (attention key, {address: text})."""
        data = self.read_until(EOR)
        while data[:1] == IAC and data[1:2] != IAC:  # leftover telnet replies
            data = data[3:]
        data = data.replace(IAC + IAC, IAC)
        body, fields, i = data[3:], {}, 0
        while i < len(body):  # (set buffer address, two bytes, data)*
            end = body.find(b"\x11", i + 3)
            end = len(body) if end < 0 else end
            fields[_address(body[i + 1 : i + 3])] = body[i + 3 : end].decode("cp037")
            i = end
        self.host.records.append((data[0], fields))
        return data[0], fields


class FakeHost:
    def __init__(self, mode: str = "normal", tls: ssl.SSLContext | None = None):
        self.mode, self.tls = mode, tls
        self.records: list[tuple[int, dict[int, str]]] = []
        self.received = bytearray()  # every byte from the client, inside TLS
        self.active = self.most_active = 0
        self._closed = threading.Event()
        self._server = socket.create_server(("127.0.0.1", 0))
        self._server.settimeout(0.05)
        self.port = self._server.getsockname()[1]
        self._thread = threading.Thread(target=self._accept, daemon=True)

    def __enter__(self) -> FakeHost:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._closed.set()
        self._thread.join()
        self._server.close()

    def _accept(self) -> None:
        while not self._closed.is_set():
            try:
                sock, _ = self._server.accept()
            except TimeoutError:
                continue
            sock.settimeout(10)
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            if self.tls:
                sock = self.tls.wrap_socket(sock, server_side=True)
            self._talk(_Connection(self, sock))
        except (EOFError, OSError):
            pass
        finally:
            self.active -= 1
            sock.close()

    def _talk(self, c: _Connection) -> None:
        mode = self.mode
        if mode == "silent":
            c.drain()
        if mode == "starttls":
            c.send(b"\xff\xfd\x2e")
            c.read_until(b"\xff\xfa\x2e\x01\xff\xf0")
            c.send(b"\xff\xfa\x2e\x01\xff\xf0")
            c.drain()
        if mode == "noise":  # random bytes, no telnet at all
            c.send(random.Random(1).randbytes(5000))
            c.drain()
        c.negotiate()
        if mode == "garbage":  # an unknown 3270 command
            c.send(b"\x99" + random.Random(1).randbytes(200).replace(IAC, b"\x00") + EOR)
            c.drain()
        if mode == "flood":
            c.send(write(b"\x40" * (1100 * 1024)))
            c.drain()
        if mode == "replay":
            for record in json.loads(REPLAY.read_text(encoding="utf-8"))["records"]:
                c.send(bytes.fromhex(record))
                time.sleep(0.02)
            c.drain()
        if mode == "unformatted":
            c.send(screen(text(1, 2, "PLAIN SCREEN")))
            c.drain()
        if mode == "drip":
            c.send(LOGON)
            for _ in range(200):
                time.sleep(0.02)
                c.send(write())
        if mode == "slow":
            self._closed.wait(3)
        c.send(LOGON)
        signed_on = False
        while True:
            key, fields = c.record()
            if not signed_on:
                signed_on = key == ENTER and bool(fields.get(position(5, 24)))
                if mode == "hangup":
                    return
                c.send(INQUIRY if signed_on else LOGON)
            elif key == PF3:
                c.send(READY)
            elif fields.get(position(2, 2)) == "LOGOFF":
                signed_on = False
                c.send(LOGON)
            else:
                self._answer(c, fields.get(position(4, 19), ""))

    def _answer(self, c: _Connection, account: str) -> None:
        shown = field(4, 19, NUMERIC, 8, account, cursor=True)
        if self.mode == "split":  # the labels first, the values a moment later
            c.send(screen(shown, *_HEADING))
            time.sleep(0.1)
            c.send(write(*_VALUES))
            return
        if self.mode == "busy":
            time.sleep(0.2)
        c.send(screen(shown, *_HEADING, *_VALUES))

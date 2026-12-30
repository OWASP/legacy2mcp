"""An in-process fake ONC RPC endpoint (RFC 5531 over TCP) on a local socket.

It reads one record-marked call per connection, hands it to a responder, and
writes back whatever bytes the responder returns, as they are, so tests can
send fragmented or malformed replies. Returning None closes the connection
without a reply. The same class plays the portmapper. With ``drip`` it sends the
reply one byte at a time, that many seconds apart.
"""

from __future__ import annotations

import socketserver
import struct
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

LAST = 0x80000000


@dataclass
class Call:
    xid: int
    program: int
    version: int
    procedure: int
    arguments: bytes
    record: bytes  # the whole call, without its record mark


def record(payload: bytes, *sizes: int) -> bytes:
    """``payload`` as one record, split after each of ``sizes`` bytes."""
    out = b""
    for size in sizes:
        out += struct.pack(">I", size) + payload[:size]
        payload = payload[size:]
    return out + struct.pack(">I", LAST | len(payload)) + payload


def accepted(xid: int, result: bytes = b"", *, stat: int = 0, verifier: bytes = b"") -> bytes:
    """An accepted reply (``stat`` 0 is SUCCESS), without a record mark."""
    padded = verifier + bytes(-len(verifier) % 4)
    return struct.pack(">5I", xid, 1, 0, 0, len(verifier)) + padded + struct.pack(">I", stat) + result


def with_xid(wire: bytes, xid: int) -> bytes:
    """A captured reply, re-addressed to the call ``xid``."""
    out = bytearray(wire)
    position, first = 0, True
    while position < len(out):
        (header,) = struct.unpack_from(">I", out, position)
        if first:
            struct.pack_into(">I", out, position + 4, xid)
        first = bool(header & LAST)
        position += 4 + (header & ~LAST)
    return bytes(out)


Responder = Callable[[Call], "bytes | None"]


class FakeRpcServer:
    def __init__(self, responder: Responder, *, drip: float | None = None):
        self.calls: list[Call] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                header = self.rfile.read(4)
                if len(header) < 4:
                    return
                data = self.rfile.read(struct.unpack(">I", header)[0] & ~LAST)
                xid, _, _, program, version, procedure = struct.unpack(">6I", data[:24])
                call = Call(xid, program, version, procedure, data[40:], data)
                outer.calls.append(call)
                reply = responder(call)
                if reply is None:
                    return
                if drip is None:
                    self.wfile.write(reply)
                else:
                    for byte in reply:
                        self.wfile.write(bytes([byte]))
                        time.sleep(drip)

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def handle_error(self, request: object, client_address: object) -> None:
                """Stay quiet: a client that gives up on a reply ends up here."""

        self._server = Server(("127.0.0.1", 0), Handler)
        self.host, self.port = self._server.server_address
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    def __enter__(self) -> FakeRpcServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

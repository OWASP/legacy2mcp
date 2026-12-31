"""One TN3270 session on top of tnz: the only file that imports it or touches its internals.

tnz reports no problem when typing can't work and returns hidden fields with the
screen, so typing and reading are checked here. It also carries IND$FILE file
transfer, which only the host can start, and only when a `zti` is passed in:
never pass one, and never call get_file, put_file, upload or download.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
import time

from tnz import tnz

from legacy2mcp.adapters.tn3270.settings import COLS, ROWS

# The most one session may receive from the host.
MAX_BYTES = 1024 * 1024

# tnz configures logging at its first message: it writes a tnz.log file in the working
# directory and re-enables a disabled logger. Handing it the logger up front stops both.
tnz.Tnz._Tnz__logger = logging.getLogger("tnz")


class HostError(Exception):
    """What went wrong, worded without screen data, typed values or tnz's text."""


class Session(tnz.Tnz):
    """Used and closed by one thread, on an event loop of its own."""

    def __init__(self, code_page: str, tls: bool, ca_file: str | None = None):
        self._tls, self._ca_file, self._context_used = tls, ca_file, False
        self._starting = False
        self._problem: str | None = None
        self._received = 0
        self._last_data = 0.0
        self._loop = asyncio.new_event_loop()
        # asyncio's own reports can quote the bytes a failed callback was given.
        self._loop.set_exception_handler(lambda loop, context: None)
        self._loop.set_debug(False)
        asyncio.set_event_loop(self._loop)
        super().__init__()
        # Screen data ends up in tnz's log messages.
        logging.getLogger("tnz").disabled = True
        self.encoding = code_page
        self._code_page = code_page
        # Otherwise the size comes from the environment or this process's terminal.
        self.amaxrow, self.amaxcol = ROWS, COLS
        self.terminal_type = "IBM-3278-2-E"

    def start(self, host: str, port: int) -> None:
        """Begin connecting; the first wait_ready completes it."""
        self._starting = True
        try:
            # secure=False makes tnz look up the host's name, outside any deadline and
            # only for STARTTLS. So always "secure": the context below decides.
            self.connect(host, port, secure=True)
        except (OSError, ValueError):  # with tls, building the context is what fails here
            problem = "could not load the CA file" if self._tls else "the connection failed"
            raise HostError(problem) from None
        finally:
            self._starting = False
        if not self._context_used:
            raise HostError("this tnz version doesn't use the adapter's TLS settings")

    def shutdown(self) -> None:
        """Close the connection and the loop, also after a failed or unfinished connect."""
        try:
            with contextlib.suppress(asyncio.CancelledError):
                super().shutdown()
            self._loop.run_until_complete(asyncio.sleep(0))  # lets the abort close the socket
        finally:
            self._loop.close()
            asyncio.set_event_loop(None)

    # --- tnz internals ----------------------------------------------------

    def _Tnz__create_context(self, verifycert=None) -> ssl.SSLContext | None:
        """tnz's own context doesn't check the host name and has no CA file option."""
        if not self._tls and self._starting:
            self._context_used = True
            return None  # a plain connection
        if not self._tls:  # asked again: the host wants STARTTLS
            self._problem = "the host asked for STARTTLS, which isn't supported; use its TLS port with tls: true"
            raise HostError(self._problem)
        self._context_used = True
        return ssl.create_default_context(cafile=self._ca_file)

    def _data_received(self, buff):
        if self._problem:
            return 0
        self._last_data = time.monotonic()
        self._received += len(buff)
        if self._received > MAX_BYTES:
            return self._abort("the host sent more than 1 MiB")
        try:
            used = super()._data_received(buff)
        except Exception:
            return self._abort("the host sent data that isn't valid TN3270")
        # tnz catches its own errors and only marks the session lost.
        if isinstance(self.seslost, tuple):
            return self._abort("the host sent data that isn't valid TN3270")
        return used

    def _abort(self, problem: str) -> int:
        self._problem = self._problem or problem
        self.seslost = True
        self.close()
        self._event.set()  # ends a wait at once
        return 0

    # --- screen -----------------------------------------------------------

    @property
    def alive(self) -> bool:
        return not self.seslost and not self._problem

    def _lost(self) -> str:
        if self._problem:
            return self._problem
        cause = self.seslost[1] if isinstance(self.seslost, tuple) else None
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "the host's TLS certificate was not accepted"
        if isinstance(cause, ssl.SSLError):
            return "the TLS connection failed"
        if isinstance(cause, (OSError, UnicodeError)):
            return "the connection failed"
        return "the host closed the connection"

    def _shows(self, text: str) -> bool:
        screen = self.scrstr(0, 0, rstrip=False)
        return any(text in screen[i : i + COLS] for i in range(0, len(screen), COLS))

    def wait_ready(self, text: str | None, deadline: float, settle: float) -> None:
        """Until `text` is on the screen, the keyboard is unlocked and the host has been
        quiet for `settle` seconds: one screen can arrive in several records."""
        while True:
            if not self.alive:  # first: wait() returns at once for ever after
                raise HostError(self._lost())
            now = time.monotonic()
            if now >= deadline:  # checked every pass, so a steady trickle can't outlast it
                raise HostError("timed out")
            ready = not (self.pwait or self.system_lock_wait) and (text is None or self._shows(text))
            quiet_in = self._last_data + settle - now
            if ready and quiet_in <= 0:
                return
            self.wait(min(deadline - now, quiet_in if ready else 0.25))

    def _check_keyboard(self) -> None:
        if not self.alive:
            raise HostError(self._lost())
        if self.pwait or self.system_lock_wait:
            raise HostError("the keyboard is locked")

    def type_text(self, row: int, col: int, value: str) -> None:
        self._check_keyboard()
        try:
            value.encode(self._code_page)
        except UnicodeEncodeError:
            raise HostError("the value has a character the code page lacks") from None
        if not value.isprintable():
            raise HostError("the value has a character that isn't printable")
        address = (row - 1) * COLS + col - 1
        field_address, attribute = self.field(address)  # -1: a screen without fields
        if field_address == address:
            raise HostError("the position is a field attribute")
        if field_address < 0:
            room = COLS - col + 1
        else:
            if self.is_protected_attr(attribute):
                raise HostError("the field is protected")
            room = (self.next_field(address)[0] - address) % self.buffer_size
        if len(value) > room:
            raise HostError("the value doesn't fit in the field")
        self.curadd = address
        if field_address >= 0:
            self.key_eraseeof()  # or the end of a value the host filled in would stay
        self.key_data(value)

    def press(self, key: str) -> None:
        self._check_keyboard()
        getattr(self, key)()

    def read(self, row: int, col: int, length: int) -> str:
        start = (row - 1) * COLS + col - 1
        for address in range(start, start + length):
            field_address, attribute = self.field(address)
            if field_address >= 0 and not self.is_displayable_attr(attribute):
                raise HostError("the region overlaps a hidden field")
        return self.scrstr(start, (start + length) % self.buffer_size, rstrip=False)

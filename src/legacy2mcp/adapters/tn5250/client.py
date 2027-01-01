"""The small screen client contract used by TN5250 flows."""

from __future__ import annotations

from enum import Enum
from typing import Protocol


class ClientErrorReason(str, Enum):
    """Fixed categories that are safe to show without screen or input data."""

    CONNECTION_FAILED = "the connection failed"
    HOST_CLOSED = "the host closed the connection"
    INVALID_DATA = "the host sent data the client cannot read"
    UNSUPPORTED_ORDER = "the host sent an unsupported 5250 order"
    UNSUPPORTED_FIELD_FORMAT = "the host sent an unsupported 5250 field format"
    UNSUPPORTED_FIELD_CONTROL_WORD = "the host sent an unsupported 5250 field-control word"
    KEYBOARD_LOCKED = "the host keyboard is locked"
    FIELD_UNAVAILABLE = "the requested input field is unavailable"
    FIELD_PROTECTED = "the input field is protected"
    NOT_NUMERIC = "the value contains a character a numeric-only field does not accept"
    VALUE_TOO_LONG = "the value does not fit in the input field"
    CHARACTER_UNAVAILABLE = "the value contains a character the code page cannot encode"
    TIMED_OUT = "timed out"
    SESSION_FAILED = "the 5250 session failed"


class ClientError(Exception):
    """A safe, screen-free error from the TN5250 session."""

    def __init__(
        self,
        reason: ClientErrorReason,
        *,
        order: int | None = None,
        code: int | None = None,
    ):
        self.reason = reason
        self.order = order
        self.code = code
        self.safe_message = (
            f"{reason.value} 0x{order:02X}"
            if order is not None
            else f"{reason.value} 0x{code:04X}"
            if code is not None
            else reason.value
        )
        super().__init__(self.safe_message)


class ScreenClient(Protocol):
    """Operations a scripted flow needs from a 5250 screen session."""

    @property
    def alive(self) -> bool: ...

    def start(self, host: str, port: int) -> None: ...

    def wait_ready(self, text: str | None, deadline: float, settle: float) -> None: ...

    def type_text(self, row: int, col: int, value: str) -> None: ...

    def press(self, key: str) -> None: ...

    def read(self, row: int, col: int, length: int) -> str: ...

    def shutdown(self) -> None: ...

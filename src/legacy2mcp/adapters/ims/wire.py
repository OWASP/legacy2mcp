"""Pure wire codec for IBM IMS Connect TCP/IP client messages (HWSSMPL0 / HWSSMPL1).

Implements IBM's documented ``HWSIMSCB`` request layout (``LLLL`` + 80-byte
``IRM`` + ``LLZZ`` application segments + ``00040000`` end-of-message) and
``RSM`` (``*REQSTS*``) / ``CSM`` (``*CSMOKY*``) / ``LLZZ`` reply parsing with
strict length checks, configurable code page (default ``cp037``), and no
socket I/O. Never quotes payload data or credentials in error messages.
"""

from __future__ import annotations

import codecs
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

# Fixed constants from IBM IMS Communications and Connections:
# - "Format of client input messages for HWSSMPL0 and HWSSMPL1"
# - "Fixed-format section of the IRM" / "User-defined section of the IRM"
IRM_BASE_LENGTH = 80  # X'50': 28-byte fixed prefix + 52-byte HWSSMPL0/1 user block
_MAX_LL_BYTES = 32767
EOM_MARKER = b"\x00\x04\x00\x00"  # 4-byte End-of-Message indicator

# Fixed-section IRM flags (HWSIMSCB)
IRM_ARCH_BASE = 0x00
IRM_SOCT_TRANSACTION = 0x00
IRM_SOCT_PERSISTENT = 0x10
IRM_SOCT_NON_PERSISTENT = 0x40
IRM_ES_EBCDIC = 0x00

# User-defined section flags (HWSSMPL0 / HWSSMPL1)
IRM_F2_CM0 = 0x40  # Commit Mode 0 (commit-then-send)
IRM_F2_CM1 = 0x20  # Commit Mode 1 (send-then-commit)
IRM_F3_NONE = 0x00  # Sync level NONE
IRM_F4_DEFAULT = 0x40  # EBCDIC blank: standard send-receive interaction

# Reply control blocks
RSM_LENGTH = 20
RSM_EYECATCHER = "*REQSTS*"
CSM_LENGTH = 12
CSM_EYECATCHER = "*CSMOKY*"

# IBM IMS Connect Request Status Message (RSM) return-code categories
_RSM_RETURN_DOMAINS = {
    0x04: "user message exit error",
    0x08: "IMS Connect error",
    0x0C: "IMS OTMA error",
    0x10: "IMS OTMA error with sense code",
    0x18: "Structured Call Interface (SCI) error",
    0x1C: "Operations Manager (OM) error",
    0x20: "IRM_TIMER expired",
    0x24: "IRM_TIMER expired",
    0x28: "IRM_TIMER expired",
}


class ImsWireError(ValueError):
    """Invalid IMS Connect message, field value, or server reply frame."""


class ImsRequestStatusError(ImsWireError):
    """Server returned an IMS Connect Request Status Message (*REQSTS*)."""

    def __init__(
        self,
        return_code: int,
        reason_code: int,
        *,
        flags: int = 0,
        otma_or_racf_reason: int = 0,
    ):
        domain = _RSM_RETURN_DOMAINS.get(return_code, "request error")
        super().__init__(
            f"IMS Connect rejected the request with RSM ({domain}: "
            f"retcode=0x{return_code:08x}, rsncode=0x{reason_code:08x})"
        )
        self.return_code = return_code
        self.reason_code = reason_code
        self.flags = flags
        self.otma_or_racf_reason = otma_or_racf_reason


@dataclass(frozen=True)
class ImsField:
    """Fixed-width field inside an IMS transaction input or output segment."""

    name: str
    length: int
    kind: Literal["string", "integer"] = "string"


@dataclass(frozen=True)
class IrmHeader:
    """Header fields written into the 80-byte HWSIMSCB IRM block."""

    transaction_code: str
    datastore: str
    client_id: str
    exit_id: str = "*SAMPL1*"
    lterm: str = ""
    racf_userid: str = ""
    racf_group: str = ""
    racf_password: str = ""
    commit_mode: Literal["CM0", "CM1"] = "CM1"
    socket_type: int = IRM_SOCT_NON_PERSISTENT
    timer: int = 0x00


@dataclass(frozen=True)
class ImsReply:
    """Decoded application segments and optional CSM flags from one reply."""

    segments: tuple[str, ...]
    raw_segments: tuple[bytes, ...] = ()
    csm_flags: int | None = None
    csm_protocol_level: int | None = None


def validate_codepage(codepage: str) -> str:
    """Verify ``codepage`` exists and can encode ASCII spaces and digits."""
    try:
        codecs.lookup(codepage)
        space = " ".encode(codepage)
        "0".encode(codepage)
    except (LookupError, UnicodeError) as exc:
        raise ImsWireError(f"Unsupported IMS code page '{codepage}'.") from exc
    if not space:
        raise ImsWireError(f"Code page '{codepage}' cannot encode space padding.")
    return codepage


def _space_bytes(codepage: str, length: int) -> bytes:
    pad = " ".encode(codepage)
    if len(pad) != 1:
        raise ImsWireError(
            f"Fixed-width IMS fields require a single-byte space encoding (got {codepage})."
        )
    return pad * length


def encode_fixed_text(value: str, length: int, codepage: str, *, label: str) -> bytes:
    """Encode ``value`` into ``length`` bytes in ``codepage``, rejecting overflow."""
    if "\x00" in value:
        raise ImsWireError(f"{label} must not contain NUL characters.")
    try:
        encoded = value.encode(codepage, errors="strict")
    except (LookupError, UnicodeError) as exc:
        raise ImsWireError(f"{label} cannot be encoded in {codepage}.") from exc
    if len(encoded) > length:
        raise ImsWireError(
            f"{label} is {len(encoded)} bytes in {codepage}, which exceeds the {length}-byte field limit."
        )
    return encoded + _space_bytes(codepage, length - len(encoded))


def _encode_integer(value: Any, length: int, codepage: str, *, label: str) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ImsWireError(f"{label} must be an integer.")
    text = f"{value:0{length}d}" if value >= 0 else f"-{abs(value):0{length - 1}d}"
    if len(text) > length:
        raise ImsWireError(f"{label} does not fit in a {length}-byte integer field.")
    try:
        encoded = text.encode(codepage, errors="strict")
    except (LookupError, UnicodeError) as exc:
        raise ImsWireError(f"{label} cannot be encoded in {codepage}.") from exc
    if len(encoded) != length:
        raise ImsWireError(f"{label} does not fit in {length} bytes in {codepage}.")
    return encoded


def encode_fields(
    fields: Sequence[ImsField],
    arguments: dict[str, Any],
    codepage: str,
) -> bytes:
    """Pack validated tool arguments into fixed-width bytes without truncation."""
    chunks: list[bytes] = []
    for field in fields:
        raw = arguments.get(field.name)
        label = f"argument '{field.name}'"
        if raw is None:
            chunks.append(_space_bytes(codepage, field.length))
        elif field.kind == "integer":
            chunks.append(_encode_integer(raw, field.length, codepage, label=label))
        else:
            if not isinstance(raw, str):
                raise ImsWireError(f"{label} must be a string.")
            chunks.append(encode_fixed_text(raw, field.length, codepage, label=label))
    return b"".join(chunks)


def decode_fields(
    fields: Sequence[ImsField],
    segment_bytes: bytes,
    codepage: str = "cp037",
) -> dict[str, Any]:
    """Slice fixed-width ``fields`` by byte offset out of decoded reply payload."""
    expected = sum(field.length for field in fields)
    if len(segment_bytes) < expected:
        raise ImsWireError(
            f"IMS Connect response payload is {len(segment_bytes)} bytes, "
            f"shorter than the {expected}-byte configured layout."
        )
    parsed: dict[str, Any] = {}
    offset = 0
    for field in fields:
        raw_chunk = segment_bytes[offset : offset + field.length]
        offset += field.length
        try:
            chunk = raw_chunk.decode(codepage, errors="strict")
        except UnicodeError as exc:
            raise ImsWireError(
                f"response field '{field.name}' could not be decoded as {codepage}."
            ) from exc
        cleaned = chunk.rstrip(" ")
        if field.kind == "integer":
            stripped = cleaned.strip()
            if not stripped:
                parsed[field.name] = None
            else:
                try:
                    parsed[field.name] = int(stripped)
                except ValueError as exc:
                    raise ImsWireError(
                        f"response field '{field.name}' is not a valid integer."
                    ) from exc
        else:
            parsed[field.name] = cleaned
    return parsed


def encode_irm_header(header: IrmHeader, codepage: str) -> bytes:
    """Build the 80-byte HWSIMSCB IRM block (28-byte fixed + 52-byte user block)."""
    validate_codepage(codepage)
    f2 = IRM_F2_CM1 if header.commit_mode == "CM1" else IRM_F2_CM0
    # 28-byte fixed prefix (IBM offsets 0x04..0x1F in the message stream):
    # IRM_LEN(2), IRM_ARCH(1), IRM_F0(1), IRM_ID(8), reserved(4),
    # IRM_F5(1), IRM_TIMER(1), IRM_SOCT(1), IRM_ES(1), IRM_CLIENTID(8).
    fixed = (
        struct.pack(">HBB", IRM_BASE_LENGTH, IRM_ARCH_BASE, 0x00)
        + encode_fixed_text(header.exit_id, 8, codepage, label="exit_id")
        + b"\x00\x00\x00\x00"
        + struct.pack(">BBBB", 0x00, header.timer & 0xFF, header.socket_type & 0xFF, IRM_ES_EBCDIC)
        + encode_fixed_text(header.client_id, 8, codepage, label="client_id")
    )
    # 52-byte HWSSMPL0/HWSSMPL1 user section (offsets 0x20..0x53):
    # IRM_F1(1), IRM_F2(1), IRM_F3(1), IRM_F4(1),
    # TRNCOD(8), IMSDESTID(8), LTERM(8), RACF_USERID(8), RACF_GRNAME(8), RACF_PW(8).
    user = (
        struct.pack(">BBBB", 0x00, f2, IRM_F3_NONE, IRM_F4_DEFAULT)
        + encode_fixed_text(header.transaction_code, 8, codepage, label="transaction code")
        + encode_fixed_text(header.datastore, 8, codepage, label="datastore")
        + encode_fixed_text(header.lterm, 8, codepage, label="lterm")
        + encode_fixed_text(header.racf_userid, 8, codepage, label="racf_userid")
        + encode_fixed_text(header.racf_group, 8, codepage, label="racf_group")
        + encode_fixed_text(header.racf_password, 8, codepage, label="racf_password")
    )
    irm = fixed + user
    if len(irm) != IRM_BASE_LENGTH:  # pragma: no cover - invariant
        raise AssertionError(f"IRM length invariant violated: {len(irm)}")
    return irm


def encode_llzz_segment(data: bytes) -> bytes:
    """Wrap one application data block in an ``LLZZ`` header (LL includes 4 bytes)."""
    total_len = 4 + len(data)
    if total_len > _MAX_LL_BYTES:
        raise ImsWireError(f"Input segment length {total_len} exceeds the 32767-byte LLZZ limit.")
    return struct.pack(">HH", total_len, 0x0000) + data


def encode_ims_request(
    header: IrmHeader,
    fields: Sequence[ImsField],
    arguments: dict[str, Any],
    codepage: str = "cp037",
) -> bytes:
    """Build a complete IMS Connect request frame: ``LLLL | IRM | LLZZ | EOM``."""
    irm = encode_irm_header(header, codepage)
    trancode = encode_fixed_text(header.transaction_code, 8, codepage, label="transaction code")
    payload = encode_fields(fields, arguments, codepage)
    segment = encode_llzz_segment(trancode + payload)
    body = irm + segment + EOM_MARKER
    return struct.pack(">I", 4 + len(body)) + body


def _matches_eyecatcher(raw_id: bytes, expected: str, codepage: str) -> bool:
    return raw_id == expected.encode(codepage, errors="ignore") or raw_id == expected.encode("ascii")


def decode_ims_response(
    body: bytes,
    *,
    codepage: str = "cp037",
    max_segments: int = 100,
) -> ImsReply:
    """Parse an IMS Connect response payload (bytes after the 4-byte ``LLLL``).

    Handles ``LLZZ`` data segments, ``*CSMOKY*`` completion blocks, ``*REQSTS*``
    error blocks, and optional ``00040000`` end-of-message markers while enforcing
    ``max_segments`` cleanly.
    """
    validate_codepage(codepage)
    segments: list[str] = []
    raw_segments: list[bytes] = []
    csm_flags: int | None = None
    csm_proto: int | None = None
    pos = 0
    total = len(body)

    while pos < total:
        if total - pos < 4:
            raise ImsWireError("Truncated LLZZ/status header in IMS Connect response.")
        ll, zz_or_flags = struct.unpack_from(">HH", body, pos)
        if ll < 4 or pos + ll > total:
            raise ImsWireError("Invalid LL length in IMS Connect response.")
        chunk = body[pos : pos + ll]
        pos += ll

        if ll >= RSM_LENGTH and _matches_eyecatcher(chunk[4:12], RSM_EYECATCHER, codepage):
            flg1 = chunk[2]
            otm_rc = chunk[3]
            retcod, rsncod = struct.unpack_from(">II", chunk, 12)
            raise ImsRequestStatusError(
                retcod, rsncod, flags=flg1, otma_or_racf_reason=otm_rc
            )

        if ll >= CSM_LENGTH and _matches_eyecatcher(chunk[4:12], CSM_EYECATCHER, codepage):
            csm_flags = chunk[2]
            csm_proto = chunk[3]
            continue

        if ll == 4 and zz_or_flags == 0:
            # 00040000 end-of-message marker terminates the reply stream.
            if pos != total:
                raise ImsWireError(
                    "Unexpected trailing bytes after IMS Connect end-of-message marker."
                )
            break

        if zz_or_flags != 0:
            raise ImsWireError("Invalid non-zero ZZ bytes in IMS Connect data segment.")
        if len(segments) >= max_segments:
            raise ImsWireError(
                f"IMS Connect response exceeded max_segments ({max_segments})."
            )
        payload = chunk[4:]
        try:
            segments.append(payload.decode(codepage, errors="strict"))
        except UnicodeError as exc:
            raise ImsWireError(
                f"IMS Connect response segment could not be decoded as {codepage}."
            ) from exc
        raw_segments.append(payload)

    return ImsReply(
        segments=tuple(segments),
        raw_segments=tuple(raw_segments),
        csm_flags=csm_flags,
        csm_protocol_level=csm_proto,
    )

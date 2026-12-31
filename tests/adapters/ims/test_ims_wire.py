"""Byte-level wire tests for IBM IMS Connect framing (HWSIMSCB / HWSSMPL0 / HWSSMPL1).

Each vector cites the IBM IMS Communications and Connections section and field
names so the wire layout can be checked directly against IBM documentation
without access to a live z/OS IMS Connect region.
"""

from __future__ import annotations

import struct

import pytest

from legacy2mcp.adapters.ims.wire import (
    EOM_MARKER,
    IRM_BASE_LENGTH,
    IRM_F2_CM0,
    IRM_F2_CM1,
    IRM_F4_DEFAULT,
    IRM_SOCT_NON_PERSISTENT,
    ImsField,
    ImsRequestStatusError,
    ImsWireError,
    IrmHeader,
    decode_fields,
    decode_ims_response,
    encode_fields,
    encode_ims_request,
    validate_codepage,
)


def _csm_cp037(flags: int = 0x00, proto: int = 0x01) -> bytes:
    """Complete Status Message (CSM): IBM IMS Communications and Connections,
    'Complete status message (CSM) format' (12 bytes: CSM_LEN=12, CSM_FLG1,
    CSM_PRLVLFLG, CSM_ID='*CSMOKY*')."""
    # '*CSMOKY*' in EBCDIC cp037 = 5c c3 e2 d4 d6 d2 e8 5c
    return struct.pack(">HBB", 12, flags, proto) + bytes.fromhex("5cc3e2d4d6d2e85c")


def _rsm_cp037(retcod: int, rsncod: int, flags: int = 0x00, reason: int = 0x00) -> bytes:
    """Request Status Message (RSM): IBM IMS Communications and Connections,
    'Request status message (RSM) format' (20 bytes: RSM_LEN=20, RSM_FLG1,
    RSM_RACFRC/RSM_OTMRSN, RSM_ID='*REQSTS*', RSM_RETCOD, RSM_RSNCOD)."""
    # '*REQSTS*' in EBCDIC cp037 = 5c d9 c5 d8 e2 e3 e2 5c
    return (
        struct.pack(">HBB", 20, flags, reason)
        + bytes.fromhex("5cd9c5d8e2e3e25c")
        + struct.pack(">II", retcod, rsncod)
    )


def test_request_vector_matches_ibm_hwsimscb_and_hwssmpl1_offsets():
    """Verify every byte offset against IBM IMS 15.x Communications and Connections:
    - 'Format of client input messages for HWSSMPL0 and HWSSMPL1'
    - 'Fixed-format section of the IRM' (HWSIMSCB, 28 bytes at 0x04..0x1F)
    - 'User-defined section of the IRM' (HWSSMPL1, 52 bytes at 0x20..0x53)
    """
    header = IrmHeader(
        transaction_code="INQACCT",
        datastore="IMS1",
        client_id="LEG2MCP",
        exit_id="*SAMPL1*",
        lterm="TERM1",
        racf_userid="USR1",
        racf_group="GRP1",
        racf_password="PASS",
        commit_mode="CM1",
    )
    fields = (ImsField("acct", 6, "string"),)
    frame = encode_ims_request(header, fields, {"acct": "A123"}, codepage="cp037")

    # Offset 0x00..0x03: LLLL (4-byte total message length including LLLL itself)
    (total_len,) = struct.unpack_from(">I", frame, 0x00)
    assert total_len == len(frame)

    # Offset 0x04..0x05: IRM_LEN = X'0050' (80 bytes for base HWSSMPL0/HWSSMPL1 IRM)
    assert frame[0x04:0x06] == struct.pack(">H", IRM_BASE_LENGTH) == b"\x00\x50"
    # Offset 0x06: IRM_ARCH = X'00', Offset 0x07: IRM_F0 = X'00'
    assert frame[0x06] == 0x00
    assert frame[0x07] == 0x00
    # Offset 0x08..0x0F: IRM_ID = '*SAMPL1*' in EBCDIC cp037 (5c e2 c1 d4 d7 d3 f1 5c)
    assert frame[0x08:0x10] == bytes.fromhex("5ce2c1d4d7d3f15c")
    # Offset 0x14..0x17: IRM_F5=0, IRM_TIMER=0, IRM_SOCT=0x40 (non-persistent), IRM_ES=0
    assert frame[0x14:0x18] == bytes([0x00, 0x00, IRM_SOCT_NON_PERSISTENT, 0x00])
    # Offset 0x18..0x1F: IRM_CLIENTID = 'LEG2MCP ' in cp037
    assert frame[0x18:0x20] == "LEG2MCP ".encode("cp037")

    # Offset 0x20..0x23: IRM_F1=0, IRM_F2=X'20' (CM1), IRM_F3=0 (NONE), IRM_F4=X'40'
    assert frame[0x20:0x24] == bytes([0x00, IRM_F2_CM1, 0x00, IRM_F4_DEFAULT])
    # Offset 0x24..0x2B: IRM_TRNCOD = 'INQACCT ' in cp037
    assert frame[0x24:0x2C] == "INQACCT ".encode("cp037")
    # Offset 0x2C..0x33: IRM_IMSDESTID = 'IMS1    ' in cp037
    assert frame[0x2C:0x34] == "IMS1    ".encode("cp037")
    # Offset 0x34..0x3B: IRM_LTERM = 'TERM1   ' in cp037
    assert frame[0x34:0x3C] == "TERM1   ".encode("cp037")
    # Offset 0x3C..0x43: IRM_RACF_USERID = 'USR1    ' in cp037
    assert frame[0x3C:0x44] == "USR1    ".encode("cp037")
    # Offset 0x44..0x4B: IRM_RACF_GRNAME = 'GRP1    ' in cp037
    assert frame[0x44:0x4C] == "GRP1    ".encode("cp037")
    # Offset 0x4C..0x53: IRM_RACF_PW = 'PASS    ' in cp037
    assert frame[0x4C:0x54] == "PASS    ".encode("cp037")

    # Offset 0x54: LLZZ application segment: LL (4 + 8 + 6 = 18), ZZ (0x0000),
    # TRANCOD (8 bytes), DATA (6 bytes)
    ll, zz = struct.unpack_from(">HH", frame, 0x54)
    assert (ll, zz) == (18, 0)
    assert frame[0x58 : 0x58 + 14] == "INQACCT A123  ".encode("cp037")

    # End-of-Message indicator: X'00040000'
    assert frame[-4:] == EOM_MARKER


def test_cm0_flag_byte_matches_ibm_irm_f2_cm0():
    """IBM HWSIMSCB: IRM_F2_CM0 is X'40' (offset 0x21)."""
    header = IrmHeader(
        transaction_code="UPDACCT",
        datastore="IMS1",
        client_id="LEG2MCP",
        commit_mode="CM0",
    )
    frame = encode_ims_request(header, (), {}, codepage="cp037")
    assert frame[0x21] == IRM_F2_CM0 == 0x40


def test_decode_llzz_segments_and_ibm_csm_block():
    """Verify multi-segment LLZZ reply + trailing *CSMOKY* + EOM decoding."""
    seg1_data = "BAL=1050.00 ".encode("cp037")
    seg2_data = "STATUS=OPEN ".encode("cp037")
    body = (
        struct.pack(">HH", 4 + len(seg1_data), 0)
        + seg1_data
        + struct.pack(">HH", 4 + len(seg2_data), 0)
        + seg2_data
        + _csm_cp037(flags=0x10, proto=0x01)
        + EOM_MARKER
    )
    reply = decode_ims_response(body, codepage="cp037", max_segments=10)
    assert reply.segments == ("BAL=1050.00 ", "STATUS=OPEN ")
    assert reply.csm_flags == 0x10
    assert reply.csm_protocol_level == 0x01


def test_decode_ibm_rsm_error_raises_status_error():
    """Verify *REQSTS* Request Status Message (IBM HWSIMSCB RSM) parsing."""
    body = _rsm_cp037(retcod=0x00000010, rsncod=0x00000024, flags=0x80, reason=0x08)
    with pytest.raises(ImsRequestStatusError) as exc_info:
        decode_ims_response(body, codepage="cp037")
    assert exc_info.value.return_code == 0x10
    assert exc_info.value.reason_code == 0x24
    assert "0x00000010" in str(exc_info.value)
    assert "0x00000024" in str(exc_info.value)


def test_configurable_codepage_ascii_and_cp500():
    header = IrmHeader(transaction_code="PING", datastore="IMS1", client_id="CL1")
    frame_ascii = encode_ims_request(header, (ImsField("msg", 4),), {"msg": "AB"}, codepage="ascii")
    assert frame_ascii[0x08:0x10] == b"*SAMPL1*"
    assert frame_ascii[0x58 : 0x58 + 12] == b"PING    AB  "

    # cp500 differs from cp037 on '!' (0x4f vs 0x5a) and '['/']'
    encoded_500 = encode_fields((ImsField("txt", 2),), {"txt": "!"}, codepage="cp500")
    assert encoded_500 == "! ".encode("cp500")

    with pytest.raises(ImsWireError, match="Unsupported IMS code page"):
        validate_codepage("no-such-codepage-999")


def test_field_overflow_is_rejected_never_truncated_and_errors_hide_values():
    with pytest.raises(ImsWireError, match="exceeds the 4-byte field limit") as exc_info:
        encode_fields((ImsField("acct", 4),), {"acct": "SECRET_OVERFLOW"}, codepage="cp037")
    assert "SECRET_OVERFLOW" not in str(exc_info.value)

    with pytest.raises(ImsWireError, match="does not fit in a 3-byte integer field"):
        encode_fields((ImsField("amt", 3, "integer"),), {"amt": 1234}, codepage="cp037")

    with pytest.raises(ImsWireError, match="must not contain NUL"):
        encode_fields((ImsField("acct", 6),), {"acct": "AB\x00C"}, codepage="cp037")


def test_segment_cap_and_malformed_llzz_are_rejected():
    seg = struct.pack(">HH", 6, 0) + b"AB"
    with pytest.raises(ImsWireError, match="max_segments"):
        decode_ims_response(seg * 4, codepage="ascii", max_segments=3)

    with pytest.raises(ImsWireError, match="Invalid non-zero ZZ"):
        decode_ims_response(struct.pack(">HH", 6, 1) + b"AB", codepage="ascii")

    with pytest.raises(ImsWireError, match="Invalid LL length"):
        decode_ims_response(struct.pack(">HH", 2, 0), codepage="ascii")

    with pytest.raises(ImsWireError, match="Truncated"):
        decode_ims_response(b"\x00\x06", codepage="ascii")


def test_decode_fields_slices_fixed_width_response():
    fields = (ImsField("status", 4, "string"), ImsField("balance_cents", 6, "integer"))
    assert decode_fields(fields, "OK  004250".encode("cp037"), codepage="cp037") == {
        "status": "OK",
        "balance_cents": 4250,
    }
    assert decode_fields(fields, b"OK  004250", codepage="ascii") == {
        "status": "OK",
        "balance_cents": 4250,
    }

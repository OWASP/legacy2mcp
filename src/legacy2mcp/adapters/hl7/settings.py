"""Config model for the `hl7` adapter (`type: hl7` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    _resolve_file_from_env,
)

# Characters that would change the shape of an HL7 v2 message if they appeared in
# a value spliced into one: the field, component, repetition, escape and
# sub-component separators, every control character (segment terminator, MLLP
# framing bytes and the rest), and lone surrogates, which UTF-8 cannot encode.
_HL7_SEPARATORS = frozenset("|^~\\&")


_HL7_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


# The segments HL7 v2.1 to v2.8 define, except ADD: it continues the segment
# before it, so its field numbers say nothing about what the fields hold.
_HL7_STANDARD_SEGMENTS = frozenset(
    """
    ABS ACC ADJ AFF AIG AIL AIP AIS AL1 APR ARQ ARV AUT BHS BLC BLG BPO BPX BTS BTX BUI
    CDM CDO CER CM0 CM1 CM2 CNS CON CSP CSR CSS CTD CTI DB1 DG1 DMI DON DPS DRG DSC DSP
    ECD ECR EDU EQL EQP EQU ERQ ERR EVN FAC FHS FT1 FTS GOL GP1 GP2 GT1 IAM IAR IIM ILT
    IN1 IN2 IN3 INV IPC IPR ISD ITM IVC IVT LAN LCC LCH LDP LOC LRL MCP MFA MFE MFI MRG
    MSA MSH NCK NDS NK1 NPU NSC NST NTE OBR OBX ODS ODT OM1 OM2 OM3 OM4 OM5 OM6 OM7 OMC
    ORC ORG ORO OVR PAC PCE PCR PD1 PDA PDC PEO PES PID PKG PM1 PMT PR1 PRA PRB PRC PRD
    PRT PSG PSH PSL PSS PTH PV1 PV2 PYE QAK QID QPD QRD QRF QRI RCP RDF RDT REL RF1 RFI
    RGS RMI ROL RQ1 RQD RX1 RXA RXC RXD RXE RXG RXO RXR RXV SAC SCD SCH SCP SDD SFT SGH
    SGT SHP SID SLT SPM SPR STF STZ TCC TCD TQ1 TQ2 TXA UAC UB1 UB2 URD URS VAR VND VTQ
    """.split()
)


_HL7_SITE_SEGMENT = re.compile(r"Z[A-Z0-9]{2}")


_HL7_FIELD_NUMBER = re.compile(r"[1-9][0-9]{0,2}")


# The fields the standard defines as a social security number: the patient's,
# next of kin's, guarantor's and insured's.
HL7_SSN_FIELDS = frozenset({"PID-19", "NK1-37", "GT1-12", "IN2-2"})


def is_hl7_segment_name(name: str) -> bool:
    """Whether ``name`` is a standard segment or a site-defined one (Z..)."""
    return name in _HL7_STANDARD_SEGMENTS or _HL7_SITE_SEGMENT.fullmatch(name) is not None


def hl7_unsafe_character(text: str, *, allow_components: bool = False) -> str | None:
    """The first character of ``text`` that cannot appear inside one HL7 field
    value, or None. ``allow_components`` permits '^' for fixed config values
    such as ``Q22^Find Candidates^HL70471``."""
    for char in text:
        if char == "^" and allow_components:
            continue
        code = ord(char)
        if char in _HL7_SEPARATORS or code < 32 or 127 <= code < 160 or 0xD800 <= code <= 0xDFFF:
            return char
    return None


def _hl7_fixed_value(value: str, label: str, *, allow_components: bool = False) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{label} must not be blank.")
    if hl7_unsafe_character(stripped, allow_components=allow_components) is not None:
        raise ValueError(f"{label} must not contain HL7 separators or control characters.")
    return stripped


class Hl7QueryParamSettings(BaseModel):
    """One value the model may supply to an allowlisted HL7 query. It lands in
    exactly one field of the query segment; the model never sends segment text."""

    model_config = {"extra": "forbid"}

    name: str
    # The 1-based field number in the query segment (QPD for QBP, QRD for QRY).
    field: int = Field(ge=3, le=40)
    description: str = ""
    required: bool = True
    max_length: int = Field(default=64, ge=1, le=512)
    # Optional extra constraint on top of the always-on separator check.
    pattern: str | None = None

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _HL7_NAME.fullmatch(value) or value == "limit":
            raise ValueError(
                "parameter names must start with a letter, use letters, digits and '_', "
                "and cannot be 'limit' (reserved for the row cap)."
            )
        return value

    @field_validator("pattern")
    @classmethod
    def _valid_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
                # The tool's JSON Schema wraps it like this, which a leading (?i) breaks.
                re.compile(f"^(?:{value})$")
            except re.error as exc:
                raise ValueError(f"pattern is not a valid regular expression: {exc}") from exc
        return value


class Hl7QuerySettings(BaseModel):
    """One allowlisted HL7 v2 query. Only the query message types QBP and QRY
    exist: there is deliberately no way to name an ADT, ORM or any other
    message type that changes data on the receiving system."""

    model_config = {"extra": "forbid"}

    name: str
    message_type: Literal["QBP", "QRY"]
    # MSH-9.2, e.g. "Q22" for QBP^Q22 or "A19" for QRY^A19.
    trigger_event: str = Field(pattern=r"^[A-Z][A-Z0-9]{2}$")
    # MSH-9.3, e.g. "QBP_Q21". Optional.
    message_structure: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,14}$")
    # QPD-1 (the query name) for QBP; QRD-9 (what subject filter) for QRY.
    query_name: str
    description: str = ""
    # Upper bound on the rows asked for (RCP-2 / QRD-7).
    max_rows: int = Field(default=50, ge=1, le=1000)
    params: list[Hl7QueryParamSettings] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        if not _HL7_NAME.fullmatch(value):
            raise ValueError(
                "query names must start with a letter and use letters, digits and '_'."
            )
        return value

    @field_validator("query_name")
    @classmethod
    def _valid_query_name(cls, value: str) -> str:
        return _hl7_fixed_value(value, "query_name", allow_components=True)

    @model_validator(mode="after")
    def _params_fit_the_query_segment(self) -> "Hl7QuerySettings":
        # QPD-1 is the query name and QPD-2 the query tag; QRD-1..7 are fixed by
        # the adapter and QRD-9 holds the query name.
        first, reserved = (3, set()) if self.message_type == "QBP" else (8, {9})
        names: set[str] = set()
        fields: set[int] = set()
        for param in self.params:
            if param.name in names:
                raise ValueError(f"duplicate parameter name '{param.name}'.")
            names.add(param.name)
            if param.field in fields:
                raise ValueError(f"two parameters use field {param.field}.")
            fields.add(param.field)
            if param.field < first or param.field in reserved:
                segment = "QPD" if self.message_type == "QBP" else "QRD"
                raise ValueError(
                    f"parameter '{param.name}': field {param.field} is not available in "
                    f"{segment} for {self.message_type} (use {first} or higher"
                    f"{', not 9' if reserved else ''})."
                )
        if self.message_type == "QRY" and max(fields) > 12:
            raise ValueError("QRY parameters must use QRD fields 8 to 12.")
        return self


class Hl7AdapterSettings(BaseModel):
    """Configuration for the read-only HL7 v2 (MLLP) adapter."""

    model_config = {"extra": "forbid"}

    host: str
    port: int = Field(ge=1, le=65535)
    # Wrap the connection in TLS, verifying the server certificate and host
    # name. MLLP itself is plaintext.
    tls: bool = False
    # tls: true only. Each names an environment variable holding a file path:
    # a CA bundle to trust instead of the system's, and a client certificate
    # and key for mutual TLS.
    tls_ca_file_env: str | None = None
    tls_client_cert_env: str | None = None
    tls_client_key_env: str | None = None
    # v1 sends only allowlisted query messages, which do not change data. The
    # flag exists so every adapter reads the same, and has no effect today:
    # there is no write tool to turn on.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=10.0, le=600)
    # Largest MLLP response (and largest message to parse), in bytes. Parsing
    # can take several hundred times that in memory.
    max_response_bytes: int = Field(default=1_048_576, ge=1024)
    # Segments returned per message; the rest are counted and flagged.
    max_segments: int = Field(default=500, ge=1)
    # Offer `parse_message`, which parses text the caller already holds and
    # never touches the network.
    enable_parse_tool: bool = True
    # Field paths ("PID-11") whose value is replaced before a result is returned.
    mask_fields: list[str] = Field(default_factory=list)
    # Mask HL7_SSN_FIELDS too. Separate from `mask_fields`, so that listing
    # another field there cannot unmask these by accident.
    mask_ssn: bool = True
    # Keep argument values out of the audit log. The tool call is still logged
    # (tool, identity, time, outcome) but not the patient identifiers in it.
    redact_audit_arguments: bool = True
    # MSH-3..6, MSH-11 and MSH-12 of the query messages sent.
    sending_application: str = "LEGACY2MCP"
    sending_facility: str = "LEGACY2MCP"
    receiving_application: str = ""
    receiving_facility: str = ""
    processing_id: Literal["P", "T", "D"] = "P"
    hl7_version: str = Field(default="2.5", pattern=r"^2\.[1-8](\.[0-9])?$")
    queries: list[Hl7QuerySettings] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        stripped = value.strip()
        # One colon is a port left in the host; an IPv6 address has at least two.
        if (
            not stripped
            or any(c.isspace() or c in "/@?#[]" for c in stripped)
            or stripped.count(":") == 1
        ):
            raise ValueError("host must be a bare host name or IP address, without the port.")
        return stripped

    @field_validator(
        "sending_application", "sending_facility", "receiving_application", "receiving_facility"
    )
    @classmethod
    def _plain_identity(cls, value: str) -> str:
        # These fields may have components: namespace^universal id^type.
        if hl7_unsafe_character(value, allow_components=True) is not None:
            raise ValueError("must not contain HL7 separators other than '^', or control characters.")
        return value.strip()

    @field_validator("mask_fields")
    @classmethod
    def _valid_mask_fields(cls, value: list[str]) -> list[str]:
        for path in value:
            # A typo that masked nothing would expose the field it meant to hide.
            segment, _, number = path.partition("-")
            if not is_hl7_segment_name(segment) or not _HL7_FIELD_NUMBER.fullmatch(number):
                raise ValueError(f"'{path}' is not a field path such as 'PID-19'.")
        return value

    @model_validator(mode="after")
    def _tls_files_need_tls(self) -> "Hl7AdapterSettings":
        files = (self.tls_ca_file_env, self.tls_client_cert_env, self.tls_client_key_env)
        if not self.tls and any(name is not None for name in files):
            raise ValueError("tls_ca_file_env, tls_client_cert_env and tls_client_key_env need tls: true.")
        if (self.tls_client_cert_env is None) != (self.tls_client_key_env is None):
            raise ValueError("tls_client_cert_env and tls_client_key_env must be set together.")
        return self

    @model_validator(mode="after")
    def _something_to_expose(self) -> "Hl7AdapterSettings":
        seen: set[str] = set()
        for query in self.queries:
            if query.name in seen:
                raise ValueError(f"queries: duplicate query name '{query.name}'.")
            seen.add(query.name)
        if not self.queries and not self.enable_parse_tool:
            raise ValueError("configure at least one query, or leave enable_parse_tool on.")
        return self

    @property
    def masked_fields(self) -> frozenset[str]:
        """Every field path whose value is hidden from results."""
        return frozenset(self.mask_fields) | (HL7_SSN_FIELDS if self.mask_ssn else frozenset())

    def resolve_tls_files(self) -> tuple[str | None, str | None, str | None]:
        """The CA bundle, client certificate and client key paths, each None when not configured."""

        def path(env_name: str | None, purpose: str) -> str | None:
            return None if env_name is None else _resolve_file_from_env(env_name, purpose)

        return (
            path(self.tls_ca_file_env, "the HL7 server CA bundle"),
            path(self.tls_client_cert_env, "the HL7 client certificate"),
            path(self.tls_client_key_env, "the HL7 client private key"),
        )

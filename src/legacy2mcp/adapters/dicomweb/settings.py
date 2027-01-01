"""Config model for the `dicomweb` adapter (`type: dicomweb` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field, field_validator

from legacy2mcp.config_base import PositiveFiniteFloat

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEX_TAG = re.compile(r"^[0-9A-Fa-f]{8}$")
_PIXEL_DATA_TAG = "7FE00010"

DEFAULT_RETURN_TAGS: tuple[str, ...] = (
    "PatientID",
    "StudyDate",
    "Modality",
    "StudyDescription",
    "SeriesDescription",
    "NumberOfStudyRelatedInstances",
)
DICOMWEB_TOOLS: tuple[str, ...] = ("search_studies", "series", "instances", "metadata")

# Common DICOM tags by keyword, so return_tags works without an extra dependency.
# pydicom, when installed, covers the rest of the standard dictionary.
KEYWORD_TO_TAG: dict[str, str] = {
    "SpecificCharacterSet": "00080005",
    "ImageType": "00080008",
    "SOPClassUID": "00080016",
    "SOPInstanceUID": "00080018",
    "StudyDate": "00080020",
    "SeriesDate": "00080021",
    "AcquisitionDate": "00080022",
    "ContentDate": "00080023",
    "StudyTime": "00080030",
    "SeriesTime": "00080031",
    "AcquisitionTime": "00080032",
    "ContentTime": "00080033",
    "AccessionNumber": "00080050",
    "Modality": "00080060",
    "ModalitiesInStudy": "00080061",
    "Manufacturer": "00080070",
    "InstitutionName": "00080080",
    "ReferringPhysicianName": "00080090",
    "StudyDescription": "00081030",
    "SeriesDescription": "0008103E",
    "PatientName": "00100010",
    "PatientID": "00100020",
    "PatientBirthDate": "00100030",
    "PatientSex": "00100040",
    "BodyPartExamined": "00180015",
    "SliceThickness": "00180050",
    "StudyInstanceUID": "0020000D",
    "SeriesInstanceUID": "0020000E",
    "StudyID": "00200010",
    "SeriesNumber": "00200011",
    "AcquisitionNumber": "00200012",
    "InstanceNumber": "00200013",
    "ImagePositionPatient": "00200032",
    "ImageOrientationPatient": "00200037",
    "Rows": "00280010",
    "Columns": "00280011",
    "PixelSpacing": "00280030",
    "WindowCenter": "00281050",
    "WindowWidth": "00281051",
    "RescaleIntercept": "00281052",
    "RescaleSlope": "00281053",
    "NumberOfStudyRelatedSeries": "00201206",
    "NumberOfStudyRelatedInstances": "00201208",
    "NumberOfSeriesRelatedInstances": "00201209",
    "PixelData": "7FE00010",
}
TAG_TO_KEYWORD: dict[str, str] = {tag: keyword for keyword, tag in KEYWORD_TO_TAG.items()}
_KEYWORD_LOWER = {keyword.lower(): (keyword, tag) for keyword, tag in KEYWORD_TO_TAG.items()}


def _pydicom_tag(keyword: str) -> str | None:
    try:
        from pydicom.datadict import tag_for_keyword
    except ImportError:
        return None
    tag = tag_for_keyword(keyword)
    return f"{tag:08X}" if tag is not None else None


def _pydicom_keyword(tag: str) -> str | None:
    try:
        from pydicom.datadict import keyword_for_tag
    except ImportError:
        return None
    try:
        keyword = keyword_for_tag(int(tag, 16))
    except (KeyError, ValueError):
        return None
    return keyword or None


def resolve_tag(name: str) -> tuple[str, str]:
    """`(8-hex tag, output key)` for a keyword or 8-hex tag in return_tags.

    The output key is the standard keyword when known, else the uppercase hex tag.
    pydicom is used only if it happens to be installed; the built-in map covers
    the common tags without it."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("return_tags entries must not be empty.")
    if _HEX_TAG.fullmatch(cleaned):
        tag = cleaned.upper()
        keyword = TAG_TO_KEYWORD.get(tag) or _pydicom_keyword(tag)
        return tag, keyword or tag
    builtin = _KEYWORD_LOWER.get(cleaned.lower())
    if builtin is not None:
        keyword, tag = builtin
        return tag, keyword
    tag = _pydicom_tag(cleaned)
    if tag is None:
        raise ValueError(
            f"Unknown DICOM tag '{name}' in return_tags: use a standard keyword (e.g. PatientID), "
            "an 8-digit hex tag (e.g. 00100020), or install the optional pydicom extra for the full "
            "dictionary."
        )
    return tag.upper(), cleaned


class DicomWebAdapterSettings(BaseModel):
    """One DICOMweb PACS base URL, read-only.

    There are no write tools: STOW-RS uploads and deletes are not implemented,
    and PixelData is never returned. `return_tags` is the allowlist of DICOM
    tags that may come back from any tool."""

    # Pydantic repeats a rejected value by default; here it could be a pasted token.
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    # DICOMweb base URL, e.g. https://pacs.internal/dicom-web. Set here, never by the model.
    base_url: str
    # Name of an environment variable holding a bearer token, if the PACS needs one.
    token_env: str | None = None
    # DICOM tags that may come back; everything else is stripped. Never PixelData.
    return_tags: list[str] = Field(default_factory=lambda: list(DEFAULT_RETURN_TAGS), min_length=1)
    # Results returned per call; QIDO-RS is asked for one extra to detect truncation.
    max_results: int = Field(default=50, gt=0, le=500)
    # Bytes read from one HTTP response before giving up.
    max_response_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    # Characters of JSON one call may return; whole items are dropped to fit.
    max_output_chars: int = Field(default=100_000, ge=1000, le=2_000_000)
    timeout_seconds: PositiveFiniteFloat = 15.0
    # Kept for the same shape as every other adapter. No write tool exists,
    # so true adds nothing.
    allow_write_operations: bool = False

    @field_validator("base_url")
    @classmethod
    def _a_base_url(cls, value: str) -> str:
        value = value.strip()
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(
                "base_url must be an http:// or https:// address, e.g. https://pacs.example.org/dicom-web."
            )
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not contain a user name or password; use token_env for a token.")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not contain a query string or fragment.")
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))

    @field_validator("token_env")
    @classmethod
    def _an_env_var_name(cls, value: str | None) -> str | None:
        if value is not None and not _ENV_NAME.fullmatch(value):
            raise ValueError(
                "token_env must be the name of an environment variable that holds the token, not the token itself."
            )
        return value

    @field_validator("return_tags")
    @classmethod
    def _allowed_tags(cls, values: list[str]) -> list[str]:
        normalised: list[str] = []
        seen: set[str] = set()
        for value in values:
            tag, key = resolve_tag(value)
            if tag == _PIXEL_DATA_TAG:
                raise ValueError("return_tags cannot include PixelData (7FE00010): pixel data is never exposed.")
            if tag in seen:
                raise ValueError(f"return_tags entries must be unique (tag {tag} is repeated).")
            seen.add(tag)
            normalised.append(key)
        return normalised

    def resolve_token(self) -> str | None:
        """The bearer token, or None when no `token_env` is set."""
        if self.token_env is None:
            return None
        value = os.environ.get(self.token_env)
        if not value:
            raise ValueError(f"Environment variable '{self.token_env}' (token_env) is not set.")
        return value

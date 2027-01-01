"""The read-only DICOMweb adapter (#616).

A small in-process server stands in for a PACS and answers the QIDO-RS and
WADO-RS metadata calls the adapter makes. Every study, patient and image here
is made up.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from flask import Flask, Response, jsonify, request
from pydantic import ValidationError

from legacy2mcp import detect
from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.dicomweb.adapter import DicomWebAdapter
from legacy2mcp.adapters.dicomweb.settings import (
    DEFAULT_RETURN_TAGS,
    DicomWebAdapterSettings,
)
from legacy2mcp.cli import main
from legacy2mcp.config import Legacy2McpConfig, load_config
from legacy2mcp.server import Legacy2McpApp
from tests.live_server import serve_app

TOKEN_ENV = "TEST_DICOMWEB_TOKEN"
STUDY_1 = "1.2.826.0.1.3680043.8.498.1001"
STUDY_2 = "1.2.826.0.1.3680043.8.498.1002"
SERIES_1 = "1.2.826.0.1.3680043.8.498.1001.1"
SOP_1 = "1.2.826.0.1.3680043.8.498.1001.1.1"
SOP_2 = "1.2.826.0.1.3680043.8.498.1001.1.2"


def _value(text: str, vr: str = "LO") -> dict:
    return {"vr": vr, "Value": [text]}


def _values(values: list[str], vr: str = "CS") -> dict:
    return {"vr": vr, "Value": list(values)}


def _name(text: str) -> dict:
    return {"vr": "PN", "Value": [{"Alphabetic": text, "Ideographic": "", "Phonetic": ""}]}


def _study(uid: str, patient_id: str, date: str, modality: str, description: str, instances: str) -> dict:
    return {
        "00080020": _value(date, "DA"),
        "00080050": _value(f"ACC-{patient_id}", "SH"),
        "00080061": _values([modality]),
        "00081030": _value(description, "LO"),
        "00100010": _name("DOE^JANE"),
        "00100020": _value(patient_id, "LO"),
        "00100030": _value("19700101", "DA"),
        "0020000D": _value(uid, "UI"),
        "00201208": _value(instances, "IS"),
        "7FE00010": {"vr": "OW", "BulkDataURI": "http://pacs.invalid/pixel-data"},
    }


STUDY_A = _study(STUDY_1, "SYN-PAT-001", "20260115", "MR", "Synthetic Brain MR", "2")
STUDY_B = _study(STUDY_2, "SYN-PAT-002", "20260220", "CT", "Synthetic Chest CT", "1")

SERIES_A = {
    "00080060": _value("MR", "CS"),
    "0008103E": _value("T1 Synthetic", "LO"),
    "00100010": _name("DOE^JANE"),
    "00100020": _value("SYN-PAT-001", "LO"),
    "0020000D": _value(STUDY_1, "UI"),
    "0020000E": _value(SERIES_1, "UI"),
    "00200011": _value("1", "IS"),
    "00201209": _value("2", "IS"),
}

INSTANCE_1 = {
    "00080018": _value(SOP_1, "UI"),
    "00080060": _value("MR", "CS"),
    "0020000D": _value(STUDY_1, "UI"),
    "0020000E": _value(SERIES_1, "UI"),
    "00200013": _value("1", "IS"),
}
INSTANCE_2 = {
    **INSTANCE_1,
    "00080018": _value(SOP_2, "UI"),
    "00200013": _value("2", "IS"),
}

META_1 = {
    **INSTANCE_1,
    "00080020": _value("20260115", "DA"),
    "00081030": _value("Synthetic Brain MR", "LO"),
    "0008103E": _value("T1 Synthetic", "LO"),
    "00100010": _name("DOE^JANE"),
    "00100020": _value("SYN-PAT-001", "LO"),
    "00100030": _value("19700101", "DA"),
    "00201208": {"vr": "IS", "InlineBinary": "c3ludGhldGlj"},
    "7FE00010": {"vr": "OW", "BulkDataURI": "http://pacs.invalid/pixel-data"},
}
META_2 = {
    **META_1,
    "00080018": _value(SOP_2, "UI"),
    "00200013": _value("2", "IS"),
}


def _first_value(dataset: dict, tag: str):
    values = dataset.get(tag, {}).get("Value") or []
    return values[0] if values else None


class FakeDicomWeb:
    """One DICOMweb server: synthetic studies and what was asked of it."""

    def __init__(self):
        self.studies = [STUDY_A, STUDY_B]
        self.series_by_study = {STUDY_1: [SERIES_A], STUDY_2: []}
        self.instances_by_series = {(STUDY_1, SERIES_1): [INSTANCE_1, INSTANCE_2]}
        self.metadata_by_study = {STUDY_1: [META_1, META_2], STUDY_2: []}
        self.metadata_by_series = {(STUDY_1, SERIES_1): [META_1]}
        self.requests = []
        self.auth_headers = []
        self.status = 200
        self.redirect = False
        self.content_type = "application/dicom+json"
        self.body_override = None
        self.base_url = ""
        self.app = Flask("fake-dicomweb")
        self.app.before_request(self._record)
        self.app.get("/dicom-web/studies")(self._studies)
        self.app.get("/dicom-web/studies/<study_uid>/series")(self._series)
        self.app.get("/dicom-web/studies/<study_uid>/series/<series_uid>/instances")(self._instances)
        self.app.get("/dicom-web/studies/<study_uid>/metadata")(self._study_metadata)
        self.app.get("/dicom-web/studies/<study_uid>/series/<series_uid>/metadata")(self._series_metadata)

    def _record(self):
        self.requests.append((request.path, dict(request.args)))
        self.auth_headers.append(request.headers.get("Authorization"))
        if self.redirect:
            return "", 302, {"Location": "https://elsewhere.example.invalid/"}
        if self.status == 204:
            return "", 204
        if self.status != 200:
            return Response(
                json.dumps({"error": "detail from the server"}),
                status=self.status,
                content_type="application/json",
            )
        return None

    def _respond(self, data):
        if self.body_override is not None:
            return Response(self.body_override, status=200, content_type=self.content_type)
        response = jsonify(data)
        response.headers["Content-Type"] = self.content_type
        return response

    @staticmethod
    def _limited(items: list) -> list:
        limit = request.args.get("limit")
        return items[: int(limit)] if limit is not None else items

    def _studies(self):
        items = list(self.studies)
        if "PatientID" in request.args:
            items = [s for s in items if _first_value(s, "00100020") == request.args["PatientID"]]
        if "ModalitiesInStudy" in request.args:
            wanted = request.args["ModalitiesInStudy"]
            items = [s for s in items if wanted in (s.get("00080061", {}).get("Value") or [])]
        if "AccessionNumber" in request.args:
            items = [s for s in items if _first_value(s, "00080050") == request.args["AccessionNumber"]]
        if "StudyDate" in request.args:
            query = request.args["StudyDate"]
            if "-" in query:
                start, end = query.split("-", 1)
                items = [
                    s
                    for s in items
                    if (not start or _first_value(s, "00080020") >= start)
                    and (not end or _first_value(s, "00080020") <= end)
                ]
            else:
                items = [s for s in items if _first_value(s, "00080020") == query]
        return self._respond(self._limited(items))

    def _series(self, study_uid: str):
        return self._respond(self._limited(self.series_by_study.get(study_uid, [])))

    def _instances(self, study_uid: str, series_uid: str):
        return self._respond(self._limited(self.instances_by_series.get((study_uid, series_uid), [])))

    def _study_metadata(self, study_uid: str):
        return self._respond(self.metadata_by_study.get(study_uid, []))

    def _series_metadata(self, study_uid: str, series_uid: str):
        return self._respond(self.metadata_by_series.get((study_uid, series_uid), []))


@pytest.fixture
def server():
    fake = FakeDicomWeb()
    with serve_app(fake.app, 0) as port:
        fake.base_url = f"http://127.0.0.1:{port}/dicom-web"
        yield fake


@pytest.fixture
def adapter(server):
    made = []

    def make(**cfg) -> DicomWebAdapter:
        settings = DicomWebAdapterSettings.model_validate({"base_url": server.base_url, **cfg})
        made.append(DicomWebAdapter("imaging", settings))
        return made[-1]

    yield make
    for item in made:
        item.close()


def _call(a: DicomWebAdapter, tool: str, args: dict | None = None):
    return asyncio.run(a.invoke(f"imaging_{tool}", args or {}))


# --- tools ----------------------------------------------------------------------


def test_tools_and_schemas():
    a = DicomWebAdapter("imaging", DicomWebAdapterSettings(base_url="https://pacs.example.invalid/dicom-web"))
    tools = {t.name: t for t in a.discover_tools()}
    assert sorted(tools) == sorted(
        ["imaging_search_studies", "imaging_series", "imaging_instances", "imaging_metadata"]
    )
    for tool in tools.values():
        assert tool.input_schema["additionalProperties"] is False
        assert tool.metadata["side_effect"] == "read"
        assert "read-only" in tool.description
    assert tools["imaging_search_studies"].input_schema["required"] == []
    assert tools["imaging_series"].input_schema["required"] == ["study_uid"]
    assert tools["imaging_instances"].input_schema["required"] == ["study_uid", "series_uid"]
    assert tools["imaging_metadata"].input_schema["required"] == ["study_uid"]
    assert tools["imaging_search_studies"].input_schema["properties"]["limit"]["maximum"] == 50
    assert "patient_id" not in tools["imaging_search_studies"].metadata["audit_log_arguments"]
    assert "accession" not in tools["imaging_search_studies"].metadata["audit_log_arguments"]
    assert "modality" in tools["imaging_search_studies"].metadata["audit_log_arguments"]
    assert "study_uid" in tools["imaging_instances"].metadata["audit_log_arguments"]


def test_allowing_writes_adds_no_tool():
    base = "https://pacs.example.invalid/dicom-web"
    plain = DicomWebAdapter("imaging", DicomWebAdapterSettings(base_url=base))
    allowed = DicomWebAdapter("imaging", DicomWebAdapterSettings(base_url=base, allow_write_operations=True))
    assert [t.name for t in plain.discover_tools()] == [t.name for t in allowed.discover_tools()]


def test_unknown_tool_is_refused():
    a = DicomWebAdapter("imaging", DicomWebAdapterSettings(base_url="https://pacs.example.invalid/dicom-web"))
    with pytest.raises(AdapterError, match="Unknown tool"):
        asyncio.run(a.invoke("imaging_store_instances", {}))


@pytest.mark.parametrize(
    ("cfg", "message"),
    [
        ({"base_url": "ftp://pacs.example.invalid/dicom-web"}, "http:// or https://"),
        ({"base_url": "https://pacs.example.invalid/dicom-web?x=1"}, "query string"),
        ({"base_url": "https://pacs.example.invalid/dicom-web#frag"}, "query string or fragment"),
        ({"base_url": "https://me:pw@pacs.example.invalid/dicom-web"}, "user name or password"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "token_env": "abc def"}, "name of an environment variable"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "max_results": 0}, "max_results"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "max_results": 501}, "max_results"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "return_tags": ["NotATag"]}, "Unknown DICOM tag"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "return_tags": ["PixelData"]}, "PixelData"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "return_tags": ["7FE00010"]}, "PixelData"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "return_tags": ["PatientID", "00100020"]}, "unique"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "return_tags": []}, "at least 1"),
        ({"base_url": "https://pacs.example.invalid/dicom-web", "allow_write_operation": True}, "Extra inputs"),
    ],
)
def test_settings_validation(cfg, message):
    with pytest.raises(ValidationError, match=message):
        DicomWebAdapterSettings.model_validate(cfg)


def test_a_token_pasted_into_token_env_is_not_repeated():
    with pytest.raises(ValidationError) as caught:
        DicomWebAdapterSettings.model_validate(
            {"base_url": "https://pacs.example.invalid/dicom-web", "token_env": "abc.def-SECRET"}
        )
    assert "SECRET" not in str(caught.value)


def test_settings_normalise_tags_and_base_url():
    settings = DicomWebAdapterSettings.model_validate(
        {
            "base_url": "https://pacs.example.invalid/dicom-web/",
            "return_tags": ["patientid", "00080060", "0008103E"],
        }
    )
    assert settings.base_url == "https://pacs.example.invalid/dicom-web"
    assert settings.return_tags == ["PatientID", "Modality", "SeriesDescription"]
    assert list(DicomWebAdapterSettings(base_url="https://pacs.example.invalid").return_tags) == list(
        DEFAULT_RETURN_TAGS
    )


# --- calls ----------------------------------------------------------------------


def test_search_studies_allowlists_tags_and_flattens_values(server, adapter):
    out = _call(adapter(), "search_studies")
    assert out["count"] == 2 and out["truncated"] is False and "note" not in out
    first = out["results"][0]
    assert first["study_uid"] == STUDY_1
    assert first["tags"] == {
        "PatientID": "SYN-PAT-001",
        "StudyDate": "20260115",
        "Modality": "MR",  # ModalitiesInStudy (00080061) stands in for Modality
        "StudyDescription": "Synthetic Brain MR",
        "NumberOfStudyRelatedInstances": "2",
    }
    encoded = json.dumps(out)
    for removed in ("DOE^JANE", "PatientName", "PatientBirthDate", "19700101", "7FE00010", "BulkDataURI"):
        assert removed not in encoded
    assert server.requests[-1] == ("/dicom-web/studies", {"limit": "51"})


def test_search_studies_maps_each_filter_to_qido(server, adapter):
    out = _call(adapter(), "search_studies", {"patient_id": "SYN-PAT-002"})
    assert out["count"] == 1 and out["results"][0]["study_uid"] == STUDY_2
    assert server.requests[-1][1]["PatientID"] == "SYN-PAT-002"

    out = _call(adapter(), "search_studies", {"modality": "mr"})
    assert out["count"] == 1 and out["results"][0]["study_uid"] == STUDY_1
    assert server.requests[-1][1]["ModalitiesInStudy"] == "MR"

    out = _call(adapter(), "search_studies", {"accession": "ACC-SYN-PAT-002"})
    assert out["count"] == 1 and out["results"][0]["study_uid"] == STUDY_2
    assert server.requests[-1][1]["AccessionNumber"] == "ACC-SYN-PAT-002"

    out = _call(adapter(), "search_studies", {"date_from": "20260101", "date_to": "20260131"})
    assert out["count"] == 1 and out["results"][0]["study_uid"] == STUDY_1
    assert server.requests[-1][1]["StudyDate"] == "20260101-20260131"

    _call(adapter(), "search_studies", {"date_from": "20260101"})
    assert server.requests[-1][1]["StudyDate"] == "20260101-"
    _call(adapter(), "search_studies", {"date_to": "20260131"})
    assert server.requests[-1][1]["StudyDate"] == "-20260131"


def test_limit_caps_results_and_says_when_cut(server, adapter):
    out = _call(adapter(), "search_studies", {"limit": 1})
    assert out["count"] == 1 and out["truncated"] is True and "note" in out
    assert server.requests[-1][1]["limit"] == "2"

    out = _call(adapter(max_results=1), "search_studies")
    assert out["count"] == 1 and out["truncated"] is True
    assert server.requests[-1][1]["limit"] == "2"

    out = _call(adapter(), "search_studies")
    assert out["count"] == 2 and out["truncated"] is False


def test_empty_qido_answer_204_is_an_empty_result(server, adapter):
    server.status = 204
    out = _call(adapter(), "search_studies")
    assert out == {"results": [], "count": 0, "truncated": False}


def test_series_and_instances_paths_and_envelopes(server, adapter):
    out = _call(adapter(), "series", {"study_uid": STUDY_1})
    assert server.requests[-1] == (f"/dicom-web/studies/{STUDY_1}/series", {"limit": "51"})
    assert out["count"] == 1
    series = out["results"][0]
    assert series["study_uid"] == STUDY_1 and series["series_uid"] == SERIES_1
    assert series["tags"] == {
        "PatientID": "SYN-PAT-001",
        "Modality": "MR",
        "SeriesDescription": "T1 Synthetic",
    }
    assert "DOE^JANE" not in json.dumps(out)

    out = _call(adapter(), "instances", {"study_uid": STUDY_1, "series_uid": SERIES_1})
    assert server.requests[-1] == (
        f"/dicom-web/studies/{STUDY_1}/series/{SERIES_1}/instances",
        {"limit": "51"},
    )
    assert out["count"] == 2
    instance = out["results"][0]
    assert instance["study_uid"] == STUDY_1
    assert instance["series_uid"] == SERIES_1
    assert instance["sop_instance_uid"] == SOP_1
    assert instance["tags"] == {"Modality": "MR"}


def test_metadata_is_filtered_and_never_returns_pixel_or_bulk_data(server, adapter):
    out = _call(adapter(), "metadata", {"study_uid": STUDY_1})
    assert server.requests[-1] == (f"/dicom-web/studies/{STUDY_1}/metadata", {})
    assert out["count"] == 2
    first = out["results"][0]
    assert first["sop_instance_uid"] == SOP_1
    assert first["tags"]["PatientID"] == "SYN-PAT-001"
    assert first["tags"]["StudyDescription"] == "Synthetic Brain MR"
    assert first["tags"]["SeriesDescription"] == "T1 Synthetic"
    # A selected tag whose entry carried InlineBinary comes back as None.
    assert first["tags"]["NumberOfStudyRelatedInstances"] is None
    encoded = json.dumps(out)
    for removed in ("7FE00010", "InlineBinary", "BulkDataURI", "DOE^JANE", "PatientName", "19700101"):
        assert removed not in encoded


def test_series_metadata_path_and_limit(server, adapter):
    out = _call(adapter(), "metadata", {"study_uid": STUDY_1, "series_uid": SERIES_1})
    assert server.requests[-1] == (f"/dicom-web/studies/{STUDY_1}/series/{SERIES_1}/metadata", {})
    assert out["count"] == 1
    assert out["results"][0]["series_uid"] == SERIES_1

    out = _call(adapter(), "metadata", {"study_uid": STUDY_1, "limit": 1})
    assert out["count"] == 1 and out["truncated"] is True and "note" in out


def test_max_output_chars_drops_whole_items_and_says_so(server, adapter):
    server.studies = [
        _study(
            f"1.2.826.0.1.3680043.8.498.200{i}",
            f"SYN-PAT-10{i}",
            "20260115",
            "MR",
            "Long synthetic description " * 12,
            "1",
        )
        for i in range(6)
    ]
    out = _call(adapter(max_output_chars=1000), "search_studies")
    assert 0 < out["count"] < 6
    assert out["truncated"] is True and "max_output_chars" in out["note"]
    assert len(json.dumps(out)) <= 1000


def test_max_response_bytes(server, adapter):
    with pytest.raises(AdapterError, match="max_response_bytes"):
        _call(adapter(max_response_bytes=100), "search_studies")


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "Not found"), (429, "rate limiting"), (500, "HTTP 500"), (401, "token_env")],
)
def test_server_errors_are_clear_and_do_not_repeat_the_server(server, adapter, status, message):
    server.status = status
    with pytest.raises(AdapterError, match=message) as caught:
        _call(adapter(), "search_studies")
    assert "detail from the server" not in str(caught.value)


def test_token_is_sent_when_configured(server, adapter, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "good-token")
    _call(adapter(token_env=TOKEN_ENV), "search_studies")
    assert server.auth_headers[-1] == "Bearer good-token"

    _call(adapter(), "search_studies")
    assert server.auth_headers[-1] is None


def test_a_refused_token_names_only_the_env_var(server, adapter, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "bad-token-value")
    server.status = 401
    with pytest.raises(AdapterError, match=TOKEN_ENV) as caught:
        _call(adapter(token_env=TOKEN_ENV), "search_studies")
    assert "bad-token-value" not in str(caught.value)


def test_an_unset_token_env_is_named(server, adapter, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    with pytest.raises(AdapterError, match=f"'{TOKEN_ENV}'"):
        _call(adapter(token_env=TOKEN_ENV), "search_studies")


def test_wrong_content_type_invalid_json_and_non_list_are_clear_errors(server, adapter):
    server.content_type = "text/html"
    with pytest.raises(AdapterError, match="Content-Type"):
        _call(adapter(), "search_studies")

    server.content_type = "application/dicom+json"
    server.body_override = b"not json"
    with pytest.raises(AdapterError, match="isn't JSON"):
        _call(adapter(), "search_studies")

    server.body_override = b'{"not": "a list"}'
    with pytest.raises(AdapterError, match="isn't a DICOM JSON list"):
        _call(adapter(), "search_studies")


def test_redirects_are_not_followed(server, adapter):
    server.redirect = True
    with pytest.raises(AdapterError, match="redirect"):
        _call(adapter(), "search_studies")
    assert all(path.startswith("/dicom-web/") for path, _ in server.requests)


def test_an_unreachable_server_is_a_clear_error():
    a = DicomWebAdapter(
        "imaging", DicomWebAdapterSettings(base_url="http://127.0.0.1:1/dicom-web")
    )
    try:
        with pytest.raises(AdapterError, match="Could not reach the DICOMweb server"):
            _call(a, "search_studies")
    finally:
        a.close()


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("series", {"study_uid": "../../admin"}),
        ("instances", {"study_uid": STUDY_1, "series_uid": "../../admin"}),
        ("metadata", {"study_uid": "not-a-uid"}),
        ("metadata", {"study_uid": STUDY_1, "series_uid": "1.2/../../x"}),
    ],
)
def test_invalid_uids_are_refused_before_any_request(server, adapter, tool, args):
    with pytest.raises(AdapterError, match="must be a DICOM UID"):
        _call(adapter(), tool, args)
    assert server.requests == []


def test_served_through_the_mcp_server_and_audited(server, tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "good-token")
    audit = tmp_path / "audit.log"
    app = Legacy2McpApp(
        Legacy2McpConfig.model_validate(
            {
                "security": {"audit": {"path": str(audit)}},
                "adapters": [
                    {
                        "id": "imaging",
                        "type": "dicomweb",
                        "config": {"base_url": server.base_url, "token_env": TOKEN_ENV},
                    }
                ],
            }
        )
    )
    try:
        out = asyncio.run(
            app._dispatch(
                "imaging_search_studies",
                {"patient_id": "SYN-PAT-001", "accession": "ACC-SYN-PAT-001", "modality": "MR"},
            )
        )
        assert json.loads(out[0].text)["count"] == 1
        with pytest.raises(Exception, match="schema validation"):
            asyncio.run(app._dispatch("imaging_search_studies", {"patient_id": "x", "url": "https://elsewhere.invalid"}))
        with pytest.raises(Exception, match="schema validation"):
            asyncio.run(app._dispatch("imaging_series", {"study_uid": "../../admin"}))
    finally:
        app.close()
    log = audit.read_text()
    entries = [json.loads(line) for line in log.splitlines()]
    assert [entry["event"] for entry in entries][:2] == ["tool_call_start", "tool_call_success"]
    assert "SYN-PAT-001" not in log
    assert "ACC-SYN-PAT-001" not in log
    assert "good-token" not in log
    start = next(entry for entry in entries if entry["event"] == "tool_call_start")
    assert start["arguments"]["patient_id"] != "SYN-PAT-001"
    assert start["arguments"]["accession"] != "ACC-SYN-PAT-001"
    assert start["arguments"]["modality"] == "MR"


# --- legacy2mcp init <url> ----------------------------------------------------------


def _site(pages: dict[str, detect.Response]):
    asked = []

    def fetch(url: str):
        asked.append(url)
        return pages.get(url, detect.Response(404, "text/html", b"<html>not found</html>"))

    return fetch, asked


def test_detect_recognises_a_dicomweb_base_url_by_probing_it():
    probe = "https://pacs.example.invalid/dicom-web/studies?limit=1"
    fetch, asked = _site({probe: detect.Response(200, "application/dicom+json", b"[]")})
    found = detect.detect("https://pacs.example.invalid/dicom-web/", fetch=fetch)
    assert (found.kind, found.value) == ("dicomweb", "https://pacs.example.invalid/dicom-web")
    assert probe in asked
    assert all(url.startswith("https://pacs.example.invalid/") for url in asked)


def test_detect_only_probes_dicomweb_for_a_dicomweb_suffix():
    fetch, asked = _site({})
    with pytest.raises(detect.DetectError, match="isn't a WSDL"):
        detect.detect("https://pacs.example.invalid/other-app", fetch=fetch)
    assert not any("/studies?limit=1" in url for url in asked)


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("application/dicom+json", b"[]", True),
        ("application/dicom+json; charset=utf-8", b'[{"0020000D": {"vr": "UI"}}]', True),
        ("application/json", b"[]", False),
        ("application/dicom+json", b"{}", False),
        ("application/dicom+json", b"not json", False),
    ],
)
def test_looks_like_dicomweb_json(content_type, body, expected):
    assert detect.looks_like_dicomweb_json(content_type, body) is expected


def test_init_writes_a_dicomweb_config_and_lists_tools(tmp_path, capsys, monkeypatch):
    probe = "https://pacs.example.invalid/dicom-web/studies?limit=1"
    fetch, _ = _site({probe: detect.Response(200, "application/dicom+json", b"[]")})
    original = detect.detect
    monkeypatch.setattr(detect, "detect", lambda target: original(target, fetch=fetch))
    out = tmp_path / "config.yaml"
    main(["init", "https://pacs.example.invalid/dicom-web", "--out", str(out), "--no-html-report", "--no-chat"])
    err = capsys.readouterr().err
    assert "Detected: DICOMweb" in err
    assert "Read-only tools:" in err
    for name in ("imaging_search_studies", "imaging_series", "imaging_instances", "imaging_metadata"):
        assert f"  - {name}  (read-only)" in err
    text = out.read_text(encoding="utf-8")
    assert "token_env" in text and "return_tags" in text
    config = load_config(str(out))
    adapter_config = config.adapters[0]
    assert adapter_config.type == "dicomweb" and adapter_config.id == "imaging"
    settings = adapter_config.dicomweb_settings()
    assert settings.base_url == "https://pacs.example.invalid/dicom-web"
    assert list(settings.return_tags) == list(DEFAULT_RETURN_TAGS)
    assert settings.max_results == 50

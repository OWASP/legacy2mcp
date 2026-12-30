from __future__ import annotations

import json

import pytest

from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.har import contract_from_har

SECRET = "Bearer SHOULD_NOT_LEAK_abc123"


def _entry(method, url, *, status=200, headers=None, body=None):
    request = {"method": method, "url": url, "headers": headers or []}
    if body is not None:
        request["postData"] = {"mimeType": "application/json", "text": json.dumps(body)}
    return {"request": request, "response": {"status": status}}


def _write_har(tmp_path, entries):
    path = tmp_path / "capture.har"
    path.write_text(json.dumps({"log": {"entries": entries}}))
    return str(path)


def test_path_templating_groups_numeric_segments(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/orders/123"),
        _entry("GET", "https://api.example.com/orders/456"),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    assert len(contract.operations) == 1
    op = contract.operations[0]
    assert op.path == "/orders/{orderId}"
    assert op.fields[0].name == "orderId"
    assert op.fields[0].location == "path"


def test_error_codes_collected_across_samples(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/orders/1", status=200),
        _entry("GET", "https://api.example.com/orders/2", status=404),
        _entry("GET", "https://api.example.com/orders/3", status=500),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    assert contract.operations[0].error_codes == ["404", "500"]


def test_everything_is_low_confidence_and_needs_review(tmp_path):
    entries = [_entry("GET", "https://api.example.com/widgets")]
    contract = contract_from_har(_write_har(tmp_path, entries))
    op = contract.operations[0]
    assert op.confidence == "low"
    assert op.needs_review is True


def test_header_value_never_persisted_only_a_note(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/secure", headers=[{"name": "Authorization", "value": SECRET}])
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    rendered = contract.model_dump_json()
    assert SECRET not in rendered
    op = contract.operations[0]
    assert any("authorization" in note.lower() for note in op.notes)


def test_body_field_value_never_persisted_except_as_gated_enum(tmp_path):
    entries = [_entry("POST", "https://api.example.com/orders", body={"total": 42.5, "note": "a one-off secret-ish note"})]
    contract = contract_from_har(_write_har(tmp_path, entries))
    # Exclude generated_at so timestamp seconds/microseconds (e.g. 42.546839)
    # cannot collide with the sample numeric value.
    rendered = contract.model_dump_json(exclude={"generated_at"})
    assert "42.5" not in rendered
    assert "secret-ish" not in rendered


def test_single_sample_never_produces_a_spurious_enum(tmp_path):
    # Regression: with only 1-2 samples, every field trivially has "few
    # distinct values" -- that must NOT be treated as a real closed set.
    entries = [_entry("POST", "https://api.example.com/orders", body={"total": 9.99})]
    contract = contract_from_har(_write_har(tmp_path, entries))
    total_field = next(f for f in contract.operations[0].fields if f.name == "total")
    assert total_field.enum is None


def test_enum_emerges_once_enough_samples_repeat_a_small_set(tmp_path):
    entries = [
        _entry("GET", f"https://api.example.com/orders?status={s}")
        for s in ["open", "closed", "open", "pending", "closed"]
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    status_field = next(f for f in contract.operations[0].fields if f.name == "status")
    assert status_field.enum == ["closed", "open", "pending"]


def test_required_only_when_present_in_every_sample(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/search?q=a&page=1"),
        _entry("GET", "https://api.example.com/search?q=b"),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    by_name = {f.name: f for f in contract.operations[0].fields}
    assert by_name["q"].required is True
    assert by_name["page"].required is False


def test_non_get_method_is_write(tmp_path):
    entries = [_entry("DELETE", "https://api.example.com/orders/1")]
    contract = contract_from_har(_write_har(tmp_path, entries))
    assert contract.operations[0].side_effect == "write"


def test_extra_redact_header_produces_a_note(tmp_path):
    entries = [_entry("GET", "https://api.example.com/x", headers=[{"name": "X-Internal-Trace", "value": "abc"}])]
    contract = contract_from_har(_write_har(tmp_path, entries), extra_sensitive_headers=frozenset({"x-internal-trace"}))
    assert any("x-internal-trace" in note.lower() for note in contract.operations[0].notes)


def test_rejects_non_har_json(tmp_path):
    path = tmp_path / "notahar.json"
    path.write_text(json.dumps({"foo": "bar"}))
    with pytest.raises(ContractError):
        contract_from_har(str(path))


def test_missing_file_raises(tmp_path):
    with pytest.raises(ContractError):
        contract_from_har(str(tmp_path / "nope.har"))


def test_field_type_covers_every_sample_not_just_one(tmp_path):
    entries = [
        _entry("POST", "https://api.example.com/cart?q=10", body={"qty": 2.5, "note": 1}),
        _entry("POST", "https://api.example.com/cart?q=shoes", body={"qty": 1, "note": "gift"}),
        _entry("POST", "https://api.example.com/cart?q=7", body={"qty": 3, "note": 2}),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    by_name = {f.name: f for f in contract.operations[0].fields}
    assert by_name["q"].type == "string"
    assert by_name["qty"].type == "number"
    assert by_name["note"].type == "string"


def test_null_samples_do_not_decide_the_field_type(tmp_path):
    entries = [
        _entry("POST", "https://api.example.com/cart", body={"qty": None, "note": None}),
        _entry("POST", "https://api.example.com/cart", body={"qty": 3, "note": None}),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    by_name = {f.name: f for f in contract.operations[0].fields}
    assert by_name["qty"].type == "integer"
    assert by_name["note"].type == "string"


def test_repeated_query_key_counts_once_per_request(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/items?tag=a&tag=b"),
        _entry("GET", "https://api.example.com/items?tag=c"),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    tag = next(f for f in contract.operations[0].fields if f.name == "tag")
    assert tag.required is True
    assert tag.description == "Observed in 2/2 sampled request(s)."


def test_one_request_with_a_repeated_key_never_produces_an_enum(tmp_path):
    entries = [_entry("GET", "https://api.example.com/items?status=open&status=open&status=closed")]
    contract = contract_from_har(_write_har(tmp_path, entries))
    status = next(f for f in contract.operations[0].fields if f.name == "status")
    assert status.enum is None
    assert "closed" not in contract.model_dump_json()


def test_key_in_query_and_body_counts_once_per_request(tmp_path):
    entries = [
        _entry("POST", "https://api.example.com/orders?id=1", body={"id": 1}),
        _entry("POST", "https://api.example.com/orders?id=2", body={"id": 2}),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    by_name = {f.name: f for f in contract.operations[0].fields}
    assert by_name["id"].required is True
    assert by_name["id"].description == "Observed in 2/2 sampled request(s)."


def test_query_keys_without_a_value_are_kept(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/search?q=&debug"),
        _entry("GET", "https://api.example.com/search?q=shoes&debug"),
        _entry("GET", "https://api.example.com/search?q=10&debug"),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    by_name = {f.name: f for f in contract.operations[0].fields}
    assert by_name["q"].required is True
    assert by_name["q"].description == "Observed in 3/3 sampled request(s)."
    assert by_name["debug"].location == "query"
    assert by_name["debug"].required is True
    assert by_name["debug"].type == "string"
    assert by_name["debug"].enum is None


def test_empty_query_values_do_not_decide_the_field_type(tmp_path):
    entries = [
        _entry("GET", "https://api.example.com/items?limit="),
        _entry("GET", "https://api.example.com/items?limit=10"),
        _entry("GET", "https://api.example.com/items?limit=20"),
    ]
    contract = contract_from_har(_write_har(tmp_path, entries))
    limit = next(f for f in contract.operations[0].fields if f.name == "limit")
    assert limit.type == "integer"
    assert limit.required is True

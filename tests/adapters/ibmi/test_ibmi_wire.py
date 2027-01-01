import re

import pytest

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.ibmi.adapter import _build_xml, _parse_xml, _schema, _validate_value
from legacy2mcp.adapters.ibmi.settings import IbmiOperationSettings, IbmiParameterSettings


def test_program_xml_uses_allowlisted_call_and_escapes_text():
    op = IbmiOperationSettings.model_validate({"name": "find", "library": "DATA", "program": "FINDC", "read_only": True, "parameters": [{"name": "code", "type": "varchar(20)", "direction": "in"}, {"name": "result", "type": "packed(9,2)", "direction": "out"}]})
    xml = _build_xml(op, {"CODE": "A&B"}).decode()
    assert '<pgm name="FINDC" lib="DATA">' in xml
    assert 'io="in"' in xml and 'varying="on"' in xml
    assert "A&amp;B" in xml and "<cmd" not in xml and "<sql" not in xml and "<sh" not in xml


def test_service_program_xml_has_func_and_fixed_request_settings_are_not_xml_config():
    op = IbmiOperationSettings.model_validate({"name": "calc", "library": "ORDERS", "service_program": "UTIL", "procedure": "TOTAL", "parameters": [{"name": "qty", "type": "int", "direction": "in"}]})
    xml = _build_xml(op, {"QTY": 4}).decode()
    assert '<pgm name="UTIL" lib="ORDERS" func="TOTAL">' in xml
    assert 'type="10i0"' in xml and ">4</data>" in xml


def _operation(parameters):
    return IbmiOperationSettings.model_validate({
        "name": "map_values", "library": "DATA", "program": "MAPVAL", "read_only": True,
        "parameters": parameters,
    })


def test_response_mapping_keeps_original_positions_and_returns_multiple_outputs():
    operation = _operation([
        {"name": "INPUT", "type": "char(5)", "direction": "in"},
        {"name": "FIRST", "type": "packed(5,2)", "direction": "out"},
        {"name": "SECOND", "type": "int", "direction": "out"},
        {"name": "LAST", "type": "varchar(5)", "direction": "out"},
    ])
    response = b"""<script><pgm name='MAPVAL' lib='DATA'>
      <parm io='in'><data type='5A' var='INPUT'>ignored</data></parm>
      <parm io='out'><data type='5p2' var='FIRST'>-999.99</data></parm>
      <parm io='out'><data type='10i0' var='SECOND'>214</data></parm>
      <parm io='out'><data type='5A' var='LAST' varying='on'>done</data></parm>
    </pgm></script>"""
    assert _parse_xml(response, operation) == {"FIRST": "-999.99", "SECOND": 214, "LAST": "done"}


def test_response_mapping_returns_both_parameters():
    operation = _operation([
        {"name": "VALUE", "type": "packed(5,2)", "direction": "both"},
        {"name": "RESULT", "type": "int", "direction": "out"},
    ])
    response = b"<script><pgm><parm><data>12.30</data></parm><parm><data>-4</data></parm></pgm></script>"
    assert _parse_xml(response, operation) == {"VALUE": "12.30", "RESULT": -4}


def test_response_identity_is_checked_when_attributes_are_present():
    operation = _operation([])
    assert _parse_xml(b"<script><pgm name='MAPVAL' lib='DATA'/></script>", operation) == {}
    assert _parse_xml(b"<script><pgm/></script>", operation) == {}
    for response in (
        b"<script><pgm name='OTHER' lib='DATA'/></script>",
        b"<script><pgm name='MAPVAL' lib='OTHER'/></script>",
    ):
        with pytest.raises(AdapterError, match="identity did not match"):
            _parse_xml(response, operation)


def test_service_program_response_identity_checks_optional_function():
    operation = IbmiOperationSettings.model_validate({
        "name": "calculate", "library": "ORDERS", "service_program": "ORDERUTIL",
        "procedure": "TOTAL", "parameters": [],
    })
    assert _parse_xml(b"<script><pgm name='ORDERUTIL' lib='ORDERS' func='TOTAL'/></script>", operation) == {}
    assert _parse_xml(b"<script><pgm name='ORDERUTIL'/></script>", operation) == {}
    with pytest.raises(AdapterError, match="procedure identity did not match"):
        _parse_xml(b"<script><pgm name='ORDERUTIL' lib='ORDERS' func='OTHER'/></script>", operation)


@pytest.mark.parametrize("params", [
    b"",
    b"<parm><data>1</data></parm><parm><data>2</data></parm>",
])
def test_response_parameter_count_must_match_configuration(params):
    operation = _operation([{"name": "ONLY", "type": "int", "direction": "out"}])
    with pytest.raises(AdapterError, match="different number of parameters"):
        _parse_xml(b"<script><pgm>" + params + b"</pgm></script>", operation)


def test_unconfigured_procedure_return_is_rejected():
    operation = _operation([])
    response = b"<script><pgm><return><data type='10i0'>0</data></return></pgm></script>"
    with pytest.raises(AdapterError, match="unsupported operation return value"):
        _parse_xml(response, operation)


def test_malformed_xml_and_invalid_output_value_are_adapter_errors():
    operation = _operation([{"name": "VALUE", "type": "int", "direction": "out"}])
    with pytest.raises(AdapterError, match="malformed or unsafe XML"):
        _parse_xml(b"<script>", operation)
    with pytest.raises(AdapterError, match="invalid value.*VALUE"):
        _parse_xml(b"<script><pgm><parm><data>not-int</data></parm></pgm></script>", operation)


def test_dtd_and_entity_xml_is_rejected():
    operation = _operation([])
    payload = b"<!DOCTYPE script [<!ENTITY x SYSTEM 'file:///etc/passwd'>]><script>&x;</script>"
    with pytest.raises(AdapterError, match="malformed or unsafe XML"):
        _parse_xml(payload, operation)


def test_multiple_pgm_responses_are_rejected():
    operation = _operation([])
    payload = b"<script><pgm/><pgm/></script>"
    with pytest.raises(AdapterError, match="unexpected response"):
        _parse_xml(payload, operation)


def test_nested_xmlservice_error_keeps_id_but_omits_joblog_text():
    operation = _operation([])
    response = b"<script><error><details><messageId>MCH3601</messageId><joblog>secret path /QSYS</joblog></details></error></script>"
    with pytest.raises(AdapterError, match="MCH3601") as exc:
        _parse_xml(response, operation)
    assert "secret path" not in str(exc.value)


def test_nested_xmlservice_numeric_error_code_is_preserved_safely():
    operation = _operation([])
    response = b"<script><error><details><errnoxml>1301050</errnoxml><xmlerrmsg>IPC timeout busy</xmlerrmsg></details></error></script>"
    with pytest.raises(AdapterError, match="1301050") as exc:
        _parse_xml(response, operation)
    assert "IPC timeout busy" not in str(exc.value)


@pytest.mark.parametrize("kind", ["packed", "zoned"])
def test_decimal_schema_and_values_cover_precision_boundaries(kind):
    parameter = IbmiParameterSettings.model_validate({"name": "AMOUNT", "type": f"{kind}(5,2)"})
    schema = _schema(parameter)
    assert schema["type"] == "string"
    assert re.fullmatch(schema["pattern"], "-999.99")
    assert re.fullmatch(schema["pattern"], "999.99")
    assert _validate_value(parameter, "-999.99") == "-999.99"
    assert _validate_value(parameter, "999.99") == "999.99"
    with pytest.raises(AdapterError):
        _validate_value(parameter, "1000.00")
    with pytest.raises(AdapterError):
        _validate_value(parameter, "1.001")


def test_decimal_inputs_reject_float_to_prevent_precision_loss():
    parameter = IbmiParameterSettings.model_validate({"name": "AMOUNT", "type": "packed(8,4)"})
    with pytest.raises(AdapterError, match="decimal string"):
        _validate_value(parameter, 0.1)
    assert _validate_value(parameter, "0.1000") == "0.1000"


def test_zero_scale_negative_values_and_custom_decimal_description():
    parameter = IbmiParameterSettings.model_validate({
        "name": "COUNT", "type": "zoned(3,0)", "description": "Configured quantity.",
    })
    schema = _schema(parameter)
    assert schema["type"] == "string"
    assert "Exact decimal string" in schema["description"]
    assert "Configured quantity." in schema["description"]
    assert _validate_value(parameter, "-999") == "-999"
    assert _validate_value(parameter, "999") == "999"
    assert _validate_value(parameter, "0") == "0"
    with pytest.raises(AdapterError):
        _validate_value(parameter, "1000")
    with pytest.raises(AdapterError):
        _validate_value(parameter, "1.0")

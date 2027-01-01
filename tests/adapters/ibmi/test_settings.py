import pytest
from pydantic import ValidationError

from legacy2mcp.adapters.ibmi.settings import IbmiAdapterSettings


def base(**extra):
    return {"endpoint_url": "https://ibmi.example/cgi-bin/xmlcgi.pgm", "username_env": "IBMI_USER", "password_env": "IBMI_PASS", **extra}


def test_valid_and_safe_defaults():
    settings = IbmiAdapterSettings.model_validate(base(programs=[{"name": "read_one", "library": "DATA", "program": "GETONE", "read_only": True, "parameters": [{"name": "key", "type": "char(10)"}]}]))
    assert settings.allow_write_operations is False
    assert settings.programs[0].read_only is True


@pytest.mark.parametrize("url", ["http://example.com/cgi-bin/xmlcgi.pgm", "https://u:p@host/path", "https://host/path?q=x"])
def test_rejects_unsafe_endpoint(url):
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(endpoint_url=url))


def test_loopback_http_allowed_and_extra_rejected():
    assert IbmiAdapterSettings.model_validate(base(endpoint_url="http://127.0.0.1:1234/xmlcgi.pgm"))
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(unrecognized=True))


@pytest.mark.parametrize("url", [
    "http://localhost/cgi-bin/xmlcgi.pgm",
    "http://localhost:8080/cgi-bin/xmlcgi.pgm",
    "http://127.0.0.1/cgi-bin/xmlcgi.pgm",
])
def test_http_loopback_endpoints_are_allowed(url):
    assert IbmiAdapterSettings.model_validate(base(endpoint_url=url)).endpoint_url == url


def test_ipv6_loopback_is_valid_https_and_not_an_http_exception():
    assert IbmiAdapterSettings.model_validate(base(endpoint_url="https://[::1]:8443/xmlcgi.pgm"))
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(endpoint_url="http://[::1]:8080/xmlcgi.pgm"))


@pytest.mark.parametrize("url", [
    "https://bad host.example/xmlcgi.pgm",
    "https://bad..example/xmlcgi.pgm",
    "https://-bad.example/xmlcgi.pgm",
    "https://bad_.example/xmlcgi.pgm",
    "https://[::1/xmlcgi.pgm",
    "https://::1/xmlcgi.pgm",
    "https://host:abc/xmlcgi.pgm",
    "https://host:0/xmlcgi.pgm",
    "https://host:65536/xmlcgi.pgm",
    "https://host/path with space",
    "https://host/path?",
    "https://host/path#",
    "https://@host/xmlcgi.pgm",
    "https://host\\evil/xmlcgi.pgm",
])
def test_rejects_malformed_or_ambiguous_endpoint_url(url):
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(endpoint_url=url))


def test_non_loopback_http_and_localhost_lookalikes_are_rejected():
    for url in ("http://localhost.example/xmlcgi.pgm", "http://127.0.0.2/xmlcgi.pgm", "http://localhost./xmlcgi.pgm"):
        with pytest.raises(ValidationError):
            IbmiAdapterSettings.model_validate(base(endpoint_url=url))


@pytest.mark.parametrize("kind", ["packed(64,2)", "zoned(4,5)", "packed(4,2)junk", "char(0)"])
def test_rejects_invalid_types(kind):
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(programs=[{"name": "t", "library": "LIB", "program": "PGM", "parameters": [{"name": "x", "type": kind}]}]))


def test_duplicate_tool_and_parameter_names_rejected():
    item = {"name": "same", "library": "LIB", "program": "PGM", "parameters": [{"name": "x", "type": "int"}, {"name": "x", "type": "int"}]}
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(programs=[item]))
    item["parameters"] = []
    with pytest.raises(ValidationError):
        IbmiAdapterSettings.model_validate(base(programs=[item], procedures=[{**item, "program": None, "service_program": "SRV", "procedure": "FUNC"}]))

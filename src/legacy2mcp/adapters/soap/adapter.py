"""
SOAP/WSDL adapter.

Points at a WSDL URL, introspects every operation on every port/binding,
and turns each one into an MCP ToolDefinition with a real JSON Schema
(built by schema.xsd_to_jsonschema). At invoke time it validates the
LLM-supplied arguments against that schema (safety net #1), calls the
underlying SOAP operation via zeep (a mature, widely used SOAP client),
and serializes the zeep response into plain JSON-safe Python.

Safety defaults:
  - Operations are name-sniffed for write-like verbs (Create, Update,
    Delete, Cancel, Void, Submit, ...). Exposing these requires
    `allow_write_operations: true` in config -- an adapter is
    read-only by default, matching the "no arbitrary writes without
    an explicit opt-in" posture the rest of legacy2mcp uses for DB
    access (see docs/roadmap.md for the DB adapter's own allowlist).
  - `operation_policy` (#241) decides which operations are candidates
    at all: `heuristic` (default) considers every operation, narrowed
    by a non-empty `include_operations`; `allowlist` considers only
    the exact, case-sensitive `include_operations` names. The allowlist
    only narrows -- `exclude_operations` is a veto in both modes, and a
    listed write-looking operation still needs
    `allow_write_operations: true`.
  - SOAP faults are caught and re-raised as AdapterError with the
    fault string, never as a raw stack trace leaking transport
    internals to the caller.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import zeep
from zeep.exceptions import Fault, TransportError
from zeep.helpers import serialize_object
from zeep.loader import parse_xml
from zeep.proxy import ServiceProxy
from zeep.transports import Transport
from zeep.wsdl.bindings.soap import SoapBinding

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.config import (
    BasicAuthConfig,
    OAuth2AuthConfig,
    SoapAdapterSettings,
    has_malformed_operation_name_characters,
)
from legacy2mcp.discovery.heuristics import looks_like_write as _looks_like_write
from legacy2mcp.oauth2 import OAuth2BearerAuth
from legacy2mcp.schema.xsd_attributes import (
    InputAttributes,
    UnsupportedAttributeError,
    XsdAttributes,
    fill_fixed,
)
from legacy2mcp.schema.xsd_choices import (
    ChoiceError,
    UnsupportedChoiceError,
    choice_notes,
    input_problems,
    prepare_arguments,
)
from legacy2mcp.schema.xsd_enumerations import XsdEnumerations
from legacy2mcp.schema.xsd_to_jsonschema import operation_input_schema, operation_output_schema

logger = logging.getLogger("legacy2mcp.soap")

# Why an operation is not exposed, as reported by `inspect` (#241). The
# keys are stable identifiers; the labels are what the CLI prints.
HIDDEN_REASON_LABELS = {
    "malformed_name": "malformed operation name (control/format characters)",
    "excluded": "excluded by exclude_operations",
    "not_in_allowlist": "not in allowlist",
    "not_in_include_operations": "not in include_operations",
    "write_looking": "write-looking, allow_write_operations is false",
    "unsupported_attribute": "a required XML attribute can't be a tool argument",
    "unsupported_choice": "an xsd:choice in it can't be sent reliably",
    "not_exposed": "could not be exposed (see warnings above)",
}


class _OrderedWssePlugins(list[Any]):
    """Keep Zeep plugin order and support its single-object response hook."""

    def verify(self, envelope: Any) -> Any:
        for plugin in self:
            plugin.verify(envelope)
        return envelope


class SoapAdapter(BaseAdapter):
    adapter_type = "soap"

    def __init__(self, adapter_id: str, settings: SoapAdapterSettings):
        super().__init__(adapter_id, settings.model_dump())
        self.settings = settings
        self._client: zeep.Client | None = None
        self._session: Any | None = None
        self._oauth_auth: OAuth2BearerAuth | None = None
        # tool name -> (service_name, port_name, operation_name, single_output_field)
        self._tool_index: dict[str, tuple[str, str, str, str | None]] = {}
        # (service_name, port_name) -> ServiceProxy bound to service_address
        self._service_overrides: dict[tuple[str, str], Any] = {}
        self._enumerations = XsdEnumerations()
        self._attributes = XsdAttributes()
        # tool name -> zeep type of the operation's input
        self._input_types: dict[str, Any] = {}
        # operation name -> which part of its input can't be sent, and why
        self._input_notes: dict[str, list[str]] = {}
        # operation name -> its reason in HIDDEN_REASON_LABELS
        self._refused_operations: dict[str, str] = {}
        # Operation names seen in the WSDL (deduplicated, WSDL order) and
        # the subset discover_tools() actually exposed; both feed the
        # `inspect` report (#241). None until the WSDL has been read.
        self._operation_names: list[str] | None = None
        self._exposed_operations: list[str] | None = None

    def _get_client(self) -> zeep.Client:
        if self._client is not None:
            return self._client

        import requests

        self._validate_password_text_wsdl_url()
        if self._uses_password_text():

            class PasswordTextSafeSession(requests.Session):
                def get_redirect_target(self, response: Any) -> str | None:
                    target = super().get_redirect_target(response)
                    if target:
                        destination = urljoin(response.url, target)
                        if urlparse(destination).scheme.lower() == "http":
                            raise AdapterError(
                                "SOAP WS-Security PasswordText refuses an HTTPS-to-HTTP "
                                "redirect."
                            )
                    return target

            session = PasswordTextSafeSession()
        else:
            session = requests.Session()
        try:
            if isinstance(self.settings.auth, BasicAuthConfig):
                from requests.auth import HTTPBasicAuth

                session.auth = HTTPBasicAuth(
                    self.settings.auth.username, self.settings.auth.resolve_password()
                )
            elif isinstance(self.settings.auth, OAuth2AuthConfig):
                self._oauth_auth = OAuth2BearerAuth(self.settings.auth)
                session.auth = self._oauth_auth

            if self.settings.tls is not None:
                session.cert, session.verify = self.settings.tls.resolve()

            transport = Transport(session=session, timeout=self.settings.timeout_seconds)
            if self._verifies_response_signatures():
                original_post_xml = transport.post_xml

                def post_xml_with_signed_response_required(
                    address: str, envelope: Any, headers: Any
                ) -> Any:
                    response = original_post_xml(address, envelope, headers)
                    if response.status_code in (201, 202) and not response.content:
                        raise AdapterError(
                            "SOAP response signature verification requires a signed "
                            "response body; the service returned an empty response."
                        )
                    return response

                transport.post_xml = post_xml_with_signed_response_required
            # zeep drops enumeration values while parsing, so keep the documents
            # it loads (the WSDL and every import) to read them from.
            documents: list[bytes] = []
            original_load = transport.load

            def load_and_keep(url: str) -> bytes:
                content = original_load(url)
                documents.append(content)
                return content

            transport.load = load_and_keep
            client = zeep.Client(
                self.settings.wsdl_url,
                transport=transport,
                wsse=self._build_wsse(),
            )
            transport.load = original_load
            roots = [parse_xml(doc, transport) for doc in documents]
            enumerations = XsdEnumerations(roots)
            attributes = XsdAttributes(roots)
            self._validate_password_text_service_urls(client)
            overrides = self._build_service_overrides(client)
        except Exception:
            session.close()
            self._oauth_auth = None
            raise

        self._session = session
        self._client = client
        self._service_overrides = overrides
        self._enumerations = enumerations
        self._attributes = attributes
        return self._client

    def _build_service_overrides(self, client: zeep.Client) -> dict[tuple[str, str], Any]:
        if not self.settings.service_address:
            return {}
        overrides: dict[tuple[str, str], Any] = {}
        for service_name, service in client.wsdl.services.items():
            for port_name, port in service.ports.items():
                binding = getattr(port, "binding", None)
                if not isinstance(binding, SoapBinding):
                    continue
                try:
                    proxy = client.create_service(
                        binding.name, self.settings.service_address
                    )
                except ValueError:
                    # A WSDL can define the binding in an imported document.
                    # client.create_service only looks in the root WSDL's
                    # bindings, so bind the resolved port binding directly.
                    try:
                        proxy = ServiceProxy(
                            client, binding, address=self.settings.service_address
                        )
                    except Exception as exc:
                        raise AdapterError(
                            f"Could not apply SOAP service_address to binding "
                            f"'{binding.name}': {exc}"
                        ) from exc
                except Exception as exc:
                    raise AdapterError(
                        f"Could not apply SOAP service_address to binding "
                        f"'{binding.name}': {exc}"
                    ) from exc
                overrides[(service_name, port_name)] = proxy
        return overrides

    def _effective_service_address(self, port: Any) -> str:
        if self.settings.service_address and isinstance(
            getattr(port, "binding", None), SoapBinding
        ):
            return self.settings.service_address
        return port.binding_options.get("address", "")

    def _build_wsse(self) -> Any | None:
        plugins: list[Any] = []
        token = self.settings.wsse.username_token
        if token is not None:
            from zeep.wsse.username import UsernameToken

            plugins.append(
                UsernameToken(
                    token.username,
                    token.resolve_password(),
                    use_digest=token.digest,
                )
            )

        signature = self.settings.wsse.signature
        if signature is not None:
            plugins.append(self._build_signature())

        if not plugins:
            return None
        if len(plugins) == 1:
            return plugins[0]
        return _OrderedWssePlugins(plugins)

    def _build_signature(self) -> Any:
        settings = self.settings.wsse.signature
        if settings is None:  # pragma: no cover - guarded by caller
            raise AdapterError("SOAP WS-Security Signature is not configured.")

        try:
            import xmlsec
            from zeep import ns
            from zeep.utils import detect_soap_env
            from zeep.wsse import utils
            from zeep.wsse.signature import (
                MemorySignature,
                _make_verify_key,
                _verify_envelope_with_key,
            )
        except ImportError as exc:
            raise AdapterError(
                "SOAP WS-Security Signature requires the optional 'wsse' extra and "
                "its native xmlsec libraries. Install legacy2mcp[wsse]; see "
                "docs/configuration.md for platform requirements."
            ) from exc

        key_path, cert_path, key_password, response_cert_path = settings.resolve()
        try:
            key_data = Path(key_path).read_bytes()
            cert_data = Path(cert_path).read_bytes()
        except OSError as exc:  # file existence was checked during resolve()
            raise AdapterError(
                "Could not read the SOAP WS-Security signing material."
            ) from exc

        response_cert_data: bytes | None = None
        try:
            if response_cert_path is not None:
                response_cert_data = Path(response_cert_path).read_bytes()
                _make_verify_key(response_cert_data)
        except Exception as exc:
            raise AdapterError(
                "Could not load the SOAP WS-Security service response certificate."
            ) from exc

        effective_key_password = key_password or ""
        try:
            signing_key = xmlsec.Key.from_memory(
                key_data,
                xmlsec.KeyFormat.PEM,
                effective_key_password,
            )
            signing_key.load_cert_from_memory(cert_data, xmlsec.KeyFormat.PEM)
            signing_context = xmlsec.SignatureContext()
            signing_context.key = signing_key
            challenge = b"legacy2mcp SOAP signing material check"
            challenge_signature = signing_context.sign_binary(
                challenge,
                xmlsec.Transform.RSA_SHA256,
            )
            verification_context = xmlsec.SignatureContext()
            verification_context.key = xmlsec.Key.from_memory(
                cert_data,
                xmlsec.KeyFormat.CERT_PEM,
                None,
            )
            verification_context.verify_binary(
                challenge,
                xmlsec.Transform.RSA_SHA256,
                challenge_signature,
            )
        except Exception as exc:
            raise AdapterError(
                "Could not load the SOAP WS-Security signing material. Check the "
                "signing key password and that the signing key matches its certificate."
            ) from exc

        verify_response = settings.verify_response_signature
        timestamp_ttl = settings.timestamp_ttl_seconds
        require_response_timestamp = settings.require_response_timestamp
        response_clock_skew = dt.timedelta(
            seconds=settings.response_timestamp_clock_skew_seconds
        )

        def unsigned_fault_message(envelope: Any) -> str | None:
            try:
                if envelope.findall(f".//{{{ns.DS}}}Signature"):
                    return None
                soap_env = detect_soap_env(envelope)
                if soap_env not in {ns.SOAP_ENV_11, ns.SOAP_ENV_12}:
                    return None
                if envelope.tag != f"{{{soap_env}}}Envelope":
                    return None
                bodies = envelope.findall(f"{{{soap_env}}}Body")
                if len(bodies) != 1:
                    return None
                faults = bodies[0].findall(f"{{{soap_env}}}Fault")
                if len(faults) != 1:
                    return None
                fault = faults[0]
                if soap_env == ns.SOAP_ENV_12:
                    reason_nodes = fault.findall(
                        f"./{{{soap_env}}}Reason/{{{soap_env}}}Text"
                    )
                else:
                    reason_nodes = fault.findall("./faultstring")
                reasons = [
                    " ".join(" ".join(node.itertext()).split())
                    for node in reason_nodes
                ]
                reason = " ".join(item for item in reasons if item)
                return reason[:500] or "no fault reason supplied"
            except Exception:
                return None

        def parse_timestamp(value: str | None) -> dt.datetime:
            if not value:
                raise ValueError("response Timestamp value is missing")
            normalized = re.sub(
                r"\.(\d+)(?=Z$|[+-]\d{2}:\d{2}$)",
                lambda match: "." + match.group(1)[:6].ljust(6, "0"),
                value,
            )
            normalized = (
                normalized[:-1] + "+00:00" if normalized.endswith("Z") else normalized
            )
            parsed = dt.datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                raise ValueError("response Timestamp must include a timezone")
            return parsed.astimezone(dt.timezone.utc)

        class ServiceVerifyingSignature(MemorySignature):
            def apply(self, envelope: Any, headers: Any) -> tuple[Any, Any]:
                try:
                    security = utils.get_security_header(envelope)
                    timestamp = security.find(f"{{{ns.WSU}}}Timestamp")
                    if timestamp is None:
                        now = dt.datetime.now(dt.timezone.utc)
                        timestamp = utils.WSU.Timestamp()
                        timestamp.extend(
                            [
                                utils.WSU.Created(utils.get_timestamp(now)),
                                utils.WSU.Expires(
                                    utils.get_timestamp(
                                        now + dt.timedelta(seconds=timestamp_ttl)
                                    )
                                ),
                            ]
                        )
                        security.append(timestamp)
                    return super().apply(envelope, headers)
                except AdapterError:
                    raise
                except Exception as exc:
                    raise AdapterError("Could not sign the SOAP request.") from exc

            def verify(self, envelope: Any) -> Any:
                if not verify_response:
                    return envelope
                if response_cert_data is None:  # pragma: no cover - model validation
                    raise AdapterError(
                        "SOAP response signature verification has no service certificate."
                    )
                try:
                    soap_env = detect_soap_env(envelope)
                    bodies = envelope.findall(f"{{{soap_env}}}Body")
                    headers = envelope.findall(f"{{{soap_env}}}Header")
                    if len(bodies) != 1 or len(headers) != 1:
                        raise ValueError("SOAP response must have one Header and Body")
                    body = bodies[0]
                    security_headers = headers[0].findall(f"{{{ns.WSSE}}}Security")
                    if len(security_headers) != 1:
                        raise ValueError("SOAP response must have one Security header")
                    signatures = security_headers[0].findall(f"{{{ns.DS}}}Signature")
                    if len(signatures) != 1 or len(
                        envelope.findall(f".//{{{ns.DS}}}Signature")
                    ) != 1:
                        raise ValueError("SOAP response must have one Security signature")
                    signature = signatures[0]

                    timestamp: Any | None = None
                    timestamp_created: dt.datetime | None = None
                    timestamp_expires: dt.datetime | None = None
                    timestamps = security_headers[0].findall(
                        f"{{{ns.WSU}}}Timestamp"
                    )
                    if len(timestamps) > 1:
                        raise ValueError("SOAP response has multiple Timestamps")
                    if not timestamps and require_response_timestamp:
                        raise ValueError("SOAP response must have a signed Timestamp")
                    if timestamps:
                        timestamp = timestamps[0]
                        created_nodes = timestamp.findall(f"{{{ns.WSU}}}Created")
                        expires_nodes = timestamp.findall(f"{{{ns.WSU}}}Expires")
                        if len(created_nodes) != 1 or len(expires_nodes) != 1:
                            raise ValueError(
                                "SOAP response Timestamp needs Created and Expires"
                            )
                        timestamp_created = parse_timestamp(created_nodes[0].text)
                        timestamp_expires = parse_timestamp(expires_nodes[0].text)

                    canonicalization_method = signature.find(
                        f"./{{{ns.DS}}}SignedInfo/{{{ns.DS}}}CanonicalizationMethod"
                    )
                    if (
                        canonicalization_method is None
                        or canonicalization_method.get("Algorithm")
                        != xmlsec.Transform.EXCL_C14N.href
                    ):
                        raise ValueError("unsupported response canonicalization")
                    signature_method = signature.find(
                        f"./{{{ns.DS}}}SignedInfo/{{{ns.DS}}}SignatureMethod"
                    )
                    if (
                        signature_method is None
                        or signature_method.get("Algorithm")
                        != xmlsec.Transform.RSA_SHA256.href
                    ):
                        raise ValueError("unsupported response signature algorithm")

                    references = signature.findall(
                        f"./{{{ns.DS}}}SignedInfo/{{{ns.DS}}}Reference"
                    )
                    reference_uris = [reference.get("URI") for reference in references]
                    if (
                        not references
                        or any(not uri or not uri.startswith("#") for uri in reference_uris)
                        or len(reference_uris) != len(set(reference_uris))
                    ):
                        raise ValueError("invalid or duplicate signature references")

                    resolved_reference_elements: list[Any] = []
                    for reference in references:
                        reference_id = reference.get("URI")[1:]
                        matching_references = envelope.xpath(
                            "//*[@wsu:Id=$value]",
                            namespaces={"wsu": ns.WSU},
                            value=reference_id,
                        )
                        if len(matching_references) != 1:
                            raise ValueError("signature reference ID is not unique")
                        resolved_reference_elements.append(matching_references[0])
                        digest_method = reference.find(f"./{{{ns.DS}}}DigestMethod")
                        if (
                            digest_method is None
                            or digest_method.get("Algorithm")
                            != xmlsec.Transform.SHA256.href
                        ):
                            raise ValueError("unsupported response digest algorithm")
                        transforms = reference.findall(
                            f".//{{{ns.DS}}}Transform"
                        )
                        if (
                            len(transforms) != 1
                            or transforms[0].get("Algorithm")
                            != xmlsec.Transform.EXCL_C14N.href
                        ):
                            raise ValueError("unsupported response reference transform")

                    referenced_timestamps = [
                        element
                        for element in resolved_reference_elements
                        if element.tag == f"{{{ns.WSU}}}Timestamp"
                    ]
                    if any(element is not timestamp for element in referenced_timestamps):
                        raise ValueError(
                            "a signed response Timestamp must be a direct child of "
                            "the Security header"
                        )

                    body_id = body.get(f"{{{ns.WSU}}}Id")
                    if not body_id or f"#{body_id}" not in reference_uris:
                        raise ValueError("response signature does not cover the SOAP Body")
                    matching_ids = envelope.xpath(
                        "//*[@wsu:Id=$value]",
                        namespaces={"wsu": ns.WSU},
                        value=body_id,
                    )
                    if len(matching_ids) != 1 or matching_ids[0] is not body:
                        raise ValueError("SOAP Body signature reference is ambiguous")

                    if timestamp is not None:
                        timestamp_id = timestamp.get(f"{{{ns.WSU}}}Id")
                        if (
                            not timestamp_id
                            or f"#{timestamp_id}" not in reference_uris
                        ):
                            raise ValueError(
                                "response signature does not cover the Timestamp"
                            )
                        matching_timestamps = envelope.xpath(
                            "//*[@wsu:Id=$value]",
                            namespaces={"wsu": ns.WSU},
                            value=timestamp_id,
                        )
                        if (
                            len(matching_timestamps) != 1
                            or matching_timestamps[0] is not timestamp
                        ):
                            raise ValueError(
                                "SOAP Timestamp signature reference is ambiguous"
                            )

                    key = _make_verify_key(response_cert_data)
                    _verify_envelope_with_key(envelope, key)
                    if timestamp_created is not None and timestamp_expires is not None:
                        now = dt.datetime.now(dt.timezone.utc)
                        if timestamp_expires < timestamp_created:
                            raise ValueError("response Timestamp expires before creation")
                        if now < timestamp_created - response_clock_skew:
                            raise ValueError("response Timestamp is not valid yet")
                        if now > timestamp_expires + response_clock_skew:
                            raise ValueError("response Timestamp has expired")
                except Exception as exc:
                    fault_message = unsigned_fault_message(envelope)
                    if fault_message is not None:
                        raise AdapterError(
                            "The service returned an unsigned SOAP Fault "
                            f"(unauthenticated): {fault_message}"
                        ) from exc
                    raise AdapterError("SOAP response signature verification failed.") from exc
                return envelope

        try:
            return ServiceVerifyingSignature(
                key_data,
                cert_data,
                password=effective_key_password,
                signature_method=xmlsec.Transform.RSA_SHA256,
                digest_method=xmlsec.Transform.SHA256,
            )
        except ImportError as exc:
            raise AdapterError(
                "SOAP WS-Security Signature requires the optional 'wsse' extra and "
                "its native xmlsec libraries. Install legacy2mcp[wsse]; see "
                "docs/configuration.md for platform requirements."
            ) from exc
        except Exception as exc:
            raise AdapterError("Could not load the SOAP WS-Security signing material.") from exc

    def _uses_password_text(self) -> bool:
        token = self.settings.wsse.username_token
        return token is not None and not token.digest

    def _uses_wsse(self) -> bool:
        wsse = self.settings.wsse
        return wsse.username_token is not None or wsse.signature is not None

    def _verifies_response_signatures(self) -> bool:
        signature = self.settings.wsse.signature
        return signature is not None and signature.verify_response_signature

    def _validate_password_text_wsdl_url(self) -> None:
        if self._uses_password_text() and urlparse(self.settings.wsdl_url).scheme.lower() == "http":
            raise AdapterError(
                "SOAP WS-Security PasswordText requires an HTTPS or local WSDL."
            )

    def _validate_password_text_service_urls(self, client: zeep.Client) -> None:
        if not self._uses_password_text():
            return
        wsdl = getattr(client, "wsdl", None)
        if wsdl is None:  # test doubles may not build a full Zeep document
            return
        for service in wsdl.services.values():
            for port in service.ports.values():
                operations = getattr(getattr(port, "binding", None), "_operations", None)
                if operations is not None and not any(
                    self._operation_is_enabled(name) for name in operations
                ):
                    continue
                address = self._effective_service_address(port)
                if urlparse(address).scheme.lower() == "http":
                    raise AdapterError(
                        "SOAP WS-Security PasswordText requires HTTPS service addresses."
                    )

    def _tool_name(self, operation_name: str) -> str:
        return f"{self.adapter_id}_{operation_name}"

    def _hidden_reason(self, operation_name: str) -> str | None:
        """Why `operation_name` is not exposed, or None if it is (#241).

        Order matters when several rules apply: a malformed name is
        reported first, then an explicit exclude_operations veto, then
        the candidate gate (allowlist / include list), then the write
        check -- so a listed write-looking operation with writes off
        reports the write check, and an unlisted one reports the
        allowlist.
        """
        # Fail closed: a name carrying control/format characters is
        # malformed (no real operation name contains one) and is never
        # exposed -- not under heuristic, not when writes are allowed.
        # Without this, the heuristic fallback generated when every
        # name was dropped at init would re-expose exactly those names.
        if has_malformed_operation_name_characters(operation_name):
            return "malformed_name"
        if operation_name in self.settings.exclude_operations:
            return "excluded"
        include = self.settings.include_operations
        if self.settings.operation_policy == "allowlist":
            # Exact, case-sensitive match only: a differently-cased name
            # is a different operation as far as the WSDL is concerned,
            # and silently folding case could expose the wrong one.
            if operation_name not in (include or []):
                return "not_in_allowlist"
        elif include and operation_name not in include:
            return "not_in_include_operations"
        if _looks_like_write(operation_name) and not self.settings.allow_write_operations:
            return "write_looking"
        return None

    def _operation_is_enabled(self, operation_name: str) -> bool:
        return self._hidden_reason(operation_name) is None

    def _iter_operations(self, client: zeep.Client):
        """(service_name, port_name, port, operation_name, operation) for
        every operation on every port, skipping non-SOAP bindings when
        WS-Security is configured (Zeep's HTTP bindings bypass it)."""
        for service_name, service in client.wsdl.services.items():
            for port_name, port in service.ports.items():
                binding = port.binding
                if self._uses_wsse() and not isinstance(binding, SoapBinding):
                    logger.warning(
                        "Skipping non-SOAP binding '%s' on service '%s': WS-Security "
                        "plugins are configured but Zeep HTTP bindings bypass them.",
                        port_name,
                        service_name,
                    )
                    continue
                operations = getattr(binding, "_operations", {})
                for op_name, operation in operations.items():
                    yield service_name, port_name, port, op_name, operation

    def operation_names(self) -> list[str]:
        """Every operation name in the WSDL, deduplicated across ports
        (the same operation on a SOAP 1.1 and a SOAP 1.2 port is one
        operation), in WSDL order."""
        if self._operation_names is None:
            names: list[str] = []
            for _, _, _, op_name, _ in self._iter_operations(self._get_client()):
                if op_name not in names:
                    names.append(op_name)
            self._operation_names = names
        return list(self._operation_names)

    def unmatched_include_operations(self) -> list[str]:
        """include_operations names that match no operation in the WSDL,
        compared exactly (case-sensitive). A typo here would otherwise
        silently expose nothing for that entry."""
        known = set(self.operation_names())
        unmatched: list[str] = []
        for name in self.settings.include_operations or []:
            if name not in known and name not in unmatched:
                unmatched.append(name)
        return unmatched

    def operation_report(self) -> dict[str, Any]:
        """Exposed operations plus hidden ones grouped by reason, for
        `legacy2mcp inspect` (#241). Exposed means discover_tools()
        actually produced a tool when it has run; before that it is the
        set the policy enables."""
        names = self.operation_names()
        if self._exposed_operations is not None:
            exposed = list(self._exposed_operations)
        else:
            exposed = [name for name in names if self._operation_is_enabled(name)]
        hidden: dict[str, list[str]] = {reason: [] for reason in HIDDEN_REASON_LABELS}
        for name in names:
            if name not in exposed:
                fallback = self._refused_operations.get(name, "not_exposed")
                hidden[self._hidden_reason(name) or fallback].append(name)
        return {
            "adapter_id": self.adapter_id,
            "operation_policy": self.settings.operation_policy,
            "exposed": exposed,
            "hidden": hidden,
            "unmatched_include_operations": self.unmatched_include_operations(),
            "input_notes": {name: list(notes) for name, notes in self._input_notes.items()},
        }

    def _input_schema(self, operation: Any) -> tuple[dict[str, Any], list[str]]:
        """The input schema, and which parts of the input can't be sent. Raises
        UnsupportedAttributeError or UnsupportedChoiceError if the operation can't be offered."""
        attributes = InputAttributes(self._attributes)
        problems = input_problems(operation.input.body.type)
        schema = operation_input_schema(operation, self._enumerations, attributes)
        return schema, attributes.skipped + problems

    def input_notes(self) -> dict[str, list[str]]:
        """For every operation in the WSDL, exposed or not: which XML attribute or
        xsd:choice can't be sent, or why the operation is refused. `init` reports it."""
        notes: dict[str, list[str]] = {}
        for _, _, _, op_name, operation in self._iter_operations(self._get_client()):
            if op_name in notes or has_malformed_operation_name_characters(op_name):
                continue
            try:
                _, problems = self._input_schema(operation)
            except (UnsupportedAttributeError, UnsupportedChoiceError) as exc:
                problems = [f"not exposed, {exc}"]
            except Exception:  # reported by discover_tools()
                continue
            if problems:
                notes[op_name] = problems
        return notes

    def discover_tools(self) -> list[ToolDefinition]:
        client = self._get_client()
        tools: list[ToolDefinition] = []
        names: list[str] = []
        exposed: list[str] = []

        for service_name, port_name, port, op_name, operation in self._iter_operations(client):
            if op_name not in names:
                names.append(op_name)
            reason = self._hidden_reason(op_name)
            if reason is not None:
                if reason == "write_looking":
                    logger.info(
                        "Skipping SOAP operation '%s' on adapter '%s': looks like a "
                        "write operation and allow_write_operations is false.",
                        op_name,
                        self.adapter_id,
                    )
                continue

            tool_name = self._tool_name(op_name)
            if tool_name in self._tool_index:
                # Common for ASMX/WCF services: the same operation exposed on
                # multiple bindings of one service (e.g. a SOAP 1.1 port and a
                # SOAP 1.2 port with identical operations). Same operation, same
                # schema either way -- keep the first port seen rather than
                # registering (and colliding on) a second tool for it.
                logger.info(
                    "Operation '%s' already exposed as tool '%s' via another port "
                    "on service '%s'; skipping the '%s' port's copy.",
                    op_name,
                    tool_name,
                    service_name,
                    port_name,
                )
                continue

            try:
                input_schema, problems = self._input_schema(operation)
                output_schema = operation_output_schema(operation, self._enumerations)
            except (UnsupportedAttributeError, UnsupportedChoiceError) as exc:
                logger.warning("Skipping SOAP operation '%s': %s", op_name, exc)
                kind = "choice" if isinstance(exc, UnsupportedChoiceError) else "attribute"
                self._refused_operations[op_name] = f"unsupported_{kind}"
                self._input_notes[op_name] = [f"not exposed, {exc}"]
                continue
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "Skipping SOAP operation '%s': failed to build schema (%s)",
                    op_name,
                    exc,
                )
                continue

            doc = (operation.__doc__ or "").strip()
            description = (
                f"SOAP operation '{op_name}' on service '{service_name}' "
                f"(adapter: {self.adapter_id})."
            )
            if doc and "Represent's an operation" not in doc:
                description += f" {doc}"
            if notes := choice_notes(operation.input.body.type):
                description += f" {notes}"

            # zeep unwraps a response with exactly one field to a bare
            # scalar. Remember that field's name so invoke() can put
            # it back into a {field_name: value} shape matching
            # output_schema, rather than silently returning a bare
            # scalar the caller has no name for.
            output_props = output_schema.get("properties") if isinstance(output_schema, dict) else None
            single_output_field = (
                next(iter(output_props)) if output_props and len(output_props) == 1 else None
            )

            tools.append(
                ToolDefinition(
                    name=tool_name,
                    description=description,
                    input_schema=input_schema,
                    output_schema=output_schema,
                    metadata={
                        "adapter_type": "soap",
                        "adapter_id": self.adapter_id,
                        "wsdl_operation": op_name,
                        "wsdl_service": service_name,
                        "wsdl_port": port_name,
                        "service_address": self._effective_service_address(port),
                        "single_output_field": single_output_field,
                        "write": _looks_like_write(op_name),
                    },
                )
            )
            self._tool_index[tool_name] = (service_name, port_name, op_name, single_output_field)
            self._input_types[tool_name] = operation.input.body.type
            self._input_notes.pop(op_name, None)
            if problems:
                self._input_notes[op_name] = problems
            exposed.append(op_name)

        self._operation_names = names
        self._exposed_operations = exposed
        # Startup warning (#241): a listed name matching no operation --
        # including one that differs only by case -- exposes nothing, and
        # must not pass silently. `inspect` reports the same names.
        for name in self.unmatched_include_operations():
            logger.warning(
                "SOAP adapter '%s': include_operations name '%s' matches no operation "
                "in the WSDL (names are case-sensitive); it exposes nothing.",
                self.adapter_id,
                name,
            )
        return tools

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name not in self._tool_index:
            raise AdapterError(f"Unknown tool '{tool_name}' for adapter '{self.adapter_id}'.")

        service_name, port_name, op_name, single_output_field = self._tool_index[tool_name]
        input_type = self._input_types.get(tool_name)
        arguments = fill_fixed(input_type, arguments, self._attributes)
        try:
            arguments = prepare_arguments(input_type, arguments)
        except ChoiceError as exc:
            raise AdapterError(f"Invalid arguments for operation '{op_name}': {exc}") from exc
        client = self._get_client()
        service_proxy = self._service_overrides.get((service_name, port_name))
        if service_proxy is None:
            service_proxy = client.bind(service_name, port_name)
        for attempt in (1, 2):
            try:
                operation_callable = getattr(service_proxy, op_name)
                result = operation_callable(**arguments)
                break
            except TransportError as exc:
                if (
                    getattr(exc, "status_code", None) == 401
                    and self._oauth_auth is not None
                    and attempt == 1
                ):
                    logger.warning(
                        "Received 401 calling '%s'; invalidating cached OAuth2 token and retrying once.",
                        op_name,
                    )
                    self._oauth_auth.invalidate_token()
                    continue
                raise AdapterError(f"Transport error calling '{op_name}': {exc}") from exc
            except Fault as exc:
                raise AdapterError(f"SOAP fault from operation '{op_name}': {exc.message}") from exc
            except TypeError as exc:
                raise AdapterError(f"Invalid arguments for operation '{op_name}': {exc}") from exc

        serialized = serialize_object(result, target_cls=dict)
        if not isinstance(serialized, dict) and single_output_field:
            # zeep unwrapped a single-field response to a bare scalar;
            # restore the field name so the caller gets a named result
            # matching the tool's declared output_schema.
            serialized = {single_output_field: serialized}
        return serialized

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
        self._client = None
        self._enumerations = XsdEnumerations()
        self._session = None
        self._oauth_auth = None
        self._service_overrides = {}

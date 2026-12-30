"""Config model for the `opcua` adapter (`type: opcua` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    queue_tool_suffix,
)

_OPCUA_NODE_ID_RE = re.compile(r"^(?:ns=\d+;|nsu=[^;]+;)?[isgb]=.+$", re.DOTALL)


class OpcUaNodeSettings(BaseModel):
    """One allowlisted OPC UA variable. The LLM never names a node: each
    entry becomes a fixed `read_<name>` tool bound to its node id."""

    model_config = {"extra": "forbid"}

    # The tool-name suffix (`boiler-temp` -> `read_boiler_temp`).
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    # Standard OPC UA node id text: `ns=2;s=Boiler1.Temperature`, `i=2258`,
    # or `nsu=<namespace uri>;s=...`. Checked again by asyncua at call time.
    node_id: str = Field(min_length=1)
    description: str = ""
    # Engineering unit, passed through to the result so the model sees it.
    unit: str = ""
    # Optional linear scaling for raw counts: value * scale + offset. The raw
    # value is returned next to the scaled one.
    scale: float | None = None
    offset: float | None = None

    @model_validator(mode="after")
    def _check_node_id(self) -> OpcUaNodeSettings:
        if not _OPCUA_NODE_ID_RE.match(self.node_id):
            raise ValueError(
                f"node_id '{self.node_id}' is not an OPC UA node id "
                "(expected e.g. 'ns=2;s=Boiler1.Temperature' or 'i=2258')."
            )
        return self


class OpcUaAdapterSettings(BaseModel):
    """Read-only access to allowlisted OPC UA variables. There is no write
    path in this version: unknown keys such as allow_write_operations are
    rejected rather than silently ignored."""

    model_config = {"extra": "forbid"}

    # Names the environment variable holding the endpoint URL
    # (opc.tcp://[user:pass@]host:port[/path]) -- never the URL itself.
    url_env: str = Field(min_length=1)
    # "None" means no message security. Any other policy needs a client
    # certificate and key, each named by an environment variable holding a
    # file path; server_cert_env optionally pins the server's certificate.
    security_policy: Literal[
        "None", "Basic256Sha256", "Aes128_Sha256_RsaOaep", "Aes256_Sha256_RsaPss"
    ] = "None"
    security_mode: Literal["Sign", "SignAndEncrypt"] = "SignAndEncrypt"
    client_cert_env: str | None = None
    client_key_env: str | None = None
    server_cert_env: str | None = None
    # A username and password in the URL are refused over an unsecured
    # channel (security_policy "None"), where they'd cross the network in
    # the clear. Set this only for a lab or an isolated network.
    allow_insecure_credentials: bool = False
    # Covers the whole call: connect, secure channel, session, read, close.
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0, le=60)
    nodes: list[OpcUaNodeSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> OpcUaAdapterSettings:
        has_cert = self.client_cert_env is not None or self.client_key_env is not None
        if self.security_policy == "None":
            if has_cert or self.server_cert_env is not None:
                raise ValueError(
                    "client_cert_env, client_key_env and server_cert_env need a security_policy other than 'None'."
                )
        elif self.client_cert_env is None or self.client_key_env is None:
            raise ValueError(
                f"security_policy '{self.security_policy}' needs client_cert_env and client_key_env."
            )
        seen: dict[str, str] = {}
        for node in self.nodes:
            suffix = queue_tool_suffix(node.name)
            if suffix in seen:
                raise ValueError(
                    f"nodes: '{seen[suffix]}' and '{node.name}' would get the same tool name ('{suffix}')."
                )
            seen[suffix] = node.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env)
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the OPC UA endpoint URL)."
            )
        return value

    def resolve_file(self, env_name: str | None) -> str | None:
        """The path held by `env_name`, or None when it isn't configured."""
        if env_name is None:
            return None
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"Environment variable '{env_name}' is not set (required for OPC UA security).")
        return value

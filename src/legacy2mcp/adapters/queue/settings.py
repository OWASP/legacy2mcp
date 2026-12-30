"""Config model for the `queue` adapter (`type: queue` in config.yaml).

Re-exported from `legacy2mcp.config`, so `from legacy2mcp.config import ...` keeps working."""

from __future__ import annotations

import os
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from legacy2mcp.config_base import (
    PositiveFiniteFloat,
    queue_tool_suffix,
)


class QueueFieldSettings(BaseModel):
    """One field of a queue's JSON message body. Same shape as a field in a
    `discover --queue-config` file, so its `queues:` list can be pasted in."""

    name: str
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    required: bool = False
    description: str = ""


class QueueSettings(BaseModel):
    """One allowlisted queue. The LLM never names a queue: each entry becomes
    fixed `peek_<queue>` / `publish_<queue>` tools bound to this name."""

    name: str = Field(min_length=1)
    # read -> a peek tool, write -> a publish tool, both -> both.
    direction: Literal["read", "write", "both"] = "both"
    description: str = ""
    # Upper bound for one peek call; the tool's own max_messages can only lower it.
    max_messages: int = Field(default=10, ge=1, le=1000)
    # Peek requeues what it reads: RabbitMQ sets `redelivered`, and on a quorum
    # queue each peek counts toward its `delivery-limit`. False drops the peek
    # tool for this queue even when its direction is read or both.
    peek: bool = True
    # Amazon SQS only: this queue's URL, an explicit allowlist entry. Never
    # list queues through the API, and never put credentials in the URL.
    url: str | None = None
    # Amazon SQS only: ReceiveMessage still counts toward the queue's redrive
    # maxReceiveCount, so a peek can move messages to its dead-letter queue.
    # False leaves peeks refused on a queue that has a redrive policy.
    allow_redrive_peek: bool = False
    # MSMQ only: explicit queue allowlist entry via Windows COM FormatName
    # (e.g. "DIRECT=OS:host\\private$\\orders") or PathName (e.g. ".\\private$\\orders").
    format_name: str | None = None
    path_name: str | None = None
    fields: list[QueueFieldSettings] = Field(default_factory=list)

    @field_validator("format_name", "path_name")
    @classmethod
    def _valid_msmq_target(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return value
        if not value.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError(
                f"{info.field_name} must be a non-empty string without control characters"
            )
        if info.field_name == "format_name" and value.lower().startswith("formatname:"):
            stripped = value[len("formatname:") :].strip()
            if not stripped:
                raise ValueError("format_name must include a queue address after 'FormatName:'")
            return stripped
        return value.strip()

    @field_validator("url")
    @classmethod
    def _valid_queue_url(cls, value: str | None) -> str | None:
        if value is None:
            return value
        parts = urlsplit(value)
        loopback = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            parts.scheme not in {"https", "http"}
            or (parts.scheme == "http" and not loopback)
            or not parts.hostname
            or any(ch.isspace() for ch in value)
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "must be an https:// queue URL (or http:// only for localhost) without "
                "credentials, query or fragment"
            )
        return value


class QueueAdapterSettings(BaseModel):
    # `rabbitmq` speaks AMQP through pika; `ibmmq` speaks MQI through pymqi;
    # `kafka` speaks the Kafka protocol through confluent-kafka, with each
    # queue `name` being a topic; `sqs` speaks Amazon SQS through boto3, with
    # each queue `name` carrying its own allowlisted `url`; `msmq` speaks
    # Microsoft Message Queuing through COM (win32com.client) on Windows,
    # with each queue `name` carrying its own `format_name` or `path_name`.
    # Each broker reads its own connection keys (below); mixing them is a
    # config error rather than a silently ignored key.
    broker: Literal["rabbitmq", "ibmmq", "kafka", "sqs", "msmq"] = "rabbitmq"
    # RabbitMQ: names the environment variable holding the broker URL
    # (amqp(s)://user:pass@host/vhost). Kafka: names the environment variable
    # holding the bootstrap servers (host:9092[,host2:9092]). Never the value
    # itself.
    url_env: str | None = None
    # Amazon SQS: region (when unset, the AWS chain / AWS_REGION decides) and
    # optional env var names for explicit credentials. When the credential env
    # names are unset, the standard AWS chain (profile, instance/task role,
    # environment) is used.
    region: str | None = None
    access_key_id_env: str | None = None
    secret_access_key_env: str | None = None
    session_token_env: str | None = None
    # IBM MQ: the queue manager, server-connection channel and listener to
    # connect to. `host` plus `port` becomes the MQI connection name,
    # "host(port)".
    queue_manager: str | None = None
    channel: str | None = None
    host: str | None = None
    port: int = Field(default=1414, ge=1, le=65535)
    # IBM MQ or Kafka SASL credentials: environment variable names, never
    # values. On IBM MQ both are optional -- an MQ client with no user connects
    # unauthenticated, which a channel set to MQCSP or TLS-only authentication
    # still accepts. On Kafka both are required with a SASL_* security_protocol
    # and refused without one.
    user_env: str | None = None
    password_env: str | None = None
    # IBM MQ TLS: the channel's SSLCIPH, and the environment variable naming
    # the client key repository (a directory holding the key database and its
    # stash file). Without a cipher spec the connection is plain TCP.
    ssl_cipher_spec: str | None = None
    ssl_key_repository_env: str | None = None
    # Kafka: how the client talks to the brokers (unset means PLAINTEXT), and
    # with SASL_PLAINTEXT / SASL_SSL the SASL mechanism to log in with.
    security_protocol: Literal["PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"] | None = None
    sasl_mechanism: Literal["PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"] | None = None
    # Publishing (or putting) is a write: no write tool exists unless this is true.
    allow_write_operations: bool = False
    timeout_seconds: PositiveFiniteFloat = Field(default=5.0)
    # Largest body a write may send; a read body beyond it is cut short.
    max_body_bytes: int = Field(default=65536, ge=1)
    queues: list[QueueSettings] = Field(default_factory=list)

    @model_validator(mode="after")
    def _broker_settings(self) -> QueueAdapterSettings:
        def stray(keys: tuple[str, ...]) -> list[str]:
            return [name for name in keys if getattr(self, name) not in (None, "")]

        if self.broker in ("rabbitmq", "kafka"):
            if not self.url_env:
                raise ValueError(f"url_env is required for broker '{self.broker}'")
            if found := stray(_IBMMQ_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'ibmmq'")
        if self.broker == "rabbitmq":
            if found := stray(_CREDENTIAL_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'ibmmq' or 'kafka'")
        if self.broker in ("rabbitmq", "ibmmq"):
            if found := stray(_KAFKA_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'kafka'")
        if self.broker == "ibmmq":
            missing = [name for name in ("queue_manager", "channel", "host") if not getattr(self, name)]
            if missing:
                plural = "are" if len(missing) > 1 else "is"
                raise ValueError(f"{', '.join(missing)} {plural} required for broker 'ibmmq'")
            if self.url_env:
                raise ValueError("url_env only applies to broker 'rabbitmq' or 'kafka'")
        if self.broker == "kafka":
            self._kafka_sasl_settings()
        if self.broker == "sqs":
            if self.url_env:
                raise ValueError("url_env only applies to broker 'rabbitmq' or 'kafka'")
            if found := stray((*_IBMMQ_KEYS, *_KAFKA_KEYS, *_CREDENTIAL_KEYS)):
                raise ValueError(f"{', '.join(found)} does not apply to broker 'sqs'")
            if bool(self.access_key_id_env) != bool(self.secret_access_key_env):
                raise ValueError(
                    "access_key_id_env and secret_access_key_env must be set together"
                )
            if self.session_token_env and not self.access_key_id_env:
                raise ValueError(
                    "session_token_env needs access_key_id_env and secret_access_key_env"
                )
            for queue in self.queues:
                if not queue.url:
                    raise ValueError(
                        f"queue '{queue.name}': url is required for broker 'sqs'"
                    )
                if queue.max_messages > 10:
                    raise ValueError(
                        f"queue '{queue.name}': max_messages cannot exceed 10 for SQS "
                        "(ReceiveMessage returns at most 10 messages)"
                    )
        else:
            if found := stray(_SQS_KEYS):
                raise ValueError(f"{', '.join(found)} only applies to broker 'sqs'")
            for queue in self.queues:
                if queue.url:
                    raise ValueError(
                        f"queue '{queue.name}': url only applies to broker 'sqs'"
                    )
                if queue.allow_redrive_peek:
                    raise ValueError(
                        f"queue '{queue.name}': allow_redrive_peek only applies to broker 'sqs'"
                    )
        if self.broker == "msmq":
            if self.url_env:
                raise ValueError("url_env only applies to broker 'rabbitmq' or 'kafka'")
            if found := stray((*_IBMMQ_KEYS, *_KAFKA_KEYS, *_CREDENTIAL_KEYS)):
                raise ValueError(f"{', '.join(found)} does not apply to broker 'msmq'")
            for queue in self.queues:
                if bool(queue.format_name) == bool(queue.path_name):
                    raise ValueError(
                        f"queue '{queue.name}': set either format_name or path_name "
                        "(and not both) for broker 'msmq'"
                    )
        else:
            for queue in self.queues:
                if queue.format_name:
                    raise ValueError(
                        f"queue '{queue.name}': format_name only applies to broker 'msmq'"
                    )
                if queue.path_name:
                    raise ValueError(
                        f"queue '{queue.name}': path_name only applies to broker 'msmq'"
                    )
        return self

    def _kafka_sasl_settings(self) -> None:
        protocol = self.kafka_security_protocol()
        if protocol.startswith("SASL_"):
            missing = [
                name for name in ("sasl_mechanism", *_CREDENTIAL_KEYS) if not getattr(self, name)
            ]
            if missing:
                plural = "are" if len(missing) > 1 else "is"
                raise ValueError(
                    f"{', '.join(missing)} {plural} required when security_protocol is {protocol}"
                )
        else:
            found = [
                name
                for name in ("sasl_mechanism", *_CREDENTIAL_KEYS)
                if getattr(self, name) not in (None, "")
            ]
            if found:
                raise ValueError(
                    f"{', '.join(found)} only applies when security_protocol is "
                    "SASL_PLAINTEXT or SASL_SSL"
                )

    @model_validator(mode="after")
    def _distinct_tool_names(self) -> QueueAdapterSettings:
        seen: dict[str, str] = {}
        for queue in self.queues:
            suffix = queue_tool_suffix(queue.name)
            if suffix in seen:
                raise ValueError(
                    f"queues: '{seen[suffix]}' and '{queue.name}' would get the same tool name "
                    f"('{suffix}')."
                )
            seen[suffix] = queue.name
        return self

    def resolve_url(self) -> str:
        value = os.environ.get(self.url_env) if self.url_env else None
        if not value:
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the broker URL)."
            )
        return value

    def kafka_security_protocol(self) -> str:
        return self.security_protocol or "PLAINTEXT"

    def resolve_kafka_bootstrap(self) -> str:
        """The bootstrap servers from the environment variable named in
        `url_env`. The value is never echoed in an error."""
        value = os.environ.get(self.url_env) if self.url_env else None
        if not value or not value.strip():
            raise ValueError(
                f"Environment variable '{self.url_env}' is not set (required for the Kafka "
                "bootstrap servers)."
            )
        return value.strip()

    def resolve_kafka_credentials(self) -> tuple[str, str] | None:
        """The SASL user and password from the environment variables named in
        config, or None when the security protocol has no SASL."""
        if not self.kafka_security_protocol().startswith("SASL_"):
            return None
        user = self._env_value(self.user_env, "the Kafka SASL user")
        password = self._env_value(self.password_env, "the Kafka SASL password")
        return user or "", password or ""

    def resolve_sqs_credentials(self) -> tuple[str | None, str | None, str | None]:
        """The SQS access key id, secret access key and optional session token
        from the environment variables named in config, or (None, None, None)
        when no explicit credentials are configured (the standard AWS chain
        then decides)."""
        access_key = self._env_value(self.access_key_id_env, "the SQS access key id")
        secret_key = self._env_value(self.secret_access_key_env, "the SQS secret access key")
        session_token = self._env_value(self.session_token_env, "the SQS session token")
        return access_key, secret_key, session_token

    def ibmmq_conn_info(self) -> str:
        """The MQI connection name, `host(port)`, built from config only."""
        return f"{self.host}({self.port})"

    def resolve_ibmmq_credentials(self) -> tuple[str | None, str | None]:
        """The MQ user and password from the environment variables named in
        config. Returns (None, None) when neither is configured."""
        user = self._env_value(self.user_env, "the MQ user")
        password = self._env_value(self.password_env, "the MQ password")
        if user and password is None:
            # pymqi refuses a user without a password string.
            password = ""
        return user, password

    @staticmethod
    def _env_value(name: str | None, what: str) -> str | None:
        if not name:
            return None
        value = os.environ.get(name)
        if value is None:
            raise ValueError(f"Environment variable '{name}' is not set (required for {what}).")
        return value


# The IBM MQ connection keys: a `broker: rabbitmq` or `kafka` config may not
# set them.
_IBMMQ_KEYS = (
    "queue_manager",
    "channel",
    "host",
    "ssl_cipher_spec",
    "ssl_key_repository_env",
)


# Credential env var names, read by IBM MQ and by Kafka SASL, not by RabbitMQ
# (its URL carries the credentials).
_CREDENTIAL_KEYS = ("user_env", "password_env")


# The Kafka-only keys.
_KAFKA_KEYS = ("security_protocol", "sasl_mechanism")


# The SQS-only keys.
_SQS_KEYS = (
    "region",
    "access_key_id_env",
    "secret_access_key_env",
    "session_token_env",
)

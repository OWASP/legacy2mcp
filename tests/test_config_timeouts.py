"""Adapter timeouts must be finite and positive before reaching a client."""

import math

import pytest
from pydantic import ValidationError

from legacy2mcp.config import (
    CassandraAdapterSettings,
    DbAdapterSettings,
    ElasticsearchAdapterSettings,
    FileDropAdapterSettings,
    GraphQLAdapterSettings,
    GrpcAdapterSettings,
    Hl7AdapterSettings,
    ImsAdapterSettings,
    Iso8583AdapterSettings,
    JmsAdapterSettings,
    MongoAdapterSettings,
    MqttAdapterSettings,
    OpcUaAdapterSettings,
    QueueAdapterSettings,
    RedisAdapterSettings,
    RestAdapterSettings,
    SapAdapterSettings,
    SearchIndexSettings,
    SoapAdapterSettings,
)

SETTINGS = [
    (SoapAdapterSettings, {"wsdl_url": "https://example.com/service.wsdl"}),
    (DbAdapterSettings, {"dialect": "sqlite", "dsn_env": "DB_DSN"}),
    (CassandraAdapterSettings, {"hosts": ["cassandra.example.com"], "keyspace": "app"}),
    (RestAdapterSettings, {"base_url": "https://example.com"}),
    (GraphQLAdapterSettings, {"url": "https://example.com/graphql"}),
    (
        ElasticsearchAdapterSettings,
        {
            "backend": "elasticsearch",
            "hosts": ["https://search.example.com"],
            "indices": [SearchIndexSettings(name="docs", search_fields=["title"])],
        },
    ),
    (QueueAdapterSettings, {"url_env": "QUEUE_URL"}),
    (JmsAdapterSettings, {"url_env": "JMS_URL"}),
    (MqttAdapterSettings, {"url_env": "MQTT_URL"}),
    (OpcUaAdapterSettings, {"url_env": "OPCUA_URL"}),
    (RedisAdapterSettings, {"url_env": "REDIS_URL"}),
    (MongoAdapterSettings, {"dsn_env": "MONGO_DSN", "database": "app"}),
    (SapAdapterSettings, {"connection": {"user_env": "SAP_USER", "password_env": "SAP_PASSWORD", "client_env": "SAP_CLIENT", "ashost_env": "SAP_HOST", "sysnr_env": "SAP_SYSNR"}}),
    (
        FileDropAdapterSettings,
        {
            "url_env": "FILE_DROP_URL",
            "known_hosts_env": "KNOWN_HOSTS",
            "drops": [{"name": "inbox", "folder": "inbox", "format": "csv"}],
        },
    ),
    (Iso8583AdapterSettings, {"specs": [{"name": "synthetic", "path": "spec.json"}]}),
    (Hl7AdapterSettings, {"host": "hl7.example.com", "port": 2575}),
    (GrpcAdapterSettings, {"target": "grpc.example.com:443"}),
    (ImsAdapterSettings, {"host": "ims.example.com", "port": 9999, "datastore": "IMS1"}),
]


@pytest.mark.parametrize(("settings_cls", "kwargs"), SETTINGS)
@pytest.mark.parametrize("timeout", [math.inf, -math.inf, math.nan, 0, -1])
def test_adapter_timeout_must_be_positive_and_finite(settings_cls, kwargs, timeout):
    with pytest.raises(ValidationError):
        settings_cls(**kwargs, timeout_seconds=timeout)


@pytest.mark.parametrize(("settings_cls", "kwargs"), SETTINGS)
def test_adapter_timeout_accepts_positive_finite_value(settings_cls, kwargs):
    settings = settings_cls(**kwargs, timeout_seconds=2.5)

    assert settings.timeout_seconds == 2.5


@pytest.mark.parametrize(
    ("settings_cls", "kwargs", "too_large"),
    [
        (OpcUaAdapterSettings, {"url_env": "OPCUA_URL"}, 61),
        (
            FileDropAdapterSettings,
            {
                "url_env": "FILE_DROP_URL",
                "known_hosts_env": "KNOWN_HOSTS",
                "drops": [{"name": "inbox", "folder": "inbox", "format": "csv"}],
            },
            301,
        ),
        (Hl7AdapterSettings, {"host": "hl7.example.com", "port": 2575}, 601),
        (GrpcAdapterSettings, {"target": "grpc.example.com:443"}, 301),
        (ImsAdapterSettings, {"host": "ims.example.com", "port": 9999, "datastore": "IMS1"}, 301),
    ],
)
def test_bounded_adapter_timeout_keeps_upper_bound(settings_cls, kwargs, too_large):
    with pytest.raises(ValidationError):
        settings_cls(**kwargs, timeout_seconds=too_large)

"""Which adapter class serves each config `type:`.

Adding an adapter? Create `adapters/<type>/` (see docs/adding-an-adapter.md),
add the type to `AdapterConfig.type` in config.py with a `<type>_settings()`
method, and add one line here.
"""

from __future__ import annotations

from legacy2mcp.adapters.apple_health.adapter import AppleHealthAdapter
from legacy2mcp.adapters.base import BaseAdapter
from legacy2mcp.adapters.cassandra.adapter import CassandraAdapter
from legacy2mcp.adapters.com.adapter import ComAdapter
from legacy2mcp.adapters.corba.adapter import CorbaAdapter
from legacy2mcp.adapters.db.adapter import DbAdapter
from legacy2mcp.adapters.documents.adapter import DocumentsAdapter
from legacy2mcp.adapters.domino.adapter import DominoAdapter
from legacy2mcp.adapters.edi.adapter import EdiAdapter
from legacy2mcp.adapters.elasticsearch.adapter import ElasticsearchAdapter
from legacy2mcp.adapters.email.adapter import EmailAdapter
from legacy2mcp.adapters.file_drop.adapter import FileDropAdapter
from legacy2mcp.adapters.google_sheets.adapter import GoogleSheetsAdapter
from legacy2mcp.adapters.graphql.adapter import GraphQLAdapter
from legacy2mcp.adapters.grpc.adapter import GrpcAdapter
from legacy2mcp.adapters.hl7.adapter import Hl7Adapter
from legacy2mcp.adapters.ibmi.adapter import IbmiAdapter
from legacy2mcp.adapters.ims.adapter import ImsAdapter
from legacy2mcp.adapters.iso8583.adapter import Iso8583Adapter
from legacy2mcp.adapters.jms.adapter import JmsAdapter
from legacy2mcp.adapters.jsonl.adapter import JsonlAdapter
from legacy2mcp.adapters.ldap.adapter import LdapAdapter
from legacy2mcp.adapters.mastodon.adapter import MastodonAdapter
from legacy2mcp.adapters.mongodb.adapter import MongoAdapter
from legacy2mcp.adapters.mqtt.adapter import MqttAdapter
from legacy2mcp.adapters.oncrpc.adapter import OncRpcAdapter
from legacy2mcp.adapters.opcua.adapter import OpcUaAdapter
from legacy2mcp.adapters.pdf.adapter import PdfAdapter
from legacy2mcp.adapters.psd.adapter import PsdAdapter
from legacy2mcp.adapters.queue.adapter import QueueAdapter
from legacy2mcp.adapters.redis.adapter import RedisAdapter
from legacy2mcp.adapters.rest.adapter import RestAdapter
from legacy2mcp.adapters.rmi.adapter import RmiAdapter
from legacy2mcp.adapters.sap_rfc.adapter import SapRfcAdapter
from legacy2mcp.adapters.soap.adapter import SoapAdapter
from legacy2mcp.adapters.spreadsheet.adapter import SpreadsheetAdapter
from legacy2mcp.adapters.swift_mt.adapter import SwiftMtAdapter
from legacy2mcp.adapters.tn3270.adapter import Tn3270Adapter
from legacy2mcp.adapters.tn5250.adapter import Tn5250Adapter

ADAPTERS: dict[str, type[BaseAdapter]] = {
    "apple_health": AppleHealthAdapter,
    "cassandra": CassandraAdapter,
    "corba": CorbaAdapter,
    "com": ComAdapter,
    "db": DbAdapter,
    "documents": DocumentsAdapter,
    "domino": DominoAdapter,
    "edi": EdiAdapter,
    "email": EmailAdapter,
    "elasticsearch": ElasticsearchAdapter,
    "file_drop": FileDropAdapter,
    "google_sheets": GoogleSheetsAdapter,
    "graphql": GraphQLAdapter,
    "grpc": GrpcAdapter,
    "hl7": Hl7Adapter,
    "ims": ImsAdapter,
    "ibmi": IbmiAdapter,
    "iso8583": Iso8583Adapter,
    "jms": JmsAdapter,
    "jsonl": JsonlAdapter,
    "ldap": LdapAdapter,
    "mastodon": MastodonAdapter,
    "mongodb": MongoAdapter,
    "mqtt": MqttAdapter,
    "oncrpc": OncRpcAdapter,
    "opcua": OpcUaAdapter,
    "pdf": PdfAdapter,
    "psd": PsdAdapter,
    "queue": QueueAdapter,
    "redis": RedisAdapter,
    "rest": RestAdapter,
    "rmi": RmiAdapter,
    "sap_rfc": SapRfcAdapter,
    "soap": SoapAdapter,
    "spreadsheet": SpreadsheetAdapter,
    "swift_mt": SwiftMtAdapter,
    "tn3270": Tn3270Adapter,
    "tn5250": Tn5250Adapter,
}

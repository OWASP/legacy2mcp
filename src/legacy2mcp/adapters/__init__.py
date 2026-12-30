"""Adapters: one folder per backend technology.

Each `adapters/<type>/` holds `adapter.py` (the code), `settings.py` (its
config model, re-exported from `legacy2mcp.config`) and a README pointing at
its tests, example config and docs. `registry.py` maps each config `type:` to
its adapter class.

The modules used to live directly in this package (`soap_adapter.py`,
`db_dialects.py`, ...). Those import paths still work: they resolve to the
same module objects in the new folders, so code and patches written against
the old names behave as before.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys

_MOVED = {
    "cassandra_adapter": "cassandra.adapter",
    "db_adapter": "db.adapter",
    "db_dialects": "db.dialects",
    "edi_adapter": "edi.adapter",
    "elasticsearch_adapter": "elasticsearch.adapter",
    "file_drop_adapter": "file_drop.adapter",
    "graphql_adapter": "graphql.adapter",
    "grpc_adapter": "grpc.adapter",
    "hl7_adapter": "hl7.adapter",
    "iso8583_adapter": "iso8583.adapter",
    "jms_adapter": "jms.adapter",
    "ldap_adapter": "ldap.adapter",
    "mongodb_adapter": "mongodb.adapter",
    "mqtt_adapter": "mqtt.adapter",
    "oncrpc_adapter": "oncrpc.adapter",
    "oncrpc_xdr": "oncrpc.xdr",
    "opcua_adapter": "opcua.adapter",
    "queue_adapter": "queue.adapter",
    "redis_adapter": "redis.adapter",
    "rest_adapter": "rest.adapter",
    "rmi_adapter": "rmi.adapter",
    "sap_rfc_adapter": "sap_rfc.adapter",
    "soap_adapter": "soap.adapter",
    "swift_mt_adapter": "swift_mt.adapter",
    "swift_mt_parser": "swift_mt.parser",
}


class _MovedModuleLoader(importlib.abc.Loader):
    def __init__(self, target: str):
        self._target = target

    def create_module(self, spec):
        return importlib.import_module(self._target)

    def exec_module(self, module) -> None:
        pass  # already executed under its new name


class _MovedModuleFinder(importlib.abc.MetaPathFinder):
    """Resolves `legacy2mcp.adapters.<old name>` to the module's new folder."""

    def find_spec(self, fullname, path, target=None):
        package, _, name = fullname.rpartition(".")
        if package != __name__ or name not in _MOVED:
            return None
        return importlib.util.spec_from_loader(fullname, _MovedModuleLoader(f"{__name__}.{_MOVED[name]}"))


if not any(isinstance(finder, _MovedModuleFinder) for finder in sys.meta_path):
    sys.meta_path.append(_MovedModuleFinder())

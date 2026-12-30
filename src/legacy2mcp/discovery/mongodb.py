"""
Infer a starter MongoDB field allowlist from a live database for
`legacy2mcp init --mongo-dsn-env`.

Unlike the SQL catalog scan, MongoDB has no schema catalog, so this reads a
small sample of documents (`$sample`, 100 by default). Only field *names*
and inferred *types* leave this module: sampled values are never stored in
the finding, the config, or an error message. The `$sample` pipeline is
built here at init time; the adapter itself still never accepts a pipeline
from a model.

The connection string is read from the environment variable the caller
names and is never stored -- the finding carries the variable's name.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from legacy2mcp.adapters.base import AdapterError
from legacy2mcp.adapters.mongodb.adapter import build_client
from legacy2mcp.config import MongoAdapterSettings, mongo_tool_suffix
from legacy2mcp.discovery.contract import ContractError
from legacy2mcp.discovery.redact import is_sensitive_field

DEFAULT_SAMPLE_SIZE = 100
MAX_SAMPLE_SIZE = 1000
DEFAULT_MAX_COLLECTIONS = 25

_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SUPPORTED = ("string", "integer", "number", "boolean", "objectid", "datetime")
_RANGE_TYPES = ("integer", "number", "datetime")


@dataclass
class MongoFieldFinding:
    name: str
    type: str
    filter: str = "none"
    needs_review: bool = False
    observed_types: list[str] = field(default_factory=list)


@dataclass
class MongoCollectionFinding:
    name: str
    fields: list[MongoFieldFinding] = field(default_factory=list)
    sampled: int = 0
    # (field name, reason) for fields left out of the allowlist.
    skipped_fields: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class MongoFinding:
    dsn_env: str
    database: str
    collections: list[MongoCollectionFinding] = field(default_factory=list)
    skipped_collections: list[tuple[str, str]] = field(default_factory=list)
    sample_size: int = DEFAULT_SAMPLE_SIZE


def discover_mongodb(
    dsn_env: str,
    database: str | None = None,
    collections: list[str] | None = None,
    max_collections: int = DEFAULT_MAX_COLLECTIONS,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    timeout_seconds: float = 15.0,
    client: Any = None,
) -> MongoFinding:
    """Sample `collections` of `database` and infer each one's field names
    and types. `client` replaces the pymongo client (a test seam)."""
    if not 1 <= sample_size <= MAX_SAMPLE_SIZE:
        raise ContractError(f"--mongo-sample-size must be between 1 and {MAX_SAMPLE_SIZE}.")
    if max_collections < 1:
        raise ContractError("--mongo-max-collections must be at least 1.")

    owns_client = client is None
    if client is None:
        settings = MongoAdapterSettings(
            dsn_env=dsn_env, database=database or "admin", timeout_seconds=timeout_seconds
        )
        try:
            client = build_client(settings)
        except AdapterError as exc:
            raise ContractError(str(exc)) from exc

    try:
        if not database:
            database = _default_database(client)
        if not database:
            raise ContractError(
                "Name the database to sample with --mongo-database "
                f"(the connection string in '{dsn_env}' doesn't name one)."
            )
        try:
            db = client[database]
            available = sorted(db.list_collection_names())
        except Exception as exc:
            raise ContractError(
                f"Could not list the collections of MongoDB database '{database}' "
                f"from ${dsn_env}: {type(exc).__name__}"
            ) from exc

        chosen, skipped = _choose(available, collections, database, max_collections)
        finding = MongoFinding(
            dsn_env=dsn_env, database=database, skipped_collections=skipped, sample_size=sample_size
        )
        timeout_ms = int(timeout_seconds * 1000)
        suffixes: dict[str, str] = {}
        for name in chosen:
            suffix = mongo_tool_suffix(name)
            if suffix in suffixes:
                finding.skipped_collections.append(
                    (name, f"it would get the same tool name as '{suffixes[suffix]}'")
                )
                continue
            try:
                docs = _sample(db[name], sample_size, timeout_ms)
            except Exception as exc:
                raise ContractError(
                    f"Could not sample MongoDB collection '{name}': {type(exc).__name__}"
                ) from exc
            collection = infer_collection(name, docs)
            if not collection.fields:
                reason = "it had no documents to sample" if not docs else "none of its fields can be exposed"
                finding.skipped_collections.append((name, reason))
                continue
            suffixes[suffix] = name
            finding.collections.append(collection)
        if not finding.collections:
            raise ContractError(
                f"No collection of MongoDB database '{database}' had fields that can be exposed."
            )
        return finding
    finally:
        if owns_client:
            try:
                client.close()
            except Exception:
                pass


def _default_database(client: Any) -> str | None:
    try:
        default = client.get_default_database()
    except Exception:
        return None
    name = getattr(default, "name", None)
    return name if isinstance(name, str) and name else None


def _choose(
    available: list[str], collections: list[str] | None, database: str, max_collections: int
) -> tuple[list[str], list[tuple[str, str]]]:
    usable = [n for n in available if "$" not in n and not n.startswith("system.")]
    skipped = [
        (n, "'$' and system.* collections are not exposed")
        for n in available
        if n not in usable
    ]
    if collections:
        missing = [c for c in collections if c not in available]
        if missing:
            raise ContractError(
                f"No collection named {', '.join(repr(c) for c in missing)} in MongoDB database '{database}'."
            )
        refused = [c for c in collections if c not in usable]
        if refused:
            raise ContractError(
                f"Collection {', '.join(repr(c) for c in refused)} can't be exposed: "
                f"'$' and system.* collections are not allowed."
            )
        return list(dict.fromkeys(collections)), []

    if not usable:
        raise ContractError(f"Found no collections in MongoDB database '{database}'.")
    if len(usable) > max_collections:
        shown = ", ".join(usable[:10]) + (", ..." if len(usable) > 10 else "")
        raise ContractError(
            f"MongoDB database '{database}' has {len(usable)} collections, more than the "
            f"{max_collections} read without a list ({shown}). Pass --mongo-collections with the "
            f"ones an agent should see, or raise --mongo-max-collections."
        )
    return usable, skipped


def _sample(collection: Any, sample_size: int, timeout_ms: int) -> list[dict[str, Any]]:
    pipeline = [{"$sample": {"size": sample_size}}]
    try:
        cursor = collection.aggregate(pipeline, maxTimeMS=timeout_ms)
    except TypeError:
        cursor = collection.aggregate(pipeline)
    return [doc for doc in cursor if isinstance(doc, dict)]


def infer_collection(name: str, docs: list[dict[str, Any]]) -> MongoCollectionFinding:
    """Field names and types seen in `docs`. Values are only inspected for
    their type and then discarded."""
    seen: dict[str, Counter[str]] = {}
    for doc in docs:
        for key, value in doc.items():
            if not isinstance(key, str):
                continue
            seen.setdefault(key, Counter())[_kind(value)] += 1

    collection = MongoCollectionFinding(name=name, sampled=len(docs))
    for field_name, kinds in seen.items():
        if not _FIELD_NAME.match(field_name):
            collection.skipped_fields.append((field_name, "its name isn't a plain top-level field name"))
            continue
        if is_sensitive_field(field_name):
            collection.skipped_fields.append((field_name, "its name looks like a secret"))
            continue
        present = Counter({k: n for k, n in kinds.items() if k != "null"})
        if "integer" in present and "number" in present:
            present["number"] += present.pop("integer")
        unsupported = sorted(k for k in present if k not in _SUPPORTED)
        if unsupported:
            collection.skipped_fields.append(
                (field_name, f"it holds {'/'.join(unsupported)} values, which can't be a scalar field")
            )
            continue
        observed = sorted(present)
        if not observed:
            inferred, review = "string", True
        elif len(observed) == 1:
            inferred, review = observed[0], False
        else:
            inferred, review = present.most_common(1)[0][0], True
        collection.fields.append(
            MongoFieldFinding(
                name=field_name,
                type=inferred,
                filter="none" if review else _default_filter(inferred),
                needs_review=review,
                observed_types=observed or ["null"],
            )
        )
    _resolve_param_clashes(collection)
    return collection


def _label(name: str) -> str:
    """A name safe to put in a one-line TODO comment."""
    return re.sub(r"[\x00-\x1f\x7f]", "?", name)


def _default_filter(kind: str) -> str:
    return "range" if kind in _RANGE_TYPES else "equality"


def _resolve_param_clashes(collection: MongoCollectionFinding) -> None:
    """Keep the generated filters valid for MongoCollectionSettings: `limit`
    is reserved, and `total_gte` can't be both a range bound and a field."""
    taken = {"limit"}
    for f in collection.fields:
        params = _params(f)
        if any(p in taken for p in params):
            f.filter = "none"
            f.needs_review = True
            continue
        taken.update(params)


def _params(f: MongoFieldFinding) -> list[str]:
    if f.filter == "equality":
        return [f.name]
    if f.filter == "range":
        return [f"{f.name}_gte", f"{f.name}_lte"]
    return []


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (datetime, date)):
        return "datetime"
    if isinstance(value, (bytes, bytearray)):
        return "binary"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    name = type(value).__name__
    if name == "ObjectId":
        return "objectid"
    if name == "Decimal128":
        return "number"
    return "other"


def build_config(finding: MongoFinding) -> tuple[dict[str, Any], list[str]]:
    """A `type: mongodb` adapter config from a finding: names and types only."""
    todos = [
        f"Keep the {finding.dsn_env} environment variable set when running `legacy2mcp run` "
        f"(dsn_env just names the variable, never the value).",
        f"Field names and types were inferred from up to {finding.sample_size} sampled "
        f"document(s) per collection; no sampled values were written. Review this list and "
        f"delete any collection or field an agent shouldn't see.",
    ]
    collections = []
    for collection in finding.collections:
        fields = []
        for f in collection.fields:
            entry: dict[str, Any] = {"name": f.name, "type": f.type, "filter": f.filter}
            if f.needs_review:
                entry["needs_review"] = True
                todos.append(
                    f"Review field '{_label(collection.name)}.{f.name}' (needs_review): sampled documents showed "
                    f"{', '.join(f.observed_types)} values; it was typed '{f.type}' with no filter."
                )
            fields.append(entry)
        collections.append({"name": collection.name, "fields": fields})
        for skipped, reason in collection.skipped_fields:
            todos.append(f"Left out field '{_label(collection.name)}.{_label(skipped)}': {reason}.")
    for skipped, reason in finding.skipped_collections:
        todos.append(f"Left out collection '{_label(skipped)}': {reason}.")

    adapter_id = re.sub(r"[^A-Za-z0-9_]", "_", finding.database) or "mongo"
    config = {
        "server": {"name": "legacy-mcp"},
        "adapters": [
            {
                "id": adapter_id,
                "type": "mongodb",
                "config": {
                    "dsn_env": finding.dsn_env,
                    "database": finding.database,
                    "allow_write_operations": False,
                    "collections": collections,
                },
            }
        ],
        "security": {"audit": {"enabled": True, "path": "./legacy2mcp-audit.log"}},
    }
    MongoAdapterSettings.model_validate(config["adapters"][0]["config"])
    return config, todos

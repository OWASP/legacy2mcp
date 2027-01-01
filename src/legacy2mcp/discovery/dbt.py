"""Build an offline DB allowlist from dbt artifacts. Never load dbt profiles."""

import json
import re
from pathlib import Path
from typing import get_args

import yaml

from legacy2mcp.adapters.db.settings import DbAdapterSettings
from legacy2mcp.discovery.contract import ContractError


def _artifact(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("nodes"), dict):
            return data
    except (OSError, ValueError) as exc:
        raise ContractError(f"Cannot read {path}. Run dbt parse or dbt docs generate.") from exc
    raise ContractError(f"Invalid {path}: expected a nodes object.")


def _columns(model: dict, catalog_node: dict) -> dict[str, str]:
    columns = {}
    for key, info in (model.get("columns") or {}).items():
        columns[info.get("name") or key] = info.get("description") or ""
    # Warehouses such as Snowflake fold unquoted names to uppercase. Keep
    # the physical spelling when there is a single case-insensitive match.
    catalog_columns = catalog_node.get("columns") or {}
    physical = {info.get("name") or key: info for key, info in catalog_columns.items()}
    by_lower: dict[str, list[str]] = {}
    for name in physical:
        by_lower.setdefault(name.lower(), []).append(name)
    for key in list(columns):
        matches = by_lower.get(key.lower(), [])
        if key not in physical and len(matches) == 1:
            columns[matches[0]] = columns.pop(key)
    for name, info in physical.items():
        if not columns.get(name):
            columns[name] = info.get("comment") or info.get("type") or ""
    return columns


def build_config(project: Path) -> tuple[dict, list[str], list[dict]]:
    try:
        return _build_config(project)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ContractError("Invalid dbt model metadata. Regenerate target artifacts with dbt docs generate.") from exc


def _build_config(project: Path) -> tuple[dict, list[str], list[dict]]:
    target = project / "target"
    manifest = _artifact(target / "manifest.json")
    metadata = manifest.get("metadata") or {}
    adapter = metadata.get("adapter_type")
    dialect = {"sqlserver": "mssql", "postgresql": "postgres"}.get(adapter, adapter)
    supported = get_args(DbAdapterSettings.model_fields["dialect"].annotation)
    if dialect not in supported:
        raise ContractError(f"Unsupported dbt adapter '{adapter}'. Supported DB dialects: {', '.join(supported)}.")

    catalog_path = target / "catalog.json"
    catalog = _artifact(catalog_path)["nodes"] if catalog_path.exists() else {}
    name = metadata.get("project_name") or project.resolve().name
    adapter_id = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "dbt"
    if adapter_id[0].isdigit():
        adapter_id = "dbt_" + adapter_id
    env = adapter_id.upper() + "_DSN"
    todos = [f"Set {env} to the connection string for the database containing these models."]
    tables = []
    staging = []
    seen = set()
    for uid, node in manifest["nodes"].items():
        if node.get("resource_type") != "model" or node.get("config", {}).get("materialized") == "ephemeral":
            continue
        relation = node.get("alias") or node["name"]
        path = Path(node.get("original_file_path") or "")
        selected = "marts" in path.parts or node.get("access") == "public"
        if not selected and "staging" not in path.parts:
            todos.append(f"Excluded {relation} outside marts. Review before adding it to tables.")
            continue
        columns = _columns(node, catalog.get(uid, {}))
        if not columns:
            todos.append(f"Skipped {relation} without columns. Run dbt docs generate and retry.")
            continue
        table = {
            "name": relation,
            "schema": node.get("schema"),
            "description": node.get("description") or "",
            "columns": columns,
            "operations": ["select"],
        }
        if not selected:
            staging.append(table)
            continue
        if relation in seen:
            raise ContractError(f"Duplicate dbt table '{relation}' would generate conflicting tool names.")
        seen.add(relation)
        tables.append(table)
    if not tables:
        raise ContractError("No marts or public models with columns. Run dbt docs generate and check the manifest.")
    settings = {"dialect": dialect, "dsn_env": env, "tables": tables}
    try:
        DbAdapterSettings.model_validate(settings)
    except ValueError as exc:
        raise ContractError("Invalid dbt table or column metadata. Check the manifest and catalog.") from exc
    return {
        "server": {"name": "legacy-mcp"},
        "adapters": [{"id": adapter_id, "type": "db", "config": settings}],
    }, todos, staging


def staging_comments(tables: list[dict]) -> str:
    """The dbt config ends with the DB tables list. Keep every continuation line disabled."""
    if not tables:
        return ""
    lines = ["    # Staging models: review the columns before uncommenting individual entries."]
    for table in tables:
        entry = yaml.safe_dump([table], sort_keys=False).rstrip()
        lines.extend("    # " + line for line in entry.split("\n"))
    return "\n".join(lines) + "\n"

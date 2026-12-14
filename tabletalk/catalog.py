"""Build a dbt-format ``catalog.json`` from the warehouse's information schema.

dbt writes ``catalog.json`` with ``dbt docs generate``. Some setups never produce
one (the dbt Fusion CLI emits only ``manifest.json``), and without it TableTalk
knows only the columns documented in dbt YAML. This module reads column names,
types, and positions for every queryable relation in the manifest and writes them
in the shape ``Manifest`` already reads.

It reads metadata only: ``information_schema.columns``, filtered by literal schema
names from the manifest. No table data is read.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlglot import exp

from tabletalk import __version__
from tabletalk.connections import ReadOnlyConnection
from tabletalk.manifest import Manifest, Node

GENERATED_BY = "tabletalk catalog"
CATALOG_SCHEMA = "https://schemas.getdbt.com/dbt/catalog/v1.json"


class CatalogError(RuntimeError):
    """The catalog cannot be built or written."""


def _columns_sql(database: str, schemas: list[str], dialect: str) -> str:
    """One query for every column of every table in ``schemas`` of ``database``."""
    # Snowflake has one information schema per database; DuckDB has one shared view
    # that lists every attached catalog, filtered by table_catalog below.
    qualified = database and dialect == "snowflake"
    table = exp.to_table(
        f"{database}.information_schema.columns" if qualified else "information_schema.columns",
        dialect=dialect,
    )
    upper_schema = exp.Upper(this=exp.column("table_schema"))
    condition: exp.Expr = exp.In(
        this=upper_schema,
        expressions=[exp.Literal.string(name) for name in sorted({s.upper() for s in schemas})],
    )
    if database and dialect != "snowflake":  # DuckDB lists every attached catalog
        condition = exp.and_(
            exp.EQ(
                this=exp.Upper(this=exp.column("table_catalog")),
                expression=exp.Literal.string(database.upper()),
            ),
            condition,
        )
    return (
        exp.select(
            exp.column("table_schema"),
            exp.column("table_name"),
            exp.column("column_name"),
            exp.column("data_type"),
            exp.column("ordinal_position"),
        )
        .from_(table)
        .where(condition)
        .sql(dialect=dialect)
    )


def _value(row: dict[str, Any], name: str) -> Any:
    """Read a column whatever case the warehouse returned it in."""
    for key, value in row.items():
        if key.lower() == name:
            return value
    raise CatalogError(f"information_schema row has no {name} column: {sorted(row)}")


def build_catalog(
    manifest: Manifest, connection: ReadOnlyConnection, *, timeout_seconds: int = 120
) -> tuple[dict[str, Any], list[Node]]:
    """Return a dbt-format catalog and the queryable relations it could not find."""
    relations = [node for node in manifest.nodes.values() if node.queryable]
    by_database: dict[str, dict[str, list[Node]]] = defaultdict(lambda: defaultdict(list))
    for node in relations:
        by_database[node.database or ""][node.schema].append(node)

    found: dict[str, dict[str, Any]] = {}
    for database, schemas in sorted(by_database.items()):
        rows = connection.execute(
            _columns_sql(database, list(schemas), connection.dialect),
            timeout_seconds,
            query_tag="tabletalk:catalog",
        )
        columns: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            key = (str(_value(row, "table_schema")).upper(), str(_value(row, "table_name")).upper())
            columns[key].append(row)
        for schema, members in schemas.items():
            for node in members:
                table_rows = columns.get((schema.upper(), (node.alias or node.name).upper()))
                if not table_rows:
                    continue
                ordered = sorted(table_rows, key=lambda item: int(_value(item, "ordinal_position")))
                found[node.unique_id] = {
                    "unique_id": node.unique_id,
                    "metadata": {
                        "type": node.materialized or node.resource_type,
                        "database": node.database,
                        "schema": node.schema,
                        "name": node.alias or node.name,
                    },
                    "columns": {
                        str(_value(item, "column_name")): {
                            "name": str(_value(item, "column_name")),
                            "type": str(_value(item, "data_type")),
                            "index": int(_value(item, "ordinal_position")),
                        }
                        for item in ordered
                    },
                    "stats": {},
                }

    sources = {key: value for key, value in found.items() if key.startswith("source.")}
    models = {key: value for key, value in found.items() if not key.startswith("source.")}
    catalog = {
        "metadata": {
            "dbt_schema_version": CATALOG_SCHEMA,
            "generated_by": GENERATED_BY,
            "tabletalk_version": __version__,
            "generated_at": datetime.now(UTC).isoformat(),
        },
        "nodes": dict(sorted(models.items())),
        "sources": dict(sorted(sources.items())),
        "errors": None,
    }
    missing = [node for node in relations if node.unique_id not in found]
    return catalog, sorted(missing, key=lambda node: node.unique_id)


def write_catalog(catalog: dict[str, Any], path: Path, *, force: bool = False) -> None:
    """Write the catalog; never overwrite one dbt generated unless ``force``."""
    if path.exists() and not force:
        try:
            existing = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            existing = {}
        generated_by = (existing.get("metadata") or {}).get("generated_by")
        if generated_by != GENERATED_BY:
            raise CatalogError(
                f"{path} already exists and was not written by '{GENERATED_BY}'. "
                "Pass --force to replace it, or --output to write elsewhere."
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(catalog, indent=2, sort_keys=False) + "\n")

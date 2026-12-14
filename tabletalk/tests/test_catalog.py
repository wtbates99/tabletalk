"""`tabletalk catalog`: build catalog.json from the warehouse when dbt did not."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tabletalk.catalog import GENERATED_BY, CatalogError, _columns_sql, build_catalog, write_catalog
from tabletalk.connections import ReadOnlyConnection, Target
from tabletalk.manifest import Manifest
from tabletalk.providers.duckdb_provider import DuckDBProvider
from tabletalk.validation import SQLValidationError, validate_sql

MANIFEST = Path(__file__).parents[2] / "examples" / "dbt-analytics" / "target" / "manifest.json"
FCT = "model.analytics.fct_orders"


@pytest.fixture
def connection() -> ReadOnlyConnection:
    """fct_orders exists, with one column dbt YAML does not document; nothing else is built."""
    provider = DuckDBProvider()
    provider.connection.execute("ATTACH ':memory:' AS analytics")
    provider.connection.execute(
        "create table analytics.main.fct_orders (order_id integer, order_date date, "
        "recognized_revenue decimal(18,2), customer_id varchar, warehouse_note varchar)"
    )
    # Same table name in another attached catalog must not leak into this one.
    provider.connection.execute("ATTACH ':memory:' AS other")
    provider.connection.execute("create table other.main.fct_orders (secret varchar)")
    return ReadOnlyConnection(Target("analytics", "dev", "duckdb", {"type": "duckdb"}), provider)


def test_builds_columns_in_warehouse_order_and_lists_what_is_missing(
    connection: ReadOnlyConnection,
) -> None:
    manifest = Manifest.load(MANIFEST, catalog_path="absent.json")
    catalog, missing = build_catalog(manifest, connection)

    columns = catalog["nodes"][FCT]["columns"]
    assert [(c["name"], c["index"]) for c in columns.values()] == [
        ("order_id", 1),
        ("order_date", 2),
        ("recognized_revenue", 3),
        ("customer_id", 4),
        ("warehouse_note", 5),
    ]
    assert columns["recognized_revenue"]["type"] == "DECIMAL(18,2)"
    assert "secret" not in columns
    assert catalog["metadata"]["generated_by"] == GENERATED_BY
    assert FCT not in {node.unique_id for node in missing}
    assert "model.analytics.stg_orders" in {node.unique_id for node in missing}


def test_the_guard_accepts_an_undocumented_column_once_the_catalog_exists(
    connection: ReadOnlyConnection, tmp_path: Path
) -> None:
    without = Manifest.load(MANIFEST, catalog_path="absent.json")
    scope = tuple(node for node in without.nodes.values() if node.unique_id == FCT)
    sql = "select warehouse_note from analytics.main.fct_orders"
    with pytest.raises(SQLValidationError, match="warehouse_note"):
        validate_sql(sql, without, scope, dialect="duckdb", max_rows=10)

    path = tmp_path / "catalog.json"
    write_catalog(build_catalog(without, connection)[0], path)
    with_catalog = Manifest.load(MANIFEST, catalog_path=path)
    scope = tuple(node for node in with_catalog.nodes.values() if node.unique_id == FCT)
    validate_sql(sql, with_catalog, scope, dialect="duckdb", max_rows=10)


def test_never_overwrites_a_catalog_dbt_wrote_unless_forced(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"metadata": {"dbt_version": "1.10.0"}, "nodes": {}}))
    ours = {"metadata": {"generated_by": GENERATED_BY}, "nodes": {}, "sources": {}}

    with pytest.raises(CatalogError, match="--force"):
        write_catalog(ours, path)
    assert "dbt_version" in path.read_text()

    write_catalog(ours, path, force=True)
    write_catalog(ours, path)  # replacing our own file needs no flag
    assert json.loads(path.read_text())["metadata"]["generated_by"] == GENERATED_BY


def test_snowflake_reads_each_databases_own_information_schema() -> None:
    sql = _columns_sql("ANALYTICS_DEV", ["marts", "Staging"], "snowflake")
    assert sql == (
        "SELECT table_schema, table_name, column_name, data_type, ordinal_position "
        "FROM ANALYTICS_DEV.information_schema.columns "
        "WHERE UPPER(table_schema) IN ('MARTS', 'STAGING')"
    )


def test_schema_names_are_literals_not_sql() -> None:
    sql = _columns_sql("db", ["x') or 1=1 --"], "duckdb")
    assert "'X'') OR 1=1 --'" in sql

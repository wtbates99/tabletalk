"""A manifest written by the dbt Fusion engine reads the same as dbt-core's.

``fixtures/fusion/manifest.json`` is ``dbt parse`` from dbt Fusion 2.0.19 on
``examples/dbt-analytics`` (macros dropped, root path replaced). dbt Fusion writes
no catalog.json; ``tabletalk catalog`` covers that (see test_catalog.py).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tabletalk.manifest import Manifest
from tabletalk.semantic_guard import is_sensitive
from tabletalk.validation import SQLValidationError, validate_sql

HERE = Path(__file__).parent
CORE = HERE.parents[1] / "examples" / "dbt-analytics" / "target" / "manifest.json"
FUSION = HERE / "fixtures" / "fusion" / "manifest.json"
FCT = "model.analytics.fct_orders"


@pytest.fixture(scope="module")
def core() -> Manifest:
    return Manifest.load(CORE, catalog_path="absent.json")


@pytest.fixture(scope="module")
def fusion() -> Manifest:
    manifest = Manifest.load(FUSION, catalog_path="absent.json")
    assert manifest.payload["metadata"]["dbt_version"].startswith("2.")
    return manifest


def test_same_resources_lineage_and_tests(core: Manifest, fusion: Manifest) -> None:
    assert set(fusion.nodes) == set(core.nodes)
    for uid, node in core.nodes.items():
        other = fusion.nodes[uid]
        assert (other.name, other.relation_name, other.resource_type) == (
            node.name,
            node.relation_name,
            node.resource_type,
        )
        assert (other.parents, other.children, other.group, other.access) == (
            node.parents,
            node.children,
            node.group,
            node.access,
        )
        assert other.materialized == node.materialized, uid
        assert sorted(t.name for t in other.tests) == sorted(t.name for t in node.tests)
        assert list(other.columns) == list(node.columns)
    assert fusion.exposures == core.exposures
    assert [m.name for m in fusion.metrics] == [m.name for m in core.metrics]


def test_sensitive_columns_and_selectors_match(core: Manifest, fusion: Manifest) -> None:
    for uid, node in core.nodes.items():
        for column in node.columns:
            assert is_sensitive(fusion.nodes[uid], column) == is_sensitive(node, column)
    for selector in ("group:finance", "tag:revenue", "exposure:weekly_revenue"):
        assert [n.unique_id for n in fusion.select((selector,))] == [
            n.unique_id for n in core.select((selector,))
        ]


def test_the_sql_guard_behaves_the_same(core: Manifest, fusion: Manifest) -> None:
    for manifest in (core, fusion):
        scope = manifest.select(("group:finance",))
        validate_sql(
            "select order_date, sum(recognized_revenue) as r from fct_orders group by order_date",
            manifest,
            scope,
            dialect="duckdb",
            max_rows=10,
        )
        with pytest.raises(SQLValidationError):
            validate_sql(
                "select customer_id from fct_orders", manifest, scope, dialect="duckdb", max_rows=10
            )

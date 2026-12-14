"""The only warehouse path for monitors and tools: guard, budget, read-only execution."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from tabletalk.connections import ReadOnlyConnection
from tabletalk.manifest import Manifest, Node
from tabletalk.scan_budget import check_scan_budget, query_tag
from tabletalk.validation import check_result_columns, validate_sql

JsonScalar = str | int | float | bool | None


class QueryRecord(BaseModel):
    """One executed query, as a receipt shows it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: str
    generated: str
    executed: str
    row_count: int
    checks: list[str]
    resources: list[str]  # dbt unique IDs the guard resolved


def json_value(value: Any) -> JsonScalar:
    """Return a JSON-safe scalar: timestamps as ISO text, decimals as numbers.

    NaN and infinity become null: ``json.dumps`` would write them as bare tokens
    that are not valid JSON.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return str(value)


def run_query(
    connection: ReadOnlyConnection,
    manifest: Manifest,
    scope: Iterable[Node],
    sql: str,
    *,
    purpose: str,
    max_rows: int,
    timeout_seconds: int,
    max_scan_bytes: int | None,
    tag: tuple[str, str],
    allow_sensitive: tuple[str, ...] = (),
) -> tuple[tuple[dict[str, Any], ...], QueryRecord]:
    """Validate ``sql`` against ``scope``, check the scan budget, and execute read-only.

    Raises ``SQLValidationError``, ``ScanBudgetError``, or a connection error. Rows keep
    their warehouse types; use ``json_value`` before storing them.
    """
    validated = validate_sql(
        sql,
        manifest,
        tuple(scope),
        dialect=connection.dialect,
        max_rows=max_rows,
        allow_sensitive=allow_sensitive,
    )
    checks = list(validated.checks)
    if max_scan_bytes is not None:
        checks.append(check_scan_budget(connection, validated.executed, max_scan_bytes))
    rows = connection.execute(validated.executed, timeout_seconds, query_tag=query_tag(*tag))
    checks.append(
        check_result_columns(validated, tuple(dict.fromkeys(key for row in rows for key in row)))
    )
    return rows, QueryRecord(
        purpose=purpose,
        generated=sql,
        executed=validated.executed,
        row_count=len(rows),
        checks=[check.name for check in checks],
        resources=[node.unique_id for node in validated.nodes],
    )

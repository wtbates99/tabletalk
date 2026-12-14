"""Context tools: named, read-only, parameterized queries on one dbt model each.

Arguments become typed SQL literals in the parsed tree, never interpolated text, and
the bound SQL passes the same guard as every other query. A failed call is reported
with status ``unknown``: a tool that could not answer says nothing about the cause.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlglot import exp, parse_one

from tabletalk.agentic.warehouse import JsonScalar, QueryRecord, json_value, run_query
from tabletalk.connections import ReadOnlyConnection
from tabletalk.manifest import Manifest, Node
from tabletalk.validation import validate_sql

if TYPE_CHECKING:
    from tabletalk.agentic.spec import ResolvedTool, ToolParameter

_SAMPLES: dict[str, Any] = {
    "string": "sample",
    "integer": 1,
    "number": 1.5,
    "boolean": True,
    "timestamp": "2000-01-01T00:00:00",
    "date": "2000-01-01",
}


class ToolArgumentError(ValueError):
    """An argument is missing, unexpected, or has the wrong type."""


class ToolRun(BaseModel):
    """One tool call and what it returned."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool: str
    origin: Literal["prefetch", "model"]
    arguments: dict[str, JsonScalar | list[JsonScalar]]
    status: Literal["ok", "unknown"]
    rows: list[dict[str, JsonScalar]] = []
    evidence_rows: list[int] = []
    error: str | None = None
    query: QueryRecord | None = None
    cites: list[str] = []  # dbt unique IDs the rows came from


def _literals(parameter: ToolParameter, name: str, value: Any) -> list[exp.Expr]:
    """One literal for a scalar parameter; one per element for an array parameter."""
    if parameter.type != "array":
        return [_literal(parameter, name, value)]
    if not isinstance(value, list) or not value:
        raise ToolArgumentError(f"{name} must be a non-empty list")
    if len(value) > parameter.max_items:
        raise ToolArgumentError(f"{name} has {len(value)} items; at most {parameter.max_items}")
    return [_literal(parameter, f"{name}[{index}]", item) for index, item in enumerate(value)]


def _literal(parameter: ToolParameter, name: str, value: Any) -> exp.Expr:
    kind = parameter.scalar
    if kind == "string":
        if not isinstance(value, str):
            raise ToolArgumentError(f"{name} must be a string")
        if parameter.enum is not None and value not in parameter.enum:
            raise ToolArgumentError(f"{name} must be one of {parameter.enum}")
        return exp.Literal.string(value)
    if kind == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ToolArgumentError(f"{name} must be an integer")
        return exp.Literal.number(value)
    if kind == "number":
        if not isinstance(value, int | float) or isinstance(value, bool):
            raise ToolArgumentError(f"{name} must be a number")
        return exp.Literal.number(value)
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ToolArgumentError(f"{name} must be true or false")
        return exp.Boolean(this=value)
    if kind == "date":
        try:
            parsed_date = date.fromisoformat(str(value))
        except ValueError as exc:
            raise ToolArgumentError(f"{name} must be an ISO date") from exc
        return exp.cast(exp.Literal.string(parsed_date.isoformat()), "DATE")
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ToolArgumentError(f"{name} must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is not None:  # Tools take UTC; stored timestamps carry no offset.
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return exp.cast(exp.Literal.string(parsed.isoformat(sep=" ")), "TIMESTAMP")


def bind(tool: ResolvedTool, arguments: dict[str, Any], *, dialect: str) -> str:
    """Return the tool's SQL with every placeholder replaced by a typed literal."""
    expected = set(tool.spec.parameters)
    missing = sorted(expected - set(arguments))
    extra = sorted(set(arguments) - expected)
    if missing or extra:
        problems = []
        if missing:
            problems.append("missing " + ", ".join(missing))
        if extra:
            problems.append("unexpected " + ", ".join(extra))
        raise ToolArgumentError(f"Tool {tool.spec.name}: " + "; ".join(problems))
    literals = {
        name: _literals(parameter, name, arguments[name])
        for name, parameter in tool.spec.parameters.items()
    }

    def replace(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.In):  # col IN (:ids) -> col IN ('a', 'b')
            expanded: list[exp.Expr] = []
            for item in node.expressions:
                if isinstance(item, exp.Placeholder):
                    expanded.extend(value.copy() for value in literals[str(item.this)])
                else:
                    expanded.append(item)
            return node.__class__(this=node.this, expressions=expanded)
        if isinstance(node, exp.Placeholder):
            return literals[str(node.this)][0].copy()
        return node

    return parse_one(tool.spec.sql, read=dialect).transform(replace).sql(dialect=dialect)


def check_placeholders(tool: ResolvedTool, *, dialect: str) -> None:
    """Array parameters may appear only as ``column IN (:name)``; scalars anywhere else."""
    from tabletalk.agentic.spec import SpecError

    for node in parse_one(tool.spec.sql, read=dialect).find_all(exp.Placeholder):
        name = str(node.this)
        parameter = tool.spec.parameters.get(name)
        if parameter is None:
            raise SpecError(f"tool {tool.spec.name}: :{name} is not a declared parameter")
        in_list = isinstance(node.parent, exp.In) and node.arg_key == "expressions"
        if parameter.type == "array" and not in_list:
            raise SpecError(
                f"tool {tool.spec.name}: array parameter :{name} must be used as "
                f"column IN (:{name})"
            )


def validate_tool_sql(tool: ResolvedTool, *, dialect: str) -> None:
    """Check the tool's SQL with sample arguments against its one-model scope."""
    from tabletalk.agentic.spec import SpecError
    from tabletalk.validation import SQLValidationError

    check_placeholders(tool, dialect=dialect)
    samples: dict[str, Any] = {}
    for name, item in tool.spec.parameters.items():
        sample = item.enum[0] if item.enum else _SAMPLES[item.scalar]
        samples[name] = [sample, sample] if item.type == "array" else sample
    try:
        validate_sql(
            bind(tool, samples, dialect=dialect),
            tool.manifest,
            tool.nodes,
            dialect=dialect,
            max_rows=tool.spec.max_rows,
        )
    except SQLValidationError as exc:
        raise SpecError(f"tool {tool.spec.name}: sql fails the SQL guard: {exc}") from exc


def definition(tool: ResolvedTool) -> dict[str, Any]:
    """Return the Responses API function-tool definition the model sees."""
    json_types = {
        "string": "string",
        "integer": "integer",
        "number": "number",
        "boolean": "boolean",
        "timestamp": "string",
        "date": "string",
    }
    properties: dict[str, Any] = {}
    for name, item in tool.spec.parameters.items():
        description = item.description
        if item.scalar == "timestamp":
            description += " Format: ISO 8601, for example 2026-03-10T19:00:00."
        if item.scalar == "date":
            description += " Format: YYYY-MM-DD."
        if item.type == "array":
            element: dict[str, Any] = {"type": json_types[item.scalar]}
            if item.enum:
                element["enum"] = list(item.enum)
            prop: dict[str, Any] = {
                "type": "array",
                "items": element,
                "description": f"{description} At most {item.max_items} values.",
            }
        else:
            prop = {"type": json_types[item.type], "description": description}
            if item.enum:
                prop["enum"] = list(item.enum)
        properties[name] = prop
    return {
        "type": "function",
        "name": tool.spec.name,
        "description": tool.spec.description.strip(),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": list(properties),
            "properties": properties,
        },
        "strict": True,
    }


def call(
    tool: ResolvedTool,
    arguments: dict[str, Any],
    *,
    connection: ReadOnlyConnection,
    origin: Literal["prefetch", "model"],
    tag: tuple[str, str],
    max_scan_bytes: int | None = None,
) -> ToolRun:
    """Run one tool call. Every failure becomes status ``unknown`` with the reason."""
    safe_arguments = {
        str(key): [json_value(item) for item in value]
        if isinstance(value, list)
        else json_value(value)
        for key, value in arguments.items()
    }
    try:
        sql = bind(tool, arguments, dialect=connection.dialect)
        rows, record = run_query(
            connection,
            tool.manifest,
            tool.nodes,
            sql,
            purpose=f"tool:{tool.spec.name}",
            max_rows=tool.spec.max_rows,
            timeout_seconds=tool.spec.timeout_seconds,
            max_scan_bytes=max_scan_bytes,
            tag=tag,
        )
    except Exception as exc:  # noqa: BLE001 - any failure means the answer is unknown
        return ToolRun(
            tool=tool.spec.name,
            origin=origin,
            arguments=safe_arguments,
            status="unknown",
            error=f"{type(exc).__name__}: {exc}",
        )
    return ToolRun(
        tool=tool.spec.name,
        origin=origin,
        arguments=safe_arguments,
        status="ok",
        rows=[{key: json_value(value) for key, value in row.items()} for row in rows],
        query=record,
        cites=record.resources,
    )


def parse_arguments(text: str) -> dict[str, Any]:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ToolArgumentError("Tool arguments must be a JSON object")
    return value


# --- built-in tools ----------------------------------------------------------------

DESCRIBE_MODEL = "describe_model"
LINEAGE = "lineage"
SEARCH_MODELS = "search_models"
SQL = "sql"


def builtin_definitions(*, sql: bool) -> list[dict[str, Any]]:
    """Metadata tools every tool-using agent gets, plus the guarded sql tool if enabled."""
    model = {"type": "string", "description": "dbt model name or unique_id in this agent's scope"}
    definitions: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": SEARCH_MODELS,
            "description": (
                "Find the dbt models in this agent's scope that match keywords, by name, "
                "description, and column. Use it when you do not know which model holds "
                "something."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["query"],
                "properties": {
                    "query": {"type": "string", "description": "Keywords, for example 'scrap'"}
                },
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": DESCRIBE_MODEL,
            "description": (
                "What a dbt model means: description, columns, data tests and their latest "
                "status, and owner. Use it to explain where a number comes from."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["model"],
                "properties": {"model": model},
            },
            "strict": True,
        },
        {
            "type": "function",
            "name": LINEAGE,
            "description": (
                "The full upstream and downstream chain of a dbt model (distance 1 = direct "
                "parent or child), and every exposure it feeds."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["model"],
                "properties": {"model": model},
            },
            "strict": True,
        },
    ]
    if sql:
        definitions.append(
            {
                "type": "function",
                "name": SQL,
                "description": (
                    "Last resort: one read-only SELECT over the dbt models in this agent's "
                    "scope, for questions no other tool answers. The SQL guard checks it."
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["sql"],
                    "properties": {"sql": {"type": "string", "description": "One SELECT"}},
                },
                "strict": True,
            }
        )
    return definitions


def _scoped(scope: tuple[Node, ...], reference: str) -> Node:
    wanted = reference.strip().casefold()
    for node in scope:
        if wanted in {node.name.casefold(), node.unique_id.casefold()}:
            return node
    names = ", ".join(sorted(node.name for node in scope))
    raise ToolArgumentError(f"'{reference}' is not in this agent's scope. Known models: {names}")


def _words(text: str) -> set[str]:
    return {word for word in re.split(r"[^0-9a-z]+", text.casefold()) if len(word) > 1}


def search_models(scope: tuple[Node, ...], query: str, *, limit: int = 10) -> dict[str, Any]:
    """Rank in-scope models by keyword overlap: name 3, column name 2, description 1."""
    wanted = _words(query)
    if not wanted:
        raise ToolArgumentError("query needs at least one keyword")
    matches = []
    for node in scope:
        columns = [
            column.name
            for column in node.columns.values()
            if wanted & (_words(column.name) | _words(column.description or ""))
        ]
        score = (
            3 * len(wanted & _words(node.name))
            + 2 * len(columns)
            + len(wanted & _words(node.description or ""))
        )
        if score:
            matches.append((score, node, columns))
    matches.sort(key=lambda item: (-item[0], item[1].name))
    return {
        "query": query,
        "models": [
            {
                "model": node.name,
                "unique_id": node.unique_id,
                "description": (node.description or "")[:300],
                "matching_columns": columns,
            }
            for _, node, columns in matches[:limit]
        ],
    }


def describe_model(manifest: Manifest, scope: tuple[Node, ...], reference: str) -> dict[str, Any]:
    node = _scoped(scope, reference)
    return {
        "unique_id": node.unique_id,
        "relation": node.relation_name,
        "description": node.description,
        "owner": node.owner,
        "columns": [
            {
                "name": column.name,
                "type": column.physical_type or column.data_type,
                "description": column.description,
            }
            for column in node.columns.values()
        ],
        "tests": [
            {"name": test.name, "column": test.column_name, "status": test.status or "not run"}
            for test in node.tests
        ],
    }


LINEAGE_LIMIT = 100


def _walk(manifest: Manifest, start: Node, direction: str) -> tuple[list[dict[str, Any]], bool]:
    """Breadth-first over parents or children: every resource with its distance."""
    found: list[dict[str, Any]] = []
    seen = {start.unique_id}
    frontier = [start.unique_id]
    distance = 0
    while frontier:
        distance += 1
        following: list[str] = []
        for uid in frontier:
            node = manifest.nodes.get(uid)
            if node is None:
                continue
            for other in node.parents if direction == "up" else node.children:
                if other in seen or other.startswith("test."):
                    continue
                seen.add(other)
                if len(found) == LINEAGE_LIMIT:
                    return found, True
                found.append({"unique_id": other, "distance": distance})
                following.append(other)
        frontier = following
    return found, False


def lineage(manifest: Manifest, scope: tuple[Node, ...], reference: str) -> dict[str, Any]:
    """The full upstream and downstream chain of a model, and every exposure it feeds."""
    node = _scoped(scope, reference)
    upstream, upstream_truncated = _walk(manifest, node, "up")
    downstream, downstream_truncated = _walk(manifest, node, "down")
    fed = {node.unique_id, *(item["unique_id"] for item in downstream)}
    return {
        "unique_id": node.unique_id,
        "upstream": upstream,
        "downstream": downstream,
        "exposures": [
            exposure.name for exposure in manifest.exposures if fed & set(exposure.parents)
        ],
        "truncated": upstream_truncated or downstream_truncated,
    }


def call_sql(
    sql: str,
    *,
    manifest: Manifest,
    scope: tuple[Node, ...],
    connection: ReadOnlyConnection,
    max_rows: int,
    timeout_seconds: int,
    max_scan_bytes: int | None,
    allow_sensitive: tuple[str, ...],
    tag: tuple[str, str],
) -> ToolRun:
    """The guarded escape hatch: model-written SQL through the same guard and scope."""
    try:
        rows, record = run_query(
            connection,
            manifest,
            scope,
            sql,
            purpose="tool:sql",
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
            max_scan_bytes=max_scan_bytes,
            tag=tag,
            allow_sensitive=allow_sensitive,
        )
    except Exception as exc:  # noqa: BLE001 - reported to the model and the receipt
        return ToolRun(
            tool=SQL,
            origin="model",
            arguments={"sql": sql},
            status="unknown",
            error=f"{type(exc).__name__}: {exc}",
        )
    return ToolRun(
        tool=SQL,
        origin="model",
        arguments={"sql": sql},
        status="ok",
        rows=[{key: json_value(value) for key, value in row.items()} for row in rows],
        query=record,
        cites=record.resources,
    )

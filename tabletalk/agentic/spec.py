"""Tool and monitor YAML: loading, typing, and validation against the dbt manifest.

The YAML only references dbt resources and columns by name. Descriptions, tests,
lineage, and owners stay in dbt and are read from the manifest when needed.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlglot import exp, parse_one
from sqlglot.errors import ParseError

from tabletalk.manifest import Manifest, ManifestError, Node
from tabletalk.schemas import MONITOR_SCHEMA, TOOL_SCHEMA, content_digest

if TYPE_CHECKING:
    from tabletalk.agents import Agent

NAME_PATTERN = r"^[a-z][a-z0-9_-]*$"
IDENTIFIER_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"


class SpecError(ValueError):
    """A tool or monitor file is invalid, or does not match the dbt manifest."""


def parse_duration(value: Any) -> timedelta:
    """Parse ``90s``, ``15m``, ``2h``, or ``1d`` into a timedelta."""
    if isinstance(value, timedelta):
        return value
    match = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(value))
    if match is None:
        raise ValueError(f"'{value}' is not a duration such as 30s, 15m, 2h, or 1d")
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    return timedelta(**{units[match.group(2)]: int(match.group(1))})


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]
Identifier = Annotated[str, Field(pattern=IDENTIFIER_PATTERN)]
Name = Annotated[str, Field(pattern=NAME_PATTERN)]


class _Spec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"'{value}' is not an IANA time zone such as America/Chicago") from exc
    return value


# --- tools -------------------------------------------------------------------------

ScalarType = Literal["string", "integer", "number", "boolean", "timestamp", "date"]
ParamType = ScalarType | Literal["array"]


class ToolParameter(_Spec):
    type: ParamType
    description: str = Field(min_length=1)
    enum: list[str] | None = None
    items: ScalarType | None = None  # element type of an array parameter
    max_items: int = Field(default=100, ge=1, le=1000)

    @model_validator(mode="after")
    def _array(self) -> ToolParameter:
        if self.type == "array" and self.items is None:
            raise ValueError("an array parameter needs items: <type>")
        if self.type != "array" and self.items is not None:
            raise ValueError("items applies only to type: array")
        if self.enum is not None and "string" not in (self.type, self.items):
            raise ValueError("enum applies only to strings")
        return self

    @property
    def scalar(self) -> ScalarType:
        """The type of one value: the element type for arrays."""
        return self.items if self.items is not None else self.type  # type: ignore[return-value]


class ToolSpec(_Spec):
    schema_version: Literal["tabletalk.tool/v1"]
    name: Name
    description: str = Field(min_length=1)
    # The dbt models the SQL may read: one with ``model``, or several with ``models``.
    model: str | None = None
    models: list[str] = []
    parameters: dict[Identifier, ToolParameter] = {}
    sql: str = Field(min_length=1)
    max_rows: int = Field(default=50, ge=1)
    timeout_seconds: int = Field(default=30, ge=1)
    digest: str = ""
    path: Path | None = None

    @property
    def model_names(self) -> tuple[str, ...]:
        return (self.model,) if self.model else tuple(self.models)

    @model_validator(mode="after")
    def _one_kind_of_model(self) -> ToolSpec:
        if self.model and self.models:
            raise ValueError("set model or models, not both")
        if not self.model_names:
            raise ValueError("set model (one dbt model) or models (a list)")
        if len(set(self.models)) != len(self.models):
            raise ValueError("models lists a model twice")
        return self

    @model_validator(mode="after")
    def _placeholders(self) -> ToolSpec:
        try:
            tree = parse_one(self.sql)
        except ParseError as exc:
            raise ValueError(f"sql could not be parsed: {exc}") from exc
        placeholders = list(tree.find_all(exp.Placeholder))
        if any(node.this is None for node in placeholders):
            raise ValueError("sql must use named parameters such as :line_id, not ?")
        used = {str(node.this) for node in placeholders}
        undeclared = sorted(used - set(self.parameters))
        unused = sorted(set(self.parameters) - used)
        if undeclared:
            raise ValueError("sql uses undeclared parameters: " + ", ".join(undeclared))
        if unused:
            raise ValueError("declared parameters are not used in sql: " + ", ".join(unused))
        return self


# --- monitors ----------------------------------------------------------------------


class Measure(_Spec):
    column: Identifier
    agg: Literal["sum", "count", "avg", "min", "max"]


class Source(_Spec):
    model: str
    measure: Measure
    time_column: Identifier
    time_column_timezone: str = "UTC"
    loaded_at_column: Identifier | None = None

    @field_validator("time_column_timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        return _zone(value)


class Exclusion(_Spec):
    """Rows of a dbt model that mark windows when a low value is expected."""

    model: str
    start_column: Identifier
    end_column: Identifier
    match: dict[Identifier, Identifier] = {}


class _Comparison(_Spec):
    """Thresholds shared by the comparison functions."""

    aggregate: Literal["median", "mean"] = "median"
    drop_pct: float | None = Field(default=None, gt=0, le=100)
    rise_pct: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _thresholds(self) -> _Comparison:
        if self.drop_pct is None and self.rise_pct is None:
            raise ValueError("set drop_pct, rise_pct, or both")
        return self


class BaselineParams(_Comparison):
    """``compare_to_baseline@1``: the same window on the same weekday in prior weeks."""

    baseline_weeks: int = Field(ge=1, le=52)
    min_baseline_weeks: int = Field(ge=1)
    min_baseline_value: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _weeks(self) -> BaselineParams:
        if self.min_baseline_weeks > self.baseline_weeks:
            raise ValueError("min_baseline_weeks cannot exceed baseline_weeks")
        return self

    @property
    def periods(self) -> int:
        return self.baseline_weeks

    @property
    def min_periods(self) -> int:
        return self.min_baseline_weeks

    @property
    def min_value(self) -> float:
        return self.min_baseline_value


class PreviousParams(_Comparison):
    """``compare_to_previous@1``: the window against the windows just before it."""

    previous_windows: int = Field(default=1, ge=1, le=52)
    min_previous_windows: int | None = Field(default=None, ge=1)
    min_previous_value: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _windows(self) -> PreviousParams:
        if (self.min_previous_windows or 0) > self.previous_windows:
            raise ValueError("min_previous_windows cannot exceed previous_windows")
        return self

    @property
    def periods(self) -> int:
        return self.previous_windows

    @property
    def min_periods(self) -> int:
        return self.min_previous_windows or self.previous_windows

    @property
    def min_value(self) -> float:
        return self.min_previous_value


LIBRARY_PARAMS: dict[str, type[BaselineParams] | type[PreviousParams]] = {
    "compare_to_baseline@1": BaselineParams,
    "compare_to_previous@1": PreviousParams,
}


class Check(_Spec):
    library: Literal["compare_to_baseline@1", "compare_to_previous@1"]
    grain: Literal["hour", "day"]
    window: int = Field(default=1, ge=1, le=366)  # grain units per evaluation window
    timezone: str
    dimensions: list[Identifier] = []
    settle: Duration = timedelta(0)
    params: BaselineParams | PreviousParams
    exclusions: list[Exclusion] = []

    @model_validator(mode="before")
    @classmethod
    def _library_params(cls, data: Any) -> Any:
        """Validate ``params`` against the chosen library, with its own error messages."""
        if isinstance(data, dict) and isinstance(data.get("params"), dict):
            model = LIBRARY_PARAMS.get(str(data.get("library")))
            if model is not None:
                try:
                    return {**data, "params": model.model_validate(data["params"])}
                except ValidationError as exc:
                    problems = [
                        ".".join(str(part) for part in ("params", *error["loc"]))
                        + f": {error['msg'].removeprefix('Value error, ')}"
                        for error in exc.errors()
                    ]
                    raise ValueError("; ".join(problems)) from None
        return data

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        return _zone(value)


ArgValue = str | int | float | bool


class PrefetchCall(_Spec):
    """A tool call made before the model, with arguments bound from the breach.

    An argument is a literal, ``$slice.<dimension>``, ``$window.start``, or
    ``$window.end`` (window bounds in the source's storage timezone).
    """

    tool: Name
    args: dict[Identifier, ArgValue] = {}


class Investigate(_Spec):
    agent: Name
    prefetch: list[PrefetchCall] = []
    max_tool_calls: int = Field(default=3, ge=0, le=20)
    max_seconds: int = Field(default=60, ge=1)
    max_total_tokens: int = Field(default=20000, ge=1)


class MonitorSpec(_Spec):
    schema_version: Literal["tabletalk.monitor/v1"]
    name: Name
    description: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    source: Source
    check: Check
    severity: Literal["info", "low", "medium", "high", "critical"] = "medium"
    cooldown: Duration = timedelta(hours=1)
    escalate_after: int | None = Field(default=None, ge=2)
    mode: Literal["shadow", "live"] = "shadow"
    route: str | None = None
    investigate: Investigate | None = None
    max_rows: int = Field(default=1000, ge=1)
    timeout_seconds: int = Field(default=60, ge=1)
    max_scan_bytes: int | None = Field(default=None, ge=1)
    digest: str = ""
    path: Path | None = None

    @property
    def effective_route(self) -> str:
        return self.route or self.owner

    @model_validator(mode="after")
    def _prefetch_references(self) -> MonitorSpec:
        allowed = {"$window.start", "$window.end"} | {
            f"$slice.{dimension}" for dimension in self.check.dimensions
        }
        for call in self.investigate.prefetch if self.investigate else ():
            for name, value in call.args.items():
                if isinstance(value, str) and value.startswith("$") and value not in allowed:
                    raise ValueError(
                        f"prefetch argument {name}={value} must be one of "
                        + ", ".join(sorted(allowed))
                    )
        return self


# --- loading -----------------------------------------------------------------------

_SpecT = TypeVar("_SpecT", bound=_Spec)


def _validation_message(kind: str, path: Path, error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"]) or "(file)"
        message = str(item["msg"]).removeprefix("Value error, ")
        lines.append(f"  {location}: {message}")
    return f"{kind.capitalize()} {path.name} is invalid:\n" + "\n".join(lines)


def _load(path: str | Path, model: type[_SpecT], expected: str, kind: str) -> _SpecT:
    source = Path(path).resolve()
    try:
        payload = yaml.safe_load(source.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise SpecError(f"Could not load {kind} {source}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SpecError(f"{kind.capitalize()} {source.name} must be a YAML mapping")
    if payload.get("schema_version") != expected:
        raise SpecError(
            f"{kind.capitalize()} {source.name} must declare schema_version: {expected}"
        )
    if "digest" in payload or "path" in payload:
        raise SpecError(f"{kind.capitalize()} {source.name}: 'digest' and 'path' are reserved")
    try:
        return model.model_validate({**payload, "digest": content_digest(payload), "path": source})
    except ValidationError as exc:
        raise SpecError(_validation_message(kind, source, exc)) from exc


def load_tool(path: str | Path) -> ToolSpec:
    return _load(path, ToolSpec, TOOL_SCHEMA, "tool")


def load_monitor(path: str | Path) -> MonitorSpec:
    return _load(path, MonitorSpec, MONITOR_SCHEMA, "monitor")


def _load_directory(directory: Path, loader: Any, kind: str) -> dict[str, Any]:
    found: dict[str, Any] = {}
    if not directory.is_dir():
        return found
    for path in sorted((*directory.glob("*.yaml"), *directory.glob("*.yml"))):
        item = loader(path)
        if item.name in found:
            raise SpecError(f"{kind.capitalize()} name '{item.name}' is defined twice")
        found[item.name] = item
    return found


def load_tools(directory: Path) -> dict[str, ToolSpec]:
    return _load_directory(directory, load_tool, "tool")


def load_monitors(directory: Path) -> dict[str, MonitorSpec]:
    return _load_directory(directory, load_monitor, "monitor")


# --- resolution against the manifest ------------------------------------------------


def model_node(manifest: Manifest, reference: str, where: str) -> Node:
    """Resolve a dbt model name or unique_id to exactly one queryable node."""
    try:
        nodes = manifest.select([f"model:{reference}"])
    except ManifestError as exc:
        raise SpecError(f"{where}: dbt model '{reference}' was not found in the manifest") from exc
    if len(nodes) != 1:
        ids = ", ".join(node.unique_id for node in nodes)
        raise SpecError(f"{where}: dbt model '{reference}' is ambiguous: {ids}")
    return nodes[0]


def column_name(node: Node, name: str, where: str) -> str:
    """Return the dbt spelling of a column, or fail naming the resource."""
    for column in node.columns:
        if column.casefold() == name.casefold():
            return column
    raise SpecError(f"{where}: column '{name}' does not exist on {node.unique_id}")


class ResolvedTool:
    """A tool whose models resolved and whose SQL passed the guard."""

    def __init__(self, spec: ToolSpec, manifest: Manifest, *, dialect: str) -> None:
        self.spec = spec
        self.manifest = manifest
        field = "model" if spec.model else "models"
        self.nodes: tuple[Node, ...] = tuple(
            model_node(manifest, name, f"tool {spec.name}: {field}") for name in spec.model_names
        )
        # Fail at load, not mid-conversation: the SQL must pass the guard in its scope.
        from tabletalk.agentic.tools import validate_tool_sql

        validate_tool_sql(self, dialect=dialect)


class ResolvedMonitor:
    """A monitor whose references all resolved against one manifest."""

    def __init__(self, spec: MonitorSpec, manifest: Manifest) -> None:
        where = f"monitor {spec.name}"
        self.spec = spec
        self.manifest = manifest
        self.source = model_node(manifest, spec.source.model, f"{where}: source.model")
        self.measure_column = column_name(
            self.source, spec.source.measure.column, f"{where}: source.measure.column"
        )
        self.time_column = column_name(
            self.source, spec.source.time_column, f"{where}: source.time_column"
        )
        self.loaded_at_column = (
            column_name(self.source, spec.source.loaded_at_column, f"{where}: loaded_at_column")
            if spec.source.loaded_at_column
            else None
        )
        self.dimensions = tuple(
            column_name(self.source, name, f"{where}: check.dimensions")
            for name in spec.check.dimensions
        )
        self.exclusions: list[tuple[Exclusion, Node]] = []
        for index, item in enumerate(spec.check.exclusions):
            label = f"{where}: check.exclusions[{index}]"
            node = model_node(manifest, item.model, label)
            column_name(node, item.start_column, label)
            column_name(node, item.end_column, label)
            for exclusion_column, dimension in item.match.items():
                column_name(node, exclusion_column, f"{label}.match")
                if dimension.casefold() not in {name.casefold() for name in self.dimensions}:
                    raise SpecError(f"{label}.match: '{dimension}' is not one of check.dimensions")
            self.exclusions.append((item, node))

    @property
    def scope(self) -> tuple[Node, ...]:
        """Every dbt resource the deterministic queries may read."""
        nodes = {self.source.unique_id: self.source}
        nodes.update({node.unique_id: node for _, node in self.exclusions})
        return tuple(nodes.values())


def check_investigation(monitor: MonitorSpec, agent: Agent, tools: dict[str, ToolSpec]) -> None:
    """The investigating agent must exist, list this monitor, and own every prefetch tool."""
    investigate = monitor.investigate
    if investigate is None:
        return
    where = f"monitor {monitor.name}: investigate"
    if agent.name != investigate.agent:
        raise SpecError(f"{where}.agent is '{investigate.agent}', not '{agent.name}'")
    if monitor.name not in agent.monitors:
        raise SpecError(f"{where}: agent '{agent.name}' does not list this monitor")
    for call in investigate.prefetch:
        if call.tool not in agent.tools or call.tool not in tools:
            raise SpecError(f"{where}.prefetch: agent '{agent.name}' has no tool '{call.tool}'")
        expected = set(tools[call.tool].parameters)
        if set(call.args) != expected:
            raise SpecError(
                f"{where}.prefetch: {call.tool} needs arguments " + ", ".join(sorted(expected))
            )

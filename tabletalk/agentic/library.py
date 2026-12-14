"""Standard functions for monitors: window math, SQL compilation, deterministic decisions.

SQL only aggregates. Python decides, so every outcome is testable without a
warehouse. Two functions share one evaluation, with its data gate (stale and
missing data) and exclusions (planned downtime):

- ``compare_to_baseline@1``: the window against the same local window on the same
  weekday in prior weeks.
- ``compare_to_previous@1``: the window against the windows just before it, for
  example the last 7 days against the 7 days before that.

Outcomes per slice, checked in this order:

1. ``data_problem/stale``: no row loaded at or after the window end, so the window
   may still be filling. Stale data is never reported as a drop.
2. ``suppressed/planned_downtime``: an exclusion row overlaps the window.
3. ``data_problem/missing``: the slice has no row in the window.
4. ``not_evaluated/insufficient_baseline``: fewer usable baseline periods than
   required. A period is unusable when it has no rows or overlaps an exclusion.
5. ``not_evaluated/baseline_too_small``: the baseline is zero or below the minimum,
   so a percentage change would mean nothing.
6. ``breach/drop`` or ``breach/rise`` past the threshold, else ``ok``.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from sqlglot import exp

from tabletalk.agentic.spec import ResolvedMonitor
from tabletalk.manifest import Node

Outcome = Literal["ok", "breach", "data_problem", "not_evaluated", "suppressed"]


class WindowError(ValueError):
    """The window end is not aligned to the grain, or has no time zone."""


class NotSettledError(ValueError):
    """The window has not been closed for the settle period yet."""


@dataclass(frozen=True)
class Window:
    """One evaluation window: local bounds for people, storage bounds for SQL."""

    start: datetime
    end: datetime
    storage_zone: ZoneInfo

    @property
    def storage_start(self) -> datetime:
        return self.start.astimezone(self.storage_zone).replace(tzinfo=None)

    @property
    def storage_end(self) -> datetime:
        return self.end.astimezone(self.storage_zone).replace(tzinfo=None)


def evaluation_window(monitor: ResolvedMonitor, window_end: datetime) -> Window:
    """Return the window ending at ``window_end``, which must align to the grain."""
    if window_end.tzinfo is None:
        raise WindowError("--window-end needs a UTC offset, for example 2026-03-10T20:00:00Z")
    check = monitor.spec.check
    local_end = window_end.astimezone(ZoneInfo(check.timezone))
    aligned = local_end.minute == local_end.second == local_end.microsecond == 0
    if check.grain == "day":
        aligned = aligned and local_end.hour == 0
    if not aligned:
        raise WindowError(
            f"Window end {local_end.isoformat()} is not on a {check.grain} boundary in "
            f"{check.timezone}"
        )
    start = _shift(local_end, check.grain, -check.window, check.timezone)
    return Window(start, local_end, ZoneInfo(monitor.spec.source.time_column_timezone))


def _shift(moment: datetime, grain: str, units: int, zone: str) -> datetime:
    """Move by whole grain units: hours in absolute time, days on the local calendar."""
    if grain == "hour":
        return (moment.astimezone(UTC) + timedelta(hours=units)).astimezone(ZoneInfo(zone))
    return _local(moment.replace(tzinfo=None) + timedelta(days=units), zone)


def latest_window_end(monitor: ResolvedMonitor, as_of: datetime) -> datetime:
    """Return the end of the latest window that is complete and settled at ``as_of``."""
    if as_of.tzinfo is None:
        raise WindowError("--as-of needs a UTC offset")
    check = monitor.spec.check
    local = (as_of - check.settle).astimezone(ZoneInfo(check.timezone))
    if check.grain == "hour":
        floored = local.replace(minute=0, second=0, microsecond=0)
    else:
        floored = _local(
            local.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0), check.timezone
        )
    return floored


def require_settled(monitor: ResolvedMonitor, window: Window, now: datetime) -> None:
    settle = monitor.spec.check.settle
    if now < window.end + settle:
        raise NotSettledError(
            f"Window ending {window.end.isoformat()} is not settled until "
            f"{(window.end + settle).isoformat()}; retry later"
        )


def _local(naive: datetime, zone: str) -> datetime:
    return naive.replace(tzinfo=ZoneInfo(zone))


def baseline_windows(monitor: ResolvedMonitor, window: Window) -> list[Window]:
    """Return the windows the current one is compared with, most recent first.

    ``compare_to_baseline@1``: the same local wall-clock window on the same weekday
    in prior weeks. Wall-clock arithmetic keeps "14:00 last Tuesday" at 14:00
    across a DST change.

    ``compare_to_previous@1``: the windows of the same length immediately before.
    """
    check = monitor.spec.check
    zone = check.timezone
    result = []
    if check.library == "compare_to_previous@1":
        end = window.start
        for _ in range(check.params.periods):
            start = _shift(end, check.grain, -check.window, zone)
            result.append(Window(start, end, window.storage_zone))
            end = start
        return result
    for week in range(1, check.params.periods + 1):
        shift = timedelta(weeks=week)
        start = _local(window.start.replace(tzinfo=None) - shift, zone)
        end = _local(window.end.replace(tzinfo=None) - shift, zone)
        result.append(Window(start, end, window.storage_zone))
    return result


def baseline_label(monitor: ResolvedMonitor, used: int) -> str:
    """How the baseline is described to people: 'over 3 prior weeks'."""
    check = monitor.spec.check
    if check.library == "compare_to_baseline@1":
        return f"over {used} prior week{'s' if used != 1 else ''}"
    length = f"{check.window} {check.grain}s" if check.window > 1 else f"{check.grain}"
    if check.params.periods == 1:
        return f"in the previous {length}"
    return f"over the {used} previous {length} windows"


def _table(node: Node, dialect: str) -> exp.Table:
    name = node.relation_name or ".".join(part for part in (node.schema, node.alias) if part)
    return exp.to_table(name, dialect=dialect)


def _timestamp(value: datetime) -> exp.Expr:
    return exp.cast(exp.Literal.string(value.isoformat(sep=" ")), "TIMESTAMP")


def _inside(column: str, window: Window) -> exp.Expr:
    return exp.and_(
        exp.GTE(this=exp.column(column), expression=_timestamp(window.storage_start)),
        exp.LT(this=exp.column(column), expression=_timestamp(window.storage_end)),
    )


def aggregate_sql(monitor: ResolvedMonitor, windows: list[Window], dialect: str) -> str:
    """One query: the measure and row count per slice and period (0 = current window)."""
    period = exp.Case(
        ifs=[
            exp.If(this=_inside(monitor.time_column, window), true=exp.Literal.number(index))
            for index, window in enumerate(windows)
        ]
    )
    agg = monitor.spec.source.measure.agg
    measure = exp.column(monitor.measure_column)
    value: exp.Expr = {
        "sum": exp.Sum(this=measure),
        "count": exp.Count(this=measure),
        "avg": exp.Avg(this=measure),
        "min": exp.Min(this=measure),
        "max": exp.Max(this=measure),
    }[agg]
    dimensions = [exp.column(name) for name in monitor.dimensions]
    query = (
        exp.select(
            *dimensions,
            exp.alias_(period, "period_index"),
            exp.alias_(value, "measure_value"),
            exp.alias_(exp.Count(this=exp.Star()), "row_count"),
        )
        .from_(_table(monitor.source, dialect))
        .where(exp.or_(*(_inside(monitor.time_column, window) for window in windows)))
        .group_by(*[name.copy() for name in dimensions], period.copy())
    )
    return query.sql(dialect=dialect)


def high_water_sql(monitor: ResolvedMonitor, window: Window, dialect: str) -> str:
    """The latest load at or after the window start (loaded_at, else the time column)."""
    column = monitor.loaded_at_column or monitor.time_column
    return (
        exp.select(exp.alias_(exp.Max(this=exp.column(column)), "high_water_mark"))
        .from_(_table(monitor.source, dialect))
        .where(
            exp.GTE(
                this=exp.column(monitor.time_column),
                expression=_timestamp(window.storage_start),
            )
        )
        .sql(dialect=dialect)
    )


def exclusion_sql(
    monitor: ResolvedMonitor, index: int, start: datetime, end: datetime, dialect: str
) -> str:
    """Exclusion rows that overlap [start, end), with their match columns."""
    item, node = monitor.exclusions[index]
    return (
        exp.select(
            *[exp.column(name) for name in item.match],
            exp.alias_(exp.column(item.start_column), "exclusion_start"),
            exp.alias_(exp.column(item.end_column), "exclusion_end"),
        )
        .from_(_table(node, dialect))
        .where(
            exp.and_(
                exp.LT(this=exp.column(item.start_column), expression=_timestamp(end)),
                exp.GT(this=exp.column(item.end_column), expression=_timestamp(start)),
            )
        )
        .sql(dialect=dialect)
    )


class Numbers(BaseModel):
    """The deterministic numbers behind one slice's outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    actual: float | None = None
    actual_rows: int = 0
    baseline: float | None = None
    baseline_values: list[float] = []
    baseline_periods_used: int = 0
    baseline_periods_skipped: list[str] = []
    change_pct: float | None = None
    lower_threshold: float | None = None
    upper_threshold: float | None = None


class SliceResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    slice: dict[str, str]
    outcome: Outcome
    reason: str
    detail: str
    numbers: Numbers


@dataclass(frozen=True)
class ExclusionRow:
    match: dict[str, str]  # monitor dimension -> value
    start: datetime
    end: datetime


def _key(row: dict[str, Any], dimensions: tuple[str, ...]) -> tuple[str, ...]:
    return tuple("(null)" if row.get(name) is None else str(row[name]) for name in dimensions)


def _excluded(exclusions: list[ExclusionRow], slice_: dict[str, str], window: Window) -> bool:
    return any(
        item.start < window.storage_end
        and item.end > window.storage_start
        and all(slice_.get(dimension) == value for dimension, value in item.match.items())
        for item in exclusions
    )


def _number(value: Any) -> float:
    return float(value) if value is not None else 0.0


def _fmt(value: float) -> str:
    return f"{value:g}" if abs(value) >= 1 or value == 0 else f"{value:.3g}"


def evaluate(
    monitor: ResolvedMonitor,
    window: Window,
    baselines: list[Window],
    rows: tuple[dict[str, Any], ...],
    high_water_mark: datetime | None,
    exclusions: list[ExclusionRow],
) -> list[SliceResult]:
    """Decide each slice's outcome from aggregate rows. No model, no warehouse."""
    params = monitor.spec.check.params
    dimensions = monitor.dimensions
    by_slice: dict[tuple[str, ...], dict[int, dict[str, Any]]] = {}
    for row in rows:
        if row.get("period_index") is None:
            continue
        by_slice.setdefault(_key(row, dimensions), {})[int(row["period_index"])] = row
    if not by_slice:
        by_slice[tuple("(all)" for _ in dimensions)] = {}
    stale = high_water_mark is None or high_water_mark < window.storage_end
    results = []
    for key in sorted(by_slice):
        periods = by_slice[key]
        slice_ = dict(zip(dimensions, key, strict=True))
        current = periods.get(0)
        actual = _number(current["measure_value"]) if current else None
        actual_rows = int(current["row_count"]) if current else 0

        def result(outcome: Outcome, reason: str, detail: str, **numbers: Any) -> SliceResult:
            return SliceResult(
                slice=slice_,
                outcome=outcome,
                reason=reason,
                detail=detail,
                numbers=Numbers(actual=actual, actual_rows=actual_rows, **numbers),
            )

        if stale:
            end = f"{window.storage_end.isoformat(sep=' ')} ({window.storage_zone.key})"
            if high_water_mark is None:
                detail = f"No data has loaded for this window yet; it ends {end}"
            else:
                detail = (
                    f"Data is loaded only up to {high_water_mark.isoformat(sep=' ')}, before "
                    f"the window end {end}; the window may be incomplete"
                )
            results.append(result("data_problem", "stale", detail))
            continue
        if _excluded(exclusions, slice_, window):
            results.append(
                result("suppressed", "planned_downtime", "Planned downtime overlaps the window")
            )
            continue
        if current is None or actual_rows == 0:
            results.append(
                result("data_problem", "missing", "No rows for this slice in the window")
            )
            continue
        values: list[float] = []
        skipped: list[str] = []
        for index, baseline in enumerate(baselines, start=1):
            label = baseline.start.date().isoformat()
            if _excluded(exclusions, slice_, baseline):
                skipped.append(f"{label}: planned downtime")
            elif index not in periods or int(periods[index]["row_count"]) == 0:
                skipped.append(f"{label}: no rows")
            else:
                values.append(_number(periods[index]["measure_value"]))
        base_numbers: dict[str, Any] = {
            "baseline_values": values,
            "baseline_periods_used": len(values),
            "baseline_periods_skipped": skipped,
        }
        if len(values) < params.min_periods:
            results.append(
                result(
                    "not_evaluated",
                    "insufficient_baseline",
                    f"{len(values)} usable baseline periods; {params.min_periods} needed",
                    **base_numbers,
                )
            )
            continue
        baseline_value = (
            statistics.median(values) if params.aggregate == "median" else statistics.fmean(values)
        )
        base_numbers["baseline"] = baseline_value
        if baseline_value <= 0 or baseline_value < params.min_value:
            results.append(
                result(
                    "not_evaluated",
                    "baseline_too_small",
                    f"Baseline {_fmt(baseline_value)} is below the minimum "
                    f"{_fmt(params.min_value)}, so a percentage change is not meaningful",
                    **base_numbers,
                )
            )
            continue
        assert actual is not None
        change = round((actual - baseline_value) / baseline_value * 100, 1)
        lower = baseline_value * (1 - params.drop_pct / 100) if params.drop_pct else None
        upper = baseline_value * (1 + params.rise_pct / 100) if params.rise_pct else None
        base_numbers.update(change_pct=change, lower_threshold=lower, upper_threshold=upper)
        if len(values) == 1:
            compared = f"{_fmt(baseline_value)} {baseline_label(monitor, 1)}"
        else:
            compared = (
                f"a {params.aggregate} baseline of {_fmt(baseline_value)} "
                f"{baseline_label(monitor, len(values))}"
            )
        description = f"{_fmt(actual)} vs {compared} ({change:+g}%)"
        if lower is not None and actual < lower:
            results.append(result("breach", "drop", description, **base_numbers))
        elif upper is not None and actual > upper:
            results.append(result("breach", "rise", description, **base_numbers))
        else:
            results.append(result("ok", "within_threshold", description, **base_numbers))
    return results

"""Monitor runs: deterministic evaluation, incidents, investigation, alerts, receipts.

``run`` is idempotent per (monitor digest, window end, mode): a repeat returns the
stored receipt and publishes nothing new. ``backtest`` replays the same deterministic
evaluation over a range with in-memory incident state, with no model and no publishing.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from tabletalk.agentic import library
from tabletalk.agentic import tools as toolkit
from tabletalk.agentic.alerts import (
    AlertMessage,
    Cause,
    Investigation,
    LocalPublisher,
    MonitorRef,
    Publisher,
    PublishResult,
    WindowRef,
    message_id,
)
from tabletalk.agentic.chat import (
    check_claims,
    monitors_directory,
    resolve_tools,
    system_prompt,
    tool_llm,
    tools_directory,
)
from tabletalk.agentic.incidents import (
    Event,
    IncidentState,
    IncidentStore,
    SqliteIncidentStore,
    incident_key,
    transition,
)
from tabletalk.agentic.library import ExclusionRow, SliceResult, Window
from tabletalk.agentic.loop import AgentLoop, Limits, LoopResult, check_claim
from tabletalk.agentic.spec import (
    MonitorSpec,
    ResolvedMonitor,
    SpecError,
    check_investigation,
    load_monitors,
    load_tools,
)
from tabletalk.agentic.tools import ToolRun
from tabletalk.agentic.warehouse import QueryRecord, json_value, run_query
from tabletalk.connections import ReadOnlyConnection
from tabletalk.inference import CachePolicy
from tabletalk.interfaces import ToolCallingLLM
from tabletalk.project import Project
from tabletalk.schemas import content_digest

MONITOR_RUNS_DIRECTORY = Path(".tabletalk") / "runs" / "monitor"

INVESTIGATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "cause_known", "likely_causes", "unknowns", "next_step"],
    "properties": {
        "summary": {"type": "string"},
        "cause_known": {"type": "boolean"},
        "likely_causes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cause", "confidence", "evidence"],
                "properties": {
                    "cause": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "evidence": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["row", "column"],
                            "properties": {
                                "row": {"type": "integer"},
                                "column": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        "unknowns": {"type": "array", "items": {"type": "string"}},
        "next_step": {"type": "string"},
    },
}


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EventRecord(_Frozen):
    kind: str
    incident_id: str
    slice: dict[str, str]
    message_id: str
    published: PublishResult | None = None
    note: str | None = None


class InvestigationRecord(_Frozen):
    incident_id: str
    slice: dict[str, str]
    investigation: Investigation
    tool_runs: list[ToolRun] = []
    evidence: list[dict[str, Any]] = []
    evidence_sources: list[str] = []
    model_calls: list[dict[str, Any]] = []


class MonitorRunReceipt(_Frozen):
    schema_version: Literal["tabletalk.monitor-run/v1"] = "tabletalk.monitor-run/v1"
    run_id: str
    monitor: MonitorRef
    mode: Literal["shadow", "live"]
    window: WindowRef
    storage_window: WindowRef
    high_water_mark: str | None
    backfill: bool
    queries: list[QueryRecord]
    slices: list[SliceResult]
    events: list[EventRecord]
    investigations: list[InvestigationRecord]
    next_states: dict[str, IncidentState]
    manifest_digest: str
    agent: str | None
    model_identity: str | None


# --- deterministic evaluation (shared by run and backtest) --------------------------


def load_monitor(project: Project, name: str) -> ResolvedMonitor:
    monitors = load_monitors(monitors_directory(project))
    if name not in monitors:
        known = ", ".join(sorted(monitors)) or "none"
        raise SpecError(f"Monitor '{name}' was not found. Known monitors: {known}")
    return ResolvedMonitor(monitors[name], project.manifest)


def evaluate_window(
    monitor: ResolvedMonitor,
    window: Window,
    connection: ReadOnlyConnection,
    *,
    tag: tuple[str, str],
) -> tuple[list[SliceResult], list[QueryRecord], datetime | None]:
    """Run the monitor's aggregate, high-water, and exclusion queries; decide outcomes."""
    spec = monitor.spec
    dialect = connection.dialect
    baselines = library.baseline_windows(monitor, window)
    windows = [window, *baselines]

    def query(sql: str, purpose: str, scope: Any) -> tuple[dict[str, Any], ...]:
        rows, record = run_query(
            connection,
            monitor.manifest,
            scope,
            sql,
            purpose=purpose,
            max_rows=spec.max_rows,
            timeout_seconds=spec.timeout_seconds,
            max_scan_bytes=spec.max_scan_bytes,
            tag=tag,
        )
        if len(rows) >= spec.max_rows:
            raise RuntimeError(
                f"{purpose} returned {len(rows)} rows, the max_rows limit; results may be "
                "truncated. Raise max_rows on the monitor."
            )
        records.append(record)
        return rows

    records: list[QueryRecord] = []
    aggregate = query(
        library.aggregate_sql(monitor, windows, dialect), "aggregate", (monitor.source,)
    )
    high_water = query(
        library.high_water_sql(monitor, window, dialect), "high_water_mark", (monitor.source,)
    )
    mark = high_water[0]["high_water_mark"] if high_water else None
    exclusions: list[ExclusionRow] = []
    earliest = min(item.storage_start for item in windows)
    for index, (item, node) in enumerate(monitor.exclusions):
        rows = query(
            library.exclusion_sql(monitor, index, earliest, window.storage_end, dialect),
            f"exclusion:{node.name}",
            (node,),
        )
        for row in rows:
            exclusions.append(
                ExclusionRow(
                    match={dimension: str(row[column]) for column, dimension in item.match.items()},
                    start=row["exclusion_start"],
                    end=row["exclusion_end"],
                )
            )
    slices = library.evaluate(monitor, window, baselines, aggregate, mark, exclusions)
    return slices, records, mark


# --- investigation -----------------------------------------------------------------


def _numbers_row(monitor: ResolvedMonitor, result: SliceResult, window: Window) -> dict[str, Any]:
    numbers = result.numbers
    row: dict[str, Any] = {
        **result.slice,
        "window_start_local": window.start.isoformat(),
        "window_end_local": window.end.isoformat(),
        "actual": numbers.actual,
        "baseline": numbers.baseline,
        "change_pct": numbers.change_pct,
        "drop_pct": -numbers.change_pct if numbers.change_pct and numbers.change_pct < 0 else None,
        "lower_threshold": numbers.lower_threshold,
    }
    unit = "week" if monitor.spec.check.library == "compare_to_baseline@1" else "period"
    row[f"baseline_{unit}s_used"] = numbers.baseline_periods_used
    for index, value in enumerate(numbers.baseline_values, start=1):
        row[f"baseline_{unit}_{index}"] = value
    return {key: json_value(value) for key, value in row.items()}


def _fallback_summary(monitor: ResolvedMonitor, result: SliceResult, window: Window) -> str:
    label = ", ".join(f"{key}={value}" for key, value in result.slice.items()) or "all"
    return (
        f"{monitor.spec.description} {label}, {window.start:%Y-%m-%d %H:%M}-"
        f"{window.end:%H:%M} {window.start.tzinfo}: {result.detail}."
    )


def _dbt_context(monitor: ResolvedMonitor) -> dict[str, Any]:
    node = monitor.source
    used = {monitor.measure_column, monitor.time_column, *monitor.dimensions}
    return {
        "model": node.unique_id,
        "description": node.description,
        "columns": {
            name: column.description for name, column in node.columns.items() if name in used
        },
        "upstream": list(node.parents),
        "data_tests": [
            {"test": test.name, "column": test.column_name, "status": test.status or "not run"}
            for test in node.tests
        ],
    }


def investigate(
    project: Project,
    monitor: ResolvedMonitor,
    result: SliceResult,
    window: Window,
    *,
    connection: ReadOnlyConnection,
    llm: ToolCallingLLM,
    tag: tuple[str, str],
) -> InvestigationRecord:
    """Have the monitor's agent explain a breach. Never raises for model failures."""
    spec = monitor.spec.investigate
    assert spec is not None
    agent = project.agent(spec.agent).resolve(project.manifest)
    loop = AgentLoop(
        agent=agent,
        manifest=project.manifest,
        tools=resolve_tools(project, agent, dialect=connection.dialect),
        connection=connection,
        llm=llm,
        tag=tag,
        max_scan_bytes=monitor.spec.max_scan_bytes,
    )
    numbers = _numbers_row(monitor, result, window)
    loop.evidence.append(numbers)
    loop.evidence_sources.append(f"monitor:{monitor.spec.name}")
    bound = {
        "$window.start": window.storage_start.isoformat(),
        "$window.end": window.storage_end.isoformat(),
        **{f"$slice.{key}": value for key, value in result.slice.items()},
    }
    for call in spec.prefetch:
        arguments = {
            name: bound.get(value, value) if isinstance(value, str) else value
            for name, value in call.args.items()
        }
        loop.add_evidence(
            toolkit.call(
                loop.tools[call.tool],
                arguments,
                connection=connection,
                origin="prefetch",
                tag=tag,
                max_scan_bytes=monitor.spec.max_scan_bytes,
            ),
            source=f"tool:{call.tool}",
        )
    failed = [run for run in loop.tool_runs if run.status != "ok"]
    context = {
        "monitor": monitor.spec.name,
        "description": monitor.spec.description,
        "finding": result.detail,
        "slice": result.slice,
        "window": {
            "start_local": window.start.isoformat(),
            "end_local": window.end.isoformat(),
            "start_storage": window.storage_start.isoformat(),
            "end_storage": window.storage_end.isoformat(),
            "storage_timezone": window.storage_zone.key,
        },
        "evidence_table": [
            {"evidence_row": index, "source": source, **row}
            for index, (source, row) in enumerate(
                zip(loop.evidence_sources, loop.evidence, strict=True)
            )
        ],
        "failed_tools": [{"tool": run.tool, "error": run.error} for run in failed],
        "dbt": _dbt_context(monitor),
    }
    instructions = (
        system_prompt(agent) + "\n\nA monitor flagged a breach. Investigate why with your "
        "tools. Evidence row 0 holds the monitor's numbers. Return a short summary, whether "
        "the cause is known, the likely causes with the evidence rows that support each, what "
        "is still unknown, and one suggested next step. 'Cause unknown' is a valid answer."
    )
    loop_result = loop.run(
        [
            {"role": "system", "content": instructions},
            {"role": "user", "content": json.dumps(context, default=str)},
        ],
        schema=INVESTIGATION_SCHEMA,
        schema_name="investigation",
        limits=Limits(
            max_rounds=agent.source.max_tool_rounds,
            max_tool_calls=spec.max_tool_calls,
            max_seconds=spec.max_seconds,
            max_total_tokens=spec.max_total_tokens,
        ),
    )
    return InvestigationRecord(
        incident_id="",
        slice=result.slice,
        investigation=_conclusion(monitor, result, window, loop_result),
        tool_runs=loop_result.tool_runs,
        evidence=loop_result.evidence,
        evidence_sources=loop_result.evidence_sources,
        model_calls=[call.model_dump() for call in loop_result.model_calls],
    )


def _conclusion(
    monitor: ResolvedMonitor, result: SliceResult, window: Window, loop: LoopResult
) -> Investigation:
    unknowns = [
        f"Tool {run.tool} failed ({run.error}); its data is unknown."
        for run in loop.tool_runs
        if run.status != "ok"
    ]
    fallback = _fallback_summary(monitor, result, window)
    if loop.status != "ok" or loop.output is None:
        return Investigation(status="failed", summary=fallback, unknowns=unknowns, error=loop.error)
    output = loop.output
    causes = output["likely_causes"]
    checked = check_claims(
        [{"text": item["cause"], "evidence": item["evidence"]} for item in causes], loop.evidence
    )
    kept = [
        Cause(cause=item["cause"], confidence=item["confidence"], evidence=item["evidence"])
        for item, claim in zip(causes, checked, strict=True)
        if claim.supported and item["evidence"]
    ]
    dropped = [
        f"{claim.text} ({claim.problem or 'no evidence cited'})"
        for item, claim in zip(causes, checked, strict=True)
        if not (claim.supported and item["evidence"])
    ]
    summary = str(output["summary"])
    summary_evidence = [item for cause in kept for item in cause.evidence] + [
        {"row": 0, "column": column} for column in loop.evidence[0]
    ]
    supported, _ = check_claim(summary, summary_evidence, loop.evidence)
    if not supported:
        summary = fallback
        unknowns.append("The agent's summary cited numbers not in evidence; it was replaced.")
    return Investigation(
        status="ok",
        summary=summary,
        cause_known=bool(output["cause_known"]) and bool(kept),
        likely_causes=kept,
        dropped_causes=dropped,
        unknowns=[*map(str, output["unknowns"]), *unknowns],
        next_step=str(output["next_step"]),
    )


# --- run ---------------------------------------------------------------------------


def _ref(monitor: MonitorSpec) -> MonitorRef:
    return MonitorRef(name=monitor.name, digest=monitor.digest, library=monitor.check.library)


def _window_ref(window: Window, *, storage: bool = False) -> WindowRef:
    if storage:
        return WindowRef(
            start=window.storage_start.isoformat(),
            end=window.storage_end.isoformat(),
            timezone=window.storage_zone.key,
        )
    return WindowRef(
        start=window.start.isoformat(), end=window.end.isoformat(), timezone=str(window.end.tzinfo)
    )


def run(
    project: Project,
    name: str,
    window_end: datetime,
    *,
    shadow: bool = False,
    publish_backfill: bool = False,
    cache_policy: CachePolicy | None = None,
    now: datetime | None = None,
    connection: ReadOnlyConnection | None = None,
    llm: ToolCallingLLM | None = None,
    store: IncidentStore | None = None,
    publisher: Publisher | None = None,
) -> tuple[MonitorRunReceipt, bool]:
    """Run one monitor window. Returns the receipt and whether it was a repeat."""
    monitor = load_monitor(project, name)
    spec = monitor.spec
    if spec.investigate:
        check_investigation(
            spec, project.agent(spec.investigate.agent), load_tools(tools_directory(project))
        )
    window = library.evaluation_window(monitor, window_end)
    library.require_settled(monitor, window, now or datetime.now(UTC))
    mode: Literal["shadow", "live"] = "shadow" if shadow or spec.mode == "shadow" else "live"
    run_key = {
        "monitor": spec.digest,
        "window_end": window.end.astimezone(UTC).isoformat(),
        "mode": mode,
    }
    run_id = "mrun_" + content_digest(run_key).removeprefix("sha256:")[:16]
    directory = project.root / MONITOR_RUNS_DIRECTORY
    receipt_path = directory / f"{run_id}.json"
    namespace = mode
    incidents = store or SqliteIncidentStore(project.root / ".tabletalk" / "incidents.sqlite")
    if receipt_path.is_file():
        stored = MonitorRunReceipt.model_validate_json(receipt_path.read_text())
        _apply_states(incidents, namespace, stored)
        return stored, True

    warehouse = connection or project.connection()
    tag = (f"monitor:{spec.name}", run_id)
    slices, queries, mark = evaluate_window(monitor, window, warehouse, tag=tag)
    window_end_utc = window.end.astimezone(UTC)

    alerts_root = project.root / ".tabletalk" / "alerts"
    sink = (
        publisher
        if publisher and mode == "live"
        else LocalPublisher(
            alerts_root / ("shadow" if mode == "shadow" else "live"), root=project.root
        )
    )
    model = None
    events: list[EventRecord] = []
    investigations: list[InvestigationRecord] = []
    next_states: dict[str, IncidentState] = {}
    expected_versions: dict[str, int] = {}
    backfill = False
    pending: list[tuple[SliceResult, Event]] = []
    for result in slices:
        key = incident_key(spec.name, result.slice)
        state, version = incidents.get(namespace, key)
        state = state or IncidentState()
        if (
            state.last_window_end
            and datetime.fromisoformat(state.last_window_end) >= window_end_utc
        ):
            backfill = True
        new_state, new_events = transition(
            state,
            result.outcome,
            monitor=spec.name,
            slice_=result.slice,
            window_end=window_end_utc,
            cooldown=spec.cooldown,
            escalate_after=spec.escalate_after,
        )
        next_states[key] = new_state
        expected_versions[key] = version
        pending.extend((result, event) for event in new_events)

    publishing = not backfill or publish_backfill
    for result, event in pending:
        investigation: Investigation | None = None
        if event.kind in {"opened", "escalated"} and spec.investigate and publishing:
            if model is None:
                model = llm or tool_llm(project, cache_policy)
            record = investigate(
                project, monitor, result, window, connection=warehouse, llm=model, tag=tag
            )
            record = record.model_copy(update={"incident_id": event.incident_id})
            investigations.append(record)
            investigation = record.investigation
        message = AlertMessage(
            message_id=message_id(event.incident_id, event.kind, window_end_utc.isoformat()),
            incident_id=event.incident_id,
            event=event.kind,
            monitor=_ref(spec),
            window=_window_ref(window),
            slice=result.slice,
            severity=spec.severity,
            route=spec.effective_route,
            owner=spec.owner,
            outcome=result.outcome,
            reason=result.reason,
            detail=result.detail,
            numbers=result.numbers,
            investigation=investigation,
            run_id=run_id,
            shadow=mode == "shadow",
        )
        events.append(
            EventRecord(
                kind=event.kind,
                incident_id=event.incident_id,
                slice=result.slice,
                message_id=message.message_id,
                published=sink.publish(message) if publishing else None,
                note=None if publishing else "backfill: not published",
            )
        )

    receipt = MonitorRunReceipt(
        run_id=run_id,
        monitor=_ref(spec),
        mode=mode,
        window=_window_ref(window),
        storage_window=_window_ref(window, storage=True),
        high_water_mark=mark.isoformat() if isinstance(mark, datetime) else None,
        backfill=backfill,
        queries=queries,
        slices=slices,
        events=events,
        investigations=investigations,
        next_states={} if backfill else next_states,
        manifest_digest=project.manifest.digest,
        agent=spec.investigate.agent if spec.investigate else None,
        model_identity=getattr(model, "model_identity", None),
    )
    directory.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(receipt.model_dump_json(indent=2) + "\n")
    if not backfill:
        for key, state in next_states.items():
            incidents.put(namespace, key, state, expected_versions[key])
    return receipt, False


def _apply_states(store: IncidentStore, namespace: str, receipt: MonitorRunReceipt) -> None:
    """Finish a run whose receipt was written but whose states were not committed."""
    for key, state in receipt.next_states.items():
        current, version = store.get(namespace, key)
        if current is None or (current.last_window_end or "") < (state.last_window_end or ""):
            store.put(namespace, key, state, version)


# --- backtest ----------------------------------------------------------------------


class BacktestSlice(_Frozen):
    slice: dict[str, str]
    outcomes: dict[str, int]
    events: dict[str, int]


class BacktestEvent(_Frozen):
    window_end: str
    slice: dict[str, str]
    kind: str
    detail: str


class BacktestReport(_Frozen):
    monitor: MonitorRef
    start: str
    end: str
    windows: int
    slices: list[BacktestSlice]
    events: list[BacktestEvent]


def window_ends(monitor: ResolvedMonitor, start: datetime, end: datetime) -> list[datetime]:
    """Every aligned window end in (start, end], stepping by the monitor's grain."""
    zone = ZoneInfo(monitor.spec.check.timezone)
    local = start.astimezone(zone)
    if monitor.spec.check.grain == "hour":
        current = local.replace(minute=0, second=0, microsecond=0)
    else:
        current = datetime(local.year, local.month, local.day, tzinfo=zone)
    result = []
    while current <= end:
        if current > start:
            result.append(current)
        if monitor.spec.check.grain == "hour":
            current = (current.astimezone(UTC) + timedelta(hours=1)).astimezone(zone)
        else:
            following = current.replace(tzinfo=None) + timedelta(days=1)
            current = following.replace(tzinfo=zone)
    return result


def backtest(
    project: Project,
    name: str,
    start: datetime,
    end: datetime,
    *,
    connection: ReadOnlyConnection | None = None,
) -> BacktestReport:
    monitor = load_monitor(project, name)
    spec = monitor.spec
    warehouse = connection or project.connection()
    states: dict[str, IncidentState] = {}
    outcomes: dict[str, Counter[str]] = {}
    counts: dict[str, Counter[str]] = {}
    labels: dict[str, dict[str, str]] = {}
    found: list[BacktestEvent] = []
    ends = window_ends(monitor, start, end)
    for window_end in ends:
        window = library.evaluation_window(monitor, window_end)
        tag = (f"monitor:{spec.name}", "backtest")
        slices, _, _ = evaluate_window(monitor, window, warehouse, tag=tag)
        for result in slices:
            key = incident_key(spec.name, result.slice)
            labels[key] = result.slice
            outcomes.setdefault(key, Counter())[f"{result.outcome}/{result.reason}"] += 1
            states[key], new_events = transition(
                states.get(key, IncidentState()),
                result.outcome,
                monitor=spec.name,
                slice_=result.slice,
                window_end=window.end.astimezone(UTC),
                cooldown=spec.cooldown,
                escalate_after=spec.escalate_after,
            )
            for event in new_events:
                counts.setdefault(key, Counter())[event.kind] += 1
                found.append(
                    BacktestEvent(
                        window_end=window.end.isoformat(),
                        slice=result.slice,
                        kind=event.kind,
                        detail=result.detail,
                    )
                )
    return BacktestReport(
        monitor=_ref(spec),
        start=start.isoformat(),
        end=end.isoformat(),
        windows=len(ends),
        slices=[
            BacktestSlice(
                slice=labels[key], outcomes=dict(outcomes[key]), events=dict(counts.get(key, {}))
            )
            for key in sorted(labels)
        ],
        events=found,
    )


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"'{value}' needs a UTC offset, for example 2026-03-10T20:00:00Z")
    return parsed

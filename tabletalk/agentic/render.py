"""Terminal rendering for agent answers, monitor runs, and backtests.

Matches the answer-receipt style in ``receipts.py``: a titled panel for the
headline, a dim-label fact grid, and plain tables. Rendering is display only;
the JSON receipts are the record.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from tabletalk.agentic.chat import AgentRunReceipt
    from tabletalk.agentic.monitor import BacktestReport, MonitorRunReceipt

OUTCOME_STYLE = {
    "ok": "green",
    "breach": "bold red",
    "data_problem": "yellow",
    "not_evaluated": "dim",
    "suppressed": "cyan",
}
OUTCOME_MARK = {
    "ok": "●",
    "breach": "▲",
    "data_problem": "◆",
    "not_evaluated": "○",
    "suppressed": "◌",
}
EVENT_STYLE = {
    "opened": "bold red",
    "escalated": "bold red",
    "repeated": "red",
    "recovered": "green",
    "data_problem": "yellow",
    "data_recovered": "green",
}
TRUST_STYLE = {"grounded": "cyan", "unverified": "yellow", "failed": "red"}


def _label(slice_: dict[str, str]) -> str:
    """Slice values only; the column header names the dimensions."""
    values = [value for value in slice_.values() if value != "(all)"]
    return " / ".join(values) or "all"


def _dimensions(slices: list[dict[str, str]]) -> str:
    names = next((list(item) for item in slices if item), [])
    return " / ".join(names) or "Slice"


def _words(value: str) -> str:
    return value.replace("_", " ")


def _outcome(outcome: str, reason: str) -> Text:
    style = OUTCOME_STYLE.get(outcome, "")
    return Text(f"{OUTCOME_MARK.get(outcome, '·')} {_words(outcome)} · {_words(reason)}", style)


def _facts() -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim", no_wrap=True)
    grid.add_column()
    return grid


def _local(stamp: str) -> str:
    """'2026-03-10T15:00:00-05:00' -> '2026-03-10 15:00'."""
    return stamp[:16].replace("T", " ")


def render_monitor_run(receipt: MonitorRunReceipt, *, repeat: bool = False) -> RenderableType:
    window = receipt.window
    total = len(receipt.slices)
    breached = sum(item.outcome == "breach" for item in receipt.slices)
    problems = sum(item.outcome == "data_problem" for item in receipt.slices)
    findings = []
    findings.append(f"{breached} of {total} slices breached" if breached else "No breaches")
    if problems:
        findings.append(f"{problems} of {total} with a data problem")
    if not breached and not problems:
        findings = [f"All clear across {total} slices"]
    headline = " · ".join(findings)
    style = "red" if breached else "yellow" if problems else "green"
    mode = receipt.mode + (" · repeat of an earlier run" if repeat else "")
    parts: list[RenderableType] = [
        Panel(
            Text(headline, style=f"bold {style}"),
            title=f"[bold]{receipt.monitor.name}[/bold] · {mode}",
            subtitle=receipt.run_id,
            border_style=style,
        )
    ]
    facts = _facts()
    facts.add_row("Window", f"{_local(window.start)} → {window.end[11:16]} {window.timezone}")
    facts.add_row("Check", receipt.monitor.library)
    if receipt.backfill:
        facts.add_row("Backfill", Text("older than the last processed window; not published"))
    parts.append(facts)

    slices = Table(show_header=True, header_style="bold", box=None, padding=(0, 2, 0, 0))
    slices.add_column(_dimensions([item.slice for item in receipt.slices]), no_wrap=True)
    slices.add_column("Outcome", no_wrap=True)
    slices.add_column("Detail")
    for item in receipt.slices:
        slices.add_row(_label(item.slice), _outcome(item.outcome, item.reason), item.detail)
    parts.extend([Text(), slices])

    if receipt.events:
        parts.extend([Text(), Text("Events", style="bold")])
        events = _facts()
        for event in receipt.events:
            if event.published is None:
                status = event.note or "not published"
            elif repeat:
                status = "published by the original run"
            else:
                status = event.published.status
            events.add_row(
                Text(event.kind, style=EVENT_STYLE.get(event.kind, "")),
                f"{_label(event.slice)}  {event.incident_id}  {status}",
            )
            if event.published is not None:
                events.add_row("", Text(event.published.location, style="dim", overflow="fold"))
        parts.append(events)

    for record in receipt.investigations:
        result = record.investigation
        body = _facts()
        body.add_row("Summary", result.summary)
        for cause in result.likely_causes:
            cited = ", ".join(f"row {item['row']}.{item['column']}" for item in cause.evidence)
            body.add_row(
                "Cause", Text.assemble(f"{cause.cause} ", (f"({cause.confidence})", "dim"))
            )
            body.add_row("", Text(f"evidence: {cited}", style="dim"))
        for dropped in result.dropped_causes:
            body.add_row("Dropped", Text(dropped, style="yellow"))
        for unknown in result.unknowns:
            body.add_row("Unknown", Text(unknown, style="yellow"))
        if result.next_step:
            body.add_row("Next step", result.next_step)
        tools = ", ".join(f"{run.tool} ({run.origin}, {run.status})" for run in record.tool_runs)
        if tools:
            body.add_row("Tools", Text(tools, style="dim"))
        if result.error:
            body.add_row("Error", Text(result.error, style="red"))
        known = "cause known" if result.cause_known else "cause unknown"
        style = {"ok": "cyan", "failed": "red"}.get(result.status, "dim")
        parts.extend(
            [
                Text(),
                Panel(
                    body,
                    title=f"[bold]Investigation[/bold] · {_label(record.slice)} · "
                    f"{result.status} · {known}",
                    border_style=style,
                ),
            ]
        )
    parts.append(
        Text.assemble(("Receipt  ", "dim"), f".tabletalk/runs/monitor/{receipt.run_id}.json")
    )
    return Group(*parts)


def render_backtest(report: BacktestReport) -> RenderableType:
    totals: Counter[str] = Counter()
    for item in report.slices:
        totals.update(item.events)
    alerts = sum(totals.values())
    headline = f"{report.windows} windows · {alerts} events would have been sent"
    parts: list[RenderableType] = [
        Panel(
            Text(headline, style="bold"),
            title=f"[bold]{report.monitor.name}[/bold] · backtest",
            subtitle="no model · nothing published",
            border_style="blue",
        )
    ]
    outcomes = Table(show_header=True, header_style="bold", box=None, padding=(0, 2, 0, 0))
    dimensions = _dimensions([item.slice for item in report.slices])
    outcomes.add_column(dimensions, no_wrap=True)
    outcomes.add_column("Outcomes")
    outcomes.add_column("Events")
    for item in report.slices:
        summary = Text()
        for index, (key, count) in enumerate(sorted(item.outcomes.items())):
            outcome, _, reason = key.partition("/")
            if index:
                summary.append("  ")
            summary.append(
                f"{OUTCOME_MARK.get(outcome, '·')} {_words(reason)} {count}",
                style=OUTCOME_STYLE.get(outcome, ""),
            )
        events = ", ".join(f"{kind} {count}" for kind, count in sorted(item.events.items()))
        outcomes.add_row(_label(item.slice), summary, events or Text("none", style="dim"))
    parts.extend([Text(), outcomes])
    if report.events:
        timeline = Table(show_header=True, header_style="bold", box=None, padding=(0, 2, 0, 0))
        timeline.add_column("Window end", no_wrap=True)
        timeline.add_column(dimensions, no_wrap=True)
        timeline.add_column("Event", no_wrap=True)
        timeline.add_column("Detail")
        for event in report.events:
            timeline.add_row(
                _local(event.window_end),
                _label(event.slice),
                Text(event.kind, style=EVENT_STYLE.get(event.kind, "")),
                event.detail,
            )
        parts.extend([Text(), Text("Timeline", style="bold"), timeline])
    return Group(*parts)


def render_agent_answer(receipt: AgentRunReceipt) -> RenderableType:
    style = TRUST_STYLE[receipt.trust]
    parts: list[RenderableType] = [
        Panel(
            receipt.answer,
            title=f"[bold]{receipt.trust.upper()}[/bold] · {receipt.agent}",
            subtitle=receipt.run_id,
            border_style=style,
        ),
        Text("How this answer was formed", style="bold"),
    ]
    facts = _facts()
    facts.add_row("Question", receipt.question)
    for run in receipt.tool_runs:
        arguments = ", ".join(f"{key}={value}" for key, value in run.arguments.items())
        status = Text(run.status, style="green" if run.status == "ok" else "red")
        facts.add_row(
            "Tool",
            Text.assemble(
                (run.tool, "bold"), f"({arguments}) → ", status, f", {len(run.rows)} rows"
            ),
        )
        if run.cites:
            facts.add_row("", Text("read " + ", ".join(run.cites), style="dim"))
    for claim in receipt.claims:
        mark = Text("✓ ", style="green") if claim.supported else Text("✗ ", style="red")
        facts.add_row("Claim", mark + Text(claim.text))
    for problem in receipt.problems:
        facts.add_row("Problem", Text(problem, style="yellow"))
    tokens = sum(
        (call.input_tokens or 0) + (call.output_tokens or 0) for call in receipt.model_calls
    )
    facts.add_row("Model", f"{len(receipt.model_calls)} turns · {tokens} tokens")
    parts.append(facts)
    parts.append(
        Text.assemble(("Receipt  ", "dim"), f".tabletalk/runs/agent/{receipt.run_id}.json")
    )
    return Group(*parts)

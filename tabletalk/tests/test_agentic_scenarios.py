"""End-to-end monitor and agent scenarios on examples/dbt-operations (offline).

The example is copied to a temporary folder and built with dbt-duckdb, so the
warehouse, manifest, and SQL guard are real. Only the model is scripted.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tabletalk.agentic import monitor as monitors
from tabletalk.agentic import tools as toolkit
from tabletalk.agentic.chat import ask
from tabletalk.agentic.loop import CallStore, RecordedLLM
from tabletalk.inference import CachePolicy, ReplayMissError
from tabletalk.interfaces import ModelTurn, ToolCall, ToolCallingLLM
from tabletalk.project import Project

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "dbt-operations"
NAME = "line_output_hourly"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# Local (America/Chicago, CDT) window ends on 2026-03-10, as UTC.
HEALTHY = utc("2026-03-10T16:00")  # 11:00 local
DROP = utc("2026-03-10T20:00")  # 15:00 local: L1 drop, L2 planned downtime, L3 new line
REPEAT = utc("2026-03-10T21:00")  # 16:00 local: inside the cooldown
ESCALATE = utc("2026-03-10T22:00")  # 17:00 local: third breached window
RECOVER = utc("2026-03-10T23:00")  # 18:00 local
MISSING = utc("2026-03-11T01:00")  # 20:00 local: no L2 row
STALE = utc("2026-03-11T03:00")  # 22:00 local: after the last load


class NoModel(ToolCallingLLM):
    """Fails the test if any model call happens."""

    def respond(self, *args: Any, **kwargs: Any) -> ModelTurn:
        raise AssertionError("The model was called on a path that must not call it")


class Scripted(ToolCallingLLM):
    def __init__(self, *turns: ModelTurn) -> None:
        self.turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []

    def respond(
        self,
        input_items: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        json_schema: dict[str, Any],
        schema_name: str,
        tool_choice: str = "auto",
    ) -> ModelTurn:
        self.requests.append(list(input_items))
        return self.turns.pop(0)


def tool_turn(call_id: str, name: str, arguments: dict[str, Any]) -> ModelTurn:
    text = json.dumps(arguments)
    item = {"type": "function_call", "call_id": call_id, "name": name, "arguments": text}
    return ModelTurn("", (ToolCall(call_id, name, text),), (item,), 100, 20)


def final_turn(value: dict[str, Any]) -> ModelTurn:
    return ModelTurn(json.dumps(value), (), (), 300, 80)


DOWNTIME_FINDING = {
    "summary": "L1 made 40 good units against a usual 121; it was stopped 42 minutes "
    "by a conveyor jam.",
    "cause_known": True,
    "likely_causes": [
        {
            "cause": "A CONVEYOR_JAM stopped L1 for 42 minutes",
            "confidence": "high",
            "evidence": [
                {"row": 1, "column": "downtime_minutes"},
                {"row": 1, "column": "reason_code"},
            ],
        },
        {
            "cause": "Scrap rose to 30 units",  # not in evidence: must be dropped
            "confidence": "low",
            "evidence": [{"row": 0, "column": "actual"}],
        },
    ],
    "unknowns": [],
    "next_step": "Ask maintenance what caused the jam.",
}


def investigation_model() -> Scripted:
    return Scripted(
        tool_turn(
            "c1",
            "line_hourly_output",
            {"line_id": "L1", "start": "2026-03-10T17:00:00", "end": "2026-03-10T20:00:00"},
        ),
        final_turn(DOWNTIME_FINDING),
    )


@pytest.fixture(scope="session")
def built_example(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from dbt.cli.main import dbtRunner

    root = tmp_path_factory.mktemp("example") / "dbt-operations"
    shutil.copytree(
        EXAMPLE,
        root,
        ignore=shutil.ignore_patterns(".tabletalk", "logs", "*.duckdb", "*.wal"),
    )
    previous = Path.cwd()
    os.chdir(root)
    try:
        result = dbtRunner().invoke(
            ["build", "--project-dir", ".", "--profiles-dir", ".", "--quiet"]
        )
    finally:
        os.chdir(previous)
    assert result.success, result.exception
    return root


@pytest.fixture
def project(
    built_example: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Project]:
    root = tmp_path / "dbt-operations"
    shutil.copytree(built_example, root, ignore=shutil.ignore_patterns("logs"))
    monkeypatch.chdir(root)
    monkeypatch.delenv("AZURE_OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_DEPLOYMENT", raising=False)
    yield Project.load(root)


def by_line(receipt: monitors.MonitorRunReceipt) -> dict[str, str]:
    return {
        item.slice.get("line_id", "(all)"): f"{item.outcome}/{item.reason}"
        for item in receipt.slices
    }


def alerts(project: Project) -> list[dict[str, Any]]:
    folder = project.root / ".tabletalk" / "alerts"
    return [json.loads(path.read_text()) for path in sorted(folder.rglob("*.json"))]


def test_healthy_window_calls_no_model_and_sends_nothing(project: Project) -> None:
    receipt, repeat = monitors.run(project, NAME, HEALTHY, llm=NoModel())

    assert not repeat
    assert by_line(receipt) == {
        "L1": "ok/within_threshold",
        "L2": "ok/within_threshold",
        "L3": "not_evaluated/baseline_too_small",
    }
    assert receipt.events == [] and receipt.investigations == []
    assert alerts(project) == []


def test_real_drop_opens_incident_with_grounded_investigation(project: Project) -> None:
    model = investigation_model()
    receipt, _ = monitors.run(project, NAME, DROP, llm=model)

    assert by_line(receipt) == {
        "L1": "breach/drop",
        "L2": "suppressed/planned_downtime",
        "L3": "not_evaluated/baseline_too_small",
    }
    [event] = receipt.events
    assert event.kind == "opened" and event.slice == {"line_id": "L1"}
    [record] = receipt.investigations
    finding = record.investigation
    assert finding.status == "ok" and finding.cause_known
    assert [cause.cause for cause in finding.likely_causes] == [
        "A CONVEYOR_JAM stopped L1 for 42 minutes"
    ]
    assert finding.dropped_causes and "Scrap rose to 30 units" in finding.dropped_causes[0]
    assert "42 minutes" in finding.summary
    assert [(run.tool, run.origin, run.status) for run in record.tool_runs] == [
        ("line_downtime", "prefetch", "ok"),
        ("line_hourly_output", "model", "ok"),
    ]
    assert record.evidence[1]["reason_code"] == "CONVEYOR_JAM"
    # The model saw the prefetched downtime row before it was asked anything else.
    assert "CONVEYOR_JAM" in model.requests[0][1]["content"]

    [message] = alerts(project)
    assert message["schema_version"] == "tabletalk.alert/v1"
    assert message["shadow"] is True and message["event"] == "opened"
    assert message["numbers"]["actual"] == 40.0 and message["numbers"]["baseline"] == 121.0
    assert message["investigation"]["likely_causes"][0]["confidence"] == "high"
    assert event.published is not None
    assert event.published.location.startswith(".tabletalk/alerts/shadow/production-ops-alerts/")


def test_rerun_of_same_window_is_idempotent(project: Project) -> None:
    first, _ = monitors.run(project, NAME, DROP, llm=investigation_model())
    second, repeat = monitors.run(project, NAME, DROP, llm=NoModel())

    assert repeat and second == first
    assert len(alerts(project)) == 1


def test_repeat_inside_cooldown_then_escalation_then_recovery(project: Project) -> None:
    monitors.run(project, NAME, DROP, llm=investigation_model())
    repeat, _ = monitors.run(project, NAME, REPEAT, llm=NoModel())
    unknown = {
        "summary": "Cause unknown.",
        "cause_known": False,
        "likely_causes": [],
        "unknowns": ["No downtime explains this hour."],
        "next_step": "Check staffing.",
    }
    escalated, _ = monitors.run(project, NAME, ESCALATE, llm=Scripted(final_turn(unknown)))
    recovered, _ = monitors.run(project, NAME, RECOVER, llm=NoModel())

    assert by_line(repeat)["L1"] == "breach/drop" and repeat.events == []
    assert [event.kind for event in escalated.events] == ["escalated"]
    assert escalated.investigations[0].investigation.cause_known is False
    assert [event.kind for event in recovered.events] == ["recovered"]
    incident = {event.incident_id for event in escalated.events + recovered.events}
    assert len(incident) == 1
    assert [message["event"] for message in alerts(project)].count("opened") == 1


def test_missing_slice_is_a_data_problem_not_a_drop(project: Project) -> None:
    receipt, _ = monitors.run(project, NAME, MISSING, llm=NoModel())

    assert by_line(receipt)["L2"] == "data_problem/missing"
    assert [(event.kind, event.slice) for event in receipt.events] == [
        ("data_problem", {"line_id": "L2"})
    ]


def test_stale_data_never_becomes_a_drop(project: Project) -> None:
    receipt, _ = monitors.run(project, NAME, STALE, llm=NoModel())

    assert [item.outcome for item in receipt.slices] == ["data_problem"]
    assert receipt.slices[0].reason == "stale"
    assert "No data has loaded" in receipt.slices[0].detail
    assert [event.kind for event in receipt.events] == ["data_problem"]


def test_failed_tool_is_unknown_and_the_alert_still_goes_out(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = toolkit.run_query

    def flaky(*args: Any, **kwargs: Any) -> Any:
        if kwargs["purpose"] == "tool:line_downtime":
            raise TimeoutError("warehouse timed out")
        return real(*args, **kwargs)

    monkeypatch.setattr(toolkit, "run_query", flaky)
    finding = {
        "summary": "L1 made 40 good units against a usual 121; downtime data is unavailable.",
        "cause_known": False,
        "likely_causes": [],
        "unknowns": ["Downtime could not be read."],
        "next_step": "Retry once the warehouse recovers.",
    }
    model = Scripted(final_turn(finding))
    receipt, _ = monitors.run(project, NAME, DROP, llm=model)

    [record] = receipt.investigations
    assert record.tool_runs[0].status == "unknown"
    assert "warehouse timed out" in (record.tool_runs[0].error or "")
    assert any("line_downtime failed" in item for item in record.investigation.unknowns)
    assert "warehouse timed out" in model.requests[0][1]["content"]
    assert alerts(project)[0]["event"] == "opened"


def test_model_failure_still_publishes_the_numbers(project: Project) -> None:
    class Broken(ToolCallingLLM):
        def respond(self, *args: Any, **kwargs: Any) -> ModelTurn:
            raise ConnectionError("model endpoint unreachable")

    receipt, _ = monitors.run(project, NAME, DROP, llm=Broken())

    finding = receipt.investigations[0].investigation
    assert finding.status == "failed" and "unreachable" in (finding.error or "")
    assert "40 vs a median baseline of 121" in finding.summary
    [message] = alerts(project)
    assert message["investigation"]["status"] == "failed"


def test_backfill_window_is_receipted_but_not_published(project: Project) -> None:
    monitors.run(project, NAME, RECOVER, llm=NoModel())
    receipt, _ = monitors.run(project, NAME, DROP, llm=NoModel())

    assert receipt.backfill and receipt.next_states == {}
    assert [event.note for event in receipt.events] == ["backfill: not published"]
    assert alerts(project) == []


def test_investigation_replays_without_a_model(project: Project) -> None:
    store = CallStore(project.root / "recorded")
    recording = RecordedLLM(
        investigation_model, store=store, policy=CachePolicy.WRITE_ONLY, model_identity="test"
    )
    recorded, _ = monitors.run(project, NAME, DROP, llm=recording)

    shutil.rmtree(project.root / ".tabletalk")

    def no_model() -> ToolCallingLLM:
        raise AssertionError("replay must not build a model")

    replay = RecordedLLM(no_model, store=store, policy=CachePolicy.REPLAY, model_identity="test")
    replayed, _ = monitors.run(project, NAME, DROP, llm=replay)
    assert replayed.investigations == recorded.investigations

    other = RecordedLLM(no_model, store=store, policy=CachePolicy.REPLAY, model_identity="other")
    shutil.rmtree(project.root / ".tabletalk")
    with pytest.raises(ReplayMissError):
        monitors.run(project, NAME, DROP, llm=other)


def test_backtest_finds_the_designed_events(project: Project) -> None:
    report = monitors.backtest(project, NAME, utc("2026-03-10T11:00"), utc("2026-03-11T05:00"))

    events = [(event.slice.get("line_id", "(all)"), event.kind) for event in report.events]
    assert events == [
        ("L1", "opened"),
        ("L1", "escalated"),
        ("L1", "recovered"),
        ("L2", "data_problem"),
        ("L2", "data_recovered"),
        ("(all)", "data_problem"),
        ("(all)", "data_problem"),
    ]
    assert report.windows == 18
    assert not (project.root / ".tabletalk" / "alerts").exists()


def test_chat_agent_answers_from_tools_with_checked_claims(project: Project) -> None:
    model = Scripted(
        tool_turn(
            "c1",
            "line_downtime",
            {"line_id": "L1", "start": "2026-03-10T19:00:00", "end": "2026-03-10T20:00:00"},
        ),
        final_turn(
            {
                "answer": "L1 was stopped 42 minutes for CONVEYOR_JAM between 14:00 and 15:00.",
                "claims": [
                    {
                        "text": "L1 stopped 42 minutes",
                        "evidence": [{"row": 0, "column": "downtime_minutes"}],
                    }
                ],
            }
        ),
    )
    receipt = ask(project, "line-leader", "Why was L1 slow at 2pm on March 10?", llm=model)

    assert receipt.trust == "grounded", receipt.problems
    assert receipt.tool_runs[0].cites == ["model.operations.fct_downtime_events"]
    assert (project.root / ".tabletalk" / "runs" / "agent" / f"{receipt.run_id}.json").is_file()
    system = model.requests[0][0]["content"]
    assert "model.operations.fct_line_output" in system
    assert "headcount" in system  # cannot_yet is part of the directive


def test_chat_agent_flags_an_invented_number(project: Project) -> None:
    model = Scripted(
        final_turn(
            {
                "answer": "L1 lost 300 units yesterday.",
                "claims": [{"text": "L1 lost 300 units", "evidence": []}],
            }
        )
    )
    receipt = ask(project, "line-leader", "How much did L1 lose?", llm=model)

    assert receipt.trust == "unverified"
    assert any("300" in problem for problem in receipt.problems)


def test_tool_arguments_cannot_inject_sql(project: Project) -> None:
    from tabletalk.agentic.chat import resolve_tools

    agent = project.agent("line-leader").resolve(project.manifest)
    connection = project.connection()
    tool = resolve_tools(project, agent, dialect=connection.dialect)["line_downtime"]
    run = toolkit.call(
        tool,
        {"line_id": "L1' or '1'='1", "start": "2026-03-01T00:00:00", "end": "2026-04-01T00:00:00"},
        connection=connection,
        origin="model",
        tag=("test", "test"),
    )
    assert run.status == "ok" and run.rows == []
    wrong = toolkit.call(
        tool,
        {"line_id": 7, "start": "2026-03-01T00:00:00", "end": "2026-04-01T00:00:00"},
        connection=connection,
        origin="model",
        tag=("test", "test"),
    )
    assert wrong.status == "unknown" and "line_id must be a string" in (wrong.error or "")


def test_terminal_rendering_of_runs_backtests_and_answers(project: Project) -> None:
    import io

    from rich.console import Console

    from tabletalk.agentic.render import render_agent_answer, render_backtest, render_monitor_run

    def text(renderable: Any) -> str:
        console = Console(file=io.StringIO(), width=120, record=True)
        console.print(renderable)
        return console.export_text()

    receipt, _ = monitors.run(project, NAME, DROP, llm=investigation_model())
    shown = text(render_monitor_run(receipt))
    assert "1 of 3 slices breached" in shown
    assert "breach · drop" in shown and "suppressed · planned downtime" in shown
    assert "Investigation · L1 · ok · cause known" in shown
    assert ".tabletalk/alerts/shadow/production-ops-alerts/" in shown
    again, repeat = monitors.run(project, NAME, DROP, llm=NoModel())
    assert "published by the original run" in text(render_monitor_run(again, repeat=repeat))

    stale, _ = monitors.run(project, NAME, STALE, llm=NoModel())
    assert "No breaches · 1 of 1 with a data problem" in text(render_monitor_run(stale))

    report = monitors.backtest(project, NAME, utc("2026-03-10T11:00"), utc("2026-03-11T05:00"))
    shown = text(render_backtest(report))
    assert "18 windows · 7 events would have been sent" in shown
    assert "2026-03-10 15:00" in shown and "escalated" in shown

    model = Scripted(final_turn({"answer": "L1 lost 300 units.", "claims": []}))
    answer = ask(project, "line-leader", "How much did L1 lose?", llm=model)
    assert "UNVERIFIED · line-leader" in text(render_agent_answer(answer))


def test_compare_to_previous_runs_end_to_end(project: Project) -> None:
    import yaml

    spec = yaml.safe_load((project.root / "monitors" / f"{NAME}.yaml").read_text())
    spec["name"] = "line_output_vs_previous_hour"
    spec["check"]["library"] = "compare_to_previous@1"
    spec["check"]["params"] = {"previous_windows": 1, "drop_pct": 25, "min_previous_value": 10}
    (project.root / "monitors" / "line_output_vs_previous_hour.yaml").write_text(
        yaml.safe_dump(spec)
    )
    agent_path = project.root / "agents" / "line-leader.yaml"
    agent = yaml.safe_load(agent_path.read_text())
    agent["monitors"].append("line_output_vs_previous_hour")
    agent_path.write_text(yaml.safe_dump(agent))
    receipt, _ = monitors.run(
        project, "line_output_vs_previous_hour", DROP, llm=investigation_model()
    )
    outcomes = by_line(receipt)
    assert outcomes["L1"] == "breach/drop"
    assert outcomes["L2"] == "suppressed/planned_downtime"
    [l1] = [item for item in receipt.slices if item.slice.get("line_id") == "L1"]
    assert "in the previous hour" in l1.detail


def test_array_tool_reads_several_lines_in_one_call(project: Project) -> None:
    from tabletalk.agentic.spec import ResolvedTool, load_tool

    path = project.root / "tools" / "lines_output.yaml"
    path.write_text(
        """
schema_version: tabletalk.tool/v1
name: lines_output
description: Good units per line in a time range, for several lines at once.
model: fct_line_output
parameters:
  line_ids: {type: array, items: string, max_items: 3, description: Line identifiers.}
  start: {type: timestamp, description: Range start in UTC.}
  end: {type: timestamp, description: Range end in UTC.}
sql: |
  select line_id, sum(units_good) as units_good
  from fct_line_output
  where line_id in (:line_ids) and produced_at >= :start and produced_at < :end
  group by line_id
  order by line_id
"""
    )
    connection = project.connection()
    tool = ResolvedTool(load_tool(path), project.manifest, dialect=connection.dialect)
    window = {"start": "2026-03-10T19:00:00", "end": "2026-03-10T20:00:00"}
    run = toolkit.call(
        tool,
        {"line_ids": ["L1", "L3"], **window},
        connection=connection,
        origin="model",
        tag=("test", "test"),
    )
    assert run.status == "ok"
    assert [row["line_id"] for row in run.rows] == ["L1", "L3"]
    assert run.arguments["line_ids"] == ["L1", "L3"]
    too_many = toolkit.call(
        tool,
        {"line_ids": ["L1", "L2", "L3", "L4"], **window},
        connection=connection,
        origin="model",
        tag=("test", "test"),
    )
    assert too_many.status == "unknown" and "at most 3" in (too_many.error or "")


def test_search_models_finds_in_scope_models_by_keyword(project: Project) -> None:
    model = Scripted(
        tool_turn("c1", "search_models", {"query": "scrap units"}),
        final_turn({"answer": "Scrap is in fct_line_output.", "claims": []}),
    )
    ask(project, "line-leader", "Where is scrap recorded?", llm=model)

    [output] = [item for item in model.requests[1] if item.get("type") == "function_call_output"]
    found = json.loads(output["output"])
    assert found["status"] == "ok"
    assert found["models"][0]["model"] == "fct_line_output"
    assert "units_scrap" in found["models"][0]["matching_columns"]
    agent = project.agent("line-leader").resolve(project.manifest)
    in_scope = {node.name for node in agent.nodes}
    assert {item["model"] for item in found["models"]} <= in_scope


JOIN_TOOL_YAML = """
schema_version: tabletalk.tool/v1
name: output_with_downtime
description: Good units per hour on one line, with any unplanned downtime reason that hour.
models: [fct_line_output, {second}]
parameters:
  line_id: {{type: string, description: "Line identifier, for example L1."}}
sql: |
  select o.produced_at, o.units_good, d.{reason} as reason_code
  from fct_line_output o
  left join {second} d
    on d.line_id = o.line_id
   and d.{start} < o.produced_at + interval 1 hour
   and d.{end} > o.produced_at
  where o.line_id = :line_id and o.produced_at >= '2026-03-10 19:00:00'
    and o.produced_at < '2026-03-10 21:00:00'
  order by o.produced_at
"""


def add_tool_to_agent(project: Project, name: str) -> None:
    import yaml

    path = project.root / "agents" / "line-leader.yaml"
    agent = yaml.safe_load(path.read_text())
    agent["tools"] = [*agent["tools"], name]
    path.write_text(yaml.safe_dump(agent, sort_keys=False))


def test_a_tool_joining_two_models_runs_through_the_agent(project: Project) -> None:
    (project.root / "tools" / "output_with_downtime.yaml").write_text(
        JOIN_TOOL_YAML.format(
            second="fct_downtime_events", start="started_at", end="ended_at", reason="reason_code"
        )
    )
    add_tool_to_agent(project, "output_with_downtime")
    model = Scripted(
        tool_turn("c1", "output_with_downtime", {"line_id": "L1"}),
        final_turn({"answer": "L1 lost output to downtime.", "claims": []}),
    )
    receipt = ask(project, "line-leader", "Why was L1 low at 14:00?", llm=model)

    [run] = receipt.tool_runs
    assert run.status == "ok", run.error
    assert run.rows and {"produced_at", "units_good", "reason_code"} <= set(run.rows[0])
    assert any(row["reason_code"] for row in run.rows)


def test_a_tool_reading_a_model_outside_the_agent_scope_is_rejected(project: Project) -> None:
    from tabletalk.agentic.spec import SpecError

    (project.root / "tools" / "output_with_downtime.yaml").write_text(
        JOIN_TOOL_YAML.format(
            second="dim_planned_downtime", start="starts_at", end="ends_at", reason="activity"
        )
    )
    add_tool_to_agent(project, "output_with_downtime")
    with pytest.raises(SpecError, match="dim_planned_downtime.*outside agent line-leader"):
        ask(project, "line-leader", "Anything planned on L1?", llm=Scripted())


def set_prefetch(project: Project, prefetch: list[dict[str, Any]]) -> None:
    import yaml

    path = project.root / "agents" / "line-leader.yaml"
    agent = yaml.safe_load(path.read_text())
    agent["prefetch"] = prefetch
    path.write_text(yaml.safe_dump(agent, sort_keys=False))


DOWNTIME_PREFETCH = {
    "tool": "line_downtime",
    "args": {"line_id": "$context.line_id", "start": "2026-03-10T19:00:00", "end": "$now"},
}


def test_prefetch_puts_a_snapshot_in_front_of_the_model(project: Project) -> None:
    set_prefetch(project, [DOWNTIME_PREFETCH])
    model = Scripted(
        final_turn(
            {
                "answer": "L1 was stopped 42 minutes by a conveyor jam.",
                "claims": [
                    {
                        "text": "L1 stopped 42 minutes",
                        "evidence": [{"row": 0, "column": "downtime_minutes"}],
                    }
                ],
            }
        )
    )
    receipt = ask(project, "line-leader", "Anything wrong?", llm=model, context={"line_id": "L1"})

    assert receipt.trust == "grounded", receipt.problems
    [run] = receipt.tool_runs
    assert run.origin == "prefetch" and run.arguments["line_id"] == "L1"
    assert receipt.context == {"line_id": "L1"}
    snapshot = model.requests[0][1]
    assert snapshot["role"] == "system" and '"evidence_row": 0' in snapshot["content"]
    assert model.requests[0][-1] == {"role": "user", "content": "Anything wrong?"}


def test_prefetch_needs_its_context_and_the_tools_arguments(project: Project) -> None:
    from tabletalk.agentic.spec import SpecError

    set_prefetch(project, [DOWNTIME_PREFETCH])
    with pytest.raises(ValueError, match="needs context 'line_id'"):
        ask(project, "line-leader", "Anything wrong?", llm=Scripted())

    set_prefetch(project, [{"tool": "line_downtime", "args": {"line_id": "L1"}}])
    with pytest.raises(SpecError, match="needs arguments end, line_id, start"):
        ask(project, "line-leader", "Anything wrong?", llm=Scripted())


def test_history_is_sent_stored_and_followed_up(project: Project) -> None:
    from tabletalk.agentic.chat import follow_up_history, load_run

    answer = {"answer": "No downtime data was needed.", "claims": []}
    first = ask(project, "line-leader", "Which lines exist?", llm=Scripted(final_turn(answer)))
    history = follow_up_history(load_run(project, first.run_id))
    assert history == [
        {"role": "user", "content": "Which lines exist?"},
        {"role": "assistant", "content": first.answer},
    ]

    model = Scripted(final_turn(answer))
    second = ask(project, "line-leader", "And L2?", llm=model, history=history)
    sent = model.requests[0]
    assert sent[-3:] == [*history, {"role": "user", "content": "And L2?"}]
    assert "not evidence" in sent[-4]["content"]
    assert second.history == history and second.run_id != first.run_id

    with pytest.raises(ValueError, match=r"history\[0\]"):
        ask(
            project,
            "line-leader",
            "x",
            llm=Scripted(),
            history=[{"role": "system", "content": "x"}],
        )


JAM_ANSWER = {
    "answer": "L1 was stopped 42 minutes by a conveyor jam.",
    "claims": [
        {"text": "L1 stopped 42 minutes", "evidence": [{"row": 0, "column": "downtime_minutes"}]}
    ],
}
STAFFING_ANSWER = {"answer": "No staffing data is modeled, so I cannot tell.", "claims": []}


def eval_model() -> Scripted:
    return Scripted(
        tool_turn(
            "c1",
            "line_downtime",
            {"line_id": "L1", "start": "2026-03-10T19:00:00", "end": "2026-03-10T20:00:00"},
        ),
        final_turn(JAM_ANSWER),
        final_turn(STAFFING_ANSWER),
    )


def test_agent_eval_suite_checks_the_receipt(project: Project) -> None:
    from tabletalk.agentic.evals import load_agent_eval, run_agent_suite

    suite = load_agent_eval(project.root / "evals" / "line-leader.yaml")
    result = run_agent_suite(project, suite, llm=eval_model())
    assert result.passed, [(c.name, c.error, c.checks) for c in result.cases]
    assert [case.name for case in result.cases] == [
        "finds-the-conveyor-jam",
        "says-staffing-is-not-modeled",
    ]
    jam = result.cases[0]
    assert {check.name for check in jam.checks} >= {
        "trust",
        "called:line_downtime",
        "evidence:downtime_minutes=42",
    }

    wrong = Scripted(final_turn({"answer": "It was a staffing problem.", "claims": []}))
    failed = run_agent_suite(project, suite, case_name="finds-the-conveyor-jam", llm=wrong)
    checks = {check.name: check.passed for check in failed.cases[0].checks}
    assert checks == {
        "trust": True,
        "called:line_downtime": False,
        "contains:conveyor": False,
        "evidence:reason_code=CONVEYOR_JAM": False,
        "evidence:downtime_minutes=42": False,
    }


def test_eval_run_cli_replays_agent_evals_offline(project: Project) -> None:
    from click.testing import CliRunner

    from tabletalk.agentic.chat import model_identity
    from tabletalk.agentic.evals import load_agent_eval, run_agent_suite
    from tabletalk.cli import cli

    store = CallStore(project._inference_directory(project._inference_config()))
    recording = RecordedLLM(
        eval_model,
        store=store,
        policy=CachePolicy.WRITE_ONLY,
        model_identity=model_identity(project),
    )
    suite = load_agent_eval(project.root / "evals" / "line-leader.yaml")
    assert run_agent_suite(project, suite, llm=recording).passed

    result = CliRunner().invoke(
        cli, ["eval", "run", "line-leader", "--cache-policy", "replay", "--format", "json"]
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["summary"]["passed"] == report["summary"]["trials"] == 2  # two cases

    doctor = CliRunner().invoke(cli, ["doctor", "--no-connect"])
    assert "PASS eval-coverage:line-leader: 1 result-verifying case" in doctor.output

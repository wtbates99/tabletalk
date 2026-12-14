"""Unit tests for the agentic layer: specs, window math, decisions, incidents, provider."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tabletalk.agentic import library
from tabletalk.agentic.alerts import AlertMessage, LocalPublisher, MonitorRef, WindowRef
from tabletalk.agentic.incidents import (
    ConflictError,
    IncidentState,
    SqliteIncidentStore,
    transition,
)
from tabletalk.agentic.library import ExclusionRow, Numbers
from tabletalk.agentic.loop import CallStore, RecordedLLM, check_claim
from tabletalk.agentic.spec import (
    ResolvedMonitor,
    SpecError,
    load_monitor,
    load_tool,
    parse_duration,
)
from tabletalk.inference import CachePolicy, ReplayMissError
from tabletalk.interfaces import ModelTurn, ToolCallingLLM
from tabletalk.manifest import Manifest
from tabletalk.providers.azure_foundry_provider import AzureFoundryProvider

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "dbt-operations"


@pytest.fixture(scope="module")
def monitor() -> ResolvedMonitor:
    manifest = Manifest.load(EXAMPLE / "target" / "manifest.json")
    return ResolvedMonitor(load_monitor(EXAMPLE / "monitors" / "line_output_hourly.yaml"), manifest)


def write(tmp_path: Path, name: str, payload: dict[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload))  # JSON is valid YAML
    return path


# --- specs -------------------------------------------------------------------------


def test_durations() -> None:
    assert parse_duration("15m") == timedelta(minutes=15)
    assert parse_duration("2h") == timedelta(hours=2)
    with pytest.raises(ValueError, match="not a duration"):
        parse_duration("soon")


TOOL = {
    "schema_version": "tabletalk.tool/v1",
    "name": "downtime",
    "description": "Downtime on a line.",
    "model": "fct_downtime_events",
    "parameters": {"line_id": {"type": "string", "description": "Line"}},
    "sql": "select * from fct_downtime_events where line_id = :line_id",
}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"sql": "select * from fct_downtime_events where line_id = :line"}, "undeclared"),
        ({"sql": "select * from fct_downtime_events"}, "not used in sql"),
        ({"sql": "select * from fct_downtime_events where line_id = ?"}, "named parameters"),
        ({"schema_version": "tabletalk.tool/v0"}, "must declare schema_version"),
        ({"surprise": 1}, "Extra inputs"),
    ],
)
def test_tool_spec_errors(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    with pytest.raises(SpecError, match=message):
        load_tool(write(tmp_path, "tool.yaml", {**TOOL, **change}))


LINES_TOOL = {
    **TOOL,
    "name": "downtime_on_lines",
    "parameters": {"line_ids": {"type": "array", "items": "string", "description": "Lines"}},
    "sql": "select * from fct_downtime_events where line_id in (:line_ids)",
}


@pytest.mark.parametrize(
    ("parameter", "message"),
    [
        ({"type": "array", "description": "Lines"}, "needs items"),
        ({"type": "string", "items": "string", "description": "Lines"}, "only to type: array"),
        ({"type": "integer", "enum": ["1"], "description": "Lines"}, "only to strings"),
    ],
)
def test_array_parameter_spec_errors(
    tmp_path: Path, parameter: dict[str, Any], message: str
) -> None:
    spec = {**LINES_TOOL, "parameters": {"line_ids": parameter}}
    with pytest.raises(SpecError, match=message):
        load_tool(write(tmp_path, "tool.yaml", spec))


def test_array_parameter_binds_one_literal_per_value(tmp_path: Path) -> None:
    from tabletalk.agentic import tools as toolkit
    from tabletalk.agentic.spec import ResolvedTool

    manifest = Manifest.load(EXAMPLE / "target" / "manifest.json")
    tool = ResolvedTool(
        load_tool(write(tmp_path, "tool.yaml", LINES_TOOL)), manifest, dialect="duckdb"
    )
    sql = toolkit.bind(tool, {"line_ids": ["L1", "L2' or '1'='1"]}, dialect="duckdb")
    assert sql.endswith("WHERE line_id IN ('L1', 'L2'' or ''1''=''1')")
    for bad, message in [([], "non-empty list"), ("L1", "non-empty list"), ([1], r"\[0\]")]:
        with pytest.raises(toolkit.ToolArgumentError, match=message):
            toolkit.bind(tool, {"line_ids": bad}, dialect="duckdb")
    schema = toolkit.definition(tool)["parameters"]["properties"]["line_ids"]
    assert schema["type"] == "array" and schema["items"] == {"type": "string"}

    outside = {**LINES_TOOL, "sql": "select * from fct_downtime_events where line_id = :line_ids"}
    with pytest.raises(SpecError, match=r"must be used as column IN \(:line_ids\)"):
        ResolvedTool(load_tool(write(tmp_path, "bad.yaml", outside)), manifest, dialect="duckdb")


JOIN_TOOL = {
    **TOOL,
    "name": "output_with_downtime",
    "model": None,
    "models": ["fct_line_output", "fct_downtime_events"],
    "sql": "select o.produced_at, o.units_good, d.reason_code from fct_line_output o "
    "left join fct_downtime_events d on d.line_id = o.line_id "
    "and d.started_at < o.produced_at + interval 1 hour and d.ended_at > o.produced_at "
    "where o.line_id = :line_id",
}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"model": "fct_downtime_events"}, "not both"),
        ({"models": []}, "set model"),
        ({"models": ["fct_line_output", "fct_line_output"]}, "twice"),
    ],
)
def test_models_spec_errors(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    with pytest.raises(SpecError, match=message):
        load_tool(write(tmp_path, "tool.yaml", {**JOIN_TOOL, **change}))


def test_a_tool_can_join_several_models_but_only_those_it_lists(tmp_path: Path) -> None:
    from tabletalk.agentic.spec import ResolvedTool

    manifest = Manifest.load(EXAMPLE / "target" / "manifest.json")
    tool = ResolvedTool(
        load_tool(write(tmp_path, "tool.yaml", JOIN_TOOL)), manifest, dialect="duckdb"
    )
    assert [node.name for node in tool.nodes] == ["fct_line_output", "fct_downtime_events"]

    unlisted = {**JOIN_TOOL, "models": ["fct_line_output"]}
    with pytest.raises(SpecError, match="fct_downtime_events"):
        ResolvedTool(load_tool(write(tmp_path, "bad.yaml", unlisted)), manifest, dialect="duckdb")


def test_monitor_rejects_unknown_column(tmp_path: Path) -> None:
    import yaml

    source = yaml.safe_load((EXAMPLE / "monitors" / "line_output_hourly.yaml").read_text())
    source["source"]["measure"]["column"] = "units_made"
    spec = load_monitor(write(tmp_path, "monitor.yaml", source))
    manifest = Manifest.load(EXAMPLE / "target" / "manifest.json")
    with pytest.raises(SpecError, match="column 'units_made' does not exist"):
        ResolvedMonitor(spec, manifest)


# --- windows -----------------------------------------------------------------------


def test_window_must_align_and_carry_an_offset(monitor: ResolvedMonitor) -> None:
    with pytest.raises(library.WindowError, match="not on a hour boundary"):
        library.evaluation_window(monitor, datetime(2026, 3, 10, 20, 30, tzinfo=UTC))
    with pytest.raises(library.WindowError, match="UTC offset"):
        library.evaluation_window(monitor, datetime(2026, 3, 10, 20))


def test_baseline_keeps_local_wall_clock_across_dst(monitor: ResolvedMonitor) -> None:
    # 2026-03-10 15:00 CDT (UTC-5); the prior Tuesdays were CST (UTC-6).
    window = library.evaluation_window(monitor, datetime(2026, 3, 10, 20, tzinfo=UTC))
    baselines = library.baseline_windows(monitor, window)

    assert window.storage_start == datetime(2026, 3, 10, 19)
    assert [item.start.hour for item in baselines] == [14, 14, 14]
    assert [item.storage_start for item in baselines] == [
        datetime(2026, 3, 3, 20),
        datetime(2026, 2, 24, 20),
        datetime(2026, 2, 17, 20),
    ]


def test_not_settled_and_latest_window(monitor: ResolvedMonitor) -> None:
    window = library.evaluation_window(monitor, datetime(2026, 3, 10, 20, tzinfo=UTC))
    with pytest.raises(library.NotSettledError):
        library.require_settled(monitor, window, datetime(2026, 3, 10, 20, 10, tzinfo=UTC))
    library.require_settled(monitor, window, datetime(2026, 3, 10, 20, 15, tzinfo=UTC))
    latest = library.latest_window_end(monitor, datetime(2026, 3, 10, 20, 14, tzinfo=UTC))
    assert latest.astimezone(UTC) == datetime(2026, 3, 10, 19, tzinfo=UTC)


# --- decisions ---------------------------------------------------------------------


def decide(
    monitor: ResolvedMonitor,
    values: dict[int, float],
    *,
    exclusions: list[ExclusionRow] | None = None,
    loaded: datetime | None = datetime(2026, 3, 10, 21),
) -> library.SliceResult:
    window = library.evaluation_window(monitor, datetime(2026, 3, 10, 20, tzinfo=UTC))
    rows = tuple(
        {"line_id": "L1", "period_index": index, "measure_value": value, "row_count": 1}
        for index, value in values.items()
    )
    baselines = library.baseline_windows(monitor, window)
    [result] = library.evaluate(monitor, window, baselines, rows, loaded, exclusions or [])
    return result


def test_real_zero_with_fresh_data_is_a_breach(monitor: ResolvedMonitor) -> None:
    result = decide(monitor, {0: 0, 1: 100, 2: 110, 3: 90})
    assert (result.outcome, result.reason) == ("breach", "drop")
    assert result.numbers.change_pct == -100


def test_planned_downtime_drops_a_baseline_week(monitor: ResolvedMonitor) -> None:
    planned = ExclusionRow(
        match={"line_id": "L1"}, start=datetime(2026, 2, 24, 20), end=datetime(2026, 2, 24, 21)
    )
    result = decide(monitor, {0: 100, 1: 100, 2: 0, 3: 100}, exclusions=[planned])
    assert result.outcome == "ok"
    assert result.numbers.baseline_values == [100, 100]
    assert result.numbers.baseline_periods_skipped == ["2026-02-24: planned downtime"]


def test_too_few_baseline_weeks_is_not_evaluated(monitor: ResolvedMonitor) -> None:
    result = decide(monitor, {0: 10, 1: 100})
    assert (result.outcome, result.reason) == ("not_evaluated", "insufficient_baseline")


def test_stale_beats_everything(monitor: ResolvedMonitor) -> None:
    result = decide(monitor, {0: 10, 1: 100, 2: 100, 3: 100}, loaded=datetime(2026, 3, 10, 19))
    assert (result.outcome, result.reason) == ("data_problem", "stale")


def previous_monitor(tmp_path: Path, **check: Any) -> ResolvedMonitor:
    import yaml

    spec = yaml.safe_load((EXAMPLE / "monitors" / "line_output_hourly.yaml").read_text())
    spec["check"] = {
        **spec["check"],
        "library": "compare_to_previous@1",
        "params": {"previous_windows": 1, "drop_pct": 25},
        **check,
    }
    manifest = Manifest.load(EXAMPLE / "target" / "manifest.json")
    return ResolvedMonitor(load_monitor(write(tmp_path, "m.yaml", spec)), manifest)


def test_previous_windows_are_contiguous_on_the_local_calendar(tmp_path: Path) -> None:
    # Last 7 days against the 7 days before, ending at local midnight after a DST change.
    monitor = previous_monitor(
        tmp_path,
        grain="day",
        window=7,
        params={"previous_windows": 2, "min_previous_windows": 1, "drop_pct": 10},
    )
    window = library.evaluation_window(monitor, datetime(2026, 3, 12, 5, tzinfo=UTC))
    [first, second] = library.baseline_windows(monitor, window)

    assert (window.start.date().isoformat(), window.end.date().isoformat()) == (
        "2026-03-05",
        "2026-03-12",
    )
    assert (first.start.date().isoformat(), first.end) == ("2026-02-26", window.start)
    assert (second.start.date().isoformat(), second.end) == ("2026-02-19", first.start)
    assert all(item.start.hour == 0 for item in (window, first, second))


def test_previous_window_breach_wording(tmp_path: Path) -> None:
    monitor = previous_monitor(tmp_path)
    window = library.evaluation_window(monitor, datetime(2026, 3, 10, 20, tzinfo=UTC))
    [previous] = library.baseline_windows(monitor, window)
    assert previous.end == window.start and previous.start.hour == 13
    rows = (
        {"line_id": "L1", "period_index": 0, "measure_value": 40, "row_count": 1},
        {"line_id": "L1", "period_index": 1, "measure_value": 120, "row_count": 1},
    )
    [result] = library.evaluate(monitor, window, [previous], rows, datetime(2026, 3, 10, 21), [])
    assert (result.outcome, result.reason) == ("breach", "drop")
    assert result.detail == "40 vs 120 in the previous hour (-66.7%)"


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ({"params": {"baseline_weeks": 3, "drop_pct": 5}}, "params.baseline_weeks"),
        ({"params": {"previous_windows": 1}}, "set drop_pct, rise_pct, or both"),
        (
            {"params": {"previous_windows": 1, "min_previous_windows": 2, "drop_pct": 5}},
            "min_previous_windows cannot exceed previous_windows",
        ),
        ({"window": 0}, "check.window"),
    ],
)
def test_previous_params_are_validated_per_library(
    tmp_path: Path, check: dict[str, Any], message: str
) -> None:
    with pytest.raises(SpecError, match=message):
        previous_monitor(tmp_path, **check)


# --- incidents and alerts ----------------------------------------------------------


def step(
    state: IncidentState, outcome: str, hour: int, escalate_after: int | None = 3
) -> tuple[IncidentState, list[str]]:
    new, events = transition(
        state,
        outcome,  # type: ignore[arg-type]
        monitor="m",
        slice_={"line_id": "L1"},
        window_end=datetime(2026, 3, 10, hour, tzinfo=UTC),
        cooldown=timedelta(hours=2),
        escalate_after=escalate_after,
    )
    return new, [event.kind for event in events]


def test_state_machine_cooldown_repeat_and_recovery() -> None:
    state, kinds = step(IncidentState(), "breach", 10, escalate_after=None)
    assert kinds == ["opened"]
    state, kinds = step(state, "breach", 11, escalate_after=None)
    assert kinds == []  # inside cooldown
    state, kinds = step(state, "suppressed", 12, escalate_after=None)
    assert kinds == [] and state.incident_id is not None
    state, kinds = step(state, "breach", 13, escalate_after=None)
    assert kinds == ["repeated"]
    state, kinds = step(state, "data_problem", 14, escalate_after=None)
    assert kinds == ["data_problem"] and state.incident_id is not None
    state, kinds = step(state, "ok", 15, escalate_after=None)
    assert kinds == ["data_recovered", "recovered"]
    assert state.incident_id is None and state.data_incident_id is None


def test_incident_ids_are_stable() -> None:
    first, _ = step(IncidentState(), "breach", 10)
    again, _ = step(IncidentState(), "breach", 10)
    assert first.incident_id == again.incident_id


def test_sqlite_store_compare_and_swap(tmp_path: Path) -> None:
    store = SqliteIncidentStore(tmp_path / "incidents.sqlite")
    assert store.get("live", "k") == (None, 0)
    store.put("live", "k", IncidentState(consecutive=1), 0)
    state, version = store.get("live", "k")
    assert state == IncidentState(consecutive=1) and version == 1
    store.put("live", "k", IncidentState(consecutive=2), 1)
    with pytest.raises(ConflictError):
        store.put("live", "k", IncidentState(consecutive=9), 1)
    with pytest.raises(ConflictError):
        store.put("live", "k", IncidentState(consecutive=9), 0)
    assert store.get("shadow", "k") == (None, 0)


def test_local_publisher_is_idempotent(tmp_path: Path) -> None:
    message = AlertMessage(
        message_id="msg_1",
        incident_id="inc_1",
        event="opened",
        monitor=MonitorRef(name="m", digest="sha256:x", library="compare_to_baseline@1"),
        window=WindowRef(start="a", end="b", timezone="UTC"),
        slice={"line_id": "L1"},
        severity="high",
        route="ops/alerts",
        owner="ops",
        outcome="breach",
        reason="drop",
        detail="d",
        numbers=Numbers(),
        run_id="r",
        shadow=False,
    )
    publisher = LocalPublisher(tmp_path)
    assert publisher.publish(message).status == "sent"
    assert publisher.publish(message).status == "duplicate"
    assert [path.name for path in tmp_path.rglob("*.json")] == ["msg_1.json"]
    assert (tmp_path / "ops_alerts").is_dir()  # route cannot escape the folder


# --- claims, recording, provider ---------------------------------------------------


def test_claim_check_ignores_clock_times_but_not_numbers() -> None:
    rows: list[dict[str, Any]] = [{"downtime_minutes": 42}]
    cited = [{"row": 0, "column": "downtime_minutes"}]
    assert check_claim("42 minutes between 14:00 and 3:00 PM", cited, rows)[0]
    assert not check_claim("43 minutes", cited, rows)[0]


def test_strict_replay_miss(tmp_path: Path) -> None:
    def never() -> ToolCallingLLM:
        raise AssertionError("must not build a model")

    model = RecordedLLM(
        never, store=CallStore(tmp_path), policy=CachePolicy.REPLAY, model_identity="x"
    )
    with pytest.raises(ReplayMissError, match="write-only"):
        model.respond([], tools=[], json_schema={}, schema_name="s")


class FakeResponses:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        return self.response


def fake_item(**fields: Any) -> SimpleNamespace:
    return SimpleNamespace(**fields, model_dump=lambda **_: dict(fields))


def test_provider_tool_turn_and_request_shape() -> None:
    call = fake_item(type="function_call", call_id="c1", name="line_downtime", arguments="{}")
    response = SimpleNamespace(
        status="completed",
        output_text="",
        output=[call],
        usage=SimpleNamespace(input_tokens=11, output_tokens=7),
    )
    responses = FakeResponses(response)
    provider = AzureFoundryProvider(
        base_url="https://example.invalid",
        model="deployment",
        client=SimpleNamespace(responses=responses),
    )
    turn = provider.respond(
        [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "name": "line_downtime"}],
        json_schema={"type": "object"},
        schema_name="answer",
    )

    [request] = responses.requests
    assert "temperature" not in request and request["store"] is False
    assert request["text"]["format"] == {
        "type": "json_schema",
        "name": "answer",
        "schema": {"type": "object"},
        "strict": True,
    }
    assert request["tool_choice"] == "auto" and request["max_output_tokens"] == 2000
    assert [(item.call_id, item.name) for item in turn.tool_calls] == [("c1", "line_downtime")]
    assert turn.output_items[0]["type"] == "function_call"
    assert (turn.input_tokens, turn.output_tokens) == (11, 7)


def test_provider_reports_incomplete_responses() -> None:
    response = SimpleNamespace(
        status="incomplete",
        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
        output_text="",
        output=[],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
    )
    provider = AzureFoundryProvider(
        base_url="https://example.invalid",
        model="deployment",
        temperature=0.2,
        client=SimpleNamespace(responses=FakeResponses(response)),
    )
    with pytest.raises(ValueError, match="max_output_tokens"):
        provider.generate_response("hi")
    assert provider.client.responses.requests[0]["temperature"] == 0.2


def test_scripted_turns_round_trip_through_the_store(tmp_path: Path) -> None:
    store = CallStore(tmp_path)
    turn = ModelTurn('{"a": 1}', (), ({"type": "message"},), 3, 4)
    store.put("sha256:abc", turn)
    assert store.get("sha256:abc") == turn


def chat_response(content: str | None, tool_calls: list[Any] | None = None) -> SimpleNamespace:
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2),
    )


class FakeChat:
    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> Any:
        self.requests.append(json.loads(json.dumps(request)))
        return self.responses.pop(0)


def chat_provider(*responses: Any) -> tuple[Any, FakeChat]:
    from tabletalk.providers.openai_provider import OpenAIProvider

    provider = OpenAIProvider(api_key="ollama", model="m", base_url="http://localhost:1/v1")
    fake = FakeChat(*responses)
    provider.client = SimpleNamespace(chat=SimpleNamespace(completions=fake))  # type: ignore[assignment]
    return provider, fake


def test_chat_provider_runs_the_same_tool_loop_items() -> None:
    call = SimpleNamespace(
        id="c1", function=SimpleNamespace(name="line_downtime", arguments='{"line_id":"L1"}')
    )
    provider, fake = chat_provider(
        chat_response(None, [call]), chat_response('Here you go: {"answer": "ok"}')
    )
    tools = [{"type": "function", "name": "line_downtime", "parameters": {}, "strict": True}]
    first = provider.respond(
        [{"role": "user", "content": "why?"}], tools=tools, json_schema={}, schema_name="a"
    )
    assert first.output_items == (
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "line_downtime",
            "arguments": '{"line_id":"L1"}',
        },
    )
    history = [
        {"role": "user", "content": "why?"},
        *first.output_items,
        {"type": "function_call_output", "call_id": "c1", "output": "[]"},
    ]
    final = provider.respond(history, tools=tools, json_schema={}, schema_name="a")

    assert json.loads(final.text) == {"answer": "ok"}
    sent = fake.requests[1]
    assert sent["tools"][0]["function"]["name"] == "line_downtime"
    assert "response_format" not in sent  # schema is a system message while tools are live
    assert [message["role"] for message in sent["messages"]] == [
        "user",
        "assistant",
        "tool",
        "system",
    ]
    assert sent["messages"][1]["tool_calls"][0]["id"] == "c1"
    assert sent["messages"][2] == {"role": "tool", "tool_call_id": "c1", "content": "[]"}


def test_chat_provider_retries_prose_with_response_format() -> None:
    provider, fake = chat_provider(
        chat_response("Line L1 was jammed."), chat_response('{"answer": "jammed"}')
    )
    turn = provider.respond(
        [{"role": "user", "content": "why?"}],
        tools=[{"type": "function", "name": "t", "parameters": {}}],
        json_schema={"type": "object"},
        schema_name="answer",
    )
    assert json.loads(turn.text) == {"answer": "jammed"}
    assert "tools" not in fake.requests[1]
    assert fake.requests[1]["response_format"]["json_schema"]["name"] == "answer"
    assert (turn.input_tokens, turn.output_tokens) == (10, 4)


def test_json_value_never_produces_invalid_json() -> None:
    from decimal import Decimal

    from tabletalk.agentic.warehouse import json_value

    values = [float("nan"), float("inf"), Decimal("NaN"), Decimal("1.5"), Decimal("2"), 3]
    assert [json_value(item) for item in values] == [None, None, None, 1.5, 2, 3]
    json.loads(json.dumps([json_value(item) for item in values], allow_nan=False))


AGENT = {
    "schema_version": "tabletalk.agent/v1",
    "name": "line-leader",
    "description": "Lines.",
    "exposure": "line_output_board",
    "tools": ["line_downtime"],
}


@pytest.mark.parametrize(
    ("prefetch", "message"),
    [
        ([{"tool": "line_hourly_output"}], "must be one of the agent's tools"),
        ([{"tool": "line_downtime", "args": {"line_id": "$yesterday"}}], "is not \\$now"),
        ([{"tool": "line_downtime", "args": {"line_id": ["L1"]}}], "string, number"),
        ([{"tool": "line_downtime", "when": "always"}], "mapping with tool"),
        ({"tool": "line_downtime"}, "must be a list"),
    ],
)
def test_agent_prefetch_errors(tmp_path: Path, prefetch: Any, message: str) -> None:
    from tabletalk.agents import Agent, AgentError

    with pytest.raises(AgentError, match=message):
        Agent.load(write(tmp_path, "agent.yaml", {**AGENT, "prefetch": prefetch}))


def test_agent_prefetch_round_trips_and_changes_the_digest(tmp_path: Path) -> None:
    from tabletalk.agents import Agent

    plain = Agent.load(write(tmp_path, "a.yaml", AGENT))
    call = {"tool": "line_downtime", "args": {"line_id": "$context.line_id", "start": "$today"}}
    with_prefetch = Agent.load(write(tmp_path, "b.yaml", {**AGENT, "prefetch": [call]}))
    assert with_prefetch.prefetch[0].context_names == {"line_id"}
    assert "prefetch" not in plain.dump()
    assert with_prefetch.digest != plain.digest
    reloaded = Agent.load(write(tmp_path, "c.yaml", yaml.safe_load(with_prefetch.dump())))
    assert reloaded.prefetch == with_prefetch.prefetch


def test_cli_context_values_read_as_yaml_scalars() -> None:
    import click

    from tabletalk.cli import _context_values

    assert _context_values(("line_id=L1", "days=35", "on=true", "note=")) == {
        "line_id": "L1",
        "days": 35,
        "on": True,
        "note": "",
    }
    assert _context_values(("ids=[1, 2]",)) == {"ids": "[1, 2]"}
    with pytest.raises(click.UsageError):
        _context_values(("no-equals",))


def test_lineage_walks_the_whole_chain_and_finds_exposures_downstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tabletalk.agentic import tools as toolkit

    analytics = Path(__file__).resolve().parents[2] / "examples" / "dbt-analytics"
    manifest = Manifest.load(analytics / "target" / "manifest.json")
    scope = tuple(manifest.nodes.values())

    staging = toolkit.lineage(manifest, scope, "stg_orders")
    assert {"unique_id": "model.analytics.fct_orders", "distance": 1} in staging["downstream"]
    assert {
        "unique_id": "exposure.analytics.weekly_revenue",
        "distance": 2,
    } in staging["downstream"]
    assert staging["exposures"] == ["weekly_revenue"]  # fed through fct_orders
    assert not any(item["unique_id"].startswith("test.") for item in staging["downstream"])

    mart = toolkit.lineage(manifest, scope, "fct_orders")
    assert mart["upstream"] == [
        {"unique_id": "model.analytics.stg_orders", "distance": 1},
        {"unique_id": "source.analytics.raw.orders", "distance": 2},
    ]
    assert mart["truncated"] is False

    monkeypatch.setattr(toolkit, "LINEAGE_LIMIT", 1)
    assert toolkit.lineage(manifest, scope, "fct_orders")["truncated"] is True

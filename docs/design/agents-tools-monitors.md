# Design: exposure-scoped agents with tools and monitors

Status: revision 2, approved 2026-12-13. Revision 1 included an Airflow DAG
factory; it was dropped.

Vocabulary: a **standard function** is library math (for example
`compare_to_baseline@1`). A **monitor** pairs a standard function with an
investigation by an agent; this is an **agentic function**: math spots the
problem, the agent explains it. An agent is a group of monitors and tools with
its own directive and description.

TableTalk attaches to a dbt project. An **agent** serves one application, which
dbt already describes as an **exposure**. The agent has a **directive**, a set of
**tools** (read-only, parameterized queries on dbt models), and a set of
**monitors** (deterministic checks that run headless). When a monitor finds a
breach, the same agent investigates it with its tools. Every agent can be
**backtested**: monitors over history, scenario evals over answers, and
investigations replayed against past breaches.

## What this replaces

Apps built by hand on dbt tend to re-implement the same parts, and those parts
drift:

| Built by hand today | In TableTalk |
|---|---|
| A trimmed copy of `manifest.json` for citations | The live manifest; `lock` and `plan` flag drift |
| A `_cite()` helper and a tool → model map | Each tool names its dbt model; citation and lineage are automatic |
| "Can / can't do yet" lists in code | Written in the agent YAML; capabilities view generated from YAML + manifest |
| A regex SQL allow-list | The existing parser-based SQL guard, scan budget, read-only connection |
| An in-process scheduler and in-memory insights | `tabletalk monitor run` called by your scheduler; incidents and receipts persisted |
| A thresholded scan that reruns the agent | A monitor: deterministic outcome, then the agent investigates breaches only |
| A promptfoo scenario pack | `tabletalk eval` scenario packs with deterministic assertions; rubric reported separately |

## Principles

1. dbt is the source of truth. YAML references dbt resources and columns by
   name and never restates descriptions, tests, lineage, owners, or metric
   definitions. Every reference is validated against the manifest with a precise
   error.
2. Deterministic code decides whether something is wrong. No model call on a
   healthy, stale, suppressed, or repeat-in-cooldown monitor run.
3. Stale or missing data is a data problem, never "rate dropped".
4. All warehouse access goes through `validate_sql`, the scan budget, and
   `ReadOnlyConnection`. Agents cannot write SQL unless the agent enables the
   guarded `sql` tool, and even then the guard and scope apply.
5. New use cases that fit the library are YAML only.
6. Scheduling, credentials, and deployment belong to the host (for example an
   Airflow task running `tabletalk monitor run`). TableTalk ships no scheduler.

## Resources

### Agent (`agents/*.yaml`, `tabletalk.agent/v1`, new optional keys)

```yaml
schema_version: tabletalk.agent/v1
name: line-leader
description: Production-floor assistant for the line output board.
exposure: line_output_board        # scope = the exposure's upstream models
# select: [...]                    # still supported; exposure or select is required
instructions:                      # the directive
  - Investigate why output is slow, since when, and how it compares to normal.
  - Ground every number in a tool result and name its line and window.
tools: [line_output_trend, line_downtime]
monitors: [line_output_hourly]
can: [Explain hourly output drops by line]
cannot_yet: [Explain staffing causes; no staffing data is modeled]
sql: false                         # true enables the guarded sql tool within scope
max_tool_rounds: 6
```

Built-in tools every tool-using agent gets, limited to its scope:
`describe_model` (description, columns, tests and their status, freshness) and
`lineage` (upstream and downstream within the manifest).

An agent with `tools` answers through the tool loop. An agent without `tools`
keeps today's question → SQL behavior, unchanged.

### Tool (`tools/*.yaml`, `tabletalk.tool/v1`)

```yaml
schema_version: tabletalk.tool/v1
name: line_downtime
description: Unplanned downtime events on one line overlapping a time range.
model: fct_downtime_events         # must be in the agent's scope
parameters:
  line_id: {type: string, description: Production line identifier}
  start:   {type: timestamp, description: Range start, UTC, inclusive}
  end:     {type: timestamp, description: Range end, UTC, exclusive}
sql: |
  select event_id, line_id, started_at, ended_at, reason_code, downtime_minutes
  from fct_downtime_events
  where line_id = :line_id and started_at < :end and ended_at > :start
max_rows: 50
```

Arguments become typed SQL literals in the parsed tree. The SQL passes the guard
at load time and on every call. Each result carries its citation (model unique
ID, description, relation). A failed call returns status `unknown` with the
reason, never an empty "no issue".

### Monitor (`monitors/*.yaml`, `tabletalk.monitor/v1`)

```yaml
schema_version: tabletalk.monitor/v1
name: line_output_hourly
description: Good units per line per hour vs the same hour in prior weeks.
owner: production-ops
source:
  model: fct_line_output
  measure: {column: units_good, agg: sum}
  time_column: produced_at
  time_column_timezone: UTC
  loaded_at_column: loaded_at
check:
  library: compare_to_baseline@1
  grain: hour
  timezone: America/Chicago
  dimensions: [line_id]
  settle: 15m
  params: {baseline_weeks: 3, min_baseline_weeks: 2, aggregate: median,
           min_baseline_value: 10, drop_pct: 25}
  exclusions:
    - {model: dim_planned_downtime, start_column: starts_at,
       end_column: ends_at, match: {line_id: line_id}}
severity: high
cooldown: 2h
escalate_after: 3
mode: shadow                        # shadow | live
investigate:
  agent: line-leader                # the same agent that answers in chat
  prefetch:
    - {tool: line_downtime,
       args: {line_id: $slice.line_id, start: $window.start, end: $window.end}}
  max_tool_calls: 3
  max_seconds: 60
  max_total_tokens: 20000
```

## Monitor library

SQL only aggregates; Python decides, so decisions are unit-tested without a
warehouse. Order of outcomes per slice: `data_problem/stale` (nothing loaded at
or after the window end) → `suppressed/planned_downtime` → `data_problem/missing`
(no rows for the slice) → `not_evaluated/insufficient_baseline` →
`not_evaluated/baseline_too_small` (zero or below minimum) → `breach` or `ok`.
Windows must be complete and settled; local wall-clock arithmetic keeps "14:00
last Tuesday" correct across DST.

| Library function | Milestone |
|---|---|
| `compare_to_baseline@1` | 1 |
| `compare_to_previous@1` (with multi-unit windows: `check.window`) | 1.5, done |
| `threshold@1`, `freshness@1`, `plan_vs_actual@1` | 3 |

Also done after milestone 1: `array` tool parameters (bound as `IN` lists) and
the `search_models` built-in.

## Agent loop

One loop serves chat and investigations, like the existing apps:
Responses API, the directive as instructions, the agent's tools plus built-ins,
at most `max_tool_rounds`, every call in the trace. Differences from the
hand-built loops:

- Stateless input (`store: false`, output items echoed back) instead of
  `previous_response_id`, so a recorded run replays with no network.
- Every model turn is recorded by request digest; `--cache-policy replay` runs
  with no model.
- Answers are structured: text plus claims, each claim citing tool result cells.
  Numbers not present in cited cells fail the claim check (the existing
  `Runtime._validate_claims`).
- Out of rounds or budget: an honest fallback, and for monitors the alert still
  goes out with the numbers.

Answer receipts (`tabletalk.agent-run/v1`) record the question, every tool call
(arguments, executed SQL, rows, citation, status), model calls (digests,
tokens), claims, and check results.

## Monitor runs, incidents, alerts

`tabletalk monitor run <monitor> --window-end <ts>` (or `--as-of <ts>` for the
latest settled window). Idempotent per (monitor digest, window end, mode).

- Incident per (monitor, slice). Events: `opened`, `repeated` (after cooldown),
  `escalated` (after N consecutive breaches), `recovered`, `data_problem`,
  `data_recovered`. Incident and message IDs are content digests, no clock time.
- Investigation only on `opened` and `escalated`.
- Backfill (a window older than the last processed one) is receipted but does
  not change incident state or publish.
- Alerts (`tabletalk.alert/v1`) go through a `Publisher`. Milestone 1 ships a
  local file publisher (idempotent by message ID); shadow mode writes to a
  separate shadow sink and state namespace.
- Incident state: an `IncidentStore` with compare-and-swap. SQLite in milestone
  1; Azure Blob with ETag writes later.

## Backtesting

- **Monitor backtest**: `tabletalk monitor backtest <monitor> --from --to`
  evaluates every window in the range deterministically, applies the incident
  state machine in memory, and reports per slice how many events would have
  fired, plus data problems and suppressions. No model, no publishing.
- **Scenario evals**: `evals/*.yaml` cases for tool-using agents: a question
  and deterministic assertions (`contains_all`, `contains_any`, `not_contains`,
  `regex`, `tools_called`, `cites_model`, `claims_supported`), plus an optional
  rubric graded by a model and reported separately. It never gates. Runs with
  recorded replay in CI.
- **Investigation replay**: rerun the agent on past breaches from their
  receipts and compare causes with feedback marked by people
  (`tabletalk alert feedback <incident> --useful | --false-positive`).

## From an exposure

`tabletalk propose --exposure <name>`: deterministic scope (the exposure's
upstream models), owner from the exposure, and a skeleton agent. With `--infer`,
the model drafts the directive, candidate tools (validated against the guard
before they are shown), monitors (only where a time column and numeric measure
exist), and scenario evals, all marked inferred. Nothing is written until you
approve. This uses the existing proposal and approval flow.

## Governance

`lock` and `plan` cover agents, tools, and monitors: each records the dbt
resources it references, so a dbt change that removes or renames a column a tool
or monitor uses is flagged before it runs. A drifted tool or monitor does not
run. Every run has a receipt.

## Module layout

```
tabletalk/agentic/spec.py         tool, monitor YAML; manifest validation
tabletalk/agentic/warehouse.py    the one governed query path
tabletalk/agentic/tools.py        binding, execution, citation, built-ins
tabletalk/agentic/loop.py         Responses tool loop, recording/replay, claims
tabletalk/agentic/chat.py         agent context, system prompt, ask, agent-run receipts
tabletalk/agentic/library.py      monitor windows, SQL, deterministic outcomes
tabletalk/agentic/incidents.py    state machine, IncidentStore (SQLite)
tabletalk/agentic/alerts.py       alert v1, Publisher, LocalPublisher
tabletalk/agentic/monitor.py      monitor run, backtest, receipts
tabletalk/providers/azure_foundry_provider.py
```

## Milestones

1. **Exposure-scoped tool agent and one monitor, end to end on the invented
   plant example.** azure-foundry provider verified live; agent `exposure`,
   `tools`, `can`/`cannot_yet`; tool YAML; built-in `describe_model`/`lineage`;
   `tabletalk ask` through the tool loop with receipts and replay;
   `compare_to_baseline@1`; `tabletalk monitor run` and `monitor backtest`;
   investigation by the agent; incidents (SQLite); local alerts; shadow mode.
   Scenarios: real drop, healthy hour, stale data, zero baseline, planned
   downtime, repeat breach and escalation, missing slice, failed tool. Tests
   offline with recorded responses.
2. Scenario evals for tool agents, investigation replay and feedback, `lock`
   and `plan` for tools and monitors, generated capabilities view, MCP tools.
3. `propose --exposure` with `--infer`, remaining library functions, Azure Blob
   incident store, Service Bus publisher.

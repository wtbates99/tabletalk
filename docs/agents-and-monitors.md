# Agents, tools, and monitors

TableTalk turns a dbt exposure into a working data agent, and turns a
deterministic check into an investigated alert.

- An **agent** is a directive plus a scope. The scope is a dbt exposure, so the
  agent can read exactly the models that the application depends on.
- A **tool** is a named, parameterized, read-only query on one dbt model. Agents
  answer by calling tools. They do not write SQL unless you allow it.
- A **monitor** is a deterministic check on a dbt model. When it finds a breach,
  the agent investigates with its tools and the result goes out as an alert.

`examples/dbt-operations` is a complete, runnable example: an invented plant
with three production lines, an exposure, two tools, one agent, and one
monitor. Run `make monitors` from the repository root to see it work.

## Agents

```yaml
# agents/line-leader.yaml
schema_version: tabletalk.agent/v1
name: line-leader
description: Production-floor assistant for the hourly line output board.
exposure: line_output_board
instructions:
  - When output is low, find what is slow, since when, and how it compares to normal.
  - Check unplanned downtime on the line before anything else.
tools: [line_hourly_output, line_downtime]
monitors: [line_output_hourly]
can:
  - Show hourly good-unit output for a line and compare it with earlier hours.
cannot_yet:
  - Explain staffing causes; no staffing data is modeled.
```

| Field | Default | Meaning |
|---|---|---|
| `exposure` | | A dbt exposure name. The agent's scope is the exposure's queryable parents. Use this or `select`. |
| `select` | | dbt selectors (`group:`, `tag:`, `model:`, and others), as for question → SQL agents. |
| `instructions` | | The directive. Each item becomes part of the system prompt. |
| `tools` | | Tool names. An agent with tools answers through the tool loop. |
| `monitors` | | Monitors this agent investigates. A monitor's `investigate.agent` must list it here too. |
| `can`, `cannot_yet` | | What the agent can do, and what it must say it cannot do yet. Both are shown to the model. |
| `sql` | `false` | Allow the guarded `sql` tool: model-written SQL over the scope, as a last resort. |
| `max_tool_rounds` | `6` | Model turns before the agent must answer. |
| `prefetch` | | Tool calls made before the model's first turn, on every question. See below. |
| `max_rows`, `timeout_seconds`, `max_scan_bytes` | `1000`, `60`, none | Limits for the `sql` tool. |

Every tool-using agent also gets three built-in tools that read only the
manifest, never the warehouse, and only within the agent's scope:

- `search_models`: models whose name, description, or columns match keywords.
- `describe_model`: description, columns, data tests and their latest status,
  and owner.
- `lineage`: the full upstream and downstream chain of a model, each resource
  with its distance (1 is a direct parent or child), and every exposure the
  model feeds, directly or through downstream models.

### Snapshot context with prefetch

`prefetch` runs tools before the model's first turn, so every answer starts from
the same snapshot, such as current status for the line a user is looking at.
The rows join the evidence table like any tool result and can be cited.

```yaml
prefetch:
  - tool: line_downtime
    args:
      line_id: $context.line_id   # supplied with the question
      start: $today               # today's date in UTC
      end: $now                   # the current UTC time
```

An argument is a literal, `$now`, `$today`, or `$context.<name>`. Each prefetch
call must pass exactly the parameters its tool declares, and the tool must be in
`tools`. A missing context value fails the question before any model call.

### Conversations

`ask` answers one question by default. To continue a conversation, pass the
earlier turns:

```python
from tabletalk.agentic.chat import ask, follow_up_history

first = ask(project, "line-leader", "How did L1 do this morning?", context={"line_id": "L1"})
second = ask(
    project,
    "line-leader",
    "And compared with yesterday?",
    history=follow_up_history(first),  # or your own [{"role": ..., "content": ...}]
    context=first.context,
)
```

On the command line, `tabletalk ask line-leader --follow-up arun_… "And yesterday?"`
continues a stored run, and `--context line_id=L1` fills `$context` values. Only
the last 20 messages are sent. Earlier answers are context, not evidence: a claim
in the new answer must cite rows fetched in this run, so the agent calls its
tools again rather than repeating an old number. The receipt stores `history` and
`context`.

### How an answer is formed

1. The model sees the directive, the models in scope, and the tool definitions.
2. It calls tools, turn by turn, up to `max_tool_rounds`. Every call is bound to
   typed SQL literals, never interpolated text, and passes the same SQL guard as
   every other query.
3. Each tool result is appended to one numbered evidence table, and records the
   dbt models it read.
4. The final answer cites evidence rows and columns for each claim. TableTalk
   checks that every number in a claim appears in a cited cell. Clock times such
   as 14:00 are ignored by this check because they name a window rather than a
   measurement.
5. The receipt (`tabletalk.agent-run/v1`) is stored in `.tabletalk/runs/agent/`.

The trust label is `grounded` when every claim is supported and no tool failed,
`unverified` when anything did not hold up, and `failed` when the agent could
not finish. `tabletalk ask` exits 4 unless the answer is `grounded`.

A tool that fails returns status `unknown` to the model, with the error. The
model is told to say the data is unknown, never "no issue".

## Tools

```yaml
# tools/line_downtime.yaml
schema_version: tabletalk.tool/v1
name: line_downtime
description: >
  Unplanned downtime events on one line that overlap a time range, with reason
  codes and minutes.
model: fct_downtime_events
parameters:
  line_id:
    type: string
    description: Production line identifier, for example L1.
  start:
    type: timestamp
    description: Range start in UTC, inclusive.
  end:
    type: timestamp
    description: Range end in UTC, exclusive.
sql: |
  select event_id, line_id, started_at, ended_at, reason_code, downtime_minutes
  from fct_downtime_events
  where line_id = :line_id and started_at < :end and ended_at > :start
  order by started_at
max_rows: 50
```

| Field | Default | Meaning |
|---|---|---|
| `model` | | The dbt model the SQL may read. It must be in the scope of every agent that lists the tool. |
| `models` | | Instead of `model`: a list of dbt models, for SQL that joins them. The SQL may read only these, and every one must be in the agent's scope. |
| `parameters` | | Named parameters. Types: `string`, `integer`, `number`, `boolean`, `timestamp`, `date`, and `array`. A string may set `enum`. Every parameter needs a `description`; the model reads it. |
| `sql` | | One `SELECT` that uses every parameter as `:name`. Positional `?` placeholders are rejected. |
| `max_rows`, `timeout_seconds` | `50`, `30` | Per-call limits. |

The SQL is validated when the tool loads, with sample values, and again on every
call. Timestamps with an offset are converted to UTC.

### Lists of values

An `array` parameter takes several values in one call. Set `items` to the
element type, and use it only as `column IN (:name)`. Each element becomes its
own typed literal.

```yaml
parameters:
  line_ids:
    type: array
    items: string
    max_items: 20          # default 100
    description: Production line identifiers, for example ["L1", "L3"].
sql: |
  select line_id, sum(units_good) as units_good
  from fct_line_output
  where line_id in (:line_ids)
  group by line_id
```

An empty list, a list longer than `max_items`, or an element of the wrong type
fails the call with status `unknown`.

### Joining models

List each model the SQL reads under `models`:

```yaml
models: [fct_line_output, fct_downtime_events]
sql: |
  select o.produced_at, o.units_good, d.reason_code
  from fct_line_output o
  left join fct_downtime_events d
    on d.line_id = o.line_id
   and d.started_at < o.produced_at + interval 1 hour
   and d.ended_at > o.produced_at
  where o.line_id = :line_id
```

### Evals for tool agents

An agent with tools is evaluated with `tabletalk.agent-eval/v1` suites in
`evals/`. Each case asks a question and checks the answer receipt:

```yaml
# evals/line-leader.yaml
schema_version: tabletalk.agent-eval/v1
name: line-leader-core
agent: line-leader
trials: 3
cases:
  - name: finds-the-conveyor-jam
    question: Why was line L1 slow between 14:00 and 15:00 Chicago time on 2026-03-10?
    context: {}            # optional $context values
    history: []            # optional earlier turns
    expect:
      trust: grounded      # grounded (default), unverified, or failed
      tools_called: [line_downtime]
      tools_not_called: []
      answer_contains: [conveyor]       # case-insensitive
      answer_excludes: []
      evidence:                         # some evidence row holds this value
        - {column: downtime_minutes, value: 42}
        - {column: units_good, value: 40.5, tolerance: 0.5}
```

`tabletalk eval run` runs both kinds of suite and writes the same JSON,
Markdown, and JUnit reports, so baselines and CI work the same way. A case that
expects a `grounded` answer and checks `evidence` or `tools_called` counts toward
`tabletalk doctor`'s eval coverage. `tabletalk eval create` is for question →
SQL agents; write tool-agent cases by hand.

## Monitors

```yaml
# monitors/line_output_hourly.yaml
schema_version: tabletalk.monitor/v1
name: line_output_hourly
description: Good units per line per hour compared with the same hour in prior weeks.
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
  params:
    baseline_weeks: 3
    min_baseline_weeks: 2
    aggregate: median
    min_baseline_value: 10
    drop_pct: 25
  exclusions:
    - model: dim_planned_downtime
      start_column: starts_at
      end_column: ends_at
      match: {line_id: line_id}
severity: high
cooldown: 2h
escalate_after: 3
mode: shadow
route: production-ops-alerts
investigate:
  agent: line-leader
  prefetch:
    - tool: line_downtime
      args: {line_id: $slice.line_id, start: $window.start, end: $window.end}
  max_tool_calls: 3
  max_seconds: 60
  max_total_tokens: 20000
```

### Source and check

| Field | Default | Meaning |
|---|---|---|
| `source.measure` | | A column and an aggregate: `sum`, `count`, `avg`, `min`, or `max`. |
| `source.time_column_timezone` | `UTC` | How the time column is stored. |
| `source.loaded_at_column` | time column | The column that shows how far data has loaded. |
| `check.library` | | `compare_to_baseline@1` or `compare_to_previous@1` (below). |
| `check.grain` | | `hour` or `day`. |
| `check.window` | `1` | Grain units per window. `grain: day` with `window: 7` is a rolling 7-day window, evaluated at each day boundary. |
| `check.timezone` | | The business time zone. Windows and "the same hour last week" are computed here, so they stay correct across daylight-saving changes. |
| `check.dimensions` | none | Columns to slice by. Each slice is evaluated and alerted on separately. |
| `check.settle` | `0` | How long after a window closes before it is evaluated, for late data. |
| `params.aggregate` | `median` | `median` or `mean` of the usable baseline periods. |
| `params.drop_pct`, `rise_pct` | | The breach thresholds. Set one or both. |
| `check.exclusions` | none | A dbt model of planned events. A window that overlaps one is suppressed, and baseline periods that overlap one are skipped. |

### Comparison functions

**`compare_to_baseline@1`** compares the window with the same local window on
the same weekday in prior weeks: "14:00–15:00 this Tuesday against 14:00–15:00
on the last three Tuesdays". Use it for anything with a weekly rhythm, such as
shifts.

| Param | Default | Meaning |
|---|---|---|
| `baseline_weeks` | | Prior weeks to compare with (1–52). |
| `min_baseline_weeks` | | How many of them must be usable. |
| `min_baseline_value` | `0` | Below this baseline, a percentage change is not meaningful. |

**`compare_to_previous@1`** compares the window with the windows of the same
length just before it: "the last 7 days against the 7 days before". Use it for
trends without a weekly rhythm.

| Param | Default | Meaning |
|---|---|---|
| `previous_windows` | `1` | How many preceding windows to compare with (1–52). |
| `min_previous_windows` | all | How many of them must be usable. |
| `min_previous_value` | `0` | Below this baseline, a percentage change is not meaningful. |

```yaml
check:
  library: compare_to_previous@1
  grain: day
  window: 7                 # the last 7 days ...
  timezone: America/Chicago
  dimensions: [line_id]
  params:
    previous_windows: 1     # ... against the 7 days before
    drop_pct: 15
```

### Outcomes

Every slice gets exactly one outcome, decided in this order:

| Outcome | Reason | When |
|---|---|---|
| `data_problem` | `stale` | Data has not loaded through the end of the window. |
| `suppressed` | `planned_downtime` | An exclusion overlaps the window for this slice. |
| `data_problem` | `missing` | The slice has no rows in the window, although data is fresh. |
| `not_evaluated` | `insufficient_baseline` | Fewer usable baseline periods than required. |
| `not_evaluated` | `baseline_too_small` | The baseline is zero or below the minimum value. |
| `breach` | `drop` or `rise` | The value crossed a threshold. |
| `ok` | `within_threshold` | Otherwise. |

Stale or missing data can never become a "drop". A real zero with fresh data
can.

### Incidents and alerts

Each slice has an incident state with two tracks: one for breaches and one for
data problems. Events are produced only on changes:

| Event | When |
|---|---|
| `opened` | The first breached window. The agent investigates. |
| `repeated` | Still breached after the `cooldown`. |
| `escalated` | `escalate_after` consecutive breached windows. The agent investigates again. |
| `recovered` | An `ok` window closes the incident. |
| `data_problem`, `data_recovered` | The same, for the data track. |

Suppressed and not-evaluated windows leave an open incident unchanged. Incident
IDs are content digests of the monitor, the slice, and the opening window, so
every worker computes the same ID.

Each event becomes a `tabletalk.alert/v1` message with the numbers, the outcome,
and, for `opened` and `escalated`, the investigation. Message IDs are digests of
the incident, the event, and the window, so publishing twice is a no-op. Today,
alerts are written as one JSON file per message under
`.tabletalk/alerts/<shadow|live>/<route>/`.

### Investigations

On `opened` and `escalated`, the monitor's agent investigates:

1. `prefetch` tool calls run first, with arguments bound from the breach:
   `$slice.<dimension>`, `$window.start`, and `$window.end` (window bounds in the
   source's storage time zone).
2. Evidence row 0 holds the monitor's numbers. Prefetched rows follow.
3. The agent may call more tools, within `max_tool_calls`, `max_seconds`, and
   `max_total_tokens`.
4. It returns a summary, whether the cause is known, likely causes with cited
   evidence, unknowns, and a next step. "Cause unknown" is a valid answer.
5. Causes whose numbers are not in the cited evidence are dropped and listed. A
   summary with unsupported numbers is replaced by a plain statement of the
   numbers.

If the model fails, times out, or runs over budget, the alert still goes out
with the numbers and `investigation.status: failed`.

## Running monitors

```console
tabletalk monitor run line_output_hourly --window-end 2026-03-10T20:00:00Z
tabletalk monitor run line_output_hourly --as-of 2026-03-10T20:20:00Z
tabletalk monitor run line_output_hourly            # the latest settled window
```

- `--window-end` must fall on a window boundary in the monitor's time zone.
  `--as-of` picks the latest settled window at that time.
- A rerun of the same window returns the stored receipt and publishes nothing
  new.
- A window older than one already processed is a backfill. It is evaluated and
  receipted but changes no incident and publishes nothing unless you pass
  `--publish-backfill`.
- `--shadow` forces shadow mode. Shadow runs keep their own incident state and
  write to the shadow sink, so they never affect live alerts.
- Exit codes: `0` completed (a breach is a result, not a failure), `4`
  validation, `6` replay miss, `7` window not settled yet (retry later), `1`
  operational.

Receipts (`tabletalk.monitor-run/v1`) are stored in `.tabletalk/runs/monitor/`.
They record every query, each slice's numbers and decision, every event and
publish result, the investigation with its tool calls and model turns, and the
next incident states.

### Scheduling

TableTalk ships no scheduler. Call `tabletalk monitor run` from the one you
have. For an hourly monitor with `settle: 15m`:

```console
# cron
20 * * * *  cd /srv/my-dbt-project && tabletalk monitor run line_output_hourly
```

In an orchestrator, pass the interval end so retries and backfills evaluate the
same window. For example, in Airflow:

```python
BashOperator(
    task_id="line_output_hourly",
    bash_command=(
        "tabletalk monitor run line_output_hourly "
        "--window-end '{{ data_interval_end }}' --project-folder /srv/my-dbt-project"
    ),
    retries=3,
    retry_delay=timedelta(minutes=10),  # exit code 7 means: not settled yet
)
```

Incident state is stored in `.tabletalk/incidents.sqlite`. It is safe across
processes on one host. Do not put it on a network file system.

## Backtesting

```console
tabletalk monitor backtest line_output_hourly \
  --from 2026-03-01T00:00:00Z --to 2026-03-11T00:00:00Z
```

A backtest runs the same deterministic evaluation over every window in the
range, with incident state in memory. It makes no model call and publishes
nothing. Use it to tune thresholds, cooldowns, and exclusions before you set
`mode: live`.

## Models, recording, and replay

Tool-using agents work with every LLM provider: `openai`, `openai-compatible`,
and `ollama` through chat completions, and `azure-foundry` through the Responses
API. See [configuration](configuration.md).

Every model turn can be recorded by a digest of the full request: model, input,
tools, and schema. Use the same cache policies as evals:

```console
tabletalk monitor run line_output_hourly --window-end ... --cache-policy write-only
tabletalk monitor run line_output_hourly --window-end ... --cache-policy replay
```

Strict replay never calls a model and exits 6 when the prompt, tools, data, or
model changed since the recording. Recordings are stored under the configured
inference store, in `calls/`. The model identity is recorded as written in
`tabletalk.yaml`, so environment-variable references such as
`${AZURE_OPENAI_DEPLOYMENT}` keep deployment names out of recordings.

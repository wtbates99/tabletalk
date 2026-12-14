# TableTalk

**Trusted data agents on dbt.** Agents scoped to your dbt exposures answer through
read-only tools and show their work. Monitors check your data deterministically
and call an agent only when something breaks. Every answer can be replayed, and
every dbt change is checked against what your agents rely on.

[![Tests](https://github.com/wtbates99/tabletalk/actions/workflows/db_provider_tests.yml/badge.svg)](https://github.com/wtbates99/tabletalk/actions/workflows/db_provider_tests.yml)
[![PyPI](https://img.shields.io/pypi/v/tabletalk)](https://pypi.org/project/tabletalk/)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

![How TableTalk attaches to a dbt project](docs/images/overview.svg)

## Why TableTalk

- **dbt stays the source of truth.** Agents are scoped by dbt exposures and
  selectors. Descriptions, tests, lineage, and owners come from your manifest and
  are never copied into a second configuration system.
- **Deterministic first, model second.** Monitors decide with plain arithmetic.
  Stale or missing data is reported as a data problem, never as a drop. A healthy
  run makes no model call at all.
- **Evidence for everything.** Every answer and alert carries the SQL that ran,
  the rows it returned, the dbt models it read, and which claims those rows
  support. Recorded model turns replay with no network.

## See it

An answer with its receipt. This one is a recorded `gemma4:31b-cloud` run,
replayed offline:

![tabletalk ask printing an answer receipt](docs/images/answer-receipt.svg)

A monitor run. The deterministic check found the drop, and the line leader agent
investigated it with its tools. The unsupported cause was dropped automatically.
The investigation shown here is replayed from the test suite's scripted model,
not a live one:

![tabletalk monitor run with an investigation](docs/images/monitor-run.svg)

A backtest shows what a monitor would have sent before you turn it on:

![tabletalk monitor backtest](docs/images/monitor-backtest.svg)

A routine dbt pull request that silently widens an agent's access fails CI:

![tabletalk plan --check catching scope drift](docs/images/plan-check.svg)

## Try it in two minutes

Everything below runs offline on DuckDB, with no model and no credentials.

```console
git clone https://github.com/wtbates99/tabletalk && cd tabletalk
uv sync --all-groups
make demo           # a dbt PR changes an agent's scope; plan --check blocks it
make replay         # replay recorded evals and an answer receipt, no model call
make monitors       # backtest and run a monitor on the example plant
```

## Use it on your dbt project

```console
pip install "tabletalk[duckdb]"        # or [snowflake], plus [azure] or [mcp]
cd my-dbt-project && dbt docs generate
tabletalk init
```

On dbt Fusion, which writes no `catalog.json`, run `dbt build` and then
`tabletalk catalog` to read column names and types from the warehouse.

Describe an agent in a few lines of YAML. Its scope is a dbt exposure:

```yaml
# agents/line-leader.yaml
schema_version: tabletalk.agent/v1
name: line-leader
description: Production-floor assistant for the hourly output board.
exposure: line_output_board
instructions:
  - When output is low, find what is slow, since when, and how it compares to normal.
tools: [line_hourly_output, line_downtime]
monitors: [line_output_hourly]
cannot_yet:
  - Explain staffing causes; no staffing data is modeled.
```

Give it tools: named, parameterized, read-only queries on the dbt models they list.

```yaml
# tools/line_downtime.yaml
schema_version: tabletalk.tool/v1
name: line_downtime
description: Unplanned downtime events on one line in a time range.
model: fct_downtime_events
parameters:
  line_id: {type: string, description: Production line identifier}
  start: {type: timestamp, description: Range start in UTC}
  end: {type: timestamp, description: Range end in UTC}
sql: |
  select line_id, started_at, ended_at, reason_code, downtime_minutes
  from fct_downtime_events
  where line_id = :line_id and started_at < :end and ended_at > :start
```

Then ask it something, or let a monitor watch the data:

```console
tabletalk ask line-leader "Why was line L1 slow at 2pm yesterday?"
tabletalk monitor backtest line_output_hourly --from 2026-03-01T00:00:00Z --to 2026-03-11T00:00:00Z
tabletalk monitor run line_output_hourly        # call this from your scheduler
```

The [agents, tools, and monitors guide](docs/agents-and-monitors.md) covers every
field. The question → SQL agents with proposals, evals, and baselines are covered
in [getting started](docs/getting-started.md).

## What's included

| Capability | Command | Details |
|---|---|---|
| Exposure-scoped agents with tools | `tabletalk ask` | [Agents and monitors](docs/agents-and-monitors.md) |
| Deterministic monitors (same hour last week, or last N days against the N before), incidents, investigated alerts | `tabletalk monitor run` | [Agents and monitors](docs/agents-and-monitors.md) |
| Backtests before go-live | `tabletalk monitor backtest` | [Agents and monitors](docs/agents-and-monitors.md) |
| Answer receipts and offline replay | `tabletalk receipt replay` | [Receipt spec](docs/spec/receipt-v1.md) |
| Reviewed proposals from dbt metadata | `tabletalk propose`, `approve` | [Getting started](docs/getting-started.md) |
| Evals with trials, intervals, and baselines, for SQL and tool agents | `tabletalk eval run` | [Evals](docs/evals.md) |
| Scope lock and drift checks in CI | `tabletalk lock`, `plan --check` | [Pull-request checks](docs/ci.md) |
| Agents in Claude, Cursor, or any MCP client | `tabletalk mcp` | [MCP server](docs/mcp.md) |
| Readiness score and certain dbt fixes | `tabletalk score`, `fix` | [Score](docs/score.md) |

**Models:** any OpenAI-compatible endpoint (`openai`, `openai-compatible`,
`ollama`) and Azure AI Foundry with Entra ID (`azure-foundry`).
**Warehouses:** DuckDB and Snowflake, read through your dbt profile.

## Security

Your warehouse role is the security boundary. TableTalk adds deterministic checks
in front of it. Every query, including every tool call, passes one SQL guard: a
single read-only statement, only tables in the agent's dbt scope, only real
columns, no sensitive columns unless approved, a row limit, and a Snowflake scan
budget. Model-written SQL is off unless an agent sets `sql: true`. The
[security model](docs/security-model.md) lists what the guard does not catch.

## Status

TableTalk is alpha software. Schemas are versioned (`tabletalk.*/v1`), and
breaking changes are called out in the [changelog](CHANGELOG.md).

Verified offline in CI on Python 3.11 to 3.13, on DuckDB with the two example
projects:

- The SQL guard, with 93 adversarial cases.
- dbt Fusion 2.0: a Fusion `manifest.json` reads the same as dbt-core's, and on
  the operations example a Fusion build plus `tabletalk catalog` gives the same
  monitor backtest as dbt-core.
- Lock, plan, and `plan --check` failing on drift.
- Strict replay of evals and answer receipts.
- The MCP server, with an in-process client.
- Agents, tools, and monitors on the example plant, built with dbt-duckdb in the
  tests: tool calls, investigations with a scripted model, incidents, shadow
  alerts, idempotent reruns, backfills, backtests, and recorded replay.

Not verified yet:

- **Live models in the tool loop.** Both the `azure-foundry` and the chat
  completions paths are tested only with fake clients.
  `scripts/azure_foundry_check.py` checks a real Foundry deployment but has not
  been run against one. Live answers from the original question → SQL runtime
  are verified with recorded `gemma4:31b-cloud` runs.
- **A real Snowflake account.** Authentication, the scan budget, timeouts, and
  query tags are tested against a fake connector. `scripts/snowflake_check.py`
  exists but has not been run against an account. Monitor and tool SQL runs only
  on DuckDB in the tests.
- **Schedulers.** TableTalk ships no scheduler. `tabletalk monitor run` is the
  command your scheduler calls.
- The Claude Desktop setup in [docs/mcp.md](docs/mcp.md), and source freshness
  from a real `dbt source freshness` run.

## Documentation

The full site is at [wtbates99.github.io/tabletalk](https://wtbates99.github.io/tabletalk/).

[Getting started](docs/getting-started.md) ·
[Agents and monitors](docs/agents-and-monitors.md) ·
[Configuration](docs/configuration.md) ·
[Commands](docs/commands.md) ·
[Evals](docs/evals.md) ·
[Pull-request checks](docs/ci.md) ·
[Security model](docs/security-model.md) ·
[Architecture](docs/architecture.md) ·
[Design: agents, tools, monitors](docs/design/agents-tools-monitors.md) ·
[Research](docs/research.md)

## Development

```console
uv sync --locked --all-groups
make check          # ruff, ruff format, mypy --strict, pytest
make docs           # Sphinx site in docs/_build/html
make screenshots    # regenerate docs/images from real CLI runs
```

See [contributing](docs/contributing.md) and the [security policy](SECURITY.md).

## License and services

TableTalk is open source under the [Apache License 2.0](LICENSE), including for
commercial use. Earlier releases keep their earlier license grants; see
[LICENSE_HISTORY.md](LICENSE_HISTORY.md).

William Bates offers implementation, integration, and custom agent and eval
development for teams adopting data agents on dbt:
[wbates@palanbates.com](mailto:wbates@palanbates.com).

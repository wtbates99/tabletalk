# Example plant: agents, tools, and monitors

An invented plant with three production lines (`L1`, `L2`, `L3`) on DuckDB. It
shows an exposure-scoped agent with tools, and a monitor that the agent
investigates. All names and numbers are made up.

| File | What it is |
|---|---|
| `models/marts/fct_line_output.sql` | Good and scrap units per line per reporting hour. |
| `models/marts/fct_downtime_events.sql` | Unplanned downtime events with reason codes. |
| `models/marts/dim_planned_downtime.sql` | Planned maintenance windows. |
| `models/exposures.yml` | `line_output_board`, the application the agent serves. |
| `agents/line-leader.yaml` | The agent: a directive, the exposure scope, two tools, one monitor. |
| `tools/*.yaml` | `line_hourly_output` and `line_downtime`. |
| `monitors/line_output_hourly.yaml` | Each hour compared with the same hour in the 3 prior weeks. |
| `generate_seeds.py` | Writes the seed CSVs. Every scenario below is encoded here. |

## Run it

From the repository root, with no model and no network:

```console
make monitors
```

The script copies this project to a scratch directory, builds it with
dbt-duckdb, backtests the monitor over 2026-03-10, and runs three windows. None
of those windows needs an investigation, so no model is called.

## What the data contains

Times are America/Chicago on Tuesday 2026-03-10. The prior three Tuesdays are
the baseline. 2026-03-08 is a daylight-saving change, so the baseline weeks are
CST and the scenario day is CDT.

| Window | What happens | Outcome |
|---|---|---|
| 10:00–11:00 | Normal output on every line. | `ok` |
| 14:00–15:00 | L1 makes 40 units against a usual 121; a conveyor jam stopped it for 42 minutes. | `breach`, incident `opened`, agent investigates |
| 14:00–15:00 | L2 is in planned maintenance. | `suppressed` |
| any | L3 is a new line with no history. | `not_evaluated` |
| 15:00–16:00 | L1 is still low, inside the 2-hour cooldown. | `breach`, no new message |
| 16:00–17:00 | L1's third low hour in a row. | `escalated`, agent investigates again |
| 17:00–18:00 | L1 is back to normal. | `recovered` |
| 19:00–20:00 | L2 reports no row. | `data_problem`, never a drop |
| after 21:00 | No data has loaded yet. | `data_problem` (stale) |

The scenario tests in `tabletalk/tests/test_agentic_scenarios.py` assert each
row, plus a failed tool, a failed model, a rerun, a backfill, and recorded
replay.

## With a model

`tabletalk.yaml` uses `gemma4:31b-cloud` through Ollama. A commented block shows
Azure AI Foundry. Any OpenAI-compatible endpoint works; see
[configuration](../../docs/configuration.md).

```console
cd examples/dbt-operations
dbt build --profiles-dir .
tabletalk ask line-leader "Why was line L1 slow between 2pm and 3pm on March 10, 2026?"
tabletalk monitor run line_output_hourly --window-end 2026-03-10T20:00:00Z
```

Add `--cache-policy write-only` to record the model's turns in
`demo/inference/`, and `--cache-policy replay` to run them again offline.

## Rebuild the data

```console
python generate_seeds.py
dbt build --profiles-dir .           # load the tables the catalog describes
dbt docs generate --profiles-dir .
dbt build --profiles-dir .           # again, so run_results.json holds test results
```

Commit the regenerated `target/manifest.json`, `catalog.json`, and
`run_results.json`; the tests read them. dbt records your local checkout path as
`root_path`. Replace it with `/workspace/dbt-operations` before you commit.

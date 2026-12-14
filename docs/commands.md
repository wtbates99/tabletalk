# Commands

| Command | Result |
|---|---|
| `tabletalk init` | Mount a parsed dbt project and create small project directories. |
| `tabletalk migrate [PATH]` | Add current schema identifiers to editable YAML resources. |
| `tabletalk propose` | Analyze semantics and create at most three review-only proposals. |
| `tabletalk proposal show [ID]` | Show exact proposal bytes, evidence, and diff. |
| `tabletalk proposal edit ID FILE --from PATH` | Create a new immutable proposal from an edited file. |
| `tabletalk proposal reject [ID] --reason TEXT` | Record a proposal rejection. |
| `tabletalk approve [ID]` | Approve exact proposal bytes and run written evals. |
| `tabletalk agent create` | Create a review-only agent proposal from explicit selectors. |
| `tabletalk agent list` | List approved agents and resolved model counts. |
| `tabletalk agent show NAME` | Show one approved agent and its resolved dbt scope. |
| `tabletalk eval create NAME` | Execute reviewed SQL and create a review-only eval proposal. |
| `tabletalk eval run [NAME]` | Run eval trials and write JSON, Markdown, and JUnit reports. |
| `tabletalk baseline approve NAME --from REPORT` | Approve exact prior trial results as a baseline. |
| `tabletalk baseline show NAME` | Show an approved baseline. |
| `tabletalk ask NAME QUESTION` | Answer a question and print its receipt (`tabletalk.receipt/v1`). |
| `tabletalk receipt show RUN_ID` | Show a stored receipt. A unique run ID prefix is enough. |
| `tabletalk receipt replay RUN_ID` | Re-run a receipt from recorded inference and compare SQL and rows. |
| `tabletalk receipt schema` | Print the receipt JSON Schema. |
| `tabletalk lock` | Record each agent's resolved dbt scope in `tabletalk.lock.yaml`. |
| `tabletalk plan` | Diff the current manifest against the lock and list eval cases at risk. |
| `tabletalk fix` | Print certain dbt YAML fixes as a patch for `git apply`. Never edits dbt files. |
| `tabletalk fix --report REPORT.json` | Also fix the columns that failed eval checks: flag a forbidden column as sensitive, or describe a missed one. |
| `tabletalk score` | Score each agent's readiness (0–100) with the fixes worth the most points. |
| `tabletalk mcp` | Serve locked agents to MCP clients over stdio. Needs `tabletalk[mcp]`. |
| `tabletalk doctor` | Validate artifacts, target access, selectors, and eval coverage. |
| `tabletalk catalog` | Build `catalog.json` from the warehouse's information schema, for dbt setups that write none (such as dbt Fusion). Reads column names and types only. |
| `tabletalk monitor run NAME` | Evaluate one monitor window, update incidents, investigate breaches with the monitor's agent, and publish alerts. |
| `tabletalk monitor backtest NAME --from TS --to TS` | Replay a monitor's deterministic checks over a range with no model and no publishing. |

`tabletalk propose` accepts `--sql-import`, `--bi-import`, `--history-import`,
`--answer GAP=VALUE`, and `--infer`.

`tabletalk eval run` accepts `--case`, `--trials`, `--workers`, `--baseline`, and
`--cache-policy`. Cache policies are `normal`, `read-only`, `write-only`,
`replay`, and `disabled`.

`replay` fails on a cache miss. It never calls a model.

`tabletalk ask` accepts `--cache-policy` and `--format json`. The JSON output is
the receipt. Receipts are stored in `.tabletalk/receipts/`. An agent that lists
`tools` answers through the tool loop instead; its receipt
(`tabletalk.agent-run/v1`) is stored in `.tabletalk/runs/agent/`. For those
agents, `--context NAME=VALUE` (repeatable) fills `$context` prefetch arguments,
and `--follow-up RUN_ID` continues the conversation of a stored run.

`tabletalk catalog` writes to the configured `dbt.catalog` path, or next to the
manifest. It refuses to replace a `catalog.json` that dbt wrote unless you pass
`--force`; `--output PATH` writes elsewhere. Rerun it after models change
columns. It lists manifest relations it could not find in the warehouse.

`tabletalk monitor run` takes `--window-end` (a window boundary with a UTC
offset) or `--as-of` (the latest settled window at that time; the default is
now), and also `--shadow`, `--publish-backfill`, `--cache-policy`, and
`--format json`. A rerun of the same window returns the stored receipt
(`tabletalk.monitor-run/v1`, in `.tabletalk/runs/monitor/`) and publishes
nothing new. Alerts (`tabletalk.alert/v1`) are written to
`.tabletalk/alerts/<shadow|live>/<route>/`.

Exit code 3 means that one or more eval hard checks failed. Exit code 4 means
that a resource or approval failed validation. Exit code 5 means that
`tabletalk plan --check` found drift from `tabletalk.lock.yaml`, or that no lock
exists. Exit code 6 means that a `--cache-policy replay` run found no
recording for the current agent configuration; re-record with
`--cache-policy write-only`. Exit code 7 means that a monitor window has not
settled yet; retry later. Exit code 1 means that an operational step failed.

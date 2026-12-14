# Changelog

## 0.9.0 (2026-12-14)

### Added

- **`tabletalk catalog`.** Builds `catalog.json` from the warehouse's
  information schema (column names, types, and positions only) for dbt setups
  that write none, such as dbt Fusion. On the examples it matches the catalog
  `dbt docs generate` writes. It never replaces a dbt-written catalog unless
  forced.
- **dbt Fusion support, tested.** A manifest from dbt Fusion 2.0 reads the same
  as dbt-core's: resources, lineage, tests, exposures, sensitivity, selectors,
  and SQL guard results. A Fusion build plus `tabletalk catalog` gives the same
  monitor backtest as dbt-core on the operations example.
- **Tools that join models.** `models: [a, b]` instead of `model:` lets one
  tool's SQL read several dbt models; every one must be in the agent's scope.
- **Agent `prefetch`.** Tool calls made before the model's first turn, with
  arguments from literals, `$now`, `$today`, or `$context.<name>` supplied with
  the question (`ask(..., context=...)`, `tabletalk ask --context NAME=VALUE`).
- **Conversations.** `ask(..., history=[...])` and
  `tabletalk ask --follow-up RUN_ID` continue a conversation. Earlier answers are
  context, not evidence; receipts store `history` and `context`.
- **Evals for tool agents.** `tabletalk.agent-eval/v1` suites check trust, tools
  called, answer text, and evidence values. `tabletalk eval run` runs them with
  the same reports, and `tabletalk doctor` counts them toward eval coverage.

### Changed

- **`lineage` built-in.** Returns the full upstream and downstream chain with
  distances, and every exposure the model feeds through downstream models.

### Fixed

- **SQL guard false positive.** An unqualified column in a CTE that reads
  another CTE was rejected as "ambiguous across selected dbt resources". Only
  relations in a query's own `FROM`/`JOIN` now own its unqualified columns.
- **`tabletalk migrate`** failed on agents defined by `exposure` without
  `select`, and on agent eval files.
- A dbt Fusion seed reports its materialization as `seed`, as dbt-core does.

## 0.8.0 (2026-12-14)

### Added

- **Agents, tools, and monitors (milestone 1).** An agent can be scoped to a
  dbt exposure and answer through named read-only tools (`tools/*.yaml`) plus
  built-in `describe_model` and `lineage`, with checked claims and an
  `agent-run/v1` receipt. `tabletalk monitor run` evaluates
  `compare_to_baseline@1` deterministically (stale and missing data, planned
  downtime, small baselines), tracks incidents in SQLite, has the monitor's
  agent investigate only breaches that open or escalate, and writes
  `alert/v1` messages. `tabletalk monitor backtest` replays the checks over a
  range. Model turns are recorded and replay offline. Example:
  `examples/dbt-operations`.
- **Tool calls on every LLM provider.** `ollama`, `openai`, and
  `openai-compatible` run the same agent loop over chat completions.
- **`azure-foundry` provider.** Entra ID and the Responses API, with tool calls.
  Install `tabletalk[azure]`. Not yet run against a real deployment.
- **`compare_to_previous@1`.** Compare a window with the windows just before
  it, for example the last 7 days against the 7 days before. `check.window`
  sets a window of several hours or days for either comparison.
- **List parameters for tools.** `type: array` with `items`, used as
  `column IN (:name)`; each element is its own typed literal.
- **`search_models` built-in.** Keyword search over the names, descriptions, and
  columns of the models in an agent's scope.

### Changed

- **Documentation.** A new README, an agents, tools, and monitors guide, an
  example README, a security policy, and a Furo-themed docs site that CI builds
  with warnings as errors. Terminal screenshots in `docs/images/` are rendered
  from real CLI runs by `make screenshots`.
- **Terminal output.** `monitor run`, `monitor backtest`, and tool-agent answers
  render like answer receipts: a headline panel, an outcome table, events, and
  an investigation panel.
- **Developer commands.** `make check`, `make docs`, `make screenshots`, and
  `make monitors`. CI type-checks `scripts/` and verifies the new modules ship in
  the wheel. The PyPI page gets absolute image and link URLs.
- Alert locations in receipts are relative to the project, not absolute paths.

### Fixed

- NaN and infinity in tool and monitor rows become `null`, so receipts and model
  inputs are always valid JSON.

## 0.7.0 (2026-10-31)

TableTalk is alpha software in maintenance mode. See the README's Status
section for what is and is not verified.

### Added

- **Lock and plan.** `tabletalk lock` records what each agent is approved to see
  in `tabletalk.lock.yaml`. `tabletalk plan` shows how a dbt change alters each
  agent's scope (added, removed, and renamed columns, logic, descriptions,
  sensitivity, and tests) and which eval cases are at risk. `plan --check` exits
  5 on drift. `tabletalk approve` refreshes the lock entries it approves.
- **Replay.** Committed inference recordings let `eval run --cache-policy replay`
  and `tabletalk receipt replay` run with no model call. `make demo` and
  `make replay` run the example offline.
- **GitHub Action.** `uses: wtbates99/tabletalk@main` runs `plan` and a
  model-free eval replay on a dbt pull request and posts one comment.
- **Answer receipts.** `tabletalk.receipt/v1`, a published JSON Schema, records
  the executed SQL, evidence rows, dbt models, tests, lineage, source freshness,
  and exposures (dashboards) behind each answer, plus a replay command.
- **Snowflake controls.** `max_scan_bytes` blocks a query whose `EXPLAIN`
  estimate is over budget. Each query sets a server-side statement timeout and a
  `QUERY_TAG`. SSO (`authenticator: externalbrowser`) and key-pair auth are
  supported. `scripts/snowflake_check.py` checks these against a real account.
  All of this is tested only against a fake connector.
- **MCP server.** `tabletalk mcp` (extra `mcp`) serves only agents that match
  the lock, with a receipt on every answer. An agent whose dbt scope drifts while
  the server runs stops answering until the change is locked.
- **Score.** `tabletalk score` rates agent readiness against a fixed rubric and
  can write a shields.io badge JSON.
- **Fix.** `tabletalk fix` prints certain dbt YAML fixes (sensitive flags and
  descriptions inherited from upstream) as a patch for `git apply`.
  `fix --report` turns column-level eval failures into fixes.

### Security

- The SQL guard resolves tables per lexical scope, so a CTE named like an
  out-of-scope table no longer hides the real table.
- Identifiers are compared with each dialect's rules, so `CUSTOMER_ID` and
  `"Customer_Id"` no longer bypass the sensitive-column check.
- `*` and `t.*` expand from the manifest's columns, so a star no longer exposes
  sensitive columns.
- Columns in `HAVING`, `QUALIFY`, `ORDER BY`, and window clauses are checked.
- Table functions in `FROM` and an empty agent scope are rejected.
- The returned column names are checked before rows reach the model, a trace,
  or an MCP client.
- Known limitations that remain are listed in `docs/security-model.md`.

### Changed

- **License:** Apache-2.0. Earlier releases keep their earlier grants; see
  `LICENSE_HISTORY.md`.
- **Python 3.11 or newer** is required. CI tests 3.11 to 3.13.
- **sqlglot 30.14 or newer** is required.
- The codebase passes `mypy --strict` and `ruff format`.
- Inference fingerprints use the agent's resolved scope instead of the whole
  manifest, and are portable across checkouts. Recordings made with 0.6.0 are
  not expected to replay (not tested); record them again with
  `--cache-policy write-only`.
- Queries that 0.6.0 accepted may now be rejected: stars over sensitive
  columns, table functions, and sensitive columns in any case or position.

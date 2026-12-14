# Contributing

## What to contribute

Issues and pull requests are welcome. The most useful contributions:

- **Security fixes**, especially to the SQL guard. A failing test that
  reproduces the bypass is the most useful part. See the
  [security policy](https://github.com/wtbates99/tabletalk/blob/main/SECURITY.md)
  for how to report one privately.
- **Bug fixes** with a test that fails before the fix.
- **Compatibility fixes** for new versions of dbt, sqlglot, DuckDB, or the
  Snowflake connector.
- **Verification reports.** Several paths are not verified against real
  services yet (see the README's Status section). A report of a run against a
  real Snowflake account or a live model is valuable even without a code change.
- **Documentation fixes.**

Open an issue before large features, new adapters, or refactors, so the design
can be agreed first.

## Development

TableTalk requires Python 3.11+ and uses `uv`:

```console
uv sync --locked --all-groups
make check          # ruff, ruff format, mypy --strict, pytest
make docs           # the documentation site, warnings as errors
```

If you change terminal output, run `make screenshots` and commit the updated
images in `docs/images/`. They are rendered from real CLI runs, never edited by
hand.

The acceptance fixtures are real dbt projects under `examples/`. When their dbt
resources change, regenerate the checked-in artifacts instead of hand-editing
them. For `examples/dbt-analytics`:

```console
cd examples/dbt-analytics
uv run dbt deps
uv run dbt seed --full-refresh --profiles-dir .
uv run dbt build --profiles-dir .
uv run dbt docs generate --profiles-dir .
```

Keep these boundaries intact:

- Manifest selection is the only source of query scope.
- Database introspection must not add resources.
- All live and eval questions use `Runtime.answer`; every tool-using agent and
  investigation uses the one agent loop.
- Monitors decide outcomes deterministically. A model is called only for an
  opened or escalated breach.
- Parsed SQL defines actual model and column use.
- Result comparison is the hard correctness gate.
- Persisted records are observability evidence. They are not deployment authorization.

Tests must use fakes at model boundaries. The opt-in Ollama test must use
`gemma4:31b-cloud`. Normal CI must not require a network service. Snowflake
tests must use a connector contract unless a test explicitly requires live
credentials.

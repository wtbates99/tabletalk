# TableTalk

**Trusted data agents on dbt.** Agents scoped to your dbt exposures answer
through read-only tools and show their work. Monitors check your data
deterministically and call an agent only when something breaks. Every answer can
be replayed, and every dbt change is checked against what your agents rely on.

![How TableTalk attaches to a dbt project](images/overview.svg)

## Start here

- **[Get started](getting-started.md)**: mount a dbt project, and review and
  approve your first agent and evals.
- **[Agents, tools, and monitors](agents-and-monitors.md)**: give an agent an
  exposure and tools, and turn a deterministic check into an investigated alert.
- **[Pull-request checks](ci.md)**: block dbt changes that silently change what
  an agent can see.

## See it

![An answer with its receipt](images/answer-receipt.svg)

![A monitor run with an investigation](images/monitor-run.svg)

```{toctree}
:caption: Guides
:maxdepth: 2

getting-started
agents-and-monitors
evals
ci
mcp
score
```

```{toctree}
:caption: Reference
:maxdepth: 2

configuration
commands
spec/receipt-v1
security-model
architecture
```

```{toctree}
:caption: Project
:maxdepth: 1

design/agents-tools-monitors
research
contributing
release
```

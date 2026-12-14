# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately. Do not open a public issue with a
working exploit.

- Use [Report a vulnerability](https://github.com/wtbates99/tabletalk/security/advisories/new)
  on GitHub, or email [wbates@palanbates.com](mailto:wbates@palanbates.com) with
  "TableTalk security" in the subject.
- Describe the class of issue, the affected version or commit, and how to
  reproduce it. A failing test against `tabletalk/tests/test_sql_guard.py` or
  `tabletalk/tests/test_agentic_scenarios.py` is the most useful form.

You will get an acknowledgement within 7 days. Fixes for confirmed issues are
released as soon as they are ready, with credit unless you ask otherwise.

## Scope

In scope: anything that lets an agent, tool, monitor, or MCP client read data
outside its dbt scope, read a sensitive column without approval, write to the
warehouse, run more than one statement, or leak credentials into traces,
receipts, alerts, or recordings.

The [security model](docs/security-model.md) lists known limitations. A report
that only restates one of them is not a new vulnerability, but a concrete
exploit of one is welcome.

## Supported versions

Security fixes go into the latest release.

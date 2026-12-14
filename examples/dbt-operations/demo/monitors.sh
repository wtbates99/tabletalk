#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR/../../../scripts
# Backtest and run the example plant's monitor. Runs offline on DuckDB with no
# model: every window shown here is decided deterministically, and none of them
# needs an investigation. Works on a scratch copy, never on the checked-in example.
# Expects `dbt` (dbt-duckdb) and `tabletalk` on PATH.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
example="$(dirname "$here")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

step() { printf '\n\033[1m▸ %s\033[0m\n' "$*"; }
quiet() { "$@" >"$work/log" 2>&1 || { cat "$work/log"; exit 1; }; }

source "$here/../../../scripts/demo_copy.sh"
copy_example "$example" "$work"
cd "$work/project"

step "Build the example plant on DuckDB"
quiet dbt build --profiles-dir .
echo "ok"

step "What would this monitor have sent on 2026-03-10?"
tabletalk monitor backtest line_output_hourly \
  --from 2026-03-10T11:00:00Z --to 2026-03-11T05:00:00Z

step "A healthy hour: nothing to send, no model call"
tabletalk monitor run line_output_hourly --window-end 2026-03-10T16:00:00Z

step "A line stops reporting: a data problem, never a 'drop'"
tabletalk monitor run line_output_hourly --window-end 2026-03-11T01:00:00Z

step "The same window again: idempotent, nothing new is published"
tabletalk monitor run line_output_hourly --window-end 2026-03-11T01:00:00Z

printf '\nAlerts written to the shadow sink:\n'
find .tabletalk/alerts -name '*.json' | sort

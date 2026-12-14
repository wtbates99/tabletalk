.PHONY: help check test lint docs screenshots demo replay monitors record

help:
	@echo "make check        lint, format check, strict types, and tests"
	@echo "make docs         build the documentation site into docs/_build/html"
	@echo "make screenshots  regenerate docs/images from real CLI runs"
	@echo "make demo         a dbt PR changes an agent's scope; plan --check blocks it"
	@echo "make replay       replay recorded evals and an answer receipt, no model"
	@echo "make monitors     backtest and run the example plant's monitor"
	@echo "make record       re-record the eval inference (needs a live model)"

check: lint test

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy --strict tabletalk scripts

test:
	uv run pytest -q

docs:
	uv run --all-groups sphinx-build -W --keep-going -b html docs docs/_build/html

screenshots:
	uv run --all-groups python scripts/screenshots.py

# Offline demos on DuckDB. See examples/*/demo/.
demo:
	uv run --all-groups bash examples/dbt-analytics/demo/drift.sh

replay:
	uv run --all-groups bash examples/dbt-analytics/demo/replay.sh

monitors:
	uv run --all-groups bash examples/dbt-operations/demo/monitors.sh

record:
	uv run --all-groups bash examples/dbt-analytics/demo/record.sh

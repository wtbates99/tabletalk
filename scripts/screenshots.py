"""Regenerate the terminal screenshots in docs/images/ from real CLI runs.

Every image is the actual output of a `tabletalk` command on a scratch copy of an
example project, rendered to SVG with Rich. Nothing is typed in by hand. Runs
offline: answers come from committed recordings, and the one investigation
comes from the test suite's scripted model (the image title says so).

    uv run --all-groups python scripts/screenshots.py
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from rich.console import Console
from rich.text import Text

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ROOT / "docs" / "images"
WIDTH = 100
ENV = {**os.environ, "FORCE_COLOR": "1", "COLUMNS": str(WIDTH), "TERM": "xterm-256color"}


def copy_example(name: str, destination: Path) -> Path:
    """Copy an example as git sees it: tracked and new files, no ignored output."""
    source = ROOT / "examples" / name
    files = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "."],
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    target = destination / name
    for file in filter(None, files):
        if (source / file).exists():
            (target / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / file, target / file)
    return target


def run(command: Sequence[str], cwd: Path, *, check: bool = True) -> str:
    result = subprocess.run(command, cwd=cwd, env=ENV, capture_output=True, text=True, check=False)
    output = result.stdout + result.stderr
    if check and result.returncode != 0:
        sys.exit(f"{' '.join(command)} failed ({result.returncode}):\n{output}")
    return output


def shoot(name: str, title: str, scenes: list[tuple[str, str]]) -> None:
    console = Console(record=True, width=WIDTH, file=io.StringIO(), force_terminal=True)
    for index, (command, output) in enumerate(scenes):
        if index:
            console.print()
        console.print(Text("$ ", style="bold green") + Text(command, style="bold"))
        console.print(Text.from_ansi(output.rstrip("\n")))
    IMAGES.mkdir(parents=True, exist_ok=True)
    (IMAGES / f"{name}.svg").write_text(console.export_svg(title=title))
    print(f"wrote docs/images/{name}.svg")


def analytics(work: Path) -> None:
    project = copy_example("dbt-analytics", work / "answers")
    # Load the warehouse but keep the committed dbt artifacts the recordings match.
    run(["dbt", "deps", "--profiles-dir", "."], project)
    for step in ("seed", "build"):
        run(["dbt", step, "--profiles-dir", ".", "--target-path", ".build-target"], project)
    question = "What was recognized revenue in July 2026?"
    shoot(
        "answer-receipt",
        "tabletalk ask: an answer with its receipt",
        [
            (
                f'tabletalk ask revenue "{question}"',
                run(["tabletalk", "ask", "revenue", question, "--cache-policy", "replay"], project),
            )
        ],
    )

    project = copy_example("dbt-analytics", work / "drift")
    run(["dbt", "deps", "--profiles-dir", "."], project)
    run(["dbt", "seed", "--profiles-dir", "."], project)
    run(["dbt", "build", "--profiles-dir", "."], project)
    run(["dbt", "docs", "generate", "--profiles-dir", "."], project)
    run(["tabletalk", "lock"], project)
    patch = (project / "demo" / "pr.patch").read_text()
    subprocess.run(["patch", "-p1", "--quiet"], cwd=project, input=patch, text=True, check=True)
    run(["dbt", "build", "--profiles-dir", "."], project)
    run(["dbt", "docs", "generate", "--profiles-dir", "."], project)
    shoot(
        "plan-check",
        "tabletalk plan --check: a dbt PR changes what an agent can see",
        [("tabletalk plan --check", run(["tabletalk", "plan", "--check"], project, check=False))],
    )


def operations(work: Path) -> None:
    project = copy_example("dbt-operations", work / "monitors")
    run(["dbt", "build", "--profiles-dir", "."], project)
    shoot(
        "monitor-backtest",
        "tabletalk monitor backtest: what a monitor would have sent",
        [
            (
                "tabletalk monitor backtest line_output_hourly "
                "--from 2026-03-10T11:00:00Z --to 2026-03-11T05:00:00Z",
                run(
                    [
                        "tabletalk",
                        "monitor",
                        "backtest",
                        "line_output_hourly",
                        "--from",
                        "2026-03-10T11:00:00Z",
                        "--to",
                        "2026-03-11T05:00:00Z",
                    ],
                    project,
                ),
            )
        ],
    )

    # Record the scripted investigation the scenario tests use, then let the real
    # CLI replay it. No live model is involved, and the image title says so.
    sys.path.insert(0, str(ROOT))
    from tabletalk.agentic import monitor as monitors
    from tabletalk.agentic.chat import model_identity
    from tabletalk.agentic.loop import CallStore, RecordedLLM
    from tabletalk.inference import CachePolicy
    from tabletalk.project import Project
    from tabletalk.tests.test_agentic_scenarios import DROP, NAME, investigation_model

    previous = Path.cwd()
    os.chdir(project)
    try:
        loaded = Project.load(project)
        store = CallStore(loaded._inference_directory(loaded._inference_config()))
        recorder = RecordedLLM(
            investigation_model,
            store=store,
            policy=CachePolicy.WRITE_ONLY,
            model_identity=model_identity(loaded),
        )
        monitors.run(loaded, NAME, DROP, llm=recorder)
    finally:
        os.chdir(previous)
    shutil.rmtree(project / ".tabletalk")
    window = DROP.strftime("%Y-%m-%dT%H:%M:%SZ")
    shoot(
        "monitor-run",
        "tabletalk monitor run (investigation replayed from the test suite's scripted model)",
        [
            (
                f"tabletalk monitor run line_output_hourly --window-end {window}",
                run(
                    [
                        "tabletalk",
                        "monitor",
                        "run",
                        NAME,
                        "--window-end",
                        window,
                        "--cache-policy",
                        "replay",
                    ],
                    project,
                ),
            )
        ],
    )


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        analytics(work)
        operations(work)


if __name__ == "__main__":
    main()

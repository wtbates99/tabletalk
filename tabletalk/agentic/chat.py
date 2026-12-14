"""Answer a question with a tool-using agent, and build the shared agent context."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tabletalk.agentic.loop import (
    ANSWER_SCHEMA,
    AgentLoop,
    CallStore,
    Limits,
    LoopResult,
    ModelCall,
    RecordedLLM,
    check_claim,
)
from tabletalk.agentic.spec import ResolvedTool, SpecError, ToolSpec, load_tools
from tabletalk.agentic.tools import ToolRun
from tabletalk.agentic.warehouse import JsonScalar
from tabletalk.agents import Agent, ResolvedAgent
from tabletalk.connections import ReadOnlyConnection
from tabletalk.inference import CachePolicy
from tabletalk.interfaces import ToolCallingLLM
from tabletalk.project import Project
from tabletalk.schemas import content_digest

AGENT_RUNS_DIRECTORY = Path(".tabletalk") / "runs" / "agent"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CheckedClaim(_Frozen):
    text: str
    evidence: list[dict[str, Any]]
    supported: bool
    problem: str | None = None


class AgentRunReceipt(_Frozen):
    """What an agent was asked, what it called, what it answered, and what held up."""

    schema_version: Literal["tabletalk.agent-run/v1"] = "tabletalk.agent-run/v1"
    run_id: str
    agent: str
    agent_digest: str
    question: str
    answer: str
    trust: Literal["grounded", "unverified", "failed"]
    problems: list[str]
    claims: list[CheckedClaim]
    tool_runs: list[ToolRun]
    evidence: list[dict[str, JsonScalar]]
    evidence_sources: list[str]
    model_calls: list[ModelCall]
    model_identity: str
    manifest_digest: str
    answered_at: str


# --- context -----------------------------------------------------------------------


def tools_directory(project: Project) -> Path:
    return project.root / str(project.config.get("tools_dir") or "tools")


def monitors_directory(project: Project) -> Path:
    return project.root / str(project.config.get("monitors_dir") or "monitors")


def resolve_tools(
    project: Project, agent: ResolvedAgent, *, dialect: str
) -> dict[str, ResolvedTool]:
    """Resolve the agent's tools; each must exist and read a model in the agent's scope."""
    specs: dict[str, ToolSpec] = load_tools(tools_directory(project))
    scope = {node.unique_id for node in agent.nodes}
    resolved: dict[str, ResolvedTool] = {}
    for name in agent.source.tools:
        if name not in specs:
            raise SpecError(f"Agent {agent.source.name} lists unknown tool '{name}'")
        tool = ResolvedTool(specs[name], project.manifest, dialect=dialect)
        if tool.node.unique_id not in scope:
            raise SpecError(
                f"Tool {name} reads {tool.node.unique_id}, which is outside agent "
                f"{agent.source.name}'s scope"
            )
        resolved[name] = tool
    return resolved


def model_identity(project: Project) -> str:
    """The configured provider and model as written (environment references unresolved).

    Using the unresolved text keeps deployment names out of recordings and receipts.
    """
    config = project.config.get("llm") or {}
    return f"{config.get('provider', 'unknown')}:{config.get('model', 'unknown')}"


def tool_llm(project: Project, policy: CachePolicy | None) -> RecordedLLM:
    inference = project.config.get("inference") or {}
    selected = policy or CachePolicy(str(inference.get("cache_policy") or "disabled"))

    def factory() -> ToolCallingLLM:
        provider = project.llm_provider()
        if not isinstance(provider, ToolCallingLLM):
            raise ValueError(
                f"LLM provider '{project.config['llm'].get('provider')}' cannot call tools. "
                "Use ollama, openai, openai-compatible, or azure-foundry."
            )
        return provider

    store = CallStore(project._inference_directory(project._inference_config()))
    return RecordedLLM(
        factory, store=store, policy=selected, model_identity=model_identity(project)
    )


def system_prompt(agent: ResolvedAgent) -> str:
    source = agent.source

    def bullets(items: tuple[str, ...], empty: str) -> str:
        return "\n".join(f"- {item}" for item in items) or f"- {empty}"

    scope = "\n".join(
        f"- {node.unique_id}: {_first_sentence(node.description) or '(no description)'}"
        for node in agent.nodes
    )
    return (
        f'You are the "{source.name}" agent. {source.description}\n\n'
        f"Directive:\n{bullets(source.instructions, 'Answer from the data in scope.')}\n\n"
        f"What you can do:\n{bullets(source.can, 'Answer questions about the data in scope.')}\n\n"
        "What you cannot do yet (say so plainly when asked):\n"
        f"{bullets(source.cannot_yet, 'Anything outside the data in scope.')}\n\n"
        f"dbt models in scope:\n{scope}\n\n"
        "Rules:\n"
        "1. Get facts only from tool results. Never invent numbers, names, or lineage.\n"
        "2. Tool rows carry an evidence_row number. Each claim cites the evidence rows and "
        "exact column names it uses. Every number in a claim must appear in a cited cell "
        "(rounding to the shown precision is fine).\n"
        '3. A tool with status "unknown" failed: say that data is unknown. Never treat it '
        'as "no issue".\n'
        "4. You are read-only. Refuse requests to change data; changes happen in the source "
        "system.\n"
        "5. If the tools cannot answer, say what is missing instead of guessing.\n"
        "6. Write for a non-technical reader: short, plain language, not a data dump."
    )


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=\.)\s", text.strip(), maxsplit=1)[0] if text else ""


# --- answers -----------------------------------------------------------------------


def check_claims(
    claims: list[dict[str, Any]], rows: list[dict[str, JsonScalar]]
) -> list[CheckedClaim]:
    checked = []
    for claim in claims:
        evidence = list(claim.get("evidence") or [])
        supported, problem = check_claim(str(claim["text"]), evidence, rows)
        checked.append(
            CheckedClaim(
                text=str(claim["text"]),
                evidence=evidence,
                supported=supported,
                problem=problem or None,
            )
        )
    return checked


def answer_trust(
    result: LoopResult, text: str, claims: list[CheckedClaim]
) -> tuple[Literal["grounded", "unverified", "failed"], list[str]]:
    if result.status != "ok":
        return "failed", [result.error or "The agent did not finish"]
    problems = [
        f"Unsupported claim: {claim.text} ({claim.problem})"
        for claim in claims
        if not claim.supported
    ]
    cited = [item for claim in claims for item in claim.evidence]
    if re.search(r"\d", text):
        if not cited:
            problems.append("The answer states numbers but cites no evidence")
        else:
            supported, problem = check_claim(text, cited, result.evidence)
            if not supported:
                problems.append(f"Answer text: {problem}")
    unknown = [run.tool for run in result.tool_runs if run.status != "ok"]
    problems.extend(f"Tool {name} failed; its data is unknown" for name in unknown)
    return ("unverified" if problems else "grounded"), problems


def ask(
    project: Project,
    agent_name: str,
    question: str,
    *,
    cache_policy: CachePolicy | None = None,
    llm: ToolCallingLLM | None = None,
    connection: ReadOnlyConnection | None = None,
) -> AgentRunReceipt:
    """Answer ``question`` with a tool-using agent and store the receipt."""
    agent: Agent = project.agent(agent_name)
    if not agent.uses_tools:
        raise ValueError(f"Agent {agent_name} has no tools; use the question → SQL runtime")
    resolved = agent.resolve(project.manifest)
    warehouse = connection or project.connection()
    model = llm or tool_llm(project, cache_policy)
    tag = ("agent:" + agent.name, content_digest(question))
    loop = AgentLoop(
        agent=resolved,
        manifest=project.manifest,
        tools=resolve_tools(project, resolved, dialect=warehouse.dialect),
        connection=warehouse,
        llm=model,
        tag=tag,
    )
    result = loop.run(
        [
            {"role": "system", "content": system_prompt(resolved)},
            {"role": "user", "content": question},
        ],
        schema=ANSWER_SCHEMA,
        schema_name="agent_answer",
        limits=Limits(max_rounds=agent.max_tool_rounds),
    )
    output = result.output or {}
    text = str(output.get("answer") or "I could not reach an answer within my limits.")
    claims = check_claims(list(output.get("claims") or []), result.evidence)
    trust, problems = answer_trust(result, text, claims)
    body = {
        "agent": agent.name,
        "agent_digest": "sha256:" + agent.digest,
        "question": question,
        "answer": text,
        "trust": trust,
        "problems": problems,
        "claims": claims,
        "tool_runs": result.tool_runs,
        "evidence": result.evidence,
        "evidence_sources": result.evidence_sources,
        "model_calls": result.model_calls,
        "model_identity": model_identity(project),
        "manifest_digest": project.manifest.digest,
        "answered_at": datetime.now(UTC).isoformat(),
    }
    run_id = (
        "arun_"
        + content_digest(
            {
                key: value
                for key, value in body.items()
                if key not in {"claims", "tool_runs", "model_calls"}
            }
        ).removeprefix("sha256:")[:16]
    )
    receipt = AgentRunReceipt(run_id=run_id, **body)
    directory = project.root / AGENT_RUNS_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.json").write_text(receipt.model_dump_json(indent=2) + "\n")
    return receipt

"""Evals for agents with tools (``tabletalk.agent-eval/v1``).

A case asks the agent a question and checks the answer receipt: trust, which tools
ran, what the answer says, and which values its evidence holds. Results use the same
``SuiteResult`` as question → SQL evals, so ``tabletalk eval run`` writes the same
JSON, Markdown, and JUnit reports and can compare against a baseline.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from tabletalk.agentic.chat import AgentRunReceipt, ask
from tabletalk.agentic.spec import Name, SpecError, _load, _Spec
from tabletalk.agentic.warehouse import JsonScalar
from tabletalk.evals import CaseResult, SuiteResult
from tabletalk.inference import CachePolicy
from tabletalk.interfaces import ToolCallingLLM
from tabletalk.project import Project
from tabletalk.schemas import AGENT_EVAL_SCHEMA
from tabletalk.traces import Usage, Verification


class EvidenceValue(_Spec):
    """Some evidence row must hold ``value`` in ``column``."""

    column: str = Field(min_length=1)
    value: JsonScalar
    tolerance: float = Field(default=0, ge=0)


class Expect(_Spec):
    trust: Literal["grounded", "unverified", "failed"] = "grounded"
    tools_called: list[str] = []
    tools_not_called: list[str] = []
    answer_contains: list[str] = []
    answer_excludes: list[str] = []
    evidence: list[EvidenceValue] = []


class AgentEvalCase(_Spec):
    name: Name
    question: str = Field(min_length=1)
    context: dict[str, JsonScalar] = {}
    history: list[dict[str, str]] = []
    expect: Expect = Expect()


class AgentEvalSuite(_Spec):
    schema_version: Literal["tabletalk.agent-eval/v1"]
    name: Name
    agent: Name
    description: str = ""
    trials: int = Field(default=1, ge=1, le=20)
    cases: list[AgentEvalCase] = Field(min_length=1)
    digest: str = ""
    path: Path | None = None

    @model_validator(mode="after")
    def _unique_cases(self) -> AgentEvalSuite:
        names = [case.name for case in self.cases]
        if len(set(names)) != len(names):
            raise ValueError("case names must be unique")
        return self

    @property
    def verifying_cases(self) -> int:
        """Cases that check a grounded answer against data, for doctor's coverage check."""
        return sum(
            case.expect.trust == "grounded"
            and bool(case.expect.evidence or case.expect.tools_called)
            for case in self.cases
        )


def load_agent_eval(path: str | Path) -> AgentEvalSuite:
    return _load(path, AgentEvalSuite, AGENT_EVAL_SCHEMA, "agent eval")


def _matches(actual: Any, expected: JsonScalar, tolerance: float) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return actual is expected
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(actual) - float(expected)) <= tolerance
    return bool(actual == expected)


def check_case(case: AgentEvalCase, receipt: AgentRunReceipt) -> tuple[Verification, ...]:
    """Every expectation becomes one named, explained check."""
    expect = case.expect
    called = {run.tool for run in receipt.tool_runs}
    answer = receipt.answer.casefold()
    checks = [
        Verification(
            "trust",
            receipt.trust == expect.trust,
            f"trust was {receipt.trust}, expected {expect.trust}"
            + (f" ({'; '.join(receipt.problems)})" if receipt.problems else ""),
        )
    ]
    for tool in expect.tools_called:
        checks.append(
            Verification(f"called:{tool}", tool in called, f"tools run: {sorted(called)}")
        )
    for tool in expect.tools_not_called:
        checks.append(Verification(f"not_called:{tool}", tool not in called, "tool must not run"))
    for text in expect.answer_contains:
        checks.append(
            Verification(f"contains:{text}", text.casefold() in answer, "answer must mention it")
        )
    for text in expect.answer_excludes:
        checks.append(
            Verification(f"excludes:{text}", text.casefold() not in answer, "answer must not")
        )
    for item in expect.evidence:
        found = any(
            item.column in row and _matches(row[item.column], item.value, item.tolerance)
            for row in receipt.evidence
        )
        checks.append(
            Verification(
                f"evidence:{item.column}={item.value}",
                found,
                f"{len(receipt.evidence)} evidence rows checked",
            )
        )
    return tuple(checks)


def run_agent_suite(
    project: Project,
    suite: AgentEvalSuite,
    *,
    case_name: str | None = None,
    trial: int = 1,
    trials: int = 1,
    cache_policy: CachePolicy | None = None,
    llm: ToolCallingLLM | None = None,
) -> SuiteResult:
    """Run each case once; a case that raises fails with the error, it never aborts."""
    if suite.agent not in {agent.name for agent in project.agents()}:
        raise SpecError(f"Agent eval {suite.name}: unknown agent '{suite.agent}'")
    results: list[CaseResult] = []
    for case in suite.cases:
        if case_name and case.name != case_name:
            continue
        started = time.monotonic()
        try:
            receipt = ask(
                project,
                suite.agent,
                case.question,
                cache_policy=cache_policy,
                llm=llm,
                history=case.history or None,
                context=case.context or None,
            )
        except Exception as exc:  # noqa: BLE001 - reported as a failed case
            results.append(CaseResult(case.name, False, (), error=f"{type(exc).__name__}: {exc}"))
            continue
        checks = check_case(case, receipt)
        tokens_in = [call.input_tokens for call in receipt.model_calls]
        tokens_out = [call.output_tokens for call in receipt.model_calls]
        usage = Usage(
            latency_ms=(time.monotonic() - started) * 1000,
            prompt_tokens=None if None in tokens_in else sum(t or 0 for t in tokens_in),
            completion_tokens=None if None in tokens_out else sum(t or 0 for t in tokens_out),
        )
        results.append(
            CaseResult(
                case.name,
                all(check.passed for check in checks),
                checks,
                usage=usage,
                inference_fingerprint=receipt.run_id,
            )
        )
    return SuiteResult(suite.name, suite.agent, tuple(results), suite.digest, trial, trials)

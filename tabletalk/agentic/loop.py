"""The agent loop: one Responses-API tool loop for chat answers and investigations.

The model decides which tools to call, turn by turn, within explicit limits. Every
tool result is appended to one numbered evidence table, and the final structured
output must cite evidence cells for its numbers (checked with the same claim check
the question → SQL runtime uses). Every model turn is recorded by request digest, so
``CachePolicy.REPLAY`` reproduces a run with no network and no credentials.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tabletalk.agentic import tools as toolkit
from tabletalk.agentic.spec import ResolvedTool
from tabletalk.agentic.tools import ToolRun
from tabletalk.agentic.warehouse import JsonScalar
from tabletalk.agents import ResolvedAgent
from tabletalk.connections import ReadOnlyConnection
from tabletalk.inference import CachePolicy, ReplayMissError
from tabletalk.interfaces import ModelTurn, ToolCall, ToolCallingLLM, validate_structured_value
from tabletalk.manifest import Manifest
from tabletalk.runtime import Runtime
from tabletalk.schemas import content_digest
from tabletalk.traces import Claim, Evidence

EVIDENCE_ITEM: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["row", "column"],
    "properties": {"row": {"type": "integer"}, "column": {"type": "string"}},
}

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "claims"],
    "properties": {
        "answer": {"type": "string"},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "evidence"],
                "properties": {
                    "text": {"type": "string"},
                    "evidence": {"type": "array", "items": EVIDENCE_ITEM},
                },
            },
        },
    },
}


# --- recording and replay ----------------------------------------------------------


class CallStore:
    """Model turns stored by request digest under ``<inference store>/calls``."""

    def __init__(self, root: Path) -> None:
        self.directory = root / "calls"

    def _path(self, digest: str) -> Path:
        return self.directory / f"{digest.removeprefix('sha256:')}.json"

    def get(self, digest: str) -> ModelTurn | None:
        path = self._path(digest)
        if not path.is_file():
            return None
        payload = json.loads(path.read_text())
        return ModelTurn(
            text=str(payload["text"]),
            tool_calls=tuple(ToolCall(**item) for item in payload["tool_calls"]),
            output_items=tuple(payload["output_items"]),
            input_tokens=payload.get("input_tokens"),
            output_tokens=payload.get("output_tokens"),
        )

    def put(self, digest: str, turn: ModelTurn) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = {
            "request_digest": digest,
            "text": turn.text,
            "tool_calls": [
                {"call_id": call.call_id, "name": call.name, "arguments": call.arguments}
                for call in turn.tool_calls
            ],
            "output_items": list(turn.output_items),
            "input_tokens": turn.input_tokens,
            "output_tokens": turn.output_tokens,
        }
        self._path(digest).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


class RecordedLLM(ToolCallingLLM):
    """Serve turns from the store when the policy reads; call the model only on a miss.

    The live model is built lazily, so a replayed run needs no credentials.
    """

    def __init__(
        self,
        factory: Callable[[], ToolCallingLLM],
        *,
        store: CallStore | None,
        policy: CachePolicy,
        model_identity: str,
    ) -> None:
        self.factory = factory
        self.store = store
        self.policy = policy
        self.model_identity = model_identity
        self._live: ToolCallingLLM | None = None
        self.digests: list[str] = []

    def respond(
        self,
        input_items: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        json_schema: dict[str, Any],
        schema_name: str,
        tool_choice: str = "auto",
    ) -> ModelTurn:
        digest = content_digest(
            {
                "model": self.model_identity,
                "input": input_items,
                "tools": tools,
                "schema": json_schema,
                "schema_name": schema_name,
                "tool_choice": tool_choice,
            }
        )
        self.digests.append(digest)
        if self.store is not None and self.policy.reads:
            cached = self.store.get(digest)
            if cached is not None:
                return cached
        if self.policy is CachePolicy.REPLAY:
            raise ReplayMissError(
                f"Strict replay found no recorded model turn ({digest}). The prompt, tools, "
                "data, or model changed since the recording. Re-record with "
                "--cache-policy write-only."
            )
        if self._live is None:
            self._live = self.factory()
        turn = self._live.respond(
            input_items,
            tools=tools,
            json_schema=json_schema,
            schema_name=schema_name,
            tool_choice=tool_choice,
        )
        if self.store is not None and self.policy.writes:
            self.store.put(digest, turn)
        return turn


# --- the loop ----------------------------------------------------------------------


@dataclass(frozen=True)
class Limits:
    max_rounds: int = 6
    max_tool_calls: int = 12
    max_seconds: float = 120
    max_total_tokens: int | None = None


class ModelCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_digest: str
    input_tokens: int | None
    output_tokens: int | None
    tool_calls: list[str]


class LoopResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["ok", "failed"]
    output: dict[str, Any] | None = None
    error: str | None = None
    tool_runs: list[ToolRun]
    evidence: list[dict[str, JsonScalar]]
    evidence_sources: list[str]
    model_calls: list[ModelCall]

    @property
    def total_tokens(self) -> int:
        return sum(
            (call.input_tokens or 0) + (call.output_tokens or 0) for call in self.model_calls
        )


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class AgentLoop:
    """Run one agent conversation over its tools, within limits, with a full trace."""

    agent: ResolvedAgent
    manifest: Manifest
    tools: dict[str, ResolvedTool]
    connection: ReadOnlyConnection
    llm: ToolCallingLLM
    tag: tuple[str, str]
    max_scan_bytes: int | None = None
    evidence: list[dict[str, JsonScalar]] = field(default_factory=list)
    evidence_sources: list[str] = field(default_factory=list)
    tool_runs: list[ToolRun] = field(default_factory=list)

    @property
    def definitions(self) -> list[dict[str, Any]]:
        own = [toolkit.definition(self.tools[name]) for name in self.agent.source.tools]
        return own + toolkit.builtin_definitions(sql=self.agent.source.sql)

    def add_evidence(self, run: ToolRun, *, source: str) -> ToolRun:
        """Append a run's rows to the evidence table and record their row numbers."""
        start = len(self.evidence)
        self.evidence.extend(run.rows)
        self.evidence_sources.extend(source for _ in run.rows)
        run = run.model_copy(update={"evidence_rows": list(range(start, len(self.evidence)))})
        self.tool_runs.append(run)
        return run

    def _call_tool(self, call: ToolCall) -> dict[str, Any]:
        """Execute one model-requested call. Never raises: failures become 'unknown'."""
        try:
            arguments = toolkit.parse_arguments(call.arguments)
        except (ValueError, json.JSONDecodeError) as exc:
            return {"status": "unknown", "error": f"Arguments were not a JSON object: {exc}"}
        source = self.agent.source
        scope = self.agent.nodes
        try:
            if call.name == toolkit.SEARCH_MODELS:
                return {"status": "ok", **toolkit.search_models(scope, str(arguments["query"]))}
            if call.name == toolkit.DESCRIBE_MODEL:
                return {
                    "status": "ok",
                    **toolkit.describe_model(self.manifest, scope, str(arguments["model"])),
                }
            if call.name == toolkit.LINEAGE:
                return {
                    "status": "ok",
                    **toolkit.lineage(self.manifest, scope, str(arguments["model"])),
                }
        except (KeyError, toolkit.ToolArgumentError) as exc:
            return {"status": "unknown", "error": str(exc)}
        if call.name == toolkit.SQL and source.sql:
            run = toolkit.call_sql(
                str(arguments.get("sql", "")),
                manifest=self.manifest,
                scope=scope,
                connection=self.connection,
                max_rows=source.max_rows,
                timeout_seconds=source.timeout_seconds,
                max_scan_bytes=self.max_scan_bytes or source.max_scan_bytes,
                allow_sensitive=source.allow_sensitive,
                tag=self.tag,
            )
        elif call.name in self.tools and call.name in source.tools:
            run = toolkit.call(
                self.tools[call.name],
                arguments,
                connection=self.connection,
                origin="model",
                tag=self.tag,
                max_scan_bytes=self.max_scan_bytes or source.max_scan_bytes,
            )
        else:
            return {"status": "unknown", "error": f"Tool '{call.name}' is not available"}
        run = self.add_evidence(run, source=f"tool:{call.name}")
        return _tool_output(run)

    def run(
        self,
        messages: list[dict[str, Any]],
        *,
        schema: dict[str, Any],
        schema_name: str,
        limits: Limits,
    ) -> LoopResult:
        started = time.monotonic()
        items: list[dict[str, Any]] = list(messages)
        calls: list[ModelCall] = []
        tool_calls_used = 0
        error: str | None = None
        output: dict[str, Any] | None = None
        try:
            for round_number in range(limits.max_rounds + 1):
                if time.monotonic() - started > limits.max_seconds:
                    raise BudgetExceeded(f"time budget of {limits.max_seconds:g}s exceeded")
                final_round = (
                    round_number == limits.max_rounds or tool_calls_used >= limits.max_tool_calls
                )
                turn = self.llm.respond(
                    items,
                    tools=self.definitions,
                    json_schema=schema,
                    schema_name=schema_name,
                    tool_choice="none" if final_round else "auto",
                )
                calls.append(
                    ModelCall(
                        request_digest=getattr(self.llm, "digests", ["unrecorded"])[-1],
                        input_tokens=turn.input_tokens,
                        output_tokens=turn.output_tokens,
                        tool_calls=[call.name for call in turn.tool_calls],
                    )
                )
                used = sum((c.input_tokens or 0) + (c.output_tokens or 0) for c in calls)
                if limits.max_total_tokens is not None and used > limits.max_total_tokens:
                    raise BudgetExceeded(f"token budget of {limits.max_total_tokens} exceeded")
                if not turn.tool_calls:
                    value = json.loads(turn.text)
                    if not isinstance(value, dict):
                        raise ValueError("The final output must be a JSON object")
                    validate_structured_value(value, schema)
                    output = value
                    break
                if final_round:
                    raise BudgetExceeded("the model kept calling tools after its last round")
                items.extend(turn.output_items)
                for call in turn.tool_calls:
                    if tool_calls_used >= limits.max_tool_calls:
                        result: dict[str, Any] = {
                            "status": "refused",
                            "error": "Tool-call budget exhausted; answer with what you have",
                        }
                    else:
                        tool_calls_used += 1
                        result = self._call_tool(call)
                    items.append(
                        {
                            "type": "function_call_output",
                            "call_id": call.call_id,
                            "output": json.dumps(result, default=str),
                        }
                    )
        except ReplayMissError:
            raise
        except Exception as exc:  # noqa: BLE001 - the caller degrades gracefully
            error = f"{type(exc).__name__}: {exc}"
        return LoopResult(
            status="ok" if output is not None else "failed",
            output=output,
            error=error,
            tool_runs=list(self.tool_runs),
            evidence=list(self.evidence),
            evidence_sources=list(self.evidence_sources),
            model_calls=calls,
        )


def _tool_output(run: ToolRun) -> dict[str, Any]:
    if run.status != "ok":
        return {
            "status": "unknown",
            "error": run.error,
            "note": "This tool failed. Its data is unknown; do not treat it as 'no issue'.",
        }
    return {
        "status": "ok",
        "source_models": run.cites,
        "rows": [
            {"evidence_row": index, **row}
            for index, row in zip(run.evidence_rows, run.rows, strict=True)
        ],
    }


def evidence_table(loop: AgentLoop) -> list[dict[str, Any]]:
    """The evidence table as the model sees it: row number, source, and cells."""
    return [
        {"evidence_row": index, "source": source, **row}
        for index, (source, row) in enumerate(
            zip(loop.evidence_sources, loop.evidence, strict=True)
        )
    ]


_CLOCK_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?\b")


def check_claim(
    text: str, evidence: list[dict[str, Any]], rows: list[dict[str, JsonScalar]]
) -> tuple[bool, str]:
    """True when every number in ``text`` appears in the cited evidence cells.

    Clock times such as 14:00 name a window rather than measure anything, so they are
    removed before the number check, like the dates the shared check already ignores.
    """
    text = _CLOCK_TIME.sub(" ", text)
    claim = Claim(
        text=text,
        evidence=tuple(Evidence(int(item["row"]), str(item["column"])) for item in evidence),
    )
    checks = Runtime._validate_claims(text, (claim,), tuple(rows))
    failures = [check.message for check in checks if not check.passed]
    return (not failures, ". ".join(item for item in failures if item))

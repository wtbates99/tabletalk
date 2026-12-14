"""Check the azure-foundry provider against a real Azure AI Foundry deployment.

Needs AZURE_OPENAI_BASE_URL, AZURE_OPENAI_DEPLOYMENT, a credential that
DefaultAzureCredential can find (for example `az login`), and
`pip install 'tabletalk[azure]'`. Runs three checks: plain text, strict JSON-schema
output, and one tool-call round trip. Prints token usage for each. Nothing here
prints or saves the endpoint or deployment name.

    uv run --extra azure python scripts/azure_foundry_check.py [--save DIR]

--save writes each raw response, with the model name removed, as JSON for tests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from tabletalk.providers.azure_foundry_provider import AzureFoundryProvider

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["capital", "country"],
    "properties": {"capital": {"type": "string"}, "country": {"type": "string"}},
}
TOOL: dict[str, Any] = {
    "type": "function",
    "name": "line_output",
    "description": "Units produced by a production line in the last hour.",
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["line_id"],
        "properties": {"line_id": {"type": "string"}},
    },
    "strict": True,
}
ANSWER: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["line_id", "units"],
    "properties": {"line_id": {"type": "string"}, "units": {"type": "integer"}},
}


class _Saving:
    """Wrap the OpenAI client to keep each raw response."""

    def __init__(self, client: Any, deployment: str) -> None:
        self.client = client
        self.deployment = deployment
        self.saved: list[dict[str, Any]] = []
        self.responses = self

    def create(self, **request: Any) -> Any:
        response = self.client.responses.create(**request)
        payload = response.model_dump(mode="json", exclude_none=True)
        payload.pop("model", None)
        text = json.dumps(payload)
        if self.deployment and self.deployment in text:
            raise SystemExit("Refusing to save: the response contains the deployment name")
        self.saved.append(payload)
        return response


def _usage(provider: AzureFoundryProvider) -> str:
    usage = provider.last_usage
    return (
        f"input_tokens={usage.get('prompt_tokens')} output_tokens={usage.get('completion_tokens')}"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    missing = [
        n for n in ("AZURE_OPENAI_BASE_URL", "AZURE_OPENAI_DEPLOYMENT") if n not in os.environ
    ]
    if missing:
        print("Set " + " and ".join(missing), file=sys.stderr)
        return 2
    provider = AzureFoundryProvider(
        base_url=os.environ["AZURE_OPENAI_BASE_URL"],
        model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
        max_output_tokens=1000,
    )
    saving = _Saving(provider.client, os.environ["AZURE_OPENAI_DEPLOYMENT"])
    provider.client = saving
    failures = 0

    text = provider.generate_response("What is the capital of France? Answer in one word.")
    print(f"[1] text: {text!r}  {_usage(provider)}")

    value = provider.generate_structured(
        [{"role": "user", "content": "Name the capital of France."}], SCHEMA
    )
    print(f"[2] structured: {value}  {_usage(provider)}")

    question = [{"role": "user", "content": "How many units did line L1 make in the last hour?"}]
    first = provider.respond(question, tools=[TOOL], json_schema=ANSWER, schema_name="answer")
    print(
        f"[3a] tool calls: {[(c.name, c.arguments) for c in first.tool_calls]}  {_usage(provider)}"
    )
    if not first.tool_calls:
        print("FAIL: the model did not call the tool", file=sys.stderr)
        failures += 1
    else:
        call = first.tool_calls[0]
        follow_up = [
            *question,
            *first.output_items,
            {"type": "function_call_output", "call_id": call.call_id, "output": '{"units": 117}'},
        ]
        second = provider.respond(follow_up, tools=[TOOL], json_schema=ANSWER, schema_name="answer")
        answer = json.loads(second.text)
        print(f"[3b] final: {answer}  {_usage(provider)}")
        if answer.get("units") != 117:
            print("FAIL: the final answer did not use the tool result", file=sys.stderr)
            failures += 1

    if args.save:
        args.save.mkdir(parents=True, exist_ok=True)
        for index, payload in enumerate(saving.saved, start=1):
            (args.save / f"response_{index}.json").write_text(json.dumps(payload, indent=2) + "\n")
        print(f"saved {len(saving.saved)} responses to {args.save}")
    print("OK" if not failures else f"{failures} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

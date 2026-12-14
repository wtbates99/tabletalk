"""Azure AI Foundry through the OpenAI Responses API, authenticated with Entra ID.

This is separate from ``OpenAIProvider``, which uses Chat Completions with
``max_tokens`` and ``temperature``. Here the limit is ``max_output_tokens``,
``temperature`` is sent only when configured, text is read from
``response.output_text`` (``output[0]`` can be a reasoning item), and usage comes from
``usage.input_tokens`` and ``usage.output_tokens``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from openai import OpenAI

from tabletalk.interfaces import (
    LLMProvider,
    ModelTurn,
    ToolCall,
    ToolCallingLLM,
    validate_structured_value,
)

AZURE_AI_SCOPE = "https://ai.azure.com/.default"


def entra_token_provider() -> Callable[[], str]:
    """Return a bearer-token callable from azure-identity's DefaultAzureCredential."""
    try:
        from azure.identity import DefaultAzureCredential, get_bearer_token_provider
    except ImportError as exc:
        raise ImportError(
            "The azure-foundry provider needs azure-identity. "
            "Install it with: pip install 'tabletalk[azure]'"
        ) from exc
    provider: Callable[[], str] = get_bearer_token_provider(
        DefaultAzureCredential(), AZURE_AI_SCOPE
    )
    return provider


class AzureFoundryProvider(LLMProvider, ToolCallingLLM):
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        max_output_tokens: int = 2000,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        request_timeout_seconds: float = 60,
        client: Any = None,
    ) -> None:
        super().__init__()
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self.client = client or OpenAI(
            base_url=base_url,
            api_key=entra_token_provider(),
            timeout=request_timeout_seconds,
        )

    def _create(self, **request: Any) -> Any:
        request = {
            "model": self.model,
            "max_output_tokens": self.max_output_tokens,
            "store": False,
            **request,
        }
        if self.temperature is not None:
            request["temperature"] = self.temperature
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        response = self.client.responses.create(**request)
        usage = getattr(response, "usage", None)
        self.last_usage = (
            {
                "prompt_tokens": int(usage.input_tokens),
                "completion_tokens": int(usage.output_tokens),
            }
            if usage is not None
            else {}
        )
        if getattr(response, "status", None) == "incomplete":
            details = getattr(response, "incomplete_details", None)
            reason = getattr(details, "reason", None) or "unknown reason"
            raise ValueError(f"Configured model '{self.model}' stopped early: {reason}")
        return response

    @staticmethod
    def _format(json_schema: dict[str, Any], name: str) -> dict[str, Any]:
        return {
            "format": {"type": "json_schema", "name": name, "schema": json_schema, "strict": True}
        }

    def generate_response(self, prompt: str) -> str:
        text = str(self._create(input=prompt).output_text or "").strip()
        if not text:
            raise ValueError(f"Configured model '{self.model}' returned an empty response")
        return text

    def generate_structured(
        self,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
    ) -> dict[str, Any]:
        response = self._create(
            input=list(messages), text=self._format(json_schema, "tabletalk_response")
        )
        value = _json_object(str(response.output_text or ""), self.model)
        validate_structured_value(value, json_schema)
        return value

    def respond(
        self,
        input_items: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        json_schema: dict[str, Any],
        schema_name: str,
        tool_choice: str = "auto",
    ) -> ModelTurn:
        request: dict[str, Any] = {
            "input": input_items,
            "text": self._format(json_schema, schema_name),
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = tool_choice
        response = self._create(**request)
        output = list(getattr(response, "output", None) or ())
        return ModelTurn(
            text=str(response.output_text or ""),
            tool_calls=tuple(
                ToolCall(str(item.call_id), str(item.name), str(item.arguments))
                for item in output
                if getattr(item, "type", None) == "function_call"
            ),
            output_items=tuple(item.model_dump(mode="json", exclude_none=True) for item in output),
            input_tokens=self.last_usage.get("prompt_tokens"),
            output_tokens=self.last_usage.get("completion_tokens"),
        )


def _json_object(text: str, model: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Configured model '{model}' returned malformed JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("Model structured output must be an object")
    return value

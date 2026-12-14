"""
openai_provider.py — OpenAI and Ollama LLM provider.

Token usage is captured from the response and attached to the shared answer trace.
"""

import json
from collections.abc import Generator
from typing import Any

from openai import OpenAI

from tabletalk.interfaces import (
    LLMProvider,
    ModelTurn,
    ToolCall,
    ToolCallingLLM,
    validate_structured_value,
)


def _json_object(content: str, model: str) -> dict[str, Any]:
    candidate = content.strip()
    if candidate.startswith("```") and candidate.endswith("```"):
        first_line, _, body = candidate.partition("\n")
        if first_line.lower() in {"```", "```json"}:
            candidate = body.rsplit("```", 1)[0].strip()
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError as error:
        # Some OpenAI-compatible cloud endpoints occasionally wrap an otherwise
        # valid structured response in a short preamble or Markdown. Recover the
        # first complete JSON object without attempting to repair invalid JSON.
        decoder = json.JSONDecoder()
        value = None
        for start, character in enumerate(candidate):
            if character != "{":
                continue
            try:
                decoded, _ = decoder.raw_decode(candidate[start:])
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                value = decoded
                break
        if value is None:
            raise ValueError(f"Configured model '{model}' returned malformed JSON") from error
    if not isinstance(value, dict):
        raise ValueError("Model structured output must be an object")
    return value


def chat_messages(input_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate Responses-style input items into chat-completions messages.

    The agent loop speaks Responses items so one loop serves every provider:
    ``function_call`` items become an assistant message with ``tool_calls`` and
    ``function_call_output`` items become ``tool`` messages.
    """
    messages: list[dict[str, Any]] = []
    for item in input_items:
        kind = item.get("type")
        if kind == "function_call":
            call = {
                "id": item["call_id"],
                "type": "function",
                "function": {"name": item["name"], "arguments": item["arguments"]},
            }
            previous = messages[-1] if messages else None
            if previous and previous["role"] == "assistant" and "tool_calls" in previous:
                previous["tool_calls"].append(call)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif kind == "function_call_output":
            messages.append(
                {"role": "tool", "tool_call_id": item["call_id"], "content": item["output"]}
            )
        elif "role" in item:
            messages.append({"role": item["role"], "content": item.get("content", "")})
    return messages


def chat_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate flat Responses tool definitions into chat-completions tools."""
    return [
        {
            "type": "function",
            "function": {
                key: tool[key]
                for key in ("name", "description", "parameters", "strict")
                if key in tool
            },
        }
        for tool in tools
    ]


class OpenAIProvider(LLMProvider, ToolCallingLLM):
    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o",
        max_tokens: int = 1000,
        temperature: float = 0.0,
        base_url: str | None = None,
        request_timeout_seconds: float = 60,
        provider_name: str = "openai-compatible",
        reasoning_effort: str | None = None,
    ):
        super().__init__()
        self.provider_name = provider_name
        self.model = model
        self.base_url = base_url
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.request_timeout_seconds = request_timeout_seconds
        self.reasoning_effort = reasoning_effort
        client_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "timeout": request_timeout_seconds,
        }
        if base_url:
            client_kwargs["base_url"] = base_url
        self.client = OpenAI(**client_kwargs)

    def generate_response(self, prompt: str) -> str:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        response = self.client.chat.completions.create(
            **request,
        )
        if response.usage:
            self.last_usage = {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
            }
        content = response.choices[0].message.content
        result = content.strip() if content is not None else ""
        if not result:
            raise ValueError(f"Configured model '{self.model}' returned an empty response")
        return result

    def generate_response_stream(self, prompt: str) -> Generator[str, None, None]:
        yield from self.generate_chat_stream([{"role": "user", "content": prompt}])

    def generate_structured(
        self,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
    ) -> dict[str, Any]:
        schema_instruction = (
            "Return only a JSON object matching this exact JSON Schema. "
            "Do not use Markdown or code fences.\n"
            + json.dumps(json_schema, separators=(",", ":"), sort_keys=True)
        )
        schema_messages = [
            {"role": "system", "content": schema_instruction},
            *messages,
        ]
        request: dict[str, Any] = {
            "model": self.model,
            "messages": schema_messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "tabletalk_response",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        last_error: ValueError | None = None
        provider_errors: list[str] = []
        self.last_retry_count = 0
        self.last_provider_errors = ()
        for attempt in range(2):
            response = self.client.chat.completions.create(**request)
            if response.usage:
                self.last_usage = {
                    "prompt_tokens": response.usage.prompt_tokens,
                    "completion_tokens": response.usage.completion_tokens,
                }
            content = response.choices[0].message.content
            if not content:
                last_error = ValueError(
                    f"Configured model '{self.model}' returned an empty response"
                )
            else:
                try:
                    value = _json_object(content, self.model)
                    validate_structured_value(value, json_schema)
                    self.last_retry_count = attempt
                    self.last_provider_errors = tuple(provider_errors)
                    return value
                except ValueError as exc:
                    last_error = exc
                    provider_errors.append(str(exc))
            if attempt == 0:
                self.last_retry_count = 1
                request["messages"] = [
                    *schema_messages,
                    {
                        "role": "system",
                        "content": (
                            "Your previous response did not match the required schema. "
                            "Try once more and return only the complete JSON object."
                        ),
                    },
                ]
        self.last_provider_errors = tuple(provider_errors)
        raise ValueError(
            f"Configured model '{self.model}' failed structured output after one retry: "
            f"{last_error}"
        ) from last_error

    def respond(
        self,
        input_items: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        json_schema: dict[str, Any],
        schema_name: str,
        tool_choice: str = "auto",
    ) -> ModelTurn:
        """One chat-completions turn of the agent loop.

        While tools may be called, the schema goes in a system message rather than
        ``response_format``: several OpenAI-compatible servers stop calling tools
        when a response format is set. A final answer that is not a JSON object
        gets one retry with ``response_format`` and no tools.
        """
        instruction = (
            "When you have what you need, reply with only a JSON object matching this "
            "JSON Schema, with no Markdown:\n"
            + json.dumps(json_schema, separators=(",", ":"), sort_keys=True)
        )
        messages = [*chat_messages(input_items), {"role": "system", "content": instruction}]
        request: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        if tools and tool_choice != "none":
            request["tools"] = chat_tools(tools)
            request["tool_choice"] = tool_choice
        else:
            request["response_format"] = self._response_format(json_schema, schema_name)
        input_tokens = output_tokens = 0
        for attempt in range(2):
            response = self.client.chat.completions.create(**request)
            if response.usage:
                input_tokens += int(response.usage.prompt_tokens or 0)
                output_tokens += int(response.usage.completion_tokens or 0)
                self.last_usage = {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": output_tokens,
                }
            message = response.choices[0].message
            calls = tuple(
                ToolCall(str(call.id), str(call.function.name), str(call.function.arguments))
                for call in (message.tool_calls or ())
            )
            if calls:
                return ModelTurn(
                    text=message.content or "",
                    tool_calls=calls,
                    output_items=tuple(
                        {
                            "type": "function_call",
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                        for call in calls
                    ),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            try:
                value = _json_object(message.content or "", self.model)
            except ValueError:
                if attempt:
                    raise
                request.pop("tools", None)
                request.pop("tool_choice", None)
                request["response_format"] = self._response_format(json_schema, schema_name)
                continue
            return ModelTurn(
                text=json.dumps(value),
                tool_calls=(),
                output_items=(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        raise AssertionError("unreachable")

    @staticmethod
    def _response_format(json_schema: dict[str, Any], name: str) -> dict[str, Any]:
        return {
            "type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": json_schema},
        }

    def generate_chat_stream(self, messages: list[dict[str, str]]) -> Generator[str, None, None]:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": True,
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        try:
            stream = self.client.chat.completions.create(
                **request,
                stream_options={"include_usage": True},
            )
        except TypeError:
            stream = self.client.chat.completions.create(**request)

        emitted = False
        for chunk in stream:
            if chunk.usage:
                self.last_usage = {
                    "prompt_tokens": chunk.usage.prompt_tokens,
                    "completion_tokens": chunk.usage.completion_tokens,
                }
            if chunk.choices and chunk.choices[0].delta.content:
                emitted = True
                yield chunk.choices[0].delta.content
        if not emitted:
            raise ValueError(f"Configured model '{self.model}' returned an empty response")

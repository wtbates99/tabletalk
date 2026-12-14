"""Narrow connector and model contracts used by the shared runtime."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any


def validate_structured_value(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    expected = schema.get("type")
    allowed = (expected,) if isinstance(expected, str) else tuple(expected or ())
    matches = {
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if allowed and not any(kind in matches and matches[kind](value) for kind in allowed):
        raise ValueError(f"Structured output {path} must have type {' or '.join(allowed)}")
    if "const" in schema and value != schema["const"]:
        raise ValueError(f"Structured output {path} must equal {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Structured output {path} must be one of {schema['enum']!r}")
    if isinstance(value, dict) and "object" in allowed:
        properties = schema.get("properties") or {}
        missing = [name for name in schema.get("required") or () if name not in value]
        if missing:
            raise ValueError(f"Structured output {path} is missing: {', '.join(missing)}")
        if schema.get("additionalProperties") is False:
            extras = set(value) - set(properties)
            if extras:
                raise ValueError(
                    f"Structured output {path} has unexpected fields: {', '.join(sorted(extras))}"
                )
        for name, item in value.items():
            if name in properties:
                validate_structured_value(item, properties[name], f"{path}.{name}")
    if isinstance(value, list) and "array" in allowed and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            validate_structured_value(item, schema["items"], f"{path}[{index}]")


class DatabaseProvider(ABC):
    @abstractmethod
    def execute_query(
        self, sql_query: str, *, timeout_seconds: int | None = None, query_tag: str | None = None
    ) -> list[dict[str, Any]]:
        """Execute a query and return row mappings.

        Adapters that can enforce a server-side timeout or label the query in warehouse
        history do so; others ignore the keywords.
        """

    def estimate_scan_bytes(self, sql_query: str) -> int | None:
        """Return the warehouse's estimate of bytes scanned, or None if it has none."""
        return None

    @abstractmethod
    def get_client(self) -> Any:
        """Return the native connection for health checks."""


class LLMProvider(ABC):
    def __init__(self) -> None:
        self.last_usage: dict[str, int] = {}
        self.last_retry_count = 0
        self.last_provider_errors: tuple[str, ...] = ()

    @abstractmethod
    def generate_response(self, prompt: str) -> str:
        """Generate a complete response."""

    def generate_response_stream(self, prompt: str) -> Generator[str, None, None]:
        yield self.generate_response(prompt)

    def generate_chat_stream(self, messages: list[dict[str, str]]) -> Generator[str, None, None]:
        prompt = "\n".join(message["content"] for message in messages)
        yield from self.generate_response_stream(prompt)

    def generate_structured(
        self,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
    ) -> dict[str, Any]:
        value = json.loads("".join(self.generate_chat_stream(messages)))
        if not isinstance(value, dict):
            raise ValueError("Model structured output must be an object")
        validate_structured_value(value, json_schema)
        return value


@dataclass(frozen=True)
class ToolCall:
    """One function call the model asked for, with its arguments as JSON text."""

    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ModelTurn:
    """One model response in a tool-calling conversation.

    ``output_items`` are the response's output items as plain mappings. They are sent
    back as input on the next turn, so a stateless conversation keeps its history.
    """

    text: str
    tool_calls: tuple[ToolCall, ...]
    output_items: tuple[dict[str, Any], ...]
    input_tokens: int | None = None
    output_tokens: int | None = None


class ToolCallingLLM(ABC):
    """A model that can call declared tools and finish with schema-conforming JSON."""

    @abstractmethod
    def respond(
        self,
        input_items: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]],
        json_schema: dict[str, Any],
        schema_name: str,
        tool_choice: str = "auto",
    ) -> ModelTurn:
        """Return either tool calls or a final JSON text that matches ``json_schema``."""

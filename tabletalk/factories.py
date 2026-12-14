"""Provider construction and environment-variable resolution."""

from __future__ import annotations

import os
import re
from typing import Any

from tabletalk.interfaces import DatabaseProvider, LLMProvider

SUPPORTED_LLM_PROVIDERS = ("ollama", "openai", "openai-compatible", "azure-foundry")
SUPPORTED_DB_PROVIDERS = ("duckdb", "snowflake", "sqlite")

_DB_INSTALL_HINTS = {
    "duckdb": "uv add 'tabletalk[duckdb]'",
    "snowflake": "uv add 'tabletalk[snowflake]'",
    "sqlite": "SQLite is included with Python",
}


def resolve_env_vars(value: str) -> str:
    """Resolve every ${NAME} placeholder, failing clearly when a value is missing."""
    for name in re.findall(r"\${([^}]+)}", value):
        resolved = os.environ.get(name)
        if resolved is None:
            raise ValueError(f"Environment variable '{name}' is not set. Export it and retry.")
        value = value.replace(f"${{{name}}}", resolved)
    return value


def get_llm_provider(config: dict[str, Any]) -> LLMProvider:
    provider = str(config.get("provider") or "")
    if provider not in SUPPORTED_LLM_PROVIDERS:
        raise ValueError(
            f"Unsupported LLM provider '{provider}'. Supported: "
            + ", ".join(SUPPORTED_LLM_PROVIDERS)
        )
    if provider == "azure-foundry":
        missing = [name for name in ("base_url", "model") if not config.get(name)]
        if missing:
            raise ValueError(
                "azure-foundry requires: " + ", ".join(missing) + ". Use environment "
                "references such as ${AZURE_OPENAI_BASE_URL} and ${AZURE_OPENAI_DEPLOYMENT}."
            )
        from tabletalk.providers.azure_foundry_provider import AzureFoundryProvider

        temperature = config.get("temperature")
        return AzureFoundryProvider(
            base_url=resolve_env_vars(str(config["base_url"])),
            model=resolve_env_vars(str(config["model"])),
            max_output_tokens=int(config.get("max_output_tokens", 2000)),
            temperature=float(temperature) if temperature is not None else None,
            reasoning_effort=config.get("reasoning_effort"),
            request_timeout_seconds=float(config.get("request_timeout_seconds", 60)),
        )
    from tabletalk.providers.openai_provider import OpenAIProvider

    if provider == "openai-compatible":
        missing = [name for name in ("base_url", "api_key", "model") if not config.get(name)]
        if missing:
            raise ValueError("openai-compatible requires: " + ", ".join(missing))
    if provider == "openai" and not config.get("api_key"):
        raise ValueError("openai requires api_key, normally ${OPENAI_API_KEY}")

    ollama = provider == "ollama"
    api_key = "ollama" if ollama else resolve_env_vars(str(config["api_key"]))
    return OpenAIProvider(
        api_key=api_key,
        model=str(config.get("model") or ("gemma4:31b-cloud" if ollama else "gpt-4o")),
        max_tokens=int(config.get("max_tokens", 1000)),
        temperature=float(config.get("temperature", 0)),
        base_url=config.get("base_url") or ("http://localhost:11434/v1" if ollama else None),
        request_timeout_seconds=float(config.get("request_timeout_seconds", 60)),
        provider_name=provider,
        reasoning_effort=config.get("reasoning_effort"),
    )


def get_db_provider(config: dict[str, Any]) -> DatabaseProvider:
    resolved = {
        key: resolve_env_vars(value) if isinstance(value, str) else value
        for key, value in config.items()
    }
    provider = str(resolved.get("type") or "")
    if provider not in SUPPORTED_DB_PROVIDERS:
        raise ValueError(
            f"Unsupported database provider '{provider}'. Supported: "
            + ", ".join(SUPPORTED_DB_PROVIDERS)
        )
    try:
        return _build_db_provider(provider, resolved)
    except ImportError as exc:
        raise ImportError(
            f"The {provider} driver is unavailable. {_DB_INSTALL_HINTS[provider]}."
        ) from exc


def _build_db_provider(provider: str, config: dict[str, Any]) -> DatabaseProvider:
    if provider == "duckdb":
        from tabletalk.providers.duckdb_provider import DuckDBProvider

        return DuckDBProvider(
            database_path=str(config.get("database_path") or ":memory:"),
            read_only=bool(config.get("read_only", False)),
        )
    if provider == "sqlite":
        from tabletalk.providers.sqlite_provider import SQLiteProvider

        if not config.get("database_path"):
            raise ValueError("sqlite requires database_path")
        return SQLiteProvider(
            database_path=str(config["database_path"]),
            read_only=bool(config.get("read_only", True)),
        )
    from tabletalk.providers.snowflake_provider import SnowflakeProvider

    missing = [
        name for name in ("account", "user", "database", "warehouse") if not config.get(name)
    ]
    if not any(config.get(name) for name in ("password", "authenticator", "private_key_path")):
        missing.append("password, authenticator, or private_key_path")
    if missing:
        raise ValueError("snowflake requires: " + ", ".join(missing))

    def optional(name: str) -> str | None:
        return str(config[name]) if config.get(name) else None

    return SnowflakeProvider(
        account=str(config["account"]),
        user=str(config["user"]),
        password=optional("password"),
        database=str(config["database"]),
        warehouse=str(config["warehouse"]),
        schema=str(config.get("schema") or "PUBLIC"),
        role=optional("role"),
        authenticator=optional("authenticator"),
        private_key_path=optional("private_key_path"),
        private_key_passphrase=optional("private_key_passphrase"),
    )

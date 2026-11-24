"""Startup warm import of the default provider's client library.

The first turn builds its LLM on the API event loop; a cold client import
there stalled every request for 30s right after an install (the anthropic
SDK's bytecode compiling). The API now imports that library on a background
thread at startup, and these tests pin which library each provider warms.
"""

from __future__ import annotations

import pytest

from nymeria.vendor.react_agent import providers


@pytest.mark.parametrize(
    ("provider", "route", "expected"),
    [
        # CLIProxy Claude and direct Anthropic both build ChatAnthropic.
        ("anthropic", None, "langchain_anthropic"),
        # A gateway's Claude route goes through langchain-anthropic too.
        ("openrouter", "anthropic_messages", "langchain_anthropic"),
        ("google", None, "langchain_google_genai"),
        ("bedrock", None, "langchain_aws"),
        ("ollama", None, "langchain_ollama"),
        # OpenAI-shaped routes use langchain_openai, imported at module load.
        ("openai", None, None),
        ("openrouter", None, None),
        ("ollama", "openai_compat", None),
        # Nothing to warm for an unknown or missing provider.
        ("no-such-provider", None, None),
        (None, None, None),
    ],
)
def test_lazy_client_module_matches_create_llm_dispatch(provider, route, expected):
    assert providers.lazy_client_module(provider, route) == expected


def test_warm_provider_client_imports_the_module(monkeypatch):
    imported: list[str] = []
    monkeypatch.setattr(providers.importlib, "import_module", imported.append)

    assert providers.warm_provider_client("anthropic") == "langchain_anthropic"
    assert imported == ["langchain_anthropic"]


def test_warm_provider_client_skips_providers_with_nothing_lazy(monkeypatch):
    imported: list[str] = []
    monkeypatch.setattr(providers.importlib, "import_module", imported.append)

    assert providers.warm_provider_client("openai") is None
    assert imported == []

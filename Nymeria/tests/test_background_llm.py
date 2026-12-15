"""The background model's call route (`core/background_llm.py`).

One builder serves every one-shot background call (extraction, Outlook
attachments, RAG, titles, nym.llm's default), so its route rules, its
lowest-effort pin and its refusal to fall back to the main model are pinned
here once.
"""

from __future__ import annotations

import pytest

from nymeria.config.model_tiers import BackgroundModelNotConfigured
from nymeria.core.background_llm import (
    background_unset_error,
    build_background_llm_config,
)


class _Settings:
    llm_background_model = None
    llm_background_base_url = None
    llm_provider = "anthropic"
    llm_model = "claude-opus-4-8"
    llm_base_url = None
    openai_api_key = None
    openrouter_api_key = None
    anthropic_api_key = None
    anthropic_direct_api_key = None
    llm_provider_route = None
    openai_api_mode = "responses"

    def __init__(self, **overrides):
        for key, value in overrides.items():
            setattr(self, key, value)

    def get_api_key_for_provider(self):
        return None


def test_unset_background_raises_instead_of_using_the_main_model():
    with pytest.raises(BackgroundModelNotConfigured):
        build_background_llm_config(_Settings(), max_tokens=100)


def test_same_provider_inherits_main_base_url_and_proxy_key():
    # This is what keeps CLIProxy working: the proxy is reached via the generic
    # LLM_BASE_URL, not a provider-specific env var, so a bare background model
    # on the main provider must ride it with the proxy key.
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="claude-haiku-4-5-20251001",
            llm_base_url="http://cli-proxy-api:8317",
            anthropic_api_key="cpx-key",
            anthropic_direct_api_key="direct-key",
        ),
        max_tokens=1500,
    )
    assert (cfg.provider, cfg.model) == ("anthropic", "claude-haiku-4-5-20251001")
    assert cfg.base_url == "http://cli-proxy-api:8317"
    assert cfg.api_key == "cpx-key"
    assert cfg.max_tokens == 1500


def test_same_provider_openai_inherits_the_main_key():
    cfg = build_background_llm_config(
        _Settings(
            llm_provider="openai",
            llm_model="gpt-main",
            llm_background_model="gpt-mini",
            openai_api_key="k",
        ),
        max_tokens=None,
    )
    assert (cfg.provider, cfg.model, cfg.api_key) == ("openai", "gpt-mini", "k")
    assert cfg.max_tokens is None


def test_base_url_override_wins_for_a_local_server():
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:qwen2.5-7b",
            llm_background_base_url="http://localhost:1234/v1",
        ),
        max_tokens=100,
    )
    assert (cfg.provider, cfg.model) == ("openai", "qwen2.5-7b")
    assert cfg.base_url == "http://localhost:1234/v1"


def test_override_arm_resolves_the_route_for_the_background_provider():
    # An ollama background model with its own server, on a deployment whose
    # global route is openai_compat: the override URL takes ollama's
    # OpenAI-compatible path, and the route is ollama's, not inherited blindly.
    cfg = build_background_llm_config(
        _Settings(
            llm_provider="google",
            llm_provider_route="openai_compat",
            llm_background_model="ollama:qwen3:8b",
            llm_background_base_url="http://localhost:11434",
        ),
        max_tokens=100,
    )
    assert (cfg.provider, cfg.model) == ("ollama", "qwen3:8b")
    assert cfg.provider_route == "openai_compat"
    assert cfg.base_url == "http://localhost:11434/v1"


def test_cross_provider_derives_the_cliproxy_openai_path():
    # main=anthropic via CLIProxy, background=openai with no override: the
    # openai-compat /v1 path on the same proxy, NOT api.openai.com direct.
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:gpt-4o-mini",
            llm_base_url="http://cli-proxy-api:8317",
            openai_api_key="cpx-key",
        ),
        max_tokens=100,
    )
    assert (cfg.provider, cfg.model) == ("openai", "gpt-4o-mini")
    assert cfg.base_url == "http://cli-proxy-api:8317/v1"


def test_cross_provider_derives_the_cliproxy_anthropic_root_with_proxy_key():
    # main=openai via CLIProxy (/v1), background=anthropic: strip /v1 to reach
    # the anthropic OAuth path at the proxy root, with the key the main route
    # already sends that proxy (one gatekeeper list fronts every path).
    cfg = build_background_llm_config(
        _Settings(
            llm_provider="openai",
            llm_model="gpt-5.5",
            llm_base_url="http://cli-proxy-api:8317/v1",
            llm_background_model="anthropic:claude-haiku-4-5-20251001",
            openai_api_key="cpx-main",
            anthropic_api_key="sk-ant-not-the-proxys",
            anthropic_direct_api_key="direct-key",
        ),
        max_tokens=100,
    )
    assert cfg.base_url == "http://cli-proxy-api:8317"
    assert cfg.api_key == "cpx-main"


def test_cross_provider_on_the_proxy_never_sends_the_vendors_own_key():
    # The deployment this was found on: Claude behind the proxy, and an
    # OPENAI_API_KEY that is OpenAI's (embeddings, media tools). The proxy
    # rejects that key, so an `openai:` background model failed with 401.
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:gpt-4o-mini",
            llm_base_url="http://cli-proxy-api:8317",
            anthropic_api_key="cpx-main",
            openai_api_key="sk-real-openai",
        ),
        max_tokens=100,
    )
    assert cfg.base_url == "http://cli-proxy-api:8317/v1"
    assert cfg.api_key == "cpx-main"


def test_an_override_spelling_the_proxy_itself_gets_the_proxys_key():
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:gpt-4o-mini",
            llm_background_base_url="http://cli-proxy-api:8317/v1",
            llm_base_url="http://cli-proxy-api:8317",
            anthropic_api_key="cpx-main",
            openai_api_key="sk-real-openai",
        ),
        max_tokens=100,
    )
    assert cfg.base_url == "http://cli-proxy-api:8317/v1"
    assert cfg.api_key == "cpx-main"


def test_an_override_elsewhere_keeps_the_providers_own_key():
    # A different server is not the proxy: the proxy's key stays home.
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:qwen2.5-7b",
            llm_background_base_url="http://localhost:1234/v1",
            llm_base_url="http://cli-proxy-api:8317",
            anthropic_api_key="cpx-main",
            openai_api_key="local-server-key",
        ),
        max_tokens=100,
    )
    assert cfg.api_key == "local-server-key"


def test_cross_provider_without_a_main_key_falls_back_to_the_provider_slot():
    cfg = build_background_llm_config(
        _Settings(
            llm_background_model="openai:gpt-4o-mini",
            llm_base_url="http://cli-proxy-api:8317",
            anthropic_api_key=None,
            openai_api_key="cpx-codex-slot",
        ),
        max_tokens=100,
    )
    assert cfg.api_key == "cpx-codex-slot"


def test_effort_is_pinned_to_the_lowest_level_the_model_accepts():
    # A disable-able model gets "off"; a model that cannot disable thinking
    # (Claude 5.5+) gets the bottom of its ladder instead of an invalid "off".
    haiku = build_background_llm_config(
        _Settings(llm_background_model="claude-haiku-4-5-20251001"), max_tokens=10
    )
    assert haiku.reasoning_effort == "off"
    assert haiku.extended_thinking is False
    always_on = build_background_llm_config(
        _Settings(llm_background_model="claude-opus-5-5"), max_tokens=10
    )
    assert always_on.reasoning_effort == "low"


def test_always_on_thinking_gets_headroom_over_a_small_answer_budget():
    from nymeria.core.background_llm import THINKING_HEADROOM_TOKENS

    # Claude 5.5 cannot switch thinking off; thinking bills against max_tokens.
    capped = build_background_llm_config(
        _Settings(llm_background_model="claude-haiku-5-5"), max_tokens=40
    )
    assert capped.reasoning_effort not in (None, "off")
    assert capped.max_tokens == 40 + THINKING_HEADROOM_TOKENS
    # A model where thinking is off keeps the exact budget; None stays None.
    exact = build_background_llm_config(
        _Settings(llm_background_model="claude-haiku-4-5-20251001"), max_tokens=40
    )
    assert (exact.reasoning_effort, exact.max_tokens) == ("off", 40)
    uncapped = build_background_llm_config(
        _Settings(llm_background_model="claude-haiku-5-5"), max_tokens=None
    )
    assert uncapped.max_tokens is None


def test_no_sampling_overrides_ride_a_background_call():
    # Several current models 400 on non-default sampling parameters.
    cfg = build_background_llm_config(
        _Settings(llm_background_model="claude-haiku-4-5-20251001"), max_tokens=10
    )
    assert cfg.temperature is None
    assert cfg.stream_max_retries == 0


def test_unset_error_names_the_feature_the_way_forward_and_the_fix():
    text = background_unset_error("chrome_find", "Use chrome_read_page instead.")
    assert text.startswith("[Error]: chrome_find needs a background model, and none is set.")
    assert "Use chrome_read_page instead." in text
    assert "/background set <model>" in text

"""Unit tests for the shared LLM provider probe helpers (slice 10 F14)."""

from __future__ import annotations

import pytest

from nymeria.core.llm_provider_utils import (
    ANTHROPIC_API_VERSION,
    OPENROUTER_ATTRIBUTION_HEADERS,
    cliproxy_base_url_with_v1,
    extract_model_metadata,
    provider_probe_headers,
)
from nymeria.vendor.react_agent.cliproxy import CLIPROXY_CLAUDE_USER_AGENT


def test_cliproxy_base_url_appends_v1_when_missing():
    assert cliproxy_base_url_with_v1("http://localhost:8317") == "http://localhost:8317/v1"


def test_cliproxy_base_url_idempotent_when_v1_present():
    assert cliproxy_base_url_with_v1("http://localhost:8317/v1") == "http://localhost:8317/v1"


def test_cliproxy_base_url_strips_trailing_slash_then_appends():
    assert cliproxy_base_url_with_v1("http://localhost:8318/") == "http://localhost:8318/v1"


def test_cliproxy_base_url_passthrough_for_non_cliproxy():
    # A non-CLIProxy host is returned rstripped and otherwise unchanged.
    assert cliproxy_base_url_with_v1("http://localhost:1234/v1") == "http://localhost:1234/v1"
    assert cliproxy_base_url_with_v1("https://api.openai.com/v1/") == "https://api.openai.com/v1"


def test_provider_probe_headers_anthropic_default_no_cloak():
    headers = provider_probe_headers("anthropic", "key-123")
    assert headers == {"x-api-key": "key-123", "anthropic-version": ANTHROPIC_API_VERSION}
    assert "User-Agent" not in headers


def test_provider_probe_headers_anthropic_custom_base_adds_cloak():
    headers = provider_probe_headers("anthropic", "key-123", has_custom_base_url=True)
    assert headers["x-api-key"] == "key-123"
    assert headers["anthropic-version"] == ANTHROPIC_API_VERSION
    assert headers["User-Agent"] == CLIPROXY_CLAUDE_USER_AGENT


def test_provider_probe_headers_openai_bearer_only():
    headers = provider_probe_headers("openai", "sk-test")
    assert headers == {"Authorization": "Bearer sk-test"}


def test_provider_probe_headers_openrouter_adds_attribution():
    headers = provider_probe_headers("openrouter", "or-test")
    assert headers["Authorization"] == "Bearer or-test"
    assert headers["HTTP-Referer"] == OPENROUTER_ATTRIBUTION_HEADERS["HTTP-Referer"]
    assert headers["X-Title"] == OPENROUTER_ATTRIBUTION_HEADERS["X-Title"]
    # has_custom_base_url is irrelevant for openai-compatible providers.
    assert provider_probe_headers("openrouter", "or-test", has_custom_base_url=True) == headers


def test_provider_probe_headers_does_not_mutate_shared_attribution_constant():
    before = dict(OPENROUTER_ATTRIBUTION_HEADERS)
    headers = provider_probe_headers("openrouter", "or-test")
    headers["X-Title"] = "mutated"
    assert OPENROUTER_ATTRIBUTION_HEADERS == before


# --- extract_model_metadata: the two axes are spelled differently per dialect ---


def test_anthropic_listing_yields_both_window_and_output_cap():
    # Anthropic's Models API: max_input_tokens IS the context window and
    # max_tokens IS the output ceiling. There is no max_output_tokens field, so
    # reading only that name returned a null ceiling for every Anthropic model.
    metadata = extract_model_metadata(
        {
            "id": "claude-opus-4-8",
            "display_name": "Claude Opus 4.8",
            "max_input_tokens": 1000000,
            "max_tokens": 128000,
        }
    )

    assert metadata["context_length"] == 1000000
    assert metadata["max_completion_tokens"] == 128000


def test_max_tokens_meaning_the_window_is_not_read_as_an_output_cap():
    # Some third-party catalogs spell the CONTEXT window max_tokens. Accepting
    # the name unconditionally would hand the model an output ceiling the size
    # of its whole window.
    same_number = extract_model_metadata({"id": "x", "context_length": 200000, "max_tokens": 200000})
    assert same_number["context_length"] == 200000
    assert same_number["max_completion_tokens"] is None

    window_only = extract_model_metadata({"id": "x", "max_tokens": 200000})
    assert window_only["max_completion_tokens"] is None


def test_explicit_output_keys_win_over_the_guarded_max_tokens_fallback():
    metadata = extract_model_metadata(
        {
            "id": "x",
            "context_length": 200000,
            "max_output_tokens": 64000,
            "max_tokens": 8192,
        }
    )
    assert metadata["max_completion_tokens"] == 64000


def test_camel_case_token_limits_are_read():
    # Google's native model listing reports camelCase (as does CLIProxy's
    # management plane); a snake_case-only reader saw no limits at all.
    metadata = extract_model_metadata(
        {
            "id": "gemini-3-pro-preview",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
        }
    )

    assert metadata["context_length"] == 1048576
    assert metadata["max_completion_tokens"] == 65536


# --- cliproxy_failure_hint: v8 cooldown with an upstream tail -----------------


_PROXY = "http://cli-proxy-api:8317"
_COOLDOWN = (
    "All credentials for model claude-opus-5-5 are cooling down via provider "
    "claude (last error: authentication_error: OAuth access token: [REDACTED])"
)


def test_cooldown_with_tail_hint_names_the_cause_not_a_usage_window():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(_PROXY, _COOLDOWN, status_code=429)
    assert "paused every subscription credential" in hint
    assert "re-login" in hint
    assert "usage window" not in hint


# Verbatim shape from the user's laptop, 2026-12-17: Fable's own weekly
# allowance ran out and v8.0.29 paused the whole login, so Opus and Haiku
# answered this without a request leaving the proxy.
_QUOTA_PAUSE = (
    "Error code: 429 - {'type': 'error', 'error': {'type': 'rate_limit_error', "
    "'message': 'All credentials for model claude-opus-5-5 are cooling down "
    "via provider claude%s'}}"
)


@pytest.mark.parametrize(
    "tail",
    [
        "",
        " (last error: rate_limit_error)",
        " (last error: rate_limit_error: This request would exceed your account's"
        " rate limit. Please try again later.)",
    ],
)
def test_a_quota_pause_never_claims_this_model_is_exhausted(tail):
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(_PROXY, _QUOTA_PAUSE % tail, status_code=429)

    assert "usage window" not in hint
    assert "nothing was sent" in hint
    assert "every model on the same login" in hint
    # Both ways out: keep working now, and stop it recurring.
    assert "/provider switch" in hint
    assert "model-level-cooling: true" in hint
    # Nothing here is evidence of a login problem: do not send them there.
    assert "re-login" not in hint


def test_quota_pause_on_another_login_does_not_name_the_claude_setting():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(
        _PROXY,
        "All credentials for model gpt-6-luna are cooling down via provider codex",
        status_code=429,
    )

    assert "/provider switch" in hint
    assert "usage window" not in hint
    assert "model-level-cooling" not in hint


def test_plain_429_keeps_the_usage_window_hint():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(_PROXY, "rate_limit_error: slow down", status_code=429)
    assert "usage window" in hint


def test_cooldown_text_on_a_direct_route_gets_no_hint():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    assert cliproxy_failure_hint("https://api.anthropic.com", _COOLDOWN, status_code=429) == ""


# --- cliproxy_failure_hint: a lapsed login (refresh token rejected) -----------
#
# 2026-10-19: the shared Claude login's refresh token expired and every turn
# on every instance surfaced this 503 with "usually a temporary backoff"
# copy for ~37 h. The proxy's sanitizer scrubbed `invalid_grant` and
# `expired` from the tail; "Refresh token" survived. Verbatim from the
# mates' Discord channel:
_LAPSED_503 = (
    "Error code: 503 - {'type': 'error', 'error': {'type': 'api_error', "
    "'message': 'auth_unavailable: no auth available (providers=claude, "
    "model=claude-opus-4-8; last upstream error: token: [REDACTED] "
    "\"error_description\": \"Refresh token: [REDACTED]); check Claude "
    "auth/key session and cooldown state via /v0/management/auth-files'}}"
)


def test_lapsed_login_503_says_relogin_with_the_exact_command():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(_PROXY, _LAPSED_503, status_code=503)

    assert "lapsed" in hint
    assert "/provider cliproxy claude" in hint
    assert "Waiting will not clear this" in hint
    assert "usually" not in hint.casefold()
    assert "temporary" not in hint.casefold()


@pytest.mark.parametrize(
    "message",
    [
        # Unsanitized spellings a future proxy might pass through intact.
        "auth_unavailable: no auth available (providers=claude, model=x; "
        "last upstream error: invalid_grant)",
        "auth_unavailable: no auth available (providers=claude, model=x; "
        "last upstream error: invalid grant)",
    ],
)
def test_lapsed_login_503_other_refresh_spellings(message):
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    assert "lapsed" in cliproxy_failure_hint(_PROXY, message, status_code=503)


@pytest.mark.parametrize(
    "message",
    [
        "auth_unavailable: no auth available (providers=claude, model=claude-fable-5)",
        "auth_unavailable: no auth available (providers=claude, model=x; "
        "last upstream error: authentication_error: OAuth access token: [REDACTED])",
        "auth_unavailable: no auth available (providers=claude, model=x; "
        "last upstream error: transient upstream error)",
    ],
)
def test_auth_unavailable_without_a_refresh_failure_keeps_the_backoff_copy(message):
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    hint = cliproxy_failure_hint(_PROXY, message, status_code=503)

    assert "temporary error backoff" in hint
    assert "lapsed" not in hint


def test_refresh_words_in_the_proxy_head_alone_do_not_count():
    """Only the error TAIL names the upstream cause; text before it is the
    proxy's own wording."""
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    message = (
        "auth_unavailable: no auth available (refresh token providers=claude,"
        " model=x; last upstream error: transient upstream error)"
    )

    assert "lapsed" not in cliproxy_failure_hint(_PROXY, message, status_code=503)


def test_cooldown_429_with_a_refresh_failure_tail_says_lapsed():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    message = (
        "All credentials for model claude-opus-5-5 are cooling down via "
        "provider claude (last error: token: [REDACTED] \"error_description\": "
        "\"Refresh token: [REDACTED])"
    )

    hint = cliproxy_failure_hint(_PROXY, message, status_code=429)

    assert "lapsed" in hint
    assert "/provider cliproxy claude" in hint
    assert "usage window" not in hint


def test_lapse_copy_without_a_known_target_uses_a_placeholder():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    for providers in ("claude,codex", "mystery"):
        message = (
            f"auth_unavailable: no auth available (providers={providers}, "
            "model=x; last upstream error: invalid_grant)"
        )
        hint = cliproxy_failure_hint(_PROXY, message, status_code=503)
        assert "/provider cliproxy <target>" in hint


def test_lapsed_503_on_a_direct_route_gets_no_hint():
    from nymeria.core.llm_provider_utils import cliproxy_failure_hint

    assert cliproxy_failure_hint("https://api.anthropic.com", _LAPSED_503, status_code=503) == ""

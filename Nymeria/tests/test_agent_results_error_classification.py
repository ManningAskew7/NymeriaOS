"""Tests for classify_stream_exception in nymeria.core.agent_results.

Covers the provider-error -> frontend payload mapping, including the Anthropic
subscription "third-party / extra usage" 400 that is really a tool-name
collision (e.g. a tool named exactly like a known MCP/Exa integration tool).
"""

from nymeria.core.agent_results import classify_stream_exception
from nymeria.vendor.react_agent.config import LLMConfig, LLMFallbackConfig
from nymeria.vendor.react_agent.nodes import mark_llm_fallback_exhausted


# --- Anthropic third-party / extra-usage 400 (tool-name collision) ------------

# The exact provider text seen when a bound tool name collides with a known
# Anthropic integration tool (e.g. the old `web_search_exa`).
_THIRD_PARTY_400 = (
    "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', "
    "'message': 'Third-party apps now draw from your extra usage, not your plan "
    "limits. Add more at claude.ai/settings/usage and keep going.'}, "
    "'request_id': 'req_011CbbpNTiH5e9oC782gjNww'}"
)


def test_third_party_extra_usage_maps_to_tool_name_hint():
    result = classify_stream_exception(Exception(_THIRD_PARTY_400))

    assert result["type"] == "error"
    assert result["code"] == "anthropic_third_party_tool_name"
    # Actionable, not the raw provider text.
    assert "tool-name collision" in result["content"]
    assert "rename" in result["content"].lower()
    assert "An error occurred" not in result["content"]
    assert result["details"]["http_status"] == 400
    assert result["details"]["hint"] == "tool_name_collision"


def test_third_party_detection_is_phrase_based_not_status_only():
    # A plain 400 without the third-party/extra-usage wording must NOT be
    # misclassified as a tool-name collision.
    result = classify_stream_exception(
        Exception("Error code: 400 - {'message': 'temperature must be <= 1'}")
    )
    assert result["code"] == "agent_runtime_error"


def test_extra_usage_phrase_alone_matches():
    # Robust to minor wording changes that keep the distinctive phrase.
    result = classify_stream_exception(
        Exception("400 - you must draw from your extra usage to continue")
    )
    assert result["code"] == "anthropic_third_party_tool_name"


# --- Regression guards for the other branches ---------------------------------


def test_openrouter_402_still_classified():
    err = Exception(
        "Error code: 402 - This request requires more credits. Requested up to "
        "8192 tokens, but can only afford 1200."
    )
    result = classify_stream_exception(err)
    assert result["code"] == "openrouter_insufficient_credits"
    assert result["details"]["http_status"] == 402
    assert result["details"]["requested_max_tokens"] == 8192
    assert result["details"]["affordable_max_tokens"] == 1200


def test_generic_error_falls_back_to_runtime_error():
    result = classify_stream_exception(Exception("kaboom"))
    assert result["code"] == "agent_runtime_error"
    assert result["content"] == "An error occurred: kaboom"


# --- CLIProxy turn-time hints (#148) ------------------------------------------
# The three taxonomy shapes gain the same actionable line /provider test
# renders, gated on the destination actually being a CLIProxy base. See the
# maintainer's CLIProxy notes, "Interpreting proxy auth errors".

_CLIPROXY_BASE = "http://cli-proxy-api:8317"

_UNKNOWN_MODEL_502 = (
    "Error code: 502 - unknown provider for model gemini-flash-5"
)
_NOT_FOUND_404 = (
    "Error code: 404 - {'error': {'code': 404, 'message': "
    "'Requested entity was not found.', 'status': 'NOT_FOUND'}}"
)
_AUTH_UNAVAILABLE_503 = (
    "Error code: 503 - auth_unavailable: no auth available "
    "(providers=claude, model=claude-fable-5)"
)


def test_cliproxy_unknown_model_gains_hint_on_cliproxy_base():
    result = classify_stream_exception(
        Exception(_UNKNOWN_MODEL_502), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "cliproxy_model_error"
    # Raw provider text retained, hint appended.
    assert "unknown provider for model gemini-flash-5" in result["content"]
    assert "no logged-in subscription" in result["content"]
    assert result["details"]["http_status"] == 502


def test_cliproxy_upstream_not_found_gains_hint_on_cliproxy_base():
    result = classify_stream_exception(
        Exception(_NOT_FOUND_404), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "cliproxy_model_error"
    assert "does not serve this model id" in result["content"]
    assert result["details"]["http_status"] == 404


def test_cliproxy_auth_unavailable_gains_backoff_hint():
    result = classify_stream_exception(
        Exception(_AUTH_UNAVAILABLE_503), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "cliproxy_model_error"
    assert "error backoff" in result["content"]
    # Both causes named: the self-clearing backoff AND the revoked login
    # (which shares the wire shape and where re-login IS the fix).
    assert "re-login does not help" in result["content"]
    assert "revoked" in result["content"]
    assert result["details"]["http_status"] == 503


def test_cliproxy_shapes_untouched_off_cliproxy_base():
    """A direct-API failure carrying the same phrase gains no editorial, and
    renders byte-identically to the no-base-url call."""
    for text in (_UNKNOWN_MODEL_502, _NOT_FOUND_404, _AUTH_UNAVAILABLE_503):
        bare = classify_stream_exception(Exception(text))
        off_proxy = classify_stream_exception(
            Exception(text), base_url="https://api.example.com/v1"
        )
        assert off_proxy == bare
        assert off_proxy["code"] == "agent_runtime_error"


def test_cliproxy_base_without_matching_shape_stays_runtime_error():
    result = classify_stream_exception(
        Exception("kaboom"), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "agent_runtime_error"
    assert result["content"] == "An error occurred: kaboom"


# --- Facade wiring: the agent resolves the active destination -----------------


def _bare_agent():
    from types import SimpleNamespace

    from nymeria.core.agent import NymeriaAgent

    agent = object.__new__(NymeriaAgent)
    agent.settings = SimpleNamespace(llm_base_url=None)
    return agent


def test_facade_uses_thread_config_base_url():
    from types import SimpleNamespace

    agent = _bare_agent()
    agent._get_llm_config_for_thread = lambda thread_id: SimpleNamespace(
        base_url=_CLIPROXY_BASE
    )

    result = agent._classify_stream_exception(
        Exception(_UNKNOWN_MODEL_502), thread_id="t1"
    )
    assert result["code"] == "cliproxy_model_error"


def test_facade_never_falls_back_to_global_settings_base_url():
    """Without a thread there is no truthful destination: a global CLIProxy
    base must NOT editorialize a turn that may have run direct-API."""
    agent = _bare_agent()
    agent.settings.llm_base_url = _CLIPROXY_BASE

    result = agent._classify_stream_exception(Exception(_UNKNOWN_MODEL_502))
    assert result["code"] == "agent_runtime_error"


def test_facade_thread_config_without_base_url_gets_no_hint():
    """A thread whose provider resolves no base_url ran against the
    provider's default public endpoint; no CLIProxy hint applies."""
    from types import SimpleNamespace

    agent = _bare_agent()
    agent.settings.llm_base_url = _CLIPROXY_BASE
    agent._get_llm_config_for_thread = lambda thread_id: SimpleNamespace(
        base_url=None
    )

    result = agent._classify_stream_exception(
        Exception(_UNKNOWN_MODEL_502), thread_id="t1"
    )
    assert result["code"] == "agent_runtime_error"


def test_facade_resolution_fault_never_masks_the_turn_error():
    def _boom(thread_id):
        raise RuntimeError("config store down")

    agent = _bare_agent()
    agent._get_llm_config_for_thread = _boom

    result = agent._classify_stream_exception(
        Exception(_UNKNOWN_MODEL_502), thread_id="t1"
    )
    assert result["code"] == "agent_runtime_error"
    assert "unknown provider for model" in result["content"]


_INVALID_KEY_401 = "Error code: 401 - {'error': 'Invalid API key'}"
_RATE_LIMIT_429 = "Error code: 429 - {'type': 'rate_limit_error', 'message': 'Error'}"


def test_cliproxy_401_gains_subscription_relogin_hint():
    """The raw SDK copy says "Invalid API key", which misleads on a
    subscription-OAuth route (live 2026-08-10: lapsed Codex sub). Both real
    causes are named; classification is by status, not message text."""
    result = classify_stream_exception(
        Exception(_INVALID_KEY_401), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "cliproxy_model_error"
    assert "Invalid API key" in result["content"]  # raw text retained
    assert "subscription login" in result["content"]
    assert "/provider cliproxy" in result["content"]
    assert "gatekeeper" in result["content"]
    assert result["details"]["http_status"] == 401


def test_cliproxy_429_gains_quota_window_hint():
    result = classify_stream_exception(
        Exception(_RATE_LIMIT_429), base_url=_CLIPROXY_BASE
    )
    assert result["code"] == "cliproxy_model_error"
    assert "usage window" in result["content"]
    assert result["details"]["http_status"] == 429


def test_auth_and_quota_hints_untouched_off_cliproxy_base():
    for text in (_INVALID_KEY_401, _RATE_LIMIT_429):
        bare = classify_stream_exception(Exception(text))
        off_proxy = classify_stream_exception(
            Exception(text), base_url="https://api.example.com/v1"
        )
        assert off_proxy == bare
        assert bare["code"] == "agent_runtime_error"


# --- No usable fallback: the failure says how to add one ----------------------
# The code-default chain is empty (it used to be a silent Haiku). A failure
# that escaped the retry/fallback machinery (stamped by it), of a kind the
# chain would have taken over, on a thread whose CONFIGURED chain had no
# candidate that could serve it, ends with copy naming /fallback add;
# details.fallback names the gap for structured clients.

_SERVER_503 = "Error code: 503 - {'type': 'error', 'error': {'type': 'api_error'}}"
_FORBIDDEN_403 = (
    "Error code: 403 - {'type': 'error', 'error': {'type': 'permission_error', "
    "'message': 'OAuth authentication is currently not allowed for this "
    "organization.'}}"
)


class _StatusError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _exhausted(error: Exception) -> Exception:
    """An error as it leaves the retry/fallback machinery (stamped)."""
    mark_llm_fallback_exhausted(error)
    return error


def _status(message: str, status_code: int) -> Exception:
    return _exhausted(_StatusError(message, status_code))


def _llm(*fallbacks: LLMFallbackConfig, **kwargs) -> LLMConfig:
    base = dict(
        provider="anthropic",
        model="claude-opus-5-5",
        base_url=_CLIPROXY_BASE,
        fallbacks=list(fallbacks),
    )
    base.update(kwargs)
    return LLMConfig(**base)


def test_retryable_failure_without_a_chain_says_how_to_add_a_fallback():
    result = classify_stream_exception(
        _status(_SERVER_503, 503), llm_config=_llm(base_url=None)
    )

    assert result["content"].startswith(f"An error occurred: {_SERVER_503}")
    assert "No fallback model is configured" in result["content"]
    assert "/fallback add <provider:model>" in result["content"]
    assert "Other models > Fallback chain" in result["content"]
    assert "LLM_FALLBACK_MODELS" in result["content"]
    assert result["details"]["fallback"] == "no_fallbacks"
    assert result["details"]["http_status"] == 503
    assert result["code"] == "agent_runtime_error"


def test_transport_failure_without_a_chain_gets_the_fallback_copy():
    # No HTTP status at all: retryable by exception class, so a fallback
    # would have taken over.
    result = classify_stream_exception(
        _exhausted(ConnectionError("Connection reset by peer")),
        llm_config=_llm(base_url=None),
    )

    assert result["details"]["fallback"] == "no_fallbacks"
    assert "No fallback model is configured" in result["content"]


def test_a_failure_outside_the_llm_call_never_blames_the_fallback_chain():
    # A checkpointer or Redis ConnectionError reaching the same terminal
    # handler matches the retryable predicate by name, but no model call
    # failed: no stamp, no fallback copy.
    for error in (
        ConnectionError("connection failed: timeout expired"),
        _StatusError(_SERVER_503, 503),
    ):
        result = classify_stream_exception(error, llm_config=_llm(base_url=None))
        assert "fallback" not in result["details"], error
        assert "No fallback model" not in result["content"], error


def test_failure_with_a_chain_that_ran_carries_no_fallback_copy():
    # A 503 walks the whole chain (same-provider entries included), so a
    # failure that still escaped had working fallbacks configured.
    result = classify_stream_exception(
        _status(_SERVER_503, 503),
        llm_config=_llm(LLMFallbackConfig(model="claude-sonnet-5"), base_url=None),
    )

    assert "fallback" not in result["content"].lower()
    assert "fallback" not in result["details"]
    assert result["content"] == f"An error occurred: {_SERVER_503}"


def test_failures_no_model_switch_fixes_carry_no_fallback_copy():
    empty = _llm(base_url=None)
    cases = [
        _status("Error code: 400 - prompt is too long: 250000 tokens", 400),
        _status("Error code: 402 - This request requires more credits.", 402),
        _exhausted(ValueError("kaboom")),
    ]
    for error in cases:
        result = classify_stream_exception(error, llm_config=empty)
        assert "No fallback model" not in result["content"], error
        assert "fallback" not in result["details"], error

    kaboom = classify_stream_exception(_exhausted(ValueError("kaboom")), llm_config=empty)
    assert kaboom["content"] == "An error occurred: kaboom"


def test_cliproxy_hint_and_fallback_copy_both_apply_cliproxy_first():
    # The dev's 2026-12-07 shape: an OAuth 403 through CLIProxy, no chain.
    result = classify_stream_exception(
        _status(_FORBIDDEN_403, 403), base_url=_CLIPROXY_BASE, llm_config=_llm()
    )

    content = result["content"]
    assert result["code"] == "cliproxy_model_error"
    assert "subscription login" in content
    assert "No fallback model is configured" in content
    assert content.index("subscription login") < content.index("No fallback model")
    assert result["details"]["fallback"] == "no_fallbacks"


def test_auth_failure_with_only_same_route_fallbacks_names_the_route_gap():
    # A sibling model on the same provider and proxy shares the failing
    # credential, so the controller skipped it and raised.
    result = classify_stream_exception(
        _status(_FORBIDDEN_403, 403),
        llm_config=_llm(LLMFallbackConfig(provider="anthropic", model="claude-haiku-4-5")),
    )

    assert result["details"]["fallback"] == "same_route"
    assert "same provider and route" in result["content"]
    assert "/fallback add <provider:model>" in result["content"]
    assert "No fallback model is configured" not in result["content"]


def test_auth_failure_with_a_cross_route_fallback_carries_no_fallback_copy():
    cross_provider = _llm(
        LLMFallbackConfig(provider="anthropic", model="claude-haiku-4-5"),
        LLMFallbackConfig(provider="openai", model="gpt-5.5"),
    )
    # Same provider on a different base URL (a direct-API rescue of a proxy
    # route) is a different route too.
    direct_api_rescue = _llm(
        LLMFallbackConfig(
            provider="anthropic",
            model="claude-haiku-4-5",
            base_url="https://api.anthropic.com",
        ),
    )
    for config in (cross_provider, direct_api_rescue):
        result = classify_stream_exception(
            _status(_FORBIDDEN_403, 403), llm_config=config
        )
        assert "fallback" not in result["details"]
        assert "same provider and route" not in result["content"]


def test_rate_limit_with_same_route_fallbacks_carries_no_route_copy():
    # 429 is per-model: same-provider entries DO serve it, so the chain ran.
    result = classify_stream_exception(
        _status(_RATE_LIMIT_429, 429),
        llm_config=_llm(LLMFallbackConfig(provider="anthropic", model="claude-haiku-4-5")),
    )

    assert "fallback" not in result["details"]


def test_facade_judges_the_configured_chain_so_the_copy_reaches_turns():
    agent = _bare_agent()
    agent._get_llm_config_for_thread = lambda thread_id: _llm(base_url=None)
    agent._get_configured_llm_config_for_thread = lambda thread_id: _llm(base_url=None)

    result = agent._classify_stream_exception(_status(_SERVER_503, 503), thread_id="t1")
    assert result["details"]["fallback"] == "no_fallbacks"

    agent._get_configured_llm_config_for_thread = lambda thread_id: _llm(
        LLMFallbackConfig(model="claude-sonnet-5"), base_url=None
    )
    result = agent._classify_stream_exception(_status(_SERVER_503, 503), thread_id="t1")
    assert "fallback" not in result["details"]


def test_thread_held_on_its_only_fallback_is_not_told_it_has_none():
    # Chain = [Haiku]; the thread is held on Haiku (the effective config is
    # built around the held model and omits it from its own chain), then Haiku
    # fails too. The user HAS a fallback; it failed as well.
    agent = _bare_agent()
    agent._get_llm_config_for_thread = lambda thread_id: _llm(
        model="claude-haiku-4-5-20251001"
    )
    agent._get_configured_llm_config_for_thread = lambda thread_id: _llm(
        LLMFallbackConfig(provider="anthropic", model="claude-haiku-4-5-20251001"),
        model="claude-sonnet-5",
    )

    # The dev's 2026-12-07 shape: the proxy had no usable Claude login left.
    result = agent._classify_stream_exception(
        _status(_AUTH_UNAVAILABLE_503, 503), thread_id="t1"
    )

    assert "fallback" not in result["details"]
    assert "No fallback model is configured" not in result["content"]
    # The CLIProxy hint still keys off the route that actually failed.
    assert result["code"] == "cliproxy_model_error"


def test_facade_configured_seam_resolves_with_the_hold_ignored():
    from unittest.mock import patch

    agent = _bare_agent()
    with patch(
        "nymeria.core.agent_llm_config.get_llm_config_for_thread",
        return_value="configured",
    ) as resolver:
        assert agent._get_configured_llm_config_for_thread("t1") == "configured"

    assert resolver.call_args.kwargs == {"ignore_active_fallback": True}


def test_facade_without_a_resolvable_config_claims_no_fallback_gap():
    # Unknown config: never tell the user they have no fallback.
    def _boom(thread_id):
        raise RuntimeError("config store down")

    agent = _bare_agent()
    agent._get_llm_config_for_thread = _boom
    agent._get_configured_llm_config_for_thread = _boom

    result = agent._classify_stream_exception(_status(_SERVER_503, 503), thread_id="t1")
    assert "fallback" not in result["details"]
    assert "No fallback model" not in result["content"]

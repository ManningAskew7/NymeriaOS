"""Unit tests for the shared LLM retry/fallback controller (optimization
slice 25, F4), plus regression guards for the F7 shared cache-control constant
and the F11 single-walk turn-safety optimization.

The integration-level retry/fallback behavior is already covered by
``test_agent_node_streaming.py`` (async) and ``test_agent_streaming.py``
(stream processor). These tests lock the decision state machine itself and the
synchronous ``_invoke_llm_with_retries`` path, which the graph-level tests do
not exercise directly.
"""

from __future__ import annotations

from typing import cast

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from nymeria.vendor.react_agent import cliproxy as cliproxy_module
from nymeria.vendor.react_agent import nodes as nodes_module
from nymeria.vendor.react_agent import providers as providers_module
from nymeria.vendor.react_agent.config import LLMConfig, LLMFallbackConfig
from nymeria.vendor.react_agent.nodes import _RetryFallbackController


class _Transient(RuntimeError):
    """Retryable provider error (HTTP 5xx)."""

    status_code = 500


class _BadRequest(RuntimeError):
    """Non-retryable provider error (HTTP 4xx)."""

    status_code = 400


def _config(**kwargs) -> LLMConfig:
    base = dict(
        provider="custom",
        model="primary-model",
        stream_max_retries=2,
        stream_retry_initial_delay=0.0,
        stream_retry_max_delay=0.0,
    )
    base.update(kwargs)
    return LLMConfig(**base)


# --- F4: controller decision state machine -------------------------------


def test_controller_raises_on_non_retryable_error():
    controller = _RetryFallbackController(_config())
    decision = controller.classify(_BadRequest("boom"))
    assert decision.action == "raise"
    # A "raise" decision must not advance any state.
    assert controller.retry_attempt == 0
    assert controller.candidate_index == 0


def test_controller_retries_then_raises_when_no_fallbacks():
    controller = _RetryFallbackController(_config(stream_max_retries=2))

    d1 = controller.classify(_Transient("boom"))
    assert d1.action == "retry"
    assert d1.attempt == 1
    assert d1.candidate_index == 0
    assert d1.max_retries == 2
    assert d1.payload["attempt"] == 1
    assert d1.payload["provider"] == "custom"
    assert d1.payload["model"] == "primary-model"

    d2 = controller.classify(_Transient("boom"))
    assert d2.action == "retry"
    assert d2.attempt == 2

    # Budget exhausted and no fallback candidate configured -> give up.
    d3 = controller.classify(_Transient("boom"))
    assert d3.action == "raise"


def test_controller_falls_back_after_retry_budget_and_commits():
    cfg = _config(
        stream_max_retries=1,
        fallback_activation_callback=lambda payload: {"hold_seconds": 7200},
        fallbacks=[LLMFallbackConfig(provider="custom", model="fallback-model")],
    )
    controller = _RetryFallbackController(cfg)
    assert controller.candidate_count == 2

    d1 = controller.classify(_Transient("boom"))
    assert d1.action == "retry"
    assert d1.attempt == 1

    d2 = controller.classify(_Transient("boom"))
    assert d2.action == "fallback"
    assert d2.candidate_index == 0
    assert d2.next_index == 1
    assert d2.payload["from_model"] == "primary-model"
    assert d2.payload["to_model"] == "fallback-model"
    # classify() returns the RAW payload: activation (the callback that injects
    # hold_seconds) is applied caller-side after logging, so it is absent here.
    assert "hold_seconds" not in d2.payload

    # State is not advanced until the caller commits (preserving the
    # dispatch-before-mark ordering of the original inline loops).
    assert controller.candidate_index == 0
    assert cfg.active_fallback_candidate_index == 0

    # The caller applies activation, then commits.
    activated = nodes_module._activate_llm_fallback(cfg, d2.payload)
    assert activated["hold_seconds"] == 7200
    controller.commit_fallback(d2.next_index)
    assert controller.candidate_index == 1
    assert controller.retry_attempt == 0
    assert cfg.active_fallback_candidate_index == 1


def test_controller_resumes_at_previously_activated_fallback_index():
    cfg = _config(
        fallbacks=[LLMFallbackConfig(provider="custom", model="fallback-model")],
        active_fallback_candidate_index=1,
    )
    controller = _RetryFallbackController(cfg)
    assert controller.candidate_index == 1


# --- F4: synchronous invoke path ----------------------------------------


def test_invoke_llm_with_retries_retries_then_succeeds():
    cfg = _config(stream_max_retries=2)
    calls = {"n": 0}

    def invoke(_candidate):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _Transient("boom")
        return AIMessage(content="ok")

    result = nodes_module._invoke_llm_with_retries(
        invoke, cfg, cast(BaseChatModel, object()), [], None
    )
    assert result.content == "ok"
    assert calls["n"] == 3


def test_invoke_llm_with_retries_propagates_non_retryable():
    cfg = _config(stream_max_retries=2)

    def invoke(_candidate):
        raise _BadRequest("boom")

    try:
        nodes_module._invoke_llm_with_retries(
            invoke, cfg, cast(BaseChatModel, object()), [], None
        )
    except _BadRequest:
        pass
    else:  # pragma: no cover - failure path
        raise AssertionError("expected _BadRequest to propagate")


def test_invoke_llm_with_retries_switches_to_fallback(monkeypatch):
    cfg = _config(
        stream_max_retries=0,
        fallbacks=[LLMFallbackConfig(provider="custom", model="fallback-model")],
    )
    fallback_llm = object()
    primary_llm = cast(BaseChatModel, object())

    def fake_create_llm_with_tools(config, _tools):
        assert config.model == "fallback-model"
        return fallback_llm

    monkeypatch.setattr(
        nodes_module, "create_llm_with_tools", fake_create_llm_with_tools
    )

    seen = []

    def invoke(candidate):
        seen.append(candidate)
        if candidate is not fallback_llm:
            raise _Transient("boom")
        return AIMessage(content="from-fallback")

    result = nodes_module._invoke_llm_with_retries(invoke, cfg, primary_llm, [], None)
    assert result.content == "from-fallback"
    assert seen[0] is primary_llm
    assert seen[-1] is fallback_llm
    assert cfg.active_fallback_candidate_index == 1


# --- F11: analyze_turn_safety walks the current turn once -----------------


def test_analyze_turn_safety_walks_current_turn_once(monkeypatch):
    messages: list[BaseMessage] = [
        HumanMessage(content="hi"),
        AIMessage(
            content="",
            tool_calls=[{"name": "t", "args": {}, "id": "1"}],
        ),
    ]
    calls = {"n": 0}
    real = nodes_module._current_turn_messages

    def counting(msgs):
        calls["n"] += 1
        return real(msgs)

    monkeypatch.setattr(nodes_module, "_current_turn_messages", counting)
    result = nodes_module.analyze_turn_safety(messages, max_iterations=10)
    assert result.tool_call_count == 1
    assert result.should_stop is False
    # The optimization: the current-turn slice is built exactly once per call.
    assert calls["n"] == 1


# --- F7: shared cache-control constant has a single source ----------------


def test_cache_control_ephemeral_single_source():
    assert cliproxy_module.CACHE_CONTROL_EPHEMERAL == {"type": "ephemeral"}
    assert (
        nodes_module._CACHE_CONTROL_EPHEMERAL
        is cliproxy_module.CACHE_CONTROL_EPHEMERAL
    )
    assert (
        providers_module._CACHE_CONTROL_EPHEMERAL
        is cliproxy_module.CACHE_CONTROL_EPHEMERAL
    )


# --- Error-class fallback policy: 401/403/400 switch cross-provider only ---


class _AuthError(RuntimeError):
    """Non-retryable auth failure (HTTP 401): credential-scoped."""

    status_code = 401


class _GoogleShapedClientError(RuntimeError):
    """google-genai APIError shape: int ``code``, string ``status``."""

    code = 400
    status = "INVALID_ARGUMENT"


def _cross_provider_config(**kwargs) -> LLMConfig:
    base = dict(
        stream_max_retries=2,
        fallbacks=[
            LLMFallbackConfig(provider="custom", model="same-provider-model"),
            LLMFallbackConfig(provider="other", model="cross-provider-model"),
        ],
    )
    base.update(kwargs)
    return _config(**base)


def test_controller_400_switches_cross_provider_skipping_same_provider():
    controller = _RetryFallbackController(_cross_provider_config())
    decision = controller.classify(_BadRequest("boom"))
    assert decision.action == "fallback"
    # Index 1 (same provider) is skipped: a sibling model shares the wire.
    assert decision.next_index == 2
    assert decision.payload["to_provider"] == "other"
    assert decision.payload["to_model"] == "cross-provider-model"
    assert decision.payload["reason"] == "invalid_request"
    assert decision.payload["http_status"] == 400
    # The retry ladder is never consumed for a deterministic 4xx.
    assert controller.retry_attempt == 0


def test_controller_401_switches_cross_provider_with_auth_reason():
    controller = _RetryFallbackController(_cross_provider_config())
    decision = controller.classify(_AuthError("boom"))
    assert decision.action == "fallback"
    assert decision.next_index == 2
    assert decision.payload["reason"] == "auth_error"
    assert decision.payload["http_status"] == 401


def test_controller_400_raises_when_chain_is_same_provider_only():
    cfg = _config(
        fallbacks=[LLMFallbackConfig(provider="custom", model="sibling-model")]
    )
    controller = _RetryFallbackController(cfg)
    decision = controller.classify(_BadRequest("boom"))
    assert decision.action == "raise"
    assert controller.candidate_index == 0


def test_controller_context_overflow_400_still_raises():
    """Overflow owns its recovery (compaction rescue); never a model switch."""
    controller = _RetryFallbackController(_cross_provider_config())

    class _Overflow(RuntimeError):
        status_code = 400

    decision = controller.classify(_Overflow("prompt is too long"))
    assert decision.action == "raise"


def test_controller_google_code_attr_yields_cross_provider_switch():
    """The google-genai 400 carries its status in ``code`` (int), not
    ``status_code``; the antigravity INVALID_ARGUMENT incident shape."""
    controller = _RetryFallbackController(_cross_provider_config())
    decision = controller.classify(_GoogleShapedClientError("items: missing field"))
    assert decision.action == "fallback"
    assert decision.payload["reason"] == "invalid_request"
    assert decision.payload["http_status"] == 400


def test_extract_status_code_ignores_non_http_int_code():
    class _GrpcShaped(RuntimeError):
        code = 13  # grpc INTERNAL; not an HTTP status

    assert nodes_module._extract_status_code(_GrpcShaped("boom")) is None


def test_retry_reason_names_auth_and_invalid_request():
    assert nodes_module._llm_retry_reason(_AuthError("x")) == "auth_error"

    class _Forbidden(RuntimeError):
        status_code = 403

    assert nodes_module._llm_retry_reason(_Forbidden("x")) == "auth_error"
    assert nodes_module._llm_retry_reason(_BadRequest("x")) == "invalid_request"


def test_invoke_llm_with_retries_auth_error_switches_without_retrying(monkeypatch):
    cfg = _cross_provider_config(stream_max_retries=2)
    fallback_llm = object()
    primary_llm = cast(BaseChatModel, object())

    def fake_create_llm_with_tools(config, _tools):
        assert config.model == "cross-provider-model"
        return fallback_llm

    monkeypatch.setattr(
        nodes_module, "create_llm_with_tools", fake_create_llm_with_tools
    )

    seen = []

    def invoke(candidate):
        seen.append(candidate)
        if candidate is not fallback_llm:
            raise _AuthError("boom")
        return AIMessage(content="from-fallback")

    result = nodes_module._invoke_llm_with_retries(invoke, cfg, primary_llm, [], None)
    assert result.content == "from-fallback"
    # Exactly one primary attempt (no retry of a dead credential), then the
    # cross-provider candidate.
    assert seen == [primary_llm, fallback_llm]
    assert cfg.active_fallback_candidate_index == 2


def test_invoke_llm_with_retries_auth_error_decline_raises_original():
    async def _decline(context):
        return {"action": "fail"}

    cfg = _cross_provider_config(fallback_decision_callback=_decline)

    def invoke(_candidate):
        raise _AuthError("boom")

    try:
        nodes_module._invoke_llm_with_retries(
            invoke, cfg, cast(BaseChatModel, object()), [], None
        )
    except _AuthError:
        pass
    else:  # pragma: no cover - failure path
        raise AssertionError("expected the original _AuthError to propagate")


def test_fallback_note_text_drops_after_retries_for_deterministic_4xx():
    payload = {
        "from_model": "a",
        "to_model": "b",
        "reason": "auth_error",
        "http_status": 401,
    }
    note = nodes_module.fallback_note_text(payload, kind="transport")
    assert "failed (auth_error, HTTP 401)" in note
    assert "after retries" not in note

    retryable = nodes_module.fallback_note_text(
        {**payload, "reason": "rate_limited", "http_status": 429}, kind="transport"
    )
    assert "failed after retries" in retryable


def test_invoke_llm_with_retries_decline_consults_callback_and_keeps_index():
    """The decline path must prove a fallback was OFFERED and refused (a
    reverted feature also raises the original error, so raising alone is
    not evidence), and must leave no candidate activated."""
    consulted: list[dict] = []

    async def _decline(context):
        consulted.append(dict(context))
        return {"action": "fail"}

    cfg = _cross_provider_config(fallback_decision_callback=_decline)

    def invoke(_candidate):
        raise _AuthError("boom")

    try:
        nodes_module._invoke_llm_with_retries(
            invoke, cfg, cast(BaseChatModel, object()), [], None
        )
    except _AuthError:
        pass
    else:  # pragma: no cover - failure path
        raise AssertionError("expected the original _AuthError to propagate")

    assert len(consulted) == 1
    # The consent context is the flat payload plus the consult metadata.
    assert consulted[0].get("reason") == "auth_error"
    assert consulted[0].get("kind") == "transport"
    assert cfg.active_fallback_candidate_index == 0


def test_controller_image_unsupported_400_still_raises():
    """Image-capability 400s own their recovery (the strip-and-retry); a
    model switch would abandon the attachment strip."""
    controller = _RetryFallbackController(_cross_provider_config())

    class _ImageUnsupported(RuntimeError):
        status_code = 400

    decision = controller.classify(
        _ImageUnsupported("image_url is only supported by certain models")
    )
    assert decision.action == "raise"


def test_controller_401_switches_same_provider_different_base_url():
    """Route identity is (provider, base_url): a direct-API candidate is a
    genuinely different route than a proxy route of the same provider for
    credential-scoped errors."""
    cfg = _config(
        base_url="http://localhost:8317",
        fallbacks=[
            LLMFallbackConfig(model="sibling-same-route"),
            LLMFallbackConfig(
                provider="custom",
                model="direct-rescue",
                base_url="https://api.example.com",
            ),
        ],
    )
    controller = _RetryFallbackController(cfg)
    decision = controller.classify(_AuthError("boom"))
    assert decision.action == "fallback"
    assert decision.next_index == 2
    assert decision.payload["to_model"] == "direct-rescue"


# --- CLIProxy v7.2+/v8 error shapes (upgrade from v7.1.61, 2026-10-15) ------
#
# Fixture texts mirror the proxy's real bodies as the anthropic SDK renders
# them ("Error code: N - {body}"):
#   - unknown model: v8 `sdk/api/handlers/handlers_routing.go:211-216`
#     (was a 502 "unknown provider for model X" on v7.1.61);
#   - auth_unavailable 503: `handlers_errors.go:75-90` plus `coreauth.Error`
#     "code: message" rendering, wrapped by `BuildErrorResponseBody`;
#   - model_cooldown 429: `sdk/cliproxy/auth/selector.go:122-162` (the
#     OpenAI-format routes keep that JSON); the Claude /v1/messages handler
#     re-emits it as rate_limit_error with the message only
#     (`sdk/api/handlers/claude/code_handlers.go:399-424, 502-533`), so the
#     `model_cooldown` code never reaches an Anthropic-route caller.


class _ProxyError(RuntimeError):
    def __init__(self, status_code: int, text: str) -> None:
        super().__init__(text)
        self.status_code = status_code


_V8_UNKNOWN_MODEL_400 = (
    "Error code: 400 - {'error': {'message': 'unknown provider for model "
    "claude-opus-9', 'type': 'invalid_request_error', 'code': "
    "'model_not_found', 'param': 'model'}}"
)
_V71_UNKNOWN_MODEL_502 = "Error code: 502 - unknown provider for model claude-opus-9"
_V8_AUTH_UNAVAILABLE_503 = (
    "Error code: 503 - {'error': {'message': 'auth_unavailable: no auth "
    "available (providers=claude, model=claude-opus-5-5; last upstream error: "
    "authentication_error: Invalid bearer token); check Claude auth/key "
    "session and cooldown state via /v0/management/auth-files', 'type': "
    "'server_error', 'code': 'internal_server_error'}}"
)
_V8_COOLDOWN_429 = (
    "Error code: 429 - {'error': {'code': 'model_cooldown', 'message': 'All "
    "credentials for model claude-opus-5-5 are cooling down via provider "
    "claude (last error: invalid_request_error: bad request)', 'model': "
    "'claude-opus-5-5', 'reset_time': '30s', 'reset_seconds': 30, "
    "'last_upstream_error': 'invalid_request_error: bad request'}}"
)

_V8_CLAUDE_ROUTE_COOLDOWN_429 = (
    "Error code: 429 - {'type': 'error', 'error': {'type': "
    "'rate_limit_error', 'message': 'All credentials for model "
    "claude-opus-5-5 are cooling down via provider claude (last error: "
    "authentication_error: OAuth access token: [REDACTED])'}}"
)


def _same_proxy_config(**kwargs) -> LLMConfig:
    """The deployed shape: primary and fallback share one CLIProxy route."""
    base = dict(
        provider="anthropic",
        model="claude-opus-9",
        base_url="http://cli-proxy-api:8317",
        stream_max_retries=2,
        fallbacks=[LLMFallbackConfig(model="claude-opus-4-8")],
    )
    base.update(kwargs)
    return _config(**base)


def test_proxy_unknown_model_400_falls_back_on_same_route():
    """R1: a proxy-local unknown-model 400 is MODEL-scoped, so a sibling model
    on the same proxy is a valid fallback (the route itself is healthy)."""
    controller = _RetryFallbackController(_same_proxy_config())
    decision = controller.classify(_ProxyError(400, _V8_UNKNOWN_MODEL_400))
    assert decision.action == "fallback"
    assert decision.next_index == 1
    assert decision.payload["to_model"] == "claude-opus-4-8"
    assert decision.payload["reason"] == "model_unavailable"
    # No retry burn: a model the proxy has not registered will not appear in
    # seconds.
    assert controller.retry_attempt == 0


def test_proxy_unknown_model_400_skips_candidates_with_the_same_model():
    cfg = _same_proxy_config(
        fallbacks=[
            LLMFallbackConfig(model="claude-opus-9"),
            LLMFallbackConfig(model="claude-sonnet-5"),
        ]
    )
    controller = _RetryFallbackController(cfg)
    decision = controller.classify(_ProxyError(400, _V8_UNKNOWN_MODEL_400))
    assert decision.action == "fallback"
    assert decision.next_index == 2
    assert decision.payload["to_model"] == "claude-sonnet-5"


def test_proxy_unknown_model_400_raises_with_no_other_model():
    controller = _RetryFallbackController(_same_proxy_config(fallbacks=[]))
    assert controller.classify(_ProxyError(400, _V8_UNKNOWN_MODEL_400)).action == (
        "raise"
    )


def test_v71_unknown_model_502_keeps_the_retry_ladder():
    """R2: the old 502 shape is unchanged (retryable, then same-route
    fallback after the ladder)."""
    controller = _RetryFallbackController(_same_proxy_config(stream_max_retries=1))
    first = controller.classify(_ProxyError(502, _V71_UNKNOWN_MODEL_502))
    assert first.action == "retry"
    second = controller.classify(_ProxyError(502, _V71_UNKNOWN_MODEL_502))
    assert second.action == "fallback"
    assert second.payload["reason"] == "provider_server_error"


def test_genuine_upstream_400_still_skips_same_route_candidates():
    """R4: only the proxy's unknown-model text is model-scoped; an ordinary
    invalid_request 400 stays route-scoped."""
    controller = _RetryFallbackController(_same_proxy_config())
    decision = controller.classify(
        _ProxyError(
            400,
            "Error code: 400 - {'type': 'error', 'error': {'type': "
            "'invalid_request_error', 'message': 'messages.3: tool_use ids "
            "must be unique'}}",
        )
    )
    assert decision.action == "raise"


def test_proxy_auth_unavailable_503_with_upstream_tail_stays_retryable():
    """R3: the v8 tail names the LAST upstream error, which can carry an
    authentication/invalid-request marker; the proxy-local 503 itself is a
    backoff and was retryable on v7.1.61."""
    exc = _ProxyError(503, _V8_AUTH_UNAVAILABLE_503)
    assert nodes_module._is_retryable_llm_error(exc) is True
    controller = _RetryFallbackController(_same_proxy_config())
    assert controller.classify(exc).action == "retry"


@pytest.mark.parametrize("text", [_V8_COOLDOWN_429, _V8_CLAUDE_ROUTE_COOLDOWN_429])
def test_proxy_model_cooldown_429_with_upstream_tail_stays_retryable(text):
    # Both wire shapes: the raw selector JSON and the Claude-route rewrite
    # (the one Nymeria's Anthropic routes actually receive).
    exc = _ProxyError(429, text)
    assert nodes_module._is_retryable_llm_error(exc) is True
    controller = _RetryFallbackController(_same_proxy_config())
    assert controller.classify(exc).action == "retry"


def test_genuine_quota_429_stays_non_retryable():
    """R4: a provider 429 that IS a quota/billing stop keeps its marker
    verdict (only proxy-local backoff codes are status-decided)."""
    exc = _ProxyError(
        429,
        "Error code: 429 - {'error': {'message': 'You exceeded your current "
        "quota', 'type': 'insufficient_quota', 'code': 'insufficient_quota'}}",
    )
    assert nodes_module._is_retryable_llm_error(exc) is False


def test_proxy_model_unavailable_reason_and_note_copy():
    """R5: the hold reason is distinct from invalid_request (which reclaim
    excludes) and the note does not claim retries happened."""
    from nymeria.core import fallback_reclaim

    exc = _ProxyError(400, _V8_UNKNOWN_MODEL_400)
    reason = nodes_module._llm_retry_reason(exc)
    assert reason == "model_unavailable"
    assert reason not in fallback_reclaim.EXCLUDED_REASONS
    controller = _RetryFallbackController(_same_proxy_config())
    decision = controller.classify(exc)
    note = nodes_module.fallback_note_text(decision.payload, kind="transport")
    assert "failed (model_unavailable, HTTP 400)" in note
    assert "after retries" not in note
    # The reclaim probe hits the same 400 while the model is unregistered:
    # it must keep probing (doubling backoff), not stop as probe_invalid.
    assert fallback_reclaim.classify_probe_failure(exc) == "model_unavailable"


def test_invoke_llm_with_retries_stamps_the_failure_it_gives_up_on():
    """An error the controller gives up on carries the exhausted stamp, so the
    terminal copy can tell an LLM-call failure from any other exception (a
    checkpointer ConnectionError matches the retryable predicate too)."""
    cfg = _config(stream_max_retries=1)

    def invoke(_candidate):
        raise _Transient("upstream 500")

    with pytest.raises(_Transient) as raised:
        nodes_module._invoke_llm_with_retries(
            invoke, cfg, cast(BaseChatModel, object()), [], None
        )

    assert nodes_module.fallback_gap_for_error(raised.value, cfg) == "no_fallbacks"
    # The same error that never went through the controller claims nothing.
    assert nodes_module.fallback_gap_for_error(_Transient("upstream 500"), cfg) is None

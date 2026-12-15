from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from nymeria.core.agent import NymeriaAgent
from nymeria.core.agent_llm_config import (
    LLMConfigHost,
    activate_temporary_llm_fallback,
    get_llm_config_for_thread,
)
from nymeria.core.thread_config import ActiveLLMFallback, ThreadConfig, ThreadLLMConfig
from nymeria.core.time_utils import utc_now

# A configured chain (the code default is no chain); tests that need one say so.
FALLBACK_CHAIN = "anthropic:claude-haiku-4-5-20251001"


_NO_THREAD_CONFIG = object()


class _Settings:
    llm_provider = "anthropic"
    llm_model = "claude-sonnet-4-6"
    llm_fallback_models = FALLBACK_CHAIN
    llm_temperature = 1.0
    llm_max_tokens = None
    llm_top_p = 0.9
    llm_top_k = None
    llm_frequency_penalty = 0.1
    llm_presence_penalty = 0.2
    llm_reasoning_effort = "medium"
    llm_extended_thinking = False
    llm_use_model_defaults = False
    llm_base_url = None
    llm_context_length = None
    llm_ollama_num_ctx = None
    llm_provider_route = None
    openai_api_mode = "responses"
    llm_stream_max_retries = 2
    llm_stream_retry_initial_delay = 1.0
    llm_stream_retry_max_delay = 8.0
    llm_fallback_hold_seconds = 7200
    anthropic_api_key = "anthropic-proxy-key"
    anthropic_direct_api_key = "anthropic-direct-key"
    openai_api_key = "openai-key"
    openrouter_api_key = "openrouter-key"

    def get_api_key_for_provider(self) -> str:
        return "generic-provider-key"


def _make_agent(llm_config: ThreadLLMConfig | object | None = _NO_THREAD_CONFIG, **settings_overrides):
    with patch.object(NymeriaAgent, "__init__", lambda self: None):
        agent = NymeriaAgent()

    settings = _Settings()
    for key, value in settings_overrides.items():
        setattr(settings, key, value)
    agent.settings = settings

    manager = MagicMock()
    if llm_config is _NO_THREAD_CONFIG:
        manager.get_config.return_value = None
    else:
        manager.get_config.return_value = ThreadConfig(
            thread_id="thread-1",
            llm_config=llm_config,
        )
    agent.thread_config_manager = manager
    return agent


def test_llm_config_resolution_uses_global_defaults_without_thread_config():
    agent = _make_agent()

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "anthropic"
    assert config.model == "claude-sonnet-4-6"
    assert config.temperature == 1.0
    assert config.reasoning_effort == "medium"
    assert config.base_url is None
    assert config.api_key == "anthropic-direct-key"
    # The global "responses" mode is an OpenAI-wire concept and is NOT
    # carried onto non-openai-wire providers (#153); anthropic ignores it
    # at dispatch, and carrying it only fed the overview a wrong wire label.
    assert config.openai_api_mode is None
    assert len(config.fallbacks) == 1
    assert config.fallbacks[0].provider == "anthropic"
    assert config.fallbacks[0].model == "claude-haiku-4-5-20251001"


def test_openai_api_mode_gated_to_openai_wire_providers():
    """#153: a host-level OPENAI_API_MODE must not ride onto providers that
    do not speak an OpenAI wire (google rendered `(responses)` in the
    overview while the CLI showed nothing). The gate mirrors the dispatch's
    own ignore predicate."""
    google_agent = _make_agent(llm_provider="google", llm_model="gemini-3-pro")
    google_config = google_agent._get_llm_config_for_thread("thread-1")
    assert google_config.openai_api_mode is None

    openai_agent = _make_agent(llm_provider="openai", llm_model="gpt-5.5")
    openai_config = openai_agent._get_llm_config_for_thread("thread-1")
    assert openai_config.openai_api_mode == "responses"


def test_openai_api_mode_kept_on_openai_compat_route():
    """#153's gate is wire-based, not provider-name-based: a google provider
    explicitly routed over the OpenAI-compat wire DOES speak the mode."""
    agent = _make_agent(
        llm_provider="google",
        llm_model="gemini-3-pro",
        llm_provider_route="openai_compat",
    )
    config = agent._get_llm_config_for_thread("thread-1")
    assert config.openai_api_mode == "responses"


def test_openai_api_mode_gate_applies_to_fallback_candidates():
    """Fallback candidates run through the same #153 gate independently of
    the primary: an openai primary keeps "responses" while its anthropic
    fallback drops it, and an openai fallback keeps it under a google
    primary."""
    agent = _make_agent(llm_provider="openai", llm_model="gpt-5.5")
    config = agent._get_llm_config_for_thread("thread-1")
    assert config.openai_api_mode == "responses"
    anthropic_fallbacks = [
        f for f in config.fallbacks if f.provider == "anthropic"
    ]
    assert anthropic_fallbacks
    assert all(f.openai_api_mode is None for f in anthropic_fallbacks)

    agent = _make_agent(
        llm_provider="google",
        llm_model="gemini-3-pro",
        llm_fallback_models="openai:gpt-5.5-mini",
    )
    config = agent._get_llm_config_for_thread("thread-1")
    assert config.openai_api_mode is None
    assert config.fallbacks[0].provider == "openai"
    assert config.fallbacks[0].openai_api_mode == "responses"


def test_llm_config_carries_thread_scoped_prompt_cache_key():
    """The stable cache-routing key derives from the thread id: stateless
    full-history replay only hits upstream prefix caches when the same key
    rides every request of a conversation (CLIProxy's Codex path otherwise
    mints a fresh session UUID per request). No thread id, no key."""
    agent = _make_agent()

    config = agent._get_llm_config_for_thread("thread-1")
    assert config.prompt_cache_key == "nym-thread-1"

    global_config = agent._get_llm_config_for_thread("")
    assert global_config.prompt_cache_key is None


def test_llm_config_resolution_preserves_falsey_thread_overrides():
    agent = _make_agent(
        ThreadLLMConfig(
            temperature=0.0,
            max_tokens=1,
            extended_thinking=False,
            use_model_defaults=False,
            reasoning_effort="low",
            provider_route="openai_compat",
            openai_api_mode="chat_completions",
        ),
        llm_extended_thinking=True,
        llm_use_model_defaults=True,
        llm_provider="google",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "google"
    assert config.provider_route == "openai_compat"
    assert config.temperature == 0.0
    assert config.max_tokens == 1
    assert config.extended_thinking is False
    assert config.reasoning_effort == "low"
    assert config.openai_api_mode == "chat_completions"
    assert config.top_p == 0.9
    assert config.frequency_penalty == 0.1
    assert config.presence_penalty == 0.2


def test_provider_route_resolution_uses_global_then_provider_default():
    agent = _make_agent(
        ThreadLLMConfig(provider="google"),
        llm_provider="anthropic",
        llm_provider_route="openai_compat",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "google"
    assert config.provider_route == "openai_compat"

    agent = _make_agent(
        ThreadLLMConfig(provider="bedrock"),
        llm_provider="anthropic",
        llm_provider_route="openai_compat",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "bedrock"
    assert config.provider_route == "native"


def test_empty_string_thread_overrides_inherit_except_base_url_direct_api():
    agent = _make_agent(
        ThreadLLMConfig(
            provider="",
            model="",
            reasoning_effort="",
            base_url="",
            api_key="",
        ),
        llm_provider="openai",
        llm_model="gpt-5.5",
        llm_base_url="http://proxy.example/v1",
        llm_reasoning_effort="high",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "openai"
    assert config.model == "gpt-5.5"
    assert config.reasoning_effort == "high"
    assert config.base_url is None
    assert config.api_key == "openai-key"


def test_llm_config_resolution_builds_global_fallback_chain():
    agent = _make_agent(
        llm_fallback_models="anthropic:claude-haiku-4-5-20251001",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert [fallback.model for fallback in config.fallbacks] == [
        "claude-haiku-4-5-20251001",
    ]
    assert [fallback.provider for fallback in config.fallbacks] == ["anthropic"]
    assert config.fallbacks[0].api_key == "anthropic-direct-key"


def test_unconfigured_fallback_chain_fails_the_turn_instead_of_switching():
    """No chain (the code default, or one cleared to "") resolves to no
    candidates, so a primary that keeps answering 503 retries and then raises:
    no fallback decision, so no provider_fallback event and no hold."""
    from nymeria.config.settings import Settings
    from nymeria.vendor.react_agent.nodes import _RetryFallbackController

    class _Server503(RuntimeError):
        status_code = 503

    default_chain = Settings.model_fields["llm_fallback_models"].default
    for unset in (default_chain, ""):
        config = _make_agent(llm_fallback_models=unset)._get_llm_config_for_thread(
            "thread-1"
        )
        assert config.fallbacks == []

        controller = _RetryFallbackController(config)
        actions = [
            controller.classify(_Server503("overloaded")).action
            for _ in range(controller.max_retries + 1)
        ]
        assert actions == ["retry"] * controller.max_retries + ["raise"]
        assert controller.candidate_index == 0


def test_model_defaults_clear_sampling_parameters_after_thread_resolution():
    agent = _make_agent(
        ThreadLLMConfig(use_model_defaults=True, temperature=0.0),
        llm_top_p=0.8,
        llm_frequency_penalty=0.4,
        llm_presence_penalty=0.5,
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.temperature is None
    assert config.top_p is None
    assert config.frequency_penalty is None
    assert config.presence_penalty is None


def test_anthropic_thread_provider_derives_cliproxy_subscription_base_url():
    agent = _make_agent(
        ThreadLLMConfig(provider="anthropic"),
        llm_provider="openai",
        llm_base_url="http://cli-proxy-api:8317/v1",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "anthropic"
    assert config.base_url == "http://cli-proxy-api:8317"
    # The proxy authenticates its own key list, so the key is the one the
    # global (openai) route already sends there, not the Anthropic slot's.
    assert config.api_key == "openai-key"


def test_context_overrides_resolve_from_thread_before_global():
    agent = _make_agent(
        ThreadLLMConfig(context_length=32_000, ollama_num_ctx=24_000),
        llm_context_length=128_000,
        llm_ollama_num_ctx=64_000,
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.context_length == 32_000
    assert config.ollama_num_ctx == 24_000


def test_local_ollama_context_probe_caps_detected_num_ctx_to_override():
    agent = _make_agent(
        ThreadLLMConfig(
            provider="ollama",
            model="qwen3:8b",
            context_length=16_000,
        )
    )

    with (
        patch("nymeria.core.agent_llm_config.detect_local_server_type", return_value="ollama"),
        patch("nymeria.core.agent_llm_config.query_local_context_length") as query_context,
        patch("nymeria.core.agent_llm_config.query_ollama_num_ctx", return_value=65_536),
    ):
        config = agent._get_llm_config_for_thread("thread-1")

    query_context.assert_not_called()
    assert config.provider == "ollama"
    assert config.context_length == 16_000
    assert config.ollama_num_ctx == 16_000


def test_active_fallback_temporarily_overrides_thread_llm_config():
    active = ActiveLLMFallback(
        provider="openai",
        model="gpt-5.5",
        source_provider="anthropic",
        source_model="claude-sonnet-4-6",
        expires_at=utc_now() + timedelta(hours=1),
        provider_route="openai_compat",
        openai_api_mode="chat_completions",
    )
    agent = _make_agent(
        ThreadLLMConfig(provider="anthropic", model="claude-sonnet-4-6"),
    )
    agent.thread_config_manager.get_config.return_value = ThreadConfig(
        thread_id="thread-1",
        llm_config=ThreadLLMConfig(provider="anthropic", model="claude-sonnet-4-6"),
        active_llm_fallback=active,
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "openai"
    assert config.model == "gpt-5.5"
    assert config.provider_route == "native"
    assert config.openai_api_mode == "chat_completions"
    assert config.api_key == "openai-key"
    assert config.fallback_hold_seconds == 7200


def test_reasoning_effort_clamped_to_model_ladder_at_choke_point():
    # gpt-5.1 tops out at "high": an xhigh thread override is clamped.
    agent = _make_agent(
        ThreadLLMConfig(reasoning_effort="xhigh"),
        llm_provider="openai",
        llm_model="gpt-5.1",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.reasoning_effort == "high"


def test_reasoning_effort_xhigh_clamps_up_to_max_on_anthropic_46():
    agent = _make_agent(
        ThreadLLMConfig(reasoning_effort="xhigh"),
        llm_provider="anthropic",
        llm_model="claude-sonnet-4-6",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.reasoning_effort == "max"


def test_reasoning_effort_off_clamps_to_floor_on_undisableable_model():
    agent = _make_agent(
        ThreadLLMConfig(reasoning_effort="off"),
        llm_provider="anthropic",
        llm_model="claude-fable-5",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.reasoning_effort == "low"


def test_reasoning_effort_off_passes_through_when_supported():
    agent = _make_agent(
        ThreadLLMConfig(reasoning_effort="off", extended_thinking=True),
        llm_provider="openai",
        llm_model="gpt-5.5",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.reasoning_effort == "off"
    assert config.extended_thinking is True


def test_reasoning_effort_none_is_not_clamped():
    agent = _make_agent(llm_reasoning_effort=None)

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.reasoning_effort is None


def test_expired_fallback_is_cleared_when_thread_idle():
    active = ActiveLLMFallback(
        provider="openai",
        model="gpt-5.5",
        source_provider="anthropic",
        source_model="claude-sonnet-4-6",
        expires_at=utc_now() - timedelta(seconds=1),
    )
    agent = _make_agent(
        ThreadLLMConfig(provider="anthropic", model="claude-sonnet-4-6"),
    )
    tc = ThreadConfig(thread_id="thread-1", active_llm_fallback=active)
    agent.thread_config_manager.get_config.return_value = tc
    agent.thread_config_manager.delete_config.return_value = True
    agent.invalidate_thread_config_cache = MagicMock()

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "anthropic"
    assert config.model == "claude-sonnet-4-6"
    # The shared clear path SAVES (never deletes): it latches the model-facing
    # end note on the config for the next turn (Phase 2, persisted-context
    # principle). The consume path runs the save-or-delete choice later.
    agent.thread_config_manager.delete_config.assert_not_called()
    agent.thread_config_manager.save_config.assert_called_once()
    saved = agent.thread_config_manager.save_config.call_args.args[0]
    assert saved.active_llm_fallback is None
    assert saved.pending_fallback_note["phase"] == "end"
    assert "expired" in saved.pending_fallback_note["text"]
    agent.invalidate_thread_config_cache.assert_called_once_with("thread-1")


def test_public_accessor_matches_private_facade():
    """Slice 07 F10: the public ``get_llm_config_for_thread`` resolves the same
    config as the private facade it wraps."""
    agent = _make_agent()

    public = agent.get_llm_config_for_thread("thread-1")
    private = agent._get_llm_config_for_thread("thread-1")

    assert public.provider == private.provider
    assert public.model == private.model


def test_public_accessor_preserves_private_monkeypatch_seam():
    """The public accessor delegates to the private facade, so the many tests
    that monkeypatch ``_get_llm_config_for_thread`` still control it."""
    agent = _make_agent()
    sentinel = object()
    agent._get_llm_config_for_thread = lambda thread_id: (sentinel, thread_id)

    assert agent.get_llm_config_for_thread("thread-9") == (sentinel, "thread-9")


# --- dev-todo #76: acting-user credential-owner fallback for unclaimed threads


def _make_agent_with_accounts(owner: str | None, **settings_overrides):
    agent = _make_agent(**settings_overrides)
    accounts = MagicMock()
    accounts.get_thread_owner.return_value = owner
    agent.accounts_repo = accounts
    agent.credential_vault = MagicMock()
    return agent


def _capture_credential_owner(seen: dict, credential=None):
    def fake(provider, *, vault, owner_user_id=None, thread_id=None):
        seen["owner_user_id"] = owner_user_id
        return credential

    return fake


def test_acting_user_is_credential_owner_fallback_for_unclaimed_thread():
    """Synthetic autonomous threads (todo-<id>, trigger threads) have no
    thread_owners row; the acting user's user-owned vault credentials must
    resolve exactly as they would on an interactive thread."""
    from nymeria.core.llm_credentials import LLMProviderCredential

    agent = _make_agent_with_accounts(owner=None)
    seen: dict = {}
    credential = LLMProviderCredential(
        api_key="vault-user-key",
        base_url="https://vault.example",
        credential_id="cred-1",
        # Explicit because the field now defaults to the restrictive "system":
        # this test is about a USER-owned record, and its own address riding
        # its own key is the bring-your-own-endpoint path.
        owner_type="user",
    )

    with patch(
        "nymeria.core.agent_llm_config.get_llm_provider_credential",
        side_effect=_capture_credential_owner(seen, credential),
    ):
        config = agent._get_llm_config_for_thread("todo-42", "user-7")

    assert seen["owner_user_id"] == "user-7"
    assert config.api_key == "vault-user-key"
    assert config.base_url == "https://vault.example"


def test_thread_owner_row_always_wins_over_acting_user():
    agent = _make_agent_with_accounts(owner="owner-1")
    seen: dict = {}

    with patch(
        "nymeria.core.agent_llm_config.get_llm_provider_credential",
        side_effect=_capture_credential_owner(seen),
    ):
        agent._get_llm_config_for_thread("thread-1", "user-7")

    assert seen["owner_user_id"] == "owner-1"


def test_no_acting_user_keeps_prior_ownerless_resolution():
    agent = _make_agent_with_accounts(owner=None)
    seen: dict = {}

    with patch(
        "nymeria.core.agent_llm_config.get_llm_provider_credential",
        side_effect=_capture_credential_owner(seen),
    ):
        agent._get_llm_config_for_thread("todo-42")

    assert seen["owner_user_id"] is None


def test_graph_build_forwards_graph_user_as_acting_user():
    """build_agent_config passes the graph's user into the LLM-config accessor
    so every turn (interactive or autonomous) carries the owner fallback."""
    agent = _make_agent()
    agent.settings.tool_timeout = 30
    agent.settings.tool_output_max_chars = 1000
    agent.settings.log_level = "INFO"
    agent.TURN_SAME_TOOL_RESULT_LIMIT = 3
    agent._on_tool_timeout = lambda *args, **kwargs: None
    captured: dict = {}

    def fake_config(thread_id, acting_user_id=None):
        captured["thread_id"] = thread_id
        captured["acting_user_id"] = acting_user_id
        return MagicMock()

    agent._get_llm_config_for_thread = fake_config

    agent._build_agent_config(
        "prompt", {"configurable": {}}, "todo-9", None, acting_user_id="user-3"
    )

    assert captured == {"thread_id": "todo-9", "acting_user_id": "user-3"}


def test_public_accessor_forwards_acting_user_and_keeps_one_arg_seam():
    """With an acting user the public accessor forwards it; without one it
    keeps the historical one-arg call so single-parameter stubs never break."""
    agent = _make_agent()
    calls: list = []

    def stub(thread_id, acting_user_id=None):
        calls.append((thread_id, acting_user_id))
        return object()

    agent._get_llm_config_for_thread = stub

    agent.get_llm_config_for_thread("t-1", "user-5")
    agent.get_llm_config_for_thread("t-1")

    assert calls == [("t-1", "user-5"), ("t-1", None)]


# --- narrow LLMConfigHost Protocol (Workstream B) ----------------------------
#
# The tests above build a bare NymeriaAgent (patched __init__) and call the
# facade. These prove the tighter contract: the free functions run against a
# plain object annotated as ``LLMConfigHost`` (no cast, no NymeriaAgent).


class _LLMConfigHost:
    """Minimal, fully typed LLMConfigHost stub (no NymeriaAgent)."""

    def __init__(self, *, settings, thread_config_manager, thread_locks=None) -> None:
        self.settings = settings
        self.thread_config_manager = thread_config_manager
        self.accounts_repo = SimpleNamespace(get_thread_owner=lambda _tid: None)
        self.credential_vault = None
        self._thread_locks = thread_locks
        self.invalidated: list[str] = []

    def invalidate_thread_config_cache(self, thread_id: str) -> None:
        self.invalidated.append(thread_id)


def _typed_host(**settings_overrides) -> _LLMConfigHost:
    settings = _Settings()
    for key, value in settings_overrides.items():
        setattr(settings, key, value)
    manager = MagicMock()
    manager.get_config.return_value = None
    manager.save_config.return_value = True
    return _LLMConfigHost(settings=settings, thread_config_manager=manager)


def test_llm_config_host_is_runtime_checkable():
    assert isinstance(_typed_host(), LLMConfigHost)


def test_get_llm_config_against_typed_host_without_agent():
    # No cast(Any, ...): declared as the narrow Protocol, so a plain
    # non-NymeriaAgent object must be accepted as the host.
    host: LLMConfigHost = _typed_host()

    config = get_llm_config_for_thread(host, "thread-x")

    assert config.provider == "anthropic"
    assert config.model == "claude-sonnet-4-6"
    assert config.base_url is None
    assert config.api_key == "anthropic-direct-key"


def test_activate_temporary_fallback_drives_typed_host_cache_invalidation():
    host = _typed_host()

    result = activate_temporary_llm_fallback(
        host,
        "thread-x",
        {
            "to_provider": "openai",
            "to_model": "gpt-5.5",
            "from_provider": "anthropic",
            "from_model": "claude-sonnet-4-6",
        },
    )

    assert result["hold_seconds"] == 7200
    assert result["expires_at"] is not None
    host.thread_config_manager.save_config.assert_called_once()
    assert host.invalidated == ["thread-x"]


# ---------------------------------------------------------------------------
# A route onto the global CLIProxy from another provider ships the proxy's key
# ---------------------------------------------------------------------------
#
# One CLIProxy container fronts every provider path behind ONE gatekeeper key
# list. A thread (or a fallback candidate) on a provider other than the global
# one is derived onto that same proxy, where the only key that authenticates is
# a gatekeeper key, and the one known to work is the key the global route
# already sends there. The provider's own slot is the wrong answer on exactly
# the deployments that have one: a real OPENAI_API_KEY kept for embeddings and
# media tools was mailed to the proxy and rejected with 401, so the per-thread
# provider switch read as simply not working.

PROXY_ROOT = "http://cli-proxy-api:8317"
GATEKEEPER = "cpx-gatekeeper"


def _proxy_agent(thread_llm: ThreadLLMConfig | object | None, **overrides):
    settings = {
        "llm_provider": "anthropic",
        "llm_base_url": PROXY_ROOT,
        "anthropic_api_key": GATEKEEPER,
        "anthropic_direct_api_key": "sk-ant-direct",
        "openai_api_key": "sk-real-openai",
        "gemini_api_key": "AIza-real-google",
        "llm_fallback_models": "",
    }
    settings.update(overrides)
    return _make_agent(thread_llm, **settings)


def test_a_thread_on_another_provider_rides_the_proxy_with_the_proxys_key():
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5"))

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "openai"
    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER


def test_a_google_thread_rides_the_proxy_with_the_proxys_key():
    agent = _proxy_agent(ThreadLLMConfig(provider="google", model="gemini-3-pro"))

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == PROXY_ROOT
    assert config.api_key == GATEKEEPER


def test_an_anthropic_thread_rides_an_openai_global_proxy_with_its_key():
    # The mirror image: the global route is Codex behind the proxy, and the
    # Anthropic slot holds something that is not this proxy's key.
    agent = _proxy_agent(
        ThreadLLMConfig(provider="anthropic", model="claude-sonnet-4-6"),
        llm_provider="openai",
        llm_base_url=f"{PROXY_ROOT}/v1",
        openai_api_key=GATEKEEPER,
        anthropic_api_key="sk-ant-not-the-proxys",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == PROXY_ROOT
    assert config.api_key == GATEKEEPER


def test_a_thread_naming_the_proxy_itself_still_gets_the_proxys_key():
    # The desktop Model tab writes the proxy address onto the thread. Naming
    # the address configuration already derives must not change the key.
    agent = _proxy_agent(
        ThreadLLMConfig(provider="openai", model="gpt-5.5", base_url=f"{PROXY_ROOT}/v1")
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER


def test_a_threads_own_key_still_wins_on_the_proxy():
    agent = _proxy_agent(
        ThreadLLMConfig(provider="openai", model="gpt-5.5", api_key="cpx-thread-own")
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == "cpx-thread-own"


def _stored_openai(base_url=None, owner_type="user"):
    from nymeria.core.llm_credentials import LLMProviderCredential

    stored = LLMProviderCredential(
        api_key="sk-stored-openai-key",
        base_url=base_url,
        credential_id="cred-1",
        owner_type=owner_type,
    )

    def lookup(provider, **_kwargs):
        return stored if provider == "openai" else None

    return patch(
        "nymeria.core.agent_llm_config.get_llm_provider_credential", side_effect=lookup
    )


def test_a_stored_key_for_the_provider_does_not_ride_to_the_proxy():
    # The deployment this was found on, second half: the account had saved its
    # own OpenAI key. That is a key for OpenAI. The server put this thread on
    # the proxy, the saved key went with it, and the proxy answered 401.
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5"))

    with _stored_openai():
        config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER


def test_a_stored_key_that_names_the_proxy_keeps_the_proxy_route():
    # A second gatekeeper stored on purpose says so by naming the proxy.
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5"))

    with _stored_openai(base_url=f"{PROXY_ROOT}/v1"):
        config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == "sk-stored-openai-key"


def test_a_thread_going_direct_uses_its_stored_key_at_the_vendor():
    # The way to spend the saved key: leave the proxy. The proxy's key must
    # not follow the thread to OpenAI.
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5", base_url=""))

    with _stored_openai():
        config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url is None
    assert config.api_key == "sk-stored-openai-key"


def test_a_thread_going_direct_keeps_the_vendors_own_key():
    # base_url "" is the explicit "no proxy" choice: the vendor's host, so the
    # vendor's key, and never the proxy's gatekeeper mailed to OpenAI.
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5", base_url=""))

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url is None
    assert config.api_key == "sk-real-openai"


def test_a_gateway_that_is_not_cliproxy_keeps_the_providers_own_key():
    # The thread names the global gateway itself, which the destination gate
    # admits. It is not a CLIProxy, so nothing says its key list fronts
    # another provider, and the provider's own key stays in charge.
    agent = _proxy_agent(
        ThreadLLMConfig(
            provider="openai", model="gpt-5.5", base_url="https://litellm.example.com/v1"
        ),
        llm_base_url="https://litellm.example.com",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == "https://litellm.example.com/v1"
    assert config.api_key == "sk-real-openai"


def test_a_stored_proxy_key_for_the_global_provider_outranks_the_settings_slot():
    # The global route itself prefers a stored credential over the settings
    # slot, so "the global route's key" has to mean the same record here: a
    # deployment that keeps its gatekeeper only in the vault, or has a stale
    # one left in settings, must not ship the wrong one across providers.
    from nymeria.core.llm_credentials import LLMProviderCredential

    stored = LLMProviderCredential(
        api_key="cpx-vault-gatekeeper", base_url=None, credential_id="c1", owner_type="system"
    )

    def lookup(provider, **_kwargs):
        return stored if provider == "anthropic" else None

    for settings_slot in ("cpx-stale-settings-key", None):
        agent = _proxy_agent(
            ThreadLLMConfig(provider="openai", model="gpt-5.5"),
            anthropic_api_key=settings_slot,
            llm_fallback_models="google:gemini-3-pro",
        )
        with patch(
            "nymeria.core.agent_llm_config.get_llm_provider_credential", side_effect=lookup
        ):
            config = agent._get_llm_config_for_thread("thread-1")

        assert config.base_url == f"{PROXY_ROOT}/v1"
        assert config.api_key == "cpx-vault-gatekeeper", settings_slot
        (fallback,) = config.fallbacks
        assert fallback.base_url == PROXY_ROOT
        assert fallback.api_key == "cpx-vault-gatekeeper", settings_slot


def test_no_global_key_leaves_the_providers_own_slot_in_charge():
    agent = _proxy_agent(
        ThreadLLMConfig(provider="openai", model="gpt-5.5"),
        anthropic_api_key=None,
        openai_api_key="cpx-codex-slot",
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == "cpx-codex-slot"


def test_a_fallback_on_another_provider_rides_the_proxy_with_the_proxys_key():
    agent = _proxy_agent(None, llm_fallback_models="openai:gpt-5.5")

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.api_key == GATEKEEPER
    (fallback,) = config.fallbacks
    assert fallback.provider == "openai"
    assert fallback.base_url == f"{PROXY_ROOT}/v1"
    assert fallback.api_key == GATEKEEPER


def test_an_active_fallback_hold_on_another_provider_gets_the_proxys_key():
    agent = _proxy_agent(None)
    agent.thread_config_manager.get_config.return_value = ThreadConfig(
        thread_id="thread-1",
        active_llm_fallback=ActiveLLMFallback(
            provider="openai",
            model="gpt-5.5",
            source_provider="anthropic",
            source_model="claude-sonnet-4-6",
            expires_at=utc_now() + timedelta(hours=1),
        ),
    )

    config = agent._get_llm_config_for_thread("thread-1")

    assert config.provider == "openai"
    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER


def test_a_fallbacks_stored_key_does_not_ride_to_the_proxy_unless_it_names_it():
    agent = _proxy_agent(None, llm_fallback_models="openai:gpt-5.5")

    with _stored_openai():
        config = agent._get_llm_config_for_thread("thread-1")
    (fallback,) = config.fallbacks
    assert fallback.base_url == f"{PROXY_ROOT}/v1"
    assert fallback.api_key == GATEKEEPER

    with _stored_openai(base_url=f"{PROXY_ROOT}/v1"):
        config = agent._get_llm_config_for_thread("thread-1")
    (fallback,) = config.fallbacks
    assert fallback.api_key == "sk-stored-openai-key"


def test_a_global_provider_record_that_names_another_address_is_not_the_proxys_key():
    # A direct Anthropic key stored with api.anthropic.com as its address is
    # a key for that address. The settings slot is the proxy's key.
    from nymeria.core.llm_credentials import LLMProviderCredential

    direct = LLMProviderCredential(
        api_key="sk-ant-direct-record",
        base_url="https://api.anthropic.com",
        credential_id="c1",
        owner_type="user",
    )
    agent = _proxy_agent(ThreadLLMConfig(provider="openai", model="gpt-5.5"))
    with patch(
        "nymeria.core.agent_llm_config.get_llm_provider_credential",
        side_effect=lambda provider, **_k: direct if provider == "anthropic" else None,
    ):
        config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER


def test_a_thread_naming_the_proxy_with_its_own_stored_key_gets_the_proxys_key():
    # The one place the key that ships departs from "the caller's own": the
    # caller's record licenses the address they named, the address is the
    # proxy, and the proxy takes the proxy's key.
    agent = _proxy_agent(
        ThreadLLMConfig(provider="openai", model="gpt-5.5", base_url=f"{PROXY_ROOT}/v1")
    )

    with _stored_openai():
        config = agent._get_llm_config_for_thread("thread-1")

    assert config.base_url == f"{PROXY_ROOT}/v1"
    assert config.api_key == GATEKEEPER

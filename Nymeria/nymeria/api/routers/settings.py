"""Global settings and model-catalog routes."""

import asyncio
import difflib
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError

from ...config import Settings
from ...config.llm_providers import (
    cliproxy_base_url_for_provider,
    get_llm_provider_spec,
    is_google_native_provider,
    is_openai_compatible_provider,
    list_llm_provider_specs,
    normalize_llm_provider,
    provider_requires_api_key,
    provider_supports_responses,
    resolve_provider_route,
    resolve_provider_api_key,
    resolve_provider_base_url,
)
from ...config.env_file import (
    EnvValueError,
    format_env_value,
    is_env_key_name,
    parse_env_value,
    write_env_file,
)
from ...config.secret_keys import is_secret_setting_key
from ...config.settings import (
    env_loading_state,
    get_env_file_paths,
    get_env_write_path,
    load_env_files_into_environ,
    restore_env_loading_state,
)
from ...config.model_capabilities import (
    list_all_models,
    max_reasoning_effort,
    parse_anthropic_reasoning_capabilities,
    register_model_metadata,
    supported_reasoning_efforts,
)
from ...core.accounts import AuthenticatedUser
from ...core.llm_credentials import get_llm_provider_credential
from ...core.secret_masking import mask_secret_value
from ...core.llm_provider_test_suite import (
    ProviderTestSuiteOptions,
    run_provider_test_suite,
)
from ...core.llm_provider_utils import (
    GOOGLE_NATIVE_BASE_URL,
    base_url_allows_no_api_key,
    cliproxy_base_url_with_v1,
    cliproxy_probe_billing_system,
    configured_llm_destinations,
    destination_redirects_away_from_config,
    extract_model_metadata,
    gatekeeper_base_url,
    is_vendor_address,
    global_cliproxy_key_for,
    http_error_detail,
    provider_probe_headers,
    redact_secrets,
    stored_llm_key_for,
)
from ..schemas.settings import (
    AGENT_WRITE_BLOCKED_SETTINGS,
    HIDDEN_CONFIG_SETTINGS,
    SETTING_KEY_MALFORMED_DETAIL,
    resolve_settings_field_name,
    server_settings_env_mapping,
    AvailableModelsRequest,
    DreamPromptInfo,
    DreamPromptsResponse,
    DreamPromptsUpdate,
    LLMProviderSpecResponse,
    LLMProviderTestRequest,
    LLMRoutePlanRequest,
    LLMProviderTestResponse,
    LLMProviderTestSuiteRequest,
    LLMProviderTestSuiteResponse,
    LLMRuntimeDiagnosticsResponse,
    OpenRouterKeyDiagnostics,
    RagCatalogResponse,
    RagComboResponse,
    RagEmbedderOptionResponse,
    RagRerankerOptionResponse,
    RETIRED_SETTING_KEYS,
    ServerSettingsResponse,
    ServerSettingsUpdate,
    SystemPromptResponse,
    SystemPromptUpdate,
)

logger = logging.getLogger(__name__)


def resolve_max_output_tokens(*args: Any, **kwargs: Any) -> Any:
    """Lazy seam over ``vendor.react_agent.providers.resolve_max_output_tokens``.

    The providers module pulls the ML stack (torch, transformers, about 8 s
    cold), and this router is also imported by `nymeria init`'s CLIProxy
    credential check (#101 entry 2), so it is loaded on first call, not at
    import. Kept at module scope as the tests' monkeypatch seam.
    """
    from ...vendor.react_agent.providers import (
        resolve_max_output_tokens as _resolve_max_output_tokens,
    )

    return _resolve_max_output_tokens(*args, **kwargs)

def _supports_thinking_updates(
    provider: Any, model_id: Any, base_url: Any = None
) -> bool:
    """Whether a listed model can serve the "updates" thinking display on its
    provider's own route. Settings pages hide the control when it cannot; the
    thread overview answers the same question for a thread's actual route."""
    from ...vendor.react_agent.providers import thinking_display_updates_supported

    return thinking_display_updates_supported(provider, model_id, base_url)


_CLEARABLE_NULL_SETTINGS = {
    "llm_context_length",
    "llm_ollama_num_ctx",
    "llm_provider_route",
    # Effort cleared = back to provider-default reasoning behavior; without
    # this the frontend "Default" option could never unset a saved effort.
    "llm_reasoning_effort",
    "embedding_dimensions",
    # Base URL / input type cleared = back to the provider's own endpoint;
    # switching e.g. from a Voyage embedder (custom base URL) to Cohere must
    # be able to drop the stale override.
    "embedding_base_url",
    "embedding_input_type",
    # Public URL cleared = OAuth auth_code providers degrade to device_code /
    # use_localhost again; without this a wrong public URL could never be
    # unset through the API.
    "nymeria_public_url",
    "rag_rerank_model",
    # Voice model/voice/base-URL cleared = back to the per-provider default
    # (core/voice.py); a stale explicit value breaks provider switches.
    "tts_model",
    "tts_voice",
    "tts_base_url",
    "stt_model",
    "stt_base_url",
}


def _env_mapping() -> dict[str, str]:
    """Return the settings-field to env-var mapping for PATCH /settings.

    Thin wrapper over `server_settings_env_mapping()` (derived from
    `ServerSettingsUpdate`); kept as a named helper because the settings applier
    and `CommandService` reference it.
    """
    return server_settings_env_mapping()


# Settings that persist immediately but require a process restart to apply.
# Module-level constants (F9): built once at import rather than rebuilt on
# every request. The `_env_categories()` accessor is retained as the read path
# for `serialize_env_entries`. Treat the returned structures as read-only;
# callers only iterate / membership-test them.
_RESTART_REQUIRED_KEYS: frozenset[str] = frozenset({
    "redis_url",
    "redis_enabled",
    "postgres_uri",
    "nymeria_data_dir",
    "discord_bot_token",
    "discord_webhook_url",
    "telegram_bot_token",
    "telegram_default_chat_id",
    # The embedder is baked into each cached MemoryIndex at construction, and a
    # dimension change also needs `nymeria reembed`, so these need a restart.
    "embedding_provider",
    "embedding_model",
    "embedding_dimensions",
    # Captured by the Ticker at construction/start (poll_interval and the
    # executor's max_workers) or read off the Settings instance the Ticker
    # holds, which the applier's hot-reload never rebinds; without the flag a
    # hot PATCH answers "applied" while the running ticker keeps the old value.
    "ticker_poll_interval",
    "max_concurrent_autonomous",
    "todo_auto_archive_days",
    # Captured when the watchdog sweep and its ticker sub-loop are
    # constructed, and in Docker the sweep runs in the worker while this
    # PATCH lands in the API, so only a restart can ever apply them.
    "todo_staleness_minutes",
    "watchdog_interval_minutes",
    "watchdog_enabled",
    # Same split (#264): the trigger action-failure policy reads these
    # through get_settings(), which is lru_cached PER PROCESS. In Docker the
    # poll-driven fires happen in the WORKER while this PATCH lands in the
    # API, so a hot PATCH would apply to webhook fires and silently not to
    # polled ones.
    "trigger_failure_alert_after",
    "trigger_failure_pause_after",
    "trigger_failure_alert_cooldown_minutes",
    "trigger_busy_alert_after_minutes",
})


def _restart_required_keys() -> frozenset[str]:
    """Settings that persist immediately but require process restart to apply."""
    return _RESTART_REQUIRED_KEYS


_UNSET: Any = object()


def _restart_keys_moved(updates: dict[str, Any], before: Any) -> set[str]:
    """Boot-captured keys in ``updates`` whose value differs from ``before``.

    A caller may re-send a key at its current value (the settings GUI saves a
    whole tab at a time), and that moves nothing, so there is nothing for a
    restart to apply. A key ``before`` cannot answer for counts as moved: a
    false "restart" is an annoyance, a missing one leaves a save silently
    half-applied. ``before`` is the last LOADED settings, not what each
    subsystem captured at boot, so once a restart has been asked for, a later
    save that re-sends the same value does not ask again.
    """
    moved: set[str] = set()
    for key in _restart_required_keys() & set(updates):
        current = getattr(before, key, _UNSET)
        if current is _UNSET or current != updates[key]:
            moved.add(key)
    return moved


_ENV_CATEGORIES: dict[str, tuple[str, ...]] = {
    "LLM": (
        "llm_provider",
        "llm_model",
        "llm_background_model",
        "llm_background_base_url",
        "llm_fallback_models",
        "llm_temperature",
        "llm_max_tokens",
        "llm_top_p",
        "llm_top_k",
        "llm_frequency_penalty",
        "llm_presence_penalty",
        "llm_reasoning_effort",
        "llm_extended_thinking",
        "llm_thinking_display",
        "dynamic_tool_binding",
        "sequential_tool_execution",
        "hooks_enabled",
        "agent_command_access",
        "agent_command_access_threads",
        "llm_use_model_defaults",
        "llm_base_url",
        "llm_context_length",
        "llm_ollama_num_ctx",
        "llm_provider_route",
        "openai_api_mode",
        "llm_stream_max_retries",
        "llm_stream_retry_initial_delay",
        "llm_stream_retry_max_delay",
        "llm_fallback_hold_seconds",
        "llm_fallback_reclaim_interval_seconds",
        "llm_fallback_switch_mode",
        "llm_fallback_prompt_timeout_seconds",
        "llm_refusal_swap_mode",
        "cliproxy_management_url",
        "cliproxy_login_check_minutes",
    ),
    "API Keys": (
        "cliproxy_management_key",
        "openai_api_key",
        "openai_direct_api_key",
        "anthropic_api_key",
        "anthropic_direct_api_key",
        "openrouter_api_key",
        "embedding_api_key",
        "perplexity_api_key",
        "perplexity_search_model",
        "gemini_api_key",
        "gemini_direct_api_key",
    ),
    "Context": (
        "context_management",
        "compact_threshold",
        "compact_threshold_mode",
        "compact_threshold_tokens",
        "compact_keep_messages",
        "idle_compact_enabled",
        "idle_compact_after_seconds",
        "idle_compact_min_mode",
        "idle_compact_min_tokens",
        "idle_compact_min_pct",
        "idle_compact_cache_aware",
        "sliding_window_cycles",
        "global_memory_char_limit",
        "thread_memory_char_limit",
        "team_memory_char_limit",
        "memory_max_entries",
        "memory_value_max_chars",
    ),
    "System": (
        "log_level",
        "watchdog_enabled",
        "watchdog_interval_minutes",
        "user_timezone",
        "nymeria_data_dir",
        # Public browser base URL; OAuth auth_code providers cannot build a
        # redirect URL without it (its invisibility here caused a 74-day
        # Google Calendar outage: settable all along, advertised nowhere).
        "nymeria_public_url",
        "tool_timeout",
        "callable_wait_max_seconds",
        "nymeria_mcp_chat_wait_seconds",
        "tool_output_max_chars",
        "tool_timing_in_results",
        "agent_max_iterations",
        "lock_timeout",
    ),
    "Tasks": (
        "ticker_poll_interval",
        "max_concurrent_autonomous",
        "max_concurrent_interactive",
        "interactive_admission_wait_seconds",
        "todo_staleness_minutes",
        "todo_auto_archive_days",
        "trigger_failure_alert_after",
        "trigger_failure_pause_after",
        "trigger_failure_alert_cooldown_minutes",
        "trigger_busy_alert_after_minutes",
        "activity_retention_hours",
        "active_threads_window_minutes",
    ),
    "Voice": (
        "tts_provider",
        "tts_base_url",
        "tts_api_key",
        "tts_model",
        "tts_voice",
        "tts_output_format",
        "tts_speed",
        "stt_provider",
        "stt_base_url",
        "stt_api_key",
        "groq_api_key",
        "stt_model",
        "stt_language",
        "voice_default_thread_id",
    ),
    "Infrastructure": (
        "redis_url",
        "redis_enabled",
        "postgres_uri",
    ),
    "Discord": (
        "discord_bot_token",
        "discord_webhook_url",
    ),
    "Telegram": (
        "telegram_bot_token",
        "telegram_default_chat_id",
    ),
    "Twitch": (
        "twitch_client_id",
        "twitch_client_secret",
        "twitch_bot_access_token",
        "twitch_bot_refresh_token",
        "twitch_bot_user_id",
        "twitch_broadcaster_token",
        "twitch_broadcaster_refresh_token",
        "twitch_channel",
        "twitch_buffer_size",
        "twitch_pulse_enabled",
        "twitch_pulse_interval",
        "twitch_pulse_min_messages",
        "twitch_command_context_count",
        "twitch_chatlog_retention_days",
        "twitch_bot_role",
        "twitch_operator_logins",
        "twitch_listen_enabled",
        "twitch_listen_window_seconds",
        "twitch_listen_wake_words",
        "twitch_listen_diarize",
        "twitch_listen_stt_model",
        "twitch_listen_speakers",
        "twitch_reaction_check_seconds",
        "twitch_nymeria_user_id",
        "twitch_thread_id",
        "twitch_chat_commands",
        "twitch_whispers_enabled",
        "youtube_chat_enabled",
        "youtube_chat_poll_seconds",
    ),
    "Security bot": (
        "security_bot_nymeria_user_id",
        "security_bot_thread_id",
        "security_bot_analyst_tool",
        "security_bot_pulse_interval",
        "security_bot_alert_cooldown_seconds",
        "security_bot_max_lines",
        "security_bot_max_events",
        "security_bot_syslog_tcp_port",
        "security_bot_syslog_udp_port",
        "security_bot_syslog_allowed_senders",
        "security_bot_graph_sources",
        "security_bot_graph_poll_seconds",
        "security_bot_device_refresh_minutes",
        "security_bot_timezone",
        "security_bot_business_hours",
        "security_bot_allowlist_accounts",
        "security_bot_home_countries",
        "security_bot_learning_days",
        "security_bot_burst_destructive_count",
        "security_bot_burst_failed_login_count",
        "security_bot_silence_minutes",
        "security_bot_retention_days",
    ),
}


def _env_categories() -> dict[str, tuple[str, ...]]:
    """Return grouped admin environment entries for GET /settings/env."""
    return _ENV_CATEGORIES


def _fallback_model_list(value: Any) -> list[str]:
    """Return a normalized fallback model list for settings responses."""
    if value is None:
        return []
    if isinstance(value, str):
        raw_items = value.replace("\n", ",").split(",")
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        raw_items = [value]
    models: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        model = str(item or "").strip()
        if not model or model in seen:
            continue
        seen.add(model)
        models.append(model)
    return models


def _resolved_background_ref(settings: Any) -> Optional[str]:
    """The background model's effective ref for the GET response.

    The bare model when it rides the main provider, else ``provider:model``, so
    the per-thread Background quick-pick can fill provider and model directly.
    ``None`` when no background model is set.
    """
    from ...config.llm_providers import normalize_llm_provider
    from ...config.model_tiers import (
        BACKGROUND,
        BackgroundModelNotConfigured,
        resolve_role,
    )

    try:
        ref = resolve_role(BACKGROUND, settings)
    except BackgroundModelNotConfigured:
        return None
    if ref is None or not ref.model:
        return None
    if normalize_llm_provider(ref.provider) == normalize_llm_provider(
        getattr(settings, "llm_provider", "")
    ):
        return ref.model
    return f"{ref.provider}:{ref.model}"


def serialize_server_settings(settings: Any) -> ServerSettingsResponse:
    """Single source of truth for the server-settings read model.

    Shared by ``GET /settings`` and ``CommandBackendClient.get_settings`` so the
    HTTP and in-process command shapes cannot drift (the TurnExecutor two-shape
    invariant). This mirrors the write-side applier sharing already done by
    ``apply_server_settings_update`` / ``CommandBackendClient.update_settings``.
    The in-process caller dumps this with ``model_dump(mode="json")``, which
    equals the JSON the HTTP backends parse back from this same route.
    """
    return ServerSettingsResponse(
        llm_provider=settings.llm_provider,
        llm_model=settings.llm_model,
        llm_background_model=settings.llm_background_model,
        llm_background_base_url=settings.llm_background_base_url,
        llm_background_model_resolved=_resolved_background_ref(settings),
        llm_fallback_models=_fallback_model_list(settings.llm_fallback_models),
        llm_temperature=settings.llm_temperature,
        llm_max_tokens=settings.llm_max_tokens,
        llm_top_p=settings.llm_top_p,
        llm_top_k=settings.llm_top_k,
        llm_frequency_penalty=settings.llm_frequency_penalty,
        llm_presence_penalty=settings.llm_presence_penalty,
        llm_reasoning_effort=settings.llm_reasoning_effort,
        llm_extended_thinking=settings.llm_extended_thinking,
        llm_thinking_display=settings.llm_thinking_display,
        dynamic_tool_binding=settings.dynamic_tool_binding,
        sequential_tool_execution=settings.sequential_tool_execution,
        hooks_enabled=settings.hooks_enabled,
        agent_command_access=settings.agent_command_access,
        agent_command_access_threads=settings.agent_command_access_threads,
        llm_use_model_defaults=settings.llm_use_model_defaults,
        llm_base_url=settings.llm_base_url,
        llm_context_length=settings.llm_context_length,
        llm_ollama_num_ctx=settings.llm_ollama_num_ctx,
        llm_provider_route=settings.llm_provider_route,
        openai_api_mode=settings.openai_api_mode,
        llm_stream_max_retries=settings.llm_stream_max_retries,
        llm_stream_retry_initial_delay=settings.llm_stream_retry_initial_delay,
        llm_stream_retry_max_delay=settings.llm_stream_retry_max_delay,
        llm_fallback_hold_seconds=settings.llm_fallback_hold_seconds,
        llm_fallback_reclaim_interval_seconds=settings.llm_fallback_reclaim_interval_seconds,
        llm_fallback_switch_mode=settings.llm_fallback_switch_mode,
        llm_fallback_prompt_timeout_seconds=settings.llm_fallback_prompt_timeout_seconds,
        llm_refusal_swap_mode=settings.llm_refusal_swap_mode,
        context_management=settings.context_management,
        compact_threshold=settings.compact_threshold,
        compact_threshold_mode=settings.compact_threshold_mode,
        compact_threshold_tokens=settings.compact_threshold_tokens,
        compact_keep_messages=settings.compact_keep_messages,
        idle_compact_enabled=settings.idle_compact_enabled,
        idle_compact_after_seconds=settings.idle_compact_after_seconds,
        idle_compact_min_mode=settings.idle_compact_min_mode,
        idle_compact_min_tokens=settings.idle_compact_min_tokens,
        idle_compact_min_pct=settings.idle_compact_min_pct,
        idle_compact_cache_aware=settings.idle_compact_cache_aware,
        sliding_window_cycles=settings.sliding_window_cycles,
        tool_output_max_chars=settings.tool_output_max_chars,
        tool_timeout=settings.tool_timeout,
        callable_wait_max_seconds=settings.callable_wait_max_seconds,
        tool_timing_in_results=settings.tool_timing_in_results,
        global_memory_char_limit=settings.global_memory_char_limit,
        thread_memory_char_limit=settings.thread_memory_char_limit,
        team_memory_char_limit=settings.team_memory_char_limit,
        memory_max_entries=settings.memory_max_entries,
        memory_value_max_chars=settings.memory_value_max_chars,
        agent_max_iterations=settings.agent_max_iterations,
        user_timezone=settings.user_timezone,
        log_level=settings.log_level,
        watchdog_enabled=settings.watchdog_enabled,
        watchdog_interval_minutes=settings.watchdog_interval_minutes,
        todo_staleness_minutes=settings.todo_staleness_minutes,
        activity_retention_hours=settings.activity_retention_hours,
        dream_default_min_interval_hours=settings.dream_default_min_interval_hours,
        dream_default_min_idle_minutes=settings.dream_default_min_idle_minutes,
        dream_default_min_turns_since_last=settings.dream_default_min_turns_since_last,
        dream_default_model=settings.dream_default_model,
        tts_provider=settings.tts_provider,
        tts_base_url=settings.tts_base_url,
        tts_model=settings.tts_model,
        tts_voice=settings.tts_voice,
        tts_output_format=settings.tts_output_format,
        tts_speed=settings.tts_speed,
        stt_provider=settings.stt_provider,
        stt_base_url=settings.stt_base_url,
        stt_model=settings.stt_model,
        stt_language=settings.stt_language,
        voice_default_thread_id=settings.voice_default_thread_id,
        embedding_provider=settings.embedding_provider,
        embedding_model=settings.embedding_model,
        embedding_dimensions=settings.embedding_dimensions,
        embedding_base_url=settings.embedding_base_url,
        embedding_input_type=settings.embedding_input_type,
        rag_retrieval_mode=settings.rag_retrieval_mode,
        rag_embed_tool_results=settings.rag_embed_tool_results,
        rag_rerank_enabled=settings.rag_rerank_enabled,
        rag_rerank_provider=settings.rag_rerank_provider,
        rag_rerank_model=settings.rag_rerank_model,
    )


def serialize_env_entries(settings: Any) -> dict:
    """Single source of truth for the masked env-var read model.

    Shared by ``GET /settings/env`` and ``CommandBackendClient.get_env_vars`` so
    the HTTP and in-process command shapes cannot drift (the TurnExecutor
    two-shape invariant), mirroring ``serialize_server_settings``. Secrecy is the
    suffix-aware ``is_secret_setting_key`` (NOT the allowlist-only
    ``SECRET_SETTING_KEYS`` membership), so a suffix-style secret like ``groq_api_key``
    is masked on both paths; labels come from the canonical
    ``server_settings_env_mapping`` (not a naive ``key.upper()`` that mislabels
    the divergent S3 fields).
    """
    env_name_map = server_settings_env_mapping()
    entries = []
    for category, keys in _env_categories().items():
        for key in keys:
            if key in HIDDEN_CONFIG_SETTINGS:
                continue
            val = getattr(settings, key, None)
            env_var = env_name_map.get(key, key.upper())
            is_secret = is_secret_setting_key(key)
            display_val = None
            if val is not None:
                display_val = mask_secret_value(str(val)) if is_secret else str(val)
            entries.append({
                "name": key,
                "env_var": env_var,
                "value": display_val,
                "is_set": val is not None and str(val) != "",
                "is_secret": is_secret,
                "category": category,
            })
    return {"entries": entries}


def serialize_env_var(
    settings: Any, key: str, *, reveal: bool, actor: str = "?"
) -> dict:
    """Single source of truth for the single-env-var read model.

    Shared by ``GET /settings/env/{key}`` and
    ``CommandBackendClient.get_env_var`` (the two-shape invariant, mirroring
    ``serialize_env_entries``; the prior in-process copy skipped masking and
    mislabeled with a naive ``key.upper()``). Unset and unknown are DIFFERENT
    answers: a real settings field that is unset returns ``value: None``, and
    only hidden or nonexistent keys 404. Conflating them made /env get report
    "Unknown variable" for the unset NYMERIA_PUBLIC_URL the 2026-08 OAuth
    outage turned on. Known-ness is judged against the ``Settings`` model
    fields ONLY, never an attribute probe: ``hasattr`` also answers True for
    BaseModel methods, and ``GET /settings/env/model_dump`` would then return
    the full Settings repr, every secret unmasked and unaudited, labeled
    ``is_secret: false``. Env-var spellings (``NYMERIA_PUBLIC_URL``, the
    divergent S3 names) resolve through the same mapping ``/env set`` uses.
    """
    resolved = resolve_settings_field_name(key)
    if resolved in HIDDEN_CONFIG_SETTINGS:
        raise HTTPException(status_code=404, detail=f"Unknown setting: {key}")
    if resolved not in Settings.model_fields:
        raise HTTPException(status_code=404, detail=f"Unknown setting: {key}")
    val = getattr(settings, resolved, None)

    is_secret = is_secret_setting_key(resolved)
    if val is None:
        display_val = None
    elif is_secret and not reveal:
        display_val = mask_secret_value(str(val))
    else:
        display_val = str(val)

    if is_secret and reveal and val is not None:
        logger.warning(
            "Admin %s revealed plaintext value of secret setting %s",
            actor,
            resolved,
        )

    return {
        "name": resolved,
        "env_var": server_settings_env_mapping().get(resolved, resolved.upper()),
        "value": display_val,
        "is_secret": is_secret,
    }


def _sync_updated_env_vars(produced: Sequence[tuple[str, str]]) -> None:
    """Export the env vars THIS update wrote into ``os.environ``.

    Needed because ``os.environ`` outranks the dotenv source in
    ``Settings.settings_customise_sources``: without this, a value already in
    the process would shadow the line just written, and the hot-reloaded
    Settings would keep serving the old one.

    ``produced`` carries values already run through ``format_env_value``, which
    quotes special-character values and escapes line breaks (#156), so each is
    decoded via ``parse_env_value`` on the way in, exactly as python-dotenv
    decodes the file at the next reload or boot. Otherwise the env source
    would feed Settings a value wrapped in literal quotes, or holding
    backslash-n text where the file reads back a newline.

    Scoped to what this request changed, never the whole merged file (#299).
    A file key the caller did not name has no stale-shadow problem to solve,
    and exporting it writes PROCESS-WIDE state the request was never asked to
    touch: os.environ is read directly (not only through Settings) by tool and
    provider code, it is never garbage-collected, and the graph rebuild,
    ``restart_required``, the ``updated`` list and the #157 agent-write owner
    alert all key off the named fields, so a wide export lands changes none of
    them account for.

    This export is now the ONLY way a file value reaches the reloaded
    ``Settings``. It used to be half the story: the dotenv source sat under the
    env source and FILLED GAPS, so a file key absent from ``os.environ`` (added
    to the file after startup, blank there, or popped by ``run.py``'s slim/fat
    pins) reached the reloaded Settings no matter how this export was scoped.
    #302 closed that by dropping ``env_file`` from ``Settings.model_config``:
    the files are materialized into ``os.environ`` once at boot, so a running
    process is authoritative and a reload is deterministic. Applying a
    config-file edit is now an explicit act, ``POST /settings/reload`` or a
    restart (``api/routers/system.py::restart_api_process`` re-merges the dotenv
    files over the inherited environment for the restart case).
    """
    for key, formatted_value in produced:
        os.environ[key] = parse_env_value(formatted_value)


def _clear_settings_cache(get_settings_fn: Callable[[], Any]) -> None:
    cache_clear = getattr(get_settings_fn, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()


# Settings whose change requires rebuilding the agent's compiled graph: the LLM
# parameters, tool-binding, and the provider credentials baked into the model client.
# Shared by both update paths so they can never trigger different rebuilds.
_LLM_FIELDS = frozenset(
    {
        "llm_provider",
        "llm_model",
        "llm_fallback_models",
        "llm_temperature",
        "llm_max_tokens",
        "llm_top_p",
        "llm_top_k",
        "llm_frequency_penalty",
        "llm_presence_penalty",
        "llm_reasoning_effort",
        "llm_extended_thinking",
        "llm_thinking_display",
        "dynamic_tool_binding",
        "llm_use_model_defaults",
        "llm_base_url",
        "llm_context_length",
        "llm_ollama_num_ctx",
        "llm_provider_route",
        "openai_api_mode",
        "llm_stream_max_retries",
        "llm_stream_retry_initial_delay",
        "llm_stream_retry_max_delay",
        "llm_fallback_hold_seconds",
        # The consent modes + prompt timeout bake into the per-thread decision
        # callback closure at LLMConfig build, so changing them must rebuild.
        "llm_fallback_switch_mode",
        "llm_fallback_prompt_timeout_seconds",
        "llm_refusal_swap_mode",
    }
)
_LLM_CREDENTIAL_FIELDS = frozenset(
    {
        "anthropic_api_key",
        "anthropic_direct_api_key",
        "openai_api_key",
        # An LLM-route credential since the antigravity native route
        # (catalog key_setting, 2026-08-07), not just a media-tools key.
        "gemini_api_key",
        "openrouter_api_key",
        # The generic slot (routed to the selected provider's declared key var)
        # is a credential change like the four above: the key is baked into the
        # model client at graph build, so it must trigger a rebuild too.
        "llm_api_key",
    }
)


def _llm_api_key_env_var(provider: str) -> str | None:
    """The env var the generic ``llm_api_key`` slot writes for ``provider``.

    Mirrors the CLI wizard finalize: the FIRST entry of the spec's
    ``api_key_env_vars`` (e.g. GROQ_API_KEY, or ANTHROPIC_DIRECT_API_KEY for
    anthropic). None when the provider is unknown or declares no key slot.
    """
    spec = get_llm_provider_spec(provider)
    if spec is None or not spec.api_key_env_vars:
        return None
    return spec.api_key_env_vars[0]
# tool_timeout is captured into SafeToolNode at graph build, so a hot PATCH must
# rebuild the graph (otherwise the cached kill-timeout drifts from settings; the
# claude_code tool's inline-vs-detach budget depends on the two staying in
# sync). A callable-thread wait is bounded separately (callable_wait_max_seconds,
# read per call) and declares its own kill timeout to the node.
_GRAPH_REBUILD_FIELDS = (
    _LLM_FIELDS | {"tool_output_max_chars", "tool_timeout"} | _LLM_CREDENTIAL_FIELDS
)


def _refuse_container_pinned_keys(produced: list[tuple[str, str]]) -> None:
    """Refuse a write to a key the container shape pins, before anything lands.

    Only while a runtime settings file is configured (the container shapes):
    there a saved value would be ignored at the next boot, and before that fix
    it would have outlived every recreate (#254 review). Elsewhere these keys
    stay writable as before, restart-required.
    """
    from ...config.settings import CONTAINER_PINNED_KEYS, runtime_settings_file

    if runtime_settings_file() is None:
        return
    pinned = sorted({key for key, _value in produced if key in CONTAINER_PINNED_KEYS})
    if pinned:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{', '.join(pinned)} is fixed by this deployment's container "
                "configuration (the compose file's environment block), so a "
                "value saved here would be ignored. Change it there and "
                "recreate the containers. No changes were applied."
            ),
        )


def _format_env_pairs(pairs: Sequence[tuple[str, str, Any]]) -> list[tuple[str, str]]:
    """Format ``(field, env var, value)`` for the env file; 400 when any cannot be stored.

    Runs before anything is written, all or nothing like the unknown-key and
    invalid-value refusals, and names every refused field at once. The detail
    says what is wrong (``EnvValueError``'s message) and never echoes the value,
    which may be a secret (#156).
    """
    produced: list[tuple[str, str]] = []
    problems: list[str] = []
    for field, env_var, value in pairs:
        try:
            produced.append((env_var, format_env_value(value)))
        except EnvValueError as exc:
            problems.append(f"{field}: {exc}")
    if problems:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid value{'s' if len(problems) > 1 else ''}: "
                f"{'; '.join(problems)}. No changes were applied."
            ),
        )
    return produced


def apply_server_settings_update(
    updates: ServerSettingsUpdate,
    *,
    settings: Settings,
    agent: Any,
    get_settings_fn: Callable[[], Any],
) -> dict:
    """Persist a settings update to the env file and hot-reload it in place.

    The single canonical path shared by `PATCH /settings` and
    `CommandService.update_settings`: filter the update (honoring nullable settings
    that were explicitly cleared), overlay the changed keys onto the env file via the
    shared atomic-0600 writer (`config/env_file.py`), sync `os.environ`, clear the
    settings cache, re-bind the agent, rebuild the agent graph when an LLM / tool /
    credential field changed, and report whether a restart is still required. Returns
    the response dict both callers send back.
    """
    # Retired keys an older client still sends are dropped, not rejected
    # (RETIRED_SETTING_KEYS): the rest of that client's save applies.
    retired = sorted(k for k in (updates.model_extra or {}) if k in RETIRED_SETTING_KEYS)
    if retired:
        updates = updates.model_copy()
        for key in retired:
            (updates.model_extra or {}).pop(key, None)
        logger.info("Ignoring retired setting(s) in update: %s", ", ".join(retired))

    # Unknown keys land in model_extra (the schema's extra="allow" exists for
    # exactly this) and reject the WHOLE update: a partial apply would report
    # success while dropping the caller's real intent, the same lie the
    # extra="ignore" default told for 74 days about NYMERIA_PUBLIC_URL.
    unknown = sorted((updates.model_extra or {}).keys())
    if unknown:
        env_names = server_settings_env_mapping()
        suggestions: list[str] = []
        for key in unknown:
            for match in difflib.get_close_matches(
                key.lower(), list(ServerSettingsUpdate.model_fields), n=2, cutoff=0.6
            ):
                label = (
                    f"{match} ({env_names[match]})" if match in env_names else match
                )
                if label not in suggestions:
                    suggestions.append(label)
        plural = "s" if len(unknown) > 1 else ""
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown setting{plural}: {', '.join(unknown)}.{hint}"
                " No changes were applied."
            ),
        )

    env_path = get_env_write_path(settings.project_root)
    env_mapping = _env_mapping()
    dumped_updates = updates.model_dump()
    explicitly_set = updates.model_fields_set
    updates_dict = {
        k: v
        for k, v in dumped_updates.items()
        if v is not None
        or (k in _CLEARABLE_NULL_SETTINGS and k in explicitly_set)
    }

    # The generic llm_api_key slot has no fixed env var (VIRTUAL_UPDATE_FIELDS):
    # route it to the declared key var of the provider being configured, the same
    # var the CLI wizard finalize writes. Resolved against the update's provider
    # when the caller switches provider and key together (the normal GUI flow),
    # falling back to the currently configured provider for a key-only rotation;
    # `llm_api_key_provider` names another one outright, so its key can be saved
    # before anything switches to it.
    extra_env_pairs: list[tuple[str, str, Any]] = []
    key_provider = str(updates_dict.pop("llm_api_key_provider", None) or "").strip()
    llm_api_key = (updates_dict.get("llm_api_key") or "").strip()
    if "llm_api_key" in updates_dict and not llm_api_key:
        updates_dict.pop("llm_api_key")
    elif llm_api_key:
        target_provider = (
            key_provider or updates_dict.get("llm_provider") or settings.llm_provider
        )
        key_env_var = _llm_api_key_env_var(target_provider)
        if not key_env_var:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Provider '{target_provider}' does not declare an API key "
                    "slot, so llm_api_key cannot be stored for it."
                ),
            )
        extra_env_pairs.append(("llm_api_key", key_env_var, llm_api_key))

    if not updates_dict:
        return {
            "message": "No updates provided",
            "updated": [],
            "restart_required": False,
            "warnings": [],
        }

    # Validate every value against the REAL Settings field (range, length, and
    # type constraints) BEFORE anything is written. ServerSettingsUpdate fields
    # do not mirror the Settings constraints, and the env write precedes the
    # hot-reload, so without this gate an out-of-range value (e.g.
    # twitch_buffer_size=10 against ge=50) persists to the env file and then
    # EVERY get_settings() raises, bricking the API across restarts until the
    # file is hand-edited. Reject at the choke point instead.
    _validate_against_settings_fields(updates_dict)

    # Overlay only the changed keys onto the existing file, preserving untouched
    # lines, comments, and the secrets key, via the shared atomic 0600 writer the
    # offline `nymeria init` finalize also uses. The formatter quotes special-char
    # values (plain alnum values, the common case, stay unquoted) and keeps
    # every value on one line; a value no line can hold (#156) is refused here,
    # still before the write, and the key slot is formatted with the rest.
    produced = _format_env_pairs(
        [
            (name, env_mapping[name], value)
            for name, value in updates_dict.items()
            if name in env_mapping
        ]
        + extra_env_pairs
    )
    _refuse_container_pinned_keys(produced)
    write_env_file(env_path, produced, merge=True)
    _sync_updated_env_vars(produced)

    _clear_settings_cache(get_settings_fn)
    new_settings = get_settings_fn()
    logger.info(
        "[SETTINGS] After hot-reload: TTS_PROVIDER=%s, STT_PROVIDER=%s, "
        "env TTS_PROVIDER=%s",
        new_settings.tts_provider,
        new_settings.stt_provider,
        os.environ.get("TTS_PROVIDER"),
    )

    agent.settings = new_settings

    rebuild = _GRAPH_REBUILD_FIELDS & set(updates_dict.keys())
    if rebuild:
        agent._rebuild_default_graphs()
        logger.info("Hot-reloaded graph settings: %s", rebuild)

    needs_restart = bool(_restart_keys_moved(updates_dict, settings))
    warnings: list[str] = []
    public_url = updates_dict.get("nymeria_public_url")
    if isinstance(public_url, str) and public_url.strip():
        warnings.extend(_public_url_warnings(public_url.strip()))
    return {
        "message": "Settings updated and applied" + (
            " (some changes require /restart api to take effect)"
            if needs_restart
            else ""
        ),
        "updated": list(updates_dict.keys()),
        "restart_required": needs_restart,
        "warnings": warnings,
    }


def _settings_file_env_key(key: str) -> tuple[str, str, bool]:
    """``(field name, env var name, known)`` for a user-typed key; 400 when malformed.

    The same spelling rule as ``/settings set`` (field names and env-var names
    both resolve, case-folded), mapped to the env-var name the file holds. A
    key that is no Settings field passes through upper-cased: a stale line
    still reaches every child process's environment, so it is clearable too.
    ``known`` is whether it names a real setting; callers echo an unknown key
    back only once the file has shown it is a real line, because a well-shaped
    unknown key may still be a pasted value (an `nym_...` account token). The
    malformed-key rejection never echoes the input at all.
    """
    raw = (key or "").strip()
    field = resolve_settings_field_name(raw)
    mapping = server_settings_env_mapping()
    env_name = mapping.get(field) or raw.upper()
    if not is_env_key_name(env_name):
        raise HTTPException(status_code=400, detail=SETTING_KEY_MALFORMED_DETAIL)
    known = field in mapping or field in Settings.model_fields
    return field, env_name, known


def clear_server_setting(
    key: str,
    *,
    settings: Settings,
    agent: Any,
    get_settings_fn: Callable[[], Any],
    blocked_settings: frozenset[str] = frozenset(),
) -> dict:
    """Remove ``key`` from the runtime settings file and restore its other value.

    The one clear path (#434), shared by ``DELETE /settings/env/{key}`` and
    ``CommandBackendClient.clear_setting``. On the container shapes a value
    saved in the app lives in the runtime settings file, which loads last and
    beats the `.env.docker` value the wizard wrote; this is how a user takes
    the app's copy back out without a host shell. Every line for the key goes
    (the shared atomic 0600 writer, comments and other lines kept), the process
    value returns to its boot baseline (or unset when nothing else sets it),
    and the agent is re-bound with the graph rebuilt for an LLM field, the same
    tail as :func:`apply_server_settings_update`.

    Refusals change nothing: a malformed key (400), a shape with no runtime
    file, where the app's own config file IS the settings and nothing shadows
    it (400), a gate setting from an agent turn (403, #157), a key the file
    does not hold (404), and a restore that would leave an invalid value from
    elsewhere (400, rolled back before the file is touched). A container-pinned
    key's dead line is removed without touching its value. The response names
    the key and where its value now comes from, never a value.
    """
    from dotenv import dotenv_values

    from ...config.secret_keys import direct_key_slot
    from ...config.settings import (
        CONTAINER_PINNED_KEYS,
        RuntimeSettingsReadError,
        remove_runtime_settings_keys,
        restore_runtime_settings_baseline,
        runtime_settings_file,
    )

    field, env_name, known = _settings_file_env_key(key)
    runtime = runtime_settings_file()
    write_path = get_env_write_path(settings.project_root)
    if runtime is None or write_path != runtime:
        raise HTTPException(
            status_code=400,
            detail=(
                f"This install saves settings changed in the app to {write_path} "
                "itself, so nothing there overrides another file and there is "
                "nothing to clear. Use /settings set to change a value."
            ),
        )
    if field in blocked_settings:
        raise HTTPException(
            status_code=403,
            detail=(
                f"{field} controls the gating machinery and cannot be changed "
                "from an agent turn. Nothing was changed. Ask the user to run "
                "this command themselves."
            ),
        )

    def _saved_in_file() -> bool:
        try:
            return runtime.is_file() and dotenv_values(runtime).get(env_name) is not None
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Could not read {runtime}. Nothing was changed.",
            ) from exc

    if not _saved_in_file():
        name = env_name if known else "That key"
        raise HTTPException(
            status_code=404,
            detail=f"{name} is not saved in the app ({runtime}); nothing to clear.",
        )

    pinned = env_name in CONTAINER_PINNED_KEYS
    had_value = env_name in os.environ
    old_value = os.environ.get(env_name)

    def _rollback() -> None:
        if had_value and old_value is not None:
            os.environ[env_name] = old_value
        else:
            os.environ.pop(env_name, None)
        _clear_settings_cache(get_settings_fn)

    # Process half first, validated BEFORE the file changes: the value set
    # elsewhere may itself be invalid (the app's copy was masking it), and a
    # process that cannot build its settings answers 500 to everything.
    restored = None if pinned else restore_runtime_settings_baseline(env_name)
    try:
        _clear_settings_cache(get_settings_fn)
        new_settings = get_settings_fn()
    except Exception as exc:  # noqa: BLE001 - re-raised below, never swallowed
        _rollback()
        if not isinstance(exc, ValidationError):
            raise
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ())) or env_name
        raise HTTPException(
            status_code=400,
            detail=(
                f"Clearing {env_name} would leave an invalid value for {loc} set "
                f"elsewhere: {first.get('msg', 'invalid value')}. Nothing was "
                "changed; fix that value first."
            ),
        ) from exc

    # The file half is the config layer's, shared with the wizard's
    # in-container clear (#435), so the two cannot drift. A read failure there
    # before its write (the file changed since the check above) is the same
    # 400 as that check; a failed write is a plain OSError (a 500), nothing
    # replaced. A failed re-read after the write raises nothing: the replace
    # landed, so this process follows the file rather than rolling back.
    try:
        removal = remove_runtime_settings_keys([env_name])[env_name]
    except RuntimeSettingsReadError as exc:
        _rollback()
        raise HTTPException(
            status_code=400,
            detail=f"Could not read {runtime}. Nothing was changed.",
        ) from exc
    except BaseException:
        _rollback()
        raise
    if removal == "unparsable":
        # A line the shared writer does not parse (`export KEY=...`, written
        # by hand on the host): saying "cleared" here would be a lie.
        _rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                f"The {env_name} line in {runtime} is not in KEY=value form, so "
                "it could not be removed here. Remove it on the host, then "
                "restart."
            ),
        )

    agent.settings = new_settings
    if field in _GRAPH_REBUILD_FIELDS:
        agent._rebuild_default_graphs()
        logger.info("Cleared graph setting from the runtime settings file: %s", field)

    is_field = field in Settings.model_fields
    # The reload path's rule: the curated PATCH register, plus any field no
    # settings write can reach (CORS, the database), which nothing was ever
    # designed to hot-apply. A pinned line never moved the value, so there is
    # nothing for a restart to apply.
    needs_restart = not pinned and (
        field in _restart_required_keys()
        or (is_field and field not in server_settings_env_mapping())
    )
    credential = is_secret_setting_key(env_name)
    slot = direct_key_slot(env_name) if credential else None
    if pinned:
        source = "pinned"
        message = (
            f"Removed the {env_name} line from the app's saved settings "
            f"({runtime}). The container configuration fixes its value, so "
            "nothing else changed."
        )
    else:
        source = "elsewhere" if restored else "unset"
        message = f"Cleared {env_name} from the app's saved settings ({runtime}). " + (
            "It now uses the value set elsewhere (for example in .env.docker)."
            if restored
            else "Nothing else sets it, so it is now unset."
        )
    if credential:
        message += (
            " The saved key is gone; if it was a real key you still need, save it "
            f"again with /settings set {slot} <key>."
            if slot
            else " The saved key is gone."
        )
    if needs_restart:
        message += " (restart required to take effect: /restart api)"
    logger.info("Cleared %s from the runtime settings file (now %s)", env_name, source)
    return {
        "message": message,
        "cleared": env_name,
        "field": field if is_field else None,
        "updated": [field] if is_field else [],
        "source": source,
        "credential": credential,
        "direct_slot": slot,
        "restart_required": needs_restart,
    }


def reload_settings_from_env_files(
    *,
    settings: Settings,
    agent: Any,
    get_settings_fn: Callable[[], Any],
    blocked_settings: frozenset[str] = frozenset(),
) -> dict:
    """Re-read the deployment's env files and apply whatever changed.

    The supported way to pick up an out-of-band config-file edit without
    restarting. A running process is authoritative (#302): the files are
    materialized into ``os.environ`` once at boot and never consulted again, so
    an edit does nothing at all until something asks for it. This is that ask,
    and the asking is the point: the previous shape applied file edits by
    accident, partially, on whatever unrelated request happened to clear the
    settings cache next.

    The same apply pipeline as :func:`apply_server_settings_update` minus the
    write: reload the files (registered shape pins re-applied, so slim's removed
    ``REDIS_URL`` cannot come back), clear the settings cache, re-bind the
    agent, rebuild the graph when an LLM/tool/credential field moved, and report
    ``restart_required`` for the boot-captured keys.

    The response names WHICH fields moved and never their values: this reads a
    file holding provider credentials and the credential-vault key.

    TRANSACTIONAL, which the write path does not have to be. `PATCH /settings`
    validates values it was handed BEFORE writing anything; a reload cannot,
    because it does not know what the file says until it has read it into the
    process. So it reads, then either commits or rolls the environment back:

    - An invalid value would otherwise brick the deployment. Every
      `get_settings()` raises once a bad value is in the environment, including
      the one behind `verify_api_key`, so the API would answer 500 to
      everything and neither this endpoint nor `/restart api` could be reached
      to undo it. Measured with `TWITCH_BUFFER_SIZE=10` against its `ge=50`.
    - `blocked_settings` is the #157 carve-out (`AGENT_WRITE_BLOCKED_SETTINGS`),
      passed by the command layer when the caller is not a human. Env files sit
      outside the file-tool secrets denylist, so without this an agent could
      write `HOOKS_ENABLED=false` and apply it here, routing around the block
      that stops it doing so via `/settings set`.

    A caller that does not know what changed until after the reload cannot gate
    beforehand, so the gate runs on the computed diff and reverts.

    One thing it deliberately does NOT do: a key REMOVED from the file keeps
    its current value. `load_dotenv` only sets what it finds, and so does the
    restart's own re-merge, so removal is not an expressible edit either way.
    """
    # Enumerate over the Settings CONTRACT, not over whatever object was
    # injected: the field set is what "a server setting" means, and a missing
    # attribute reads as None on both sides, so it can never look like a change.
    field_names = tuple(Settings.model_fields)
    before = {name: getattr(settings, name, None) for name in field_names}
    environ_before = dict(os.environ)
    # The load also records what each file set (the #434 baseline); a
    # rolled-back load must not leave that record describing values it undid.
    loading_before = env_loading_state()

    def _rollback() -> None:
        os.environ.clear()
        os.environ.update(environ_before)
        restore_env_loading_state(loading_before)
        _clear_settings_cache(get_settings_fn)

    loaded = load_env_files_into_environ(settings.project_root, force=True)

    try:
        _clear_settings_cache(get_settings_fn)
        new_settings = get_settings_fn()
    except Exception as exc:  # noqa: BLE001 - re-raised below, never swallowed
        # Broad on purpose: the failure mode being prevented is a process left
        # unable to build its own settings, so ANY failure here has to restore
        # the environment before it propagates. A bad value is the expected
        # case and answers 400; anything else is a genuine fault and keeps its
        # own traceback, now on a process that still works.
        _rollback()
        if not isinstance(exc, ValidationError):
            raise
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "a setting"
        raise HTTPException(
            status_code=400,
            detail=(
                f"The config files hold an invalid value for {field}: "
                f"{first.get('msg', 'invalid value')}. Nothing was applied; "
                "fix the file and reload again."
            ),
        ) from exc

    changed = sorted(
        name
        for name in field_names
        if getattr(new_settings, name, None) != before[name]
    )

    refused = blocked_settings & set(changed)
    if refused:
        _rollback()
        raise HTTPException(
            status_code=403,
            detail=(
                f"Reloading would change {', '.join(sorted(refused))}, which "
                "control the gating machinery and cannot be changed from an "
                "agent turn. Nothing was applied. Ask the user to reload."
            ),
        )

    agent.settings = new_settings

    rebuild = _GRAPH_REBUILD_FIELDS & set(changed)
    if rebuild:
        agent._rebuild_default_graphs()
        logger.info("Reloaded graph settings from the env files: %s", rebuild)

    # Wider than the PATCH register, deliberately. `_RESTART_REQUIRED_KEYS` was
    # curated for the ~600 keys a PATCH can write; a reload can move ANY
    # Settings field, including ones no settings write can reach (`api_port`,
    # `database_backend`, `sqlite_path`, CORS). Nothing was ever designed to
    # hot-apply those, so a reload that moves one has to say restart.
    changed_set = set(changed)
    patchable = set(server_settings_env_mapping())
    needs_restart = bool(
        (_restart_required_keys() & changed_set) or (changed_set - patchable)
    )
    file_count = len(loaded)
    if not changed:
        message = f"Reloaded {file_count} env file(s); no settings changed"
    else:
        message = (
            f"Reloaded {file_count} env file(s); {len(changed)} setting(s) changed"
            + (
                " (some changes require /restart api to take effect)"
                if needs_restart
                else ""
            )
        )
    return {
        "message": message,
        "changed": changed,
        "files": [str(path) for path in loaded],
        "restart_required": needs_restart,
    }


def _validate_against_settings_fields(updates_dict: dict) -> None:
    """400 when a value violates the Settings model's own field constraints.

    The applier's counterpart to the unknown-key rejection: unknown keys and
    invalid values both fail loudly BEFORE the env write. Virtual fields
    (llm_api_key) and any key without a Settings twin are skipped; None values
    only reach here for _CLEARABLE_NULL_SETTINGS entries, whose Settings
    fields are Optional by construction.
    """
    from typing import Annotated

    from pydantic import TypeAdapter, ValidationError

    problems: list[str] = []
    for key, value in updates_dict.items():
        field = Settings.model_fields.get(key)
        if field is None:
            continue
        try:
            TypeAdapter(Annotated[field.annotation, field]).validate_python(value)
        except ValidationError as exc:
            first = exc.errors()[0]
            problems.append(f"{key}: {first.get('msg', 'invalid value')}")
    if problems:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid value{'s' if len(problems) > 1 else ''}: "
                f"{'; '.join(problems)}. No changes were applied."
            ),
        )


def _public_url_warnings(value: str) -> list[str]:
    """Advisory checks for a freshly set public base URL (warn, never block).

    OAuth auth_code redirect URLs are built from this value, so a mangled one
    breaks every provider that needs it. The concrete failure this guards:
    pasting a URL out of an email client whose rewriter (Outlook Safe Links,
    Proofpoint urldefense) wrapped the real site in a tracking redirector.
    """
    from urllib.parse import parse_qs, urlsplit

    unparseable = [
        f"'{value}' does not look like an http(s) URL; OAuth redirect URLs"
        " built from it will not work."
    ]
    try:
        # urlsplit raises on some malformed inputs (e.g. an unclosed IPv6
        # bracket); a helper whose job is judging pasted junk must never
        # crash on it, especially since it runs after the value is applied.
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
    except ValueError:
        return unparseable
    if parts.scheme not in ("http", "https") or not host:
        return unparseable
    if host == "safelinks.protection.outlook.com" or host.endswith(
        ".safelinks.protection.outlook.com"
    ):
        message = (
            "This looks like an Outlook Safe Links wrapper, not the real site URL."
        )
        candidate = (parse_qs(parts.query).get("url") or [""])[0]
        if candidate:
            message += (
                f" The wrapped destination is {candidate}; you probably want"
                " that value instead."
            )
        return [message]
    if host in ("urldefense.com", "urldefense.proofpoint.com") or host.endswith(
        (".urldefense.com", ".urldefense.proofpoint.com")
    ):
        return [
            "This looks like a Proofpoint urldefense wrapper, not the real site"
            " URL; unwrap it before relying on OAuth redirects."
        ]
    return []



def _normalize_openai_test_base_url(
    provider: str,
    base_url: str | None,
    *,
    provider_route: str | None = None,
) -> str:
    provider = normalize_llm_provider(provider)
    if not base_url:
        resolved = resolve_provider_base_url(
            provider,
            provider_route=provider_route,
        )
        if resolved:
            return resolved
        if provider == "openrouter":
            return "https://openrouter.ai/api/v1"
        return "https://api.openai.com/v1"

    clean = base_url.strip()
    if provider == "openai":
        return cliproxy_base_url_with_v1(clean)
    return clean.rstrip("/")




async def _post_llm_test_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> None:
    request_headers = {
        "Content-Type": "application/json",
        **headers,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(url, headers=request_headers, json=payload)
        response.raise_for_status()


async def _test_llm_provider_config(
    request: LLMProviderTestRequest,
    settings: Settings | None = None,
    vault: Any | None = None,
    owner_user_id: str | None = None,
) -> LLMProviderTestResponse:
    provider = normalize_llm_provider(request.llm_provider)
    model = request.llm_model
    api_key = request.api_key.get_secret_value() if request.api_key else None
    base_url = request.llm_base_url
    provider_route = resolve_provider_route(
        provider,
        route_override=request.provider_route,
        global_route=getattr(settings, "llm_provider_route", None) if settings else None,
    )
    openai_api_mode = request.openai_api_mode or "chat_completions"

    if not api_key:
        credential = get_llm_provider_credential(
            provider, vault=vault, owner_user_id=owner_user_id,
        )
        if credential and credential.api_key:
            api_key = credential.api_key
            if not base_url and credential.base_url:
                base_url = credential.base_url
        # The key a turn on this route takes (`stored_llm_key_for`): a second
        # ladder here answered 401 for routes the runtime serves, by sending
        # the direct Anthropic key to a CLIProxy when both were configured.
        # Anthropic's own endpoint spelled out is not a gateway, so it keeps
        # the direct key (`_anthropic_destination_is_gateway`).
        spelled_vendor = (
            provider == "anthropic" and not _anthropic_destination_is_gateway(base_url)
        )
        api_key = (
            stored_llm_key_for(
                provider,
                None if spelled_vendor else base_url,
                settings=settings,
                credential=credential,
            )
            or api_key
            or resolve_provider_api_key(provider, settings=settings)
        )
        base_url = gatekeeper_base_url(provider, base_url, api_key, settings=settings)

    if not api_key:
        resolved_base = base_url or resolve_provider_base_url(
            provider,
            provider_route=provider_route,
            settings=settings,
        )
        if base_url_allows_no_api_key(resolved_base):
            api_key = "not-needed"
        elif provider_requires_api_key(provider):
            return LLMProviderTestResponse(
                ok=False,
                provider=provider,
                model=model,
                provider_route=provider_route,
                openai_api_mode=None,
                message="No API key provided and none found in vault, settings, or environment.",
                error_type="missing_api_key",
            )
        else:
            api_key = "not-needed"

    google_native = (
        is_google_native_provider(provider) and provider_route != "openai_compat"
    )

    if provider == "anthropic" or provider_route == "anthropic_messages":
        # The second arm is a gateway's own Anthropic endpoint (the route a
        # turn takes there, `_create_llm`), at the gateway's address for it.
        clean_base = (
            base_url
            or resolve_provider_base_url(
                provider, provider_route=provider_route, settings=settings
            )
            or "https://api.anthropic.com"
        ).rstrip("/").removesuffix("/v1")
        url = f"{clean_base}/v1/messages"
        # base_url adds the safe Anthropic-Beta override on CLIProxy-shaped
        # routes inside the helper (single owner of probe header identity).
        headers = provider_probe_headers(
            "anthropic",
            api_key,
            has_custom_base_url=_anthropic_destination_is_gateway(clean_base),
            base_url=base_url,
        )
        payload = {
            "model": model,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "Reply with ok."}],
        }
        # The probe sends the production cloak-skip identity (headers above),
        # which requires the OAuth billing fingerprint on a CLIProxy base or
        # premium Claude models 429 on a perfectly valid token; with it, a
        # residual 429 really means quota-window exhaustion. Shared helper
        # (#161): this payload and the provider test suite's must not drift.
        system_blocks = cliproxy_probe_billing_system(base_url)
        if system_blocks:
            payload["system"] = system_blocks
        response_api_mode = None
    elif google_native:
        # Native Gemini wire (google-genai REST shape). The configured base
        # is honored so CLIProxy's /v1beta inbound surface (antigravity
        # native route, catalog 2026-08-07) is testable; without a base this
        # probes Google directly. Bearer/chat-completions here would 404 the
        # proxy root, which silently broke antigravity credential verify and
        # gated the desktop wizard's Save behind a test that could not pass.
        clean_base = (base_url or GOOGLE_NATIVE_BASE_URL).rstrip("/")
        url = f"{clean_base}/v1beta/models/{model}:generateContent"
        # Shared with the models listing so the two google probes cannot
        # drift; Content-Type comes from the json= post.
        headers = provider_probe_headers(provider, api_key)
        payload = {
            "contents": [{"role": "user", "parts": [{"text": "Reply with ok."}]}],
            "generationConfig": {"maxOutputTokens": 64},
        }
        response_api_mode = None
    else:
        if (
            not is_openai_compatible_provider(provider)
            and provider_route != "openai_compat"
            and not base_url
        ):
            return LLMProviderTestResponse(
                ok=False,
                provider=provider,
                model=model,
                provider_route=provider_route,
                openai_api_mode=None,
                message=(
                    f"Provider '{provider}' is not in Nymeria's OpenAI-compatible "
                    "registry. Provide an API base URL to test it as a custom endpoint."
                ),
                error_type="unknown_provider",
            )
        clean_base = _normalize_openai_test_base_url(
            provider,
            base_url,
            provider_route=provider_route,
        )
        headers = provider_probe_headers(
            provider, api_key, has_custom_base_url=bool(base_url)
        )

        effective_api_mode = (
            openai_api_mode
            if openai_api_mode == "responses"
            and (
                provider_supports_responses(provider)
                or bool(base_url and not is_openai_compatible_provider(provider))
            )
            else "chat_completions"
        )

        if effective_api_mode == "chat_completions":
            url = f"{clean_base}/chat/completions"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "Reply with ok."}],
                "max_tokens": 16,
            }
        else:
            url = f"{clean_base}/responses"
            payload = {
                "model": model,
                "input": "Reply with ok.",
                "max_output_tokens": 16,
            }
        response_api_mode = effective_api_mode

    try:
        await _post_llm_test_json(url, headers=headers, payload=payload)
    except httpx.TimeoutException:
        logger.info("LLM provider test timed out: provider=%s", provider)
        return LLMProviderTestResponse(
            ok=False,
            provider=provider,
            model=model,
            provider_route=provider_route,
            openai_api_mode=response_api_mode,
            message="Provider did not respond before the 15s timeout.",
            error_type="timeout",
        )
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        logger.info(
            "LLM provider test returned HTTP error: provider=%s status=%s",
            provider,
            status_code,
        )
        detail = http_error_detail(exc.response, api_key, base_url)
        return LLMProviderTestResponse(
            ok=False,
            provider=provider,
            model=model,
            provider_route=provider_route,
            openai_api_mode=response_api_mode,
            message=f"Provider returned HTTP {status_code}: {detail}",
            status_code=status_code,
            error_type="http_error",
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.info(
            "LLM provider test transport error: provider=%s error=%s",
            provider,
            type(exc).__name__,
        )
        return LLMProviderTestResponse(
            ok=False,
            provider=provider,
            model=model,
            provider_route=provider_route,
            openai_api_mode=response_api_mode,
            message=redact_secrets(str(exc), api_key, base_url)[:300],
            error_type=type(exc).__name__,
        )

    return LLMProviderTestResponse(
        ok=True,
        provider=provider,
        model=model,
        provider_route=provider_route,
        openai_api_mode=response_api_mode,
        message="Provider test succeeded.",
    )


def _anthropic_destination_is_gateway(base_url: Optional[str]) -> bool:
    """True when an Anthropic-format destination is a gateway, not Anthropic.

    Mirrors ``Settings.get_api_key_for_provider``: any base URL is a gateway
    unless it is Anthropic's own endpoint (named explicitly, with or
    without the ``/v1`` suffix).
    """
    clean = (base_url or "").strip().rstrip("/")
    if not clean:
        return False
    return clean.removesuffix("/v1") != "https://api.anthropic.com"


async def _available_models(
    *,
    provider: Optional[str],
    base_url: Optional[str],
    api_key: Optional[str],
    vault: Any,
    owner_user_id: Optional[str],
    settings: Any,
    for_thread: bool = False,
) -> list[dict]:
    """Fetch available models from the configured LLM provider or CLIProxy.

    ``for_thread`` says ``provider`` is one conversation's own choice beside
    the server default: with no address named, the list is of the route that
    conversation's turns take.

    Module-scope on purpose (mirroring ``_test_llm_provider_config``): the
    single implementation behind GET/POST /models/available AND
    ``CommandBackendClient.list_available_models``, so the two TurnExecutor
    shapes cannot drift (the previous in-process hand-copy lacked the
    CLIProxy /v1 normalization and probe headers). ``api_key`` is an
    EPHEMERAL credential override (nothing stored, never logged): it wins
    over the vault/settings resolution so the /provider setup flow can list
    models with a just-pasted key before saving it.

    The gate: when the DESTINATION came from the request rather than from
    configuration, every STORED credential source is suppressed (vault, then
    the per-provider settings fallbacks further down), so an address the caller
    named gets an unauthenticated probe or nothing. This is the same shape as
    ``anthropic_probe_base_url`` in the vendored provider factory, which states
    the principle plainly: the gate lives at the resolver every caller shares,
    so a caller that forgets gets no egress rather than a leak. The property
    defended is that the key never reaches the wire, not that the request never
    happens.

    "Came from the request" is asked with the SHARED predicate, the same one
    the per-thread resolver uses (``core/llm_provider_utils``), and that
    sharing is the point: these are the two consumption points of one
    invariant, and the audit's fix map calls them one fix. Two consequences,
    both corrections to an earlier shape that tested ``bool(base_url)`` and
    exempted admins.

    Naming a destination configuration ALREADY uses is not a redirection, so
    listing models against the deployment's own CLIProxy host keeps working
    instead of returning an empty list for no security benefit.

    And there is no role exemption, which is why this function takes no role.
    The earlier reasoning (an admin already reaches destination-plus-key
    through the admin-gated POST route) does not survive the single-user
    deployment this ships as by default, where the only account IS an admin and
    the exemption therefore switches the control off everywhere. A per-role
    policy, if one is ever wanted, re-adds the argument in the same three lines
    it was removed from; keeping a parameter nothing reads would only invite a
    reader to believe a role still decides something here. The ephemeral
    ``api_key`` argument is unaffected either way, since a caller supplying
    both address and key is spending only their own credential.
    """
    effective_provider = normalize_llm_provider(provider or settings.llm_provider)
    google_native = is_google_native_provider(effective_provider)
    use_stored_credentials = not destination_redirects_away_from_config(
        base_url,
        configured=configured_llm_destinations(effective_provider, settings=settings),
    )
    credential = (
        get_llm_provider_credential(
            effective_provider,
            vault=vault,
            owner_user_id=owner_user_id,
        )
        if use_stored_credentials
        else None
    )

    effective_base_url = base_url
    ephemeral_key = (api_key or "").strip()
    api_key = ephemeral_key or (credential.api_key if credential else None)
    if effective_base_url:
        effective_base_url = effective_base_url.strip().rstrip("/")
    if (
        not effective_base_url
        and effective_provider == normalize_llm_provider(settings.llm_provider)
    ):
        effective_base_url = settings.llm_base_url
    elif not effective_base_url and for_thread:
        # A conversation on another provider rides the global CLIProxy when it
        # fronts that provider, so list what the proxy serves, in the order
        # the turn resolver reads (ahead of a stored record's address). Asked
        # for explicitly, because the same request from a settings page means
        # the vendor: there the provider is to BE the default.
        effective_base_url = cliproxy_base_url_for_provider(
            effective_provider, settings.llm_base_url
        )
    if not effective_base_url and credential and credential.base_url:
        effective_base_url = credential.base_url

    # Whether a non-default base URL was configured (query/settings/credential)
    # before provider defaults are applied. Drives the anthropic cloak header
    # below, matching the provider-test path.
    had_custom_base = bool(effective_base_url)
    # Before the provider default is filled in below: None means "the
    # provider's own API", which is what the support check wants to see.
    thinking_route_base_url = effective_base_url

    if use_stored_credentials and not ephemeral_key:
        # A listing against the global CLIProxy for another provider takes the
        # key a turn on that route takes, ahead of a stored key for the
        # provider, so the picker lists what the thread can run instead of an
        # empty 401. Confined to the global host by the helper's own
        # destination check; None everywhere else.
        api_key = (
            global_cliproxy_key_for(
                effective_provider,
                effective_base_url,
                settings=settings,
                credential=credential,
            )
            or api_key
        )

    if effective_provider == "anthropic":
        if use_stored_credentials:
            # Same rule as Settings.get_api_key_for_provider: a base URL
            # other than Anthropic's own means a gateway (CLIProxy), whose
            # key is ANTHROPIC_API_KEY; the direct pay-per-token key is for
            # api.anthropic.com only. Preferring the direct key here sent
            # it to CLIProxy, which answered 401, so every deployment that
            # holds both keys listed no Anthropic models at all.
            api_key = api_key or (
                settings.anthropic_api_key
                if _anthropic_destination_is_gateway(effective_base_url)
                else (settings.anthropic_direct_api_key or settings.anthropic_api_key)
            )
            effective_base_url = gatekeeper_base_url(
                effective_provider, effective_base_url, api_key, settings=settings
            )
            thinking_route_base_url = effective_base_url
        # Anthropic's own address spelled out is not a gateway.
        had_custom_base = _anthropic_destination_is_gateway(effective_base_url)
        effective_base_url = effective_base_url or "https://api.anthropic.com"
        clean_base = effective_base_url.rstrip("/")
        models_url = (
            f"{clean_base}/models"
            if clean_base.endswith("/v1")
            else f"{clean_base}/v1/models"
        )
    elif google_native:
        # Native Gemini wire (google-genai REST shape), mirroring the
        # provider-test branch: the configured base is honored so CLIProxy's
        # /v1beta inbound (the antigravity native route) is listable with the
        # CLIProxy local key; without a base this lists Google directly.
        # Before this branch the google provider fell through to the empty
        # return below, and "/models" rendering "No models returned from
        # provider." is what pushed the blind model pick in the 2026-08-09
        # wedged-thread incident (see the google history sanitizer in
        # vendor/react_agent/providers.py). No provider_route check here,
        # unlike the test probe: this function has no route parameter, and
        # for the default native base the listing serves the same pool
        # either route. Known limits: an EXPLICIT compat-shim base
        # (.../v1beta/openai) still gets the native URL appended and 404s
        # into the same empty list the old code returned (route-awareness
        # needs the parameter plumbed through), and only the FIRST page is
        # read, which the page size below makes the whole list.
        if use_stored_credentials:
            api_key = api_key or resolve_provider_api_key(
                effective_provider,
                settings=settings,
            )
            effective_base_url = gatekeeper_base_url(
                effective_provider, effective_base_url, api_key, settings=settings
            )
        effective_base_url = effective_base_url or GOOGLE_NATIVE_BASE_URL
        clean_base = effective_base_url.rstrip("/")
        models_url = f"{clean_base}/v1beta/models"
        if is_vendor_address(effective_provider, clean_base):
            # Google pages at 50 by default; 1000 is its maximum, and more than
            # it offers. A proxy returns everything at once.
            models_url += "?pageSize=1000"
    elif is_openai_compatible_provider(effective_provider):
        if use_stored_credentials:
            api_key = api_key or resolve_provider_api_key(
                effective_provider,
                settings=settings,
            )
            effective_base_url = gatekeeper_base_url(
                effective_provider, effective_base_url, api_key, settings=settings
            )
        effective_base_url = effective_base_url or resolve_provider_base_url(
            effective_provider,
            settings=settings,
        )
        if not effective_base_url:
            return []
        models_base = effective_base_url.rstrip("/")
        if effective_provider == "openai":
            # CLIProxy serves its OpenAI surface under /v1; mirror the
            # provider-test path so a proxy root without /v1 still lists models.
            models_base = cliproxy_base_url_with_v1(models_base)
        models_url = f"{models_base}/models"
    else:
        return []

    if (
        not api_key
        and provider_requires_api_key(effective_provider)
        and not base_url_allows_no_api_key(effective_base_url)
    ):
        return []
    if not api_key:
        api_key = "not-needed"

    headers = provider_probe_headers(
        effective_provider,
        api_key,
        has_custom_base_url=had_custom_base,
        base_url=effective_base_url,
    )

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(models_url, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        if google_native:
            # Gemini listing shape: {"models": [{"name": "models/<id>", ...}]}.
            # Normalize into the id/name shape the shared loop expects; the
            # camelCase token limits ride along for extract_model_metadata
            # (which reads inputTokenLimit/outputTokenLimit). Rows that cannot
            # generateContent (embedding models, aqa) are not chat-pickable
            # and are filtered when the listing declares methods at all.
            raw_models = []
            for m in data.get("models", []) or []:
                methods = m.get("supportedGenerationMethods") or []
                if methods and "generateContent" not in methods:
                    continue
                model_id = str(m.get("name") or "").removeprefix("models/")
                if not model_id:
                    continue
                raw_models.append(
                    {**m, "id": model_id, "name": m.get("displayName") or model_id}
                )
        else:
            raw_models = data.get("data", [])
        result = []
        for m in sorted(raw_models, key=lambda x: x.get("id", "")):
            model_id = m.get("id", "")
            if not model_id:
                continue
            model_name = m.get("name") or m.get("display_name") or model_id
            metadata = extract_model_metadata(m)
            # Anthropic publishes a per-model capabilities tree with
            # per-effort-level support flags; registering it here makes
            # the advertised ladder exact for newly released models
            # without a static-table edit.
            live_efforts = parse_anthropic_reasoning_capabilities(
                m.get("capabilities")
            )
            register_model_metadata(
                model_id=model_id,
                name=model_name,
                context_length=metadata["context_length"],
                max_completion_tokens=metadata["max_completion_tokens"],
                input_modalities=set(metadata["input_modalities"]),
                supported_parameters=set(metadata["supported_parameters"]),
                reasoning_efforts=live_efforts,
                default_temperature=metadata["default_temperature"],
                default_top_p=metadata["default_top_p"],
                default_frequency_penalty=metadata["default_frequency_penalty"],
                pricing_prompt=metadata["pricing_prompt"],
                pricing_completion=metadata["pricing_completion"],
                tokenizer=metadata["tokenizer"],
            )
            result.append({
                "id": model_id,
                "name": model_name,
                "owned_by": m.get("owned_by", ""),
                "created": m.get("created"),
                **metadata,
                # Effort ladder computed with the provider this listing was
                # proxied for, so it matches the runtime clamp for threads
                # routed through that provider.
                "supported_reasoning_efforts": list(
                    supported_reasoning_efforts(effective_provider, model_id)
                ),
                "max_reasoning_effort": max_reasoning_effort(
                    effective_provider, model_id
                ),
                # For the route this listing was fetched from: the same
                # provider behind an unmeasured gateway cannot serve it.
                "supports_thinking_updates": _supports_thinking_updates(
                    effective_provider, model_id, thinking_route_base_url
                ),
            })
        return result
    except httpx.HTTPStatusError as e:
        # Distinguish provider-side rejections (e.g. 401 bad key, 404 wrong
        # endpoint) from transport failures so the log is actionable. The
        # response contract stays "[] == no models" for the frontend.
        logger.warning(
            "Model fetch from %s returned HTTP %s: %s",
            models_url,
            e.response.status_code,
            e,
        )
        return []
    except httpx.HTTPError as e:
        logger.warning("Model fetch from %s failed (transport): %s", models_url, e)
        return []
    except Exception as e:
        logger.error(
            "Unexpected error fetching models from %s: %s",
            models_url,
            e,
            exc_info=True,
        )
        return []


def create_settings_router(
    verify_api_key: Callable[..., Any],
    require_admin_user: Callable[..., Any],
    get_agent_fn: Callable[[], Any],
    get_settings_fn: Callable[[], Any],
    require_thread_access_fn: Callable[..., Any],
) -> APIRouter:
    """Create the settings/model-catalog router with app dependencies injected."""
    router = APIRouter(tags=["Settings"])

    @router.get("/settings", response_model=ServerSettingsResponse)
    async def get_server_settings(
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Get current server settings. Admin-only because values expose topology."""
        return serialize_server_settings(settings)

    def _system_prompt_response() -> SystemPromptResponse:
        """Build the current system-prompt editor payload from disk."""
        settings = get_settings_fn()
        default_content = (
            settings.soul_path.read_text(encoding="utf-8")
            if settings.soul_path.exists()
            else ""
        )
        override_path = settings.system_prompt_override_path
        is_override = bool(
            override_path.exists()
            and override_path.read_text(encoding="utf-8").strip()
        )
        return SystemPromptResponse(
            content=settings.load_soul(),
            default_content=default_content,
            is_override=is_override,
        )

    @router.get("/settings/system-prompt", response_model=SystemPromptResponse)
    async def get_system_prompt(
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Get the effective base system prompt, the shipped default, and override status."""
        return _system_prompt_response()

    @router.put("/settings/system-prompt", response_model=SystemPromptResponse)
    async def update_system_prompt(
        request: SystemPromptUpdate,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Set or clear the base system-prompt override, then hot-reload the agent.

        Blank content clears the override (reset to the shipped soul.md). The
        packaged soul.md is never modified; the override lives in the data dir.
        """
        override_path = settings.system_prompt_override_path
        content = request.content.strip()
        if content:
            override_path.parent.mkdir(parents=True, exist_ok=True)
            override_path.write_text(content, encoding="utf-8")
        elif override_path.exists():
            override_path.unlink()

        get_agent_fn().reload_base_system_prompt()
        return _system_prompt_response()

    @router.delete("/settings/system-prompt", response_model=SystemPromptResponse)
    async def reset_system_prompt(
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Delete the override and restore the shipped soul.md, then hot-reload."""
        override_path = settings.system_prompt_override_path
        if override_path.exists():
            override_path.unlink()
        get_agent_fn().reload_base_system_prompt()
        return _system_prompt_response()

    def _dream_prompt_info(default_path: Path, override_path: Path, effective: str) -> DreamPromptInfo:
        default_content = (
            default_path.read_text(encoding="utf-8") if default_path.exists() else ""
        )
        is_override = bool(
            override_path.exists()
            and override_path.read_text(encoding="utf-8").strip()
        )
        return DreamPromptInfo(
            content=effective,
            default_content=default_content,
            is_override=is_override,
        )

    def _dream_prompts_response() -> DreamPromptsResponse:
        """Build the dream-prompt editor payload (system + kickoff) from disk."""
        settings = get_settings_fn()
        return DreamPromptsResponse(
            system=_dream_prompt_info(
                settings.dream_prompt_path,
                settings.dream_prompt_override_path,
                settings.load_dream_prompt(),
            ),
            kickoff=_dream_prompt_info(
                settings.dream_kickoff_path,
                settings.dream_kickoff_override_path,
                settings.load_dream_kickoff_prompt(),
            ),
        )

    def _write_dream_override(override_path: Path, content: Optional[str]) -> None:
        """Write a non-blank override, or clear it when blank. None leaves it alone."""
        if content is None:
            return
        text = content.strip()
        if text:
            override_path.parent.mkdir(parents=True, exist_ok=True)
            override_path.write_text(text, encoding="utf-8")
        elif override_path.exists():
            override_path.unlink()

    @router.get("/settings/dream-prompts", response_model=DreamPromptsResponse)
    async def get_dream_prompts(
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Get the global dream prompts (system + kickoff), defaults, and override flags."""
        return _dream_prompts_response()

    @router.put("/settings/dream-prompts", response_model=DreamPromptsResponse)
    async def update_dream_prompts(
        request: DreamPromptsUpdate,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Set or clear the global dream-prompt overrides.

        Per field: a non-blank string writes the data-dir override, a blank string
        clears it (resets to the shipped default), and an omitted field is left
        untouched. No agent reload is needed: invoke_dream reads these fresh on every
        dream cycle. The shipped package files are never modified.
        """
        _write_dream_override(settings.dream_prompt_override_path, request.system)
        _write_dream_override(settings.dream_kickoff_override_path, request.kickoff)
        return _dream_prompts_response()

    @router.post("/settings/llm/test", response_model=LLMProviderTestResponse)
    async def test_llm_provider_config(
        request: LLMProviderTestRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Test an arbitrary LLM provider configuration without writing it."""
        agent = get_agent_fn()
        return await _test_llm_provider_config(
            request,
            settings=settings,
            vault=getattr(agent, "credential_vault", None),
            owner_user_id=user.id,
        )

    @router.post("/settings/llm/route-plan")
    async def plan_llm_route_endpoint(
        request: LLMRoutePlanRequest,
        user: AuthenticatedUser = Depends(verify_api_key),
        settings: Settings = Depends(get_settings_fn),
    ) -> dict:
        """Resolve and test a provider switch, or the current route; write nothing.

        Thread scope is open to whoever may configure that thread: the plan
        sends only what the thread's next turn would, to an address the server
        derives. Anything touching the server default is admin-only, like the
        settings write it prepares.
        """
        if request.scope != "thread" and user.role != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        if request.scope == "thread" and not request.thread_id:
            raise HTTPException(
                status_code=400, detail="thread_id is required when scope is 'thread'"
            )
        if request.thread_id:
            require_thread_access_fn(user, request.thread_id, claim=False)
        from ...core.provider_switch import plan_llm_route

        return await plan_llm_route(
            get_agent_fn(),
            settings,
            user_id=user.id,
            # GET /settings is admin-only partly because it names the server's
            # own addresses; this must not be the way around it.
            show_address=user.role == "admin",
            **request.model_dump(),
        )

    @router.post(
        "/settings/llm/test-suite",
        response_model=LLMProviderTestSuiteResponse,
    )
    async def test_llm_provider_suite(
        request: LLMProviderTestSuiteRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Run the production-readiness suite for an LLM provider setup."""
        agent = get_agent_fn()
        api_key = request.api_key.get_secret_value() if request.api_key else None
        report = await run_provider_test_suite(
            ProviderTestSuiteOptions(
                provider=request.llm_provider,
                model=request.llm_model,
                api_key=api_key,
                base_url=request.llm_base_url,
                api_mode=request.openai_api_mode,
                settings=settings,
                vault=getattr(agent, "credential_vault", None),
                owner_user_id=user.id,
                run_model_list=request.run_model_list,
                run_chat_completion=request.run_chat_completion,
                run_tool_call=request.run_tool_call,
                allow_billable=request.allow_billable,
                prefer_free_model=request.prefer_free_model,
                timeout_seconds=request.timeout_seconds,
            )
        )
        return LLMProviderTestSuiteResponse(**report.to_dict())

    @router.get(
        "/settings/llm/providers",
        response_model=list[LLMProviderSpecResponse],
    )
    async def get_llm_provider_catalog(
        user: AuthenticatedUser = Depends(verify_api_key),
    ):
        """Return known LLM provider compatibility metadata."""
        return [
            LLMProviderSpecResponse(
                id=spec.id,
                label=spec.label,
                api_format=spec.api_format,
                default_base_url=spec.default_base_url,
                api_key_env_vars=list(spec.api_key_env_vars),
                base_url_env_vars=list(spec.base_url_env_vars),
                default_model=spec.default_model,
                default_api_mode=spec.default_api_mode,
                supports_chat_completions=spec.supports_chat_completions,
                supports_responses=spec.supports_responses,
                requires_api_key=spec.requires_api_key,
                requires_base_url=spec.requires_base_url,
                docs_url=spec.docs_url,
                notes=spec.notes,
                aliases=list(spec.aliases),
                tier=spec.tier,
                notes_for_user=spec.notes_for_user,
                supported_routes=list(spec.supported_routes),
                default_route=spec.default_route,
                openai_compat_base_url=spec.openai_compat_base_url,
                verified=spec.verified,
                anthropic_native_for_claude=spec.anthropic_native_for_claude,
                reasoning_passback_verified=spec.reasoning_passback_verified,
                signup_url=spec.signup_url or "",
                signup_guidance=spec.signup_guidance or "",
            )
            for spec in list_llm_provider_specs()
        ]

    @router.get("/settings/rag/catalog", response_model=RagCatalogResponse)
    async def get_rag_catalog(
        user: AuthenticatedUser = Depends(verify_api_key),
    ):
        """Return the RAG embedder/reranker catalog the CLI wizard renders.

        Served from ``setup/rag_catalog.py`` (TUI-free by design) so GUI
        onboarding and the CLI wizard share one source of truth instead of a
        hand-copied frontend table. Function-local import to keep the setup
        package off the API's import path until first use.
        """
        from ...setup.rag_catalog import (
            EMBEDDERS,
            QUICKSTART_EMBEDDER,
            QUICKSTART_RERANKER,
            RECOMMENDED_COMBOS,
            RERANKERS,
        )

        return RagCatalogResponse(
            embedders=[
                RagEmbedderOptionResponse(
                    id=opt.id,
                    tier=opt.tier,
                    label=opt.label,
                    description=opt.description,
                    provider=opt.provider,
                    model=opt.model,
                    dimensions=opt.dimensions,
                    requires_key=opt.requires_key,
                    key_vendor=opt.key_vendor,
                    base_url=opt.base_url,
                    input_type=opt.input_type,
                    pricing=opt.pricing,
                    key_label=opt.key_label,
                    eval_tag=opt.eval_tag,
                )
                for opt in EMBEDDERS
            ],
            rerankers=[
                RagRerankerOptionResponse(
                    id=opt.id,
                    tier=opt.tier,
                    label=opt.label,
                    description=opt.description,
                    provider=opt.provider,
                    model=opt.model,
                    requires_key=opt.requires_key,
                    key_vendor=opt.key_vendor,
                    pricing=opt.pricing,
                    key_label=opt.key_label,
                    eval_tag=opt.eval_tag,
                )
                for opt in RERANKERS
            ],
            combos=[
                RagComboResponse(
                    label=label,
                    embedder_id=embedder_id,
                    reranker_id=reranker_id,
                    description=description,
                )
                for label, embedder_id, reranker_id, description in RECOMMENDED_COMBOS
            ],
            quickstart_embedder=QUICKSTART_EMBEDDER,
            quickstart_reranker=QUICKSTART_RERANKER,
        )

    @router.get(
        "/settings/llm/runtime",
        response_model=LLMRuntimeDiagnosticsResponse,
    )
    async def get_llm_runtime_diagnostics(
        user: AuthenticatedUser = Depends(verify_api_key),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Get runtime LLM diagnostics including active OpenRouter key budget details."""
        agent = get_agent_fn()
        llm_cfg = agent._get_llm_config_for_thread("")

        # Report the ceiling a real turn actually gets. This used to resolve for
        # OpenRouter only, so once the Anthropic factory started discovering a
        # ceiling too the diagnostic reported None while the wire carried a real
        # number: the one place a user looks to check this was the last place to
        # learn it. Route through the same resolver the factories use.
        #
        # The probe speaks the Anthropic dialect, so it is opt-in per provider,
        # exactly as in the factories. It is cached and normally warm here (the
        # agent's own LLM primed it), but resolution can do blocking HTTP, and
        # this is an async route: hand it to a thread rather than stalling the
        # event loop for every other request in flight.
        #
        # Reports the UNCLAMPED ceiling deliberately: interactive turns stream,
        # and streaming opts back up past the instance's non-streaming clamp.
        effective_max_tokens = llm_cfg.max_tokens
        if effective_max_tokens is None:
            try:
                effective_max_tokens = await asyncio.to_thread(
                    resolve_max_output_tokens,
                    llm_cfg,
                    probe=llm_cfg.provider == "anthropic",
                )
            except Exception as e:
                logger.warning("Failed to resolve max output tokens: %s", e)

        source_env_files = [
            str(path)
            for path in get_env_file_paths(settings.project_root)
            if path.exists()
        ]

        response = LLMRuntimeDiagnosticsResponse(
            provider=llm_cfg.provider,
            model=llm_cfg.model,
            provider_route=llm_cfg.provider_route,
            llm_max_tokens=settings.llm_max_tokens,
            effective_max_tokens=effective_max_tokens,
            source_env_files=source_env_files,
        )

        if llm_cfg.provider == "openrouter":
            if not llm_cfg.api_key:
                response.openrouter = OpenRouterKeyDiagnostics(
                    fetch_error="OPENROUTER_API_KEY is missing in active runtime settings"
                )
                return response

            try:
                async with httpx.AsyncClient(timeout=6) as client:
                    api_response = await client.get(
                        "https://openrouter.ai/api/v1/key",
                        headers={
                            "Authorization": f"Bearer {llm_cfg.api_key}",
                            "Content-Type": "application/json",
                        },
                    )
                    api_response.raise_for_status()
                    payload = api_response.json()
                data = payload.get("data", {}) if isinstance(payload, dict) else {}

                if isinstance(data, dict):
                    response.openrouter = OpenRouterKeyDiagnostics(
                        label=data.get("label"),
                        limit=data.get("limit"),
                        limit_remaining=data.get("limit_remaining"),
                        usage=data.get("usage"),
                        limit_reset=data.get("limit_reset"),
                        include_byok_in_limit=data.get("include_byok_in_limit"),
                        is_management_key=data.get("is_management_key"),
                    )
                else:
                    response.openrouter = OpenRouterKeyDiagnostics(
                        fetch_error="Unexpected response shape from OpenRouter /key endpoint"
                    )
            except httpx.HTTPStatusError as e:
                body = e.response.text[:300]
                response.openrouter = OpenRouterKeyDiagnostics(
                    fetch_error=f"HTTP {e.response.status_code}: {body}"
                )
            except Exception as e:
                response.openrouter = OpenRouterKeyDiagnostics(
                    fetch_error=f"{type(e).__name__}: {e}"
                )

        return response

    @router.patch("/settings")
    async def update_server_settings(
        updates: ServerSettingsUpdate,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """
        Update server settings with hot-reload. Admin-only because settings are
        global and can include provider credentials.
        """
        return apply_server_settings_update(
            updates,
            settings=settings,
            agent=get_agent_fn(),
            get_settings_fn=get_settings_fn,
        )

    @router.post("/settings/reload")
    async def reload_server_settings(
        gate_agent_writes: bool = Query(
            False,
            description=(
                "Refuse the reload if it would change a setting an agent may "
                "not write (#157). Set by the command layer for a non-human "
                "caller; the API itself has no actor of its own."
            ),
        ),
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Re-read the env files and apply what changed, without restarting.

        Admin-only for the same reason as `PATCH /settings`: this applies
        whatever the file now says, provider credentials included.
        """
        return reload_settings_from_env_files(
            settings=settings,
            agent=get_agent_fn(),
            get_settings_fn=get_settings_fn,
            blocked_settings=(
                AGENT_WRITE_BLOCKED_SETTINGS if gate_agent_writes else frozenset()
            ),
        )

    @router.get("/settings/env")
    async def get_env_vars(
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Get settable environment variables with masked sensitive values."""
        return serialize_env_entries(settings)

    @router.get("/settings/env/{key}")
    async def get_env_var(
        key: str,
        reveal: bool = False,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Get a single environment variable. Admin-only.

        Secret-named values (``*_api_key``/``*_token``/``*_secret``/... and the
        allowlist) are masked unless ``reveal=true`` is passed, which is an
        explicit admin reveal and is audit-logged. Non-secret values always
        return raw.
        """
        return serialize_env_var(
            settings, key, reveal=reveal, actor=str(getattr(user, "id", "?"))
        )

    @router.delete("/settings/env/{key}")
    async def clear_env_var(
        key: str,
        gate_agent_writes: bool = Query(
            False,
            description=(
                "Refuse to clear a setting an agent may not write (#157). Set "
                "by the command layer for a non-human caller."
            ),
        ),
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """Remove a key from the app's saved settings file (#434). Admin-only.

        Container shapes only: the app's copy loads last and overrides the
        value set elsewhere (`.env.docker`), so clearing it puts that value
        back in effect. Names the key and its new source, never a value.
        """
        return clear_server_setting(
            key,
            settings=settings,
            agent=get_agent_fn(),
            get_settings_fn=get_settings_fn,
            blocked_settings=(
                AGENT_WRITE_BLOCKED_SETTINGS if gate_agent_writes else frozenset()
            ),
        )

    @router.get("/models")
    async def get_cached_models(
        user: AuthenticatedUser = Depends(verify_api_key),
    ):
        """Return cached model metadata for frontend enrichment."""
        models = list_all_models()
        result = []
        for m in models:
            # Provider-qualified ids (e.g. "x-ai/grok-4") come from the
            # OpenRouter catalog, where OpenRouter's unified reasoning config
            # decides the ladder; bare ids keep the per-family lookup. This
            # matches what the runtime clamp does for openrouter threads.
            provider_hint = "openrouter" if "/" in m.id else ""
            result.append({
                "id": m.id,
                "name": m.name,
                "context_length": m.context_length,
                "max_completion_tokens": m.max_completion_tokens,
                "pricing_prompt": m.pricing_prompt,
                "pricing_completion": m.pricing_completion,
                "supported_parameters": sorted(m.supported_parameters),
                "input_modalities": sorted(m.input_modalities),
                "tokenizer": m.tokenizer,
                "default_temperature": m.default_temperature,
                "default_top_p": m.default_top_p,
                "default_frequency_penalty": m.default_frequency_penalty,
                # Static reasoning-effort ladder (rank-ordered) so frontends
                # can warn before a per-model clamp kicks in.
                "supported_reasoning_efforts": list(
                    supported_reasoning_efforts(provider_hint, m.id)
                ),
                "max_reasoning_effort": max_reasoning_effort(provider_hint, m.id),
            })
        return result

    @router.get("/models/available")
    async def get_available_models(
        provider: Optional[str] = Query(
            default=None,
            description=(
                "Provider to fetch models for. Defaults to global provider."
            ),
        ),
        base_url: Optional[str] = Query(
            default=None,
            description="Optional OpenAI-compatible base URL override for unsaved provider settings.",
        ),
        for_thread: bool = Query(
            default=False,
            description=(
                "The provider is one thread's own choice beside the server default:"
                " list what that thread's turns can reach."
            ),
        ),
        user: AuthenticatedUser = Depends(verify_api_key),
        settings: Settings = Depends(get_settings_fn),
    ):
        """List models. Any authenticated user, so NO stored key may egress.

        ``base_url`` is a live, unsaved value typed into a settings or
        per-thread model field, which is why it stays: the local-endpoint flows
        (Ollama, LM Studio, CLIProxy, a self-hosted gateway) all list against an
        address the user is still editing, and per-thread model config is
        deliberately not admin-gated.

        What it must NOT do is name a destination that a server-held credential
        is then mailed to. ``destination_redirects_away_from_config``, shared
        with the per-thread resolver, is that gate: when the address is one the
        deployment is NOT configured for, vault and settings key resolution is
        skipped entirely, so that host gets an unauthenticated probe or
        nothing. Naming an address configuration already uses is not a
        redirection and keeps its credential, so listing models against the
        deployment's own CLIProxy host still works. Keyless endpoints work
        either way. The admin-gated POST twin below is where a caller-supplied
        destination may carry a caller-supplied key.

        No role is exempt. See ``_available_models`` for why the earlier admin
        exemption was removed rather than widened.

        A residual remains and is accepted: any authenticated caller can still
        make the server issue a credential-free GET to an address of their
        choosing. This is a credential-egress gate, not an SSRF control, and
        ``validate_http_egress_url`` would not serve here because loopback is a
        legitimate target for exactly the local-LLM flows above. ``SECURITY.md``
        2.5 records it.
        """
        return await _available_models(
            provider=provider,
            base_url=base_url,
            api_key=None,
            vault=getattr(get_agent_fn(), "credential_vault", None),
            owner_user_id=user.id,
            settings=settings,
            for_thread=for_thread,
        )

    @router.post("/models/available")
    async def list_models_with_credentials(
        request: AvailableModelsRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
        settings: Settings = Depends(get_settings_fn),
    ):
        """List models with an ephemeral credential override (nothing stored).

        POST so the key never appears in a URL or access log; admin-gated like
        the provider connectivity test. Backs the /provider setup flow's model
        step, where the pasted key exists only in the pending-setup state.
        """
        return await _available_models(
            provider=request.provider,
            base_url=request.base_url,
            api_key=(
                request.api_key.get_secret_value() if request.api_key else None
            ),
            vault=getattr(get_agent_fn(), "credential_vault", None),
            owner_user_id=user.id,
            settings=settings,
        )

    return router

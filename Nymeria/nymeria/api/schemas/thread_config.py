"""Thread configuration and callable-team API schemas."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

_VALID_REASONING_EFFORTS = {"off", "low", "medium", "high", "xhigh", "max"}


class ThreadLLMConfigRequest(BaseModel):
    """Partial LLM override update for a thread."""

    provider: str | None = None
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    extended_thinking: bool | None = None
    # "off", "low", "medium", "high", "xhigh", "max"; "" = inherit global.
    reasoning_effort: str | None = None
    # "summarized" or "updates"; "" = inherit global.
    thinking_display: str | None = None
    use_model_defaults: bool | None = None
    provider_route: Literal["native", "openai_compat", "anthropic_messages"] | None = None
    openai_api_mode: Literal["chat_completions", "responses"] | None = None
    base_url: str | None = None
    context_length: int | None = Field(default=None, ge=1_000, le=2_000_000)
    ollama_num_ctx: int | None = Field(default=None, ge=1_000, le=2_000_000)
    api_key: str | None = None
    compact_threshold_mode: Literal["percentage", "tokens"] | None = None
    compact_threshold: float | None = Field(default=None, ge=0.05, le=0.95)
    compact_threshold_tokens: int | None = Field(default=None, ge=1_000, le=2_000_000)
    idle_compact_enabled: bool | None = None
    idle_compact_after_seconds: int | None = Field(default=None, ge=30, le=3600)
    idle_compact_min_mode: Literal["tokens", "percentage"] | None = None
    idle_compact_min_tokens: int | None = Field(default=None, ge=1_000, le=2_000_000)
    idle_compact_min_pct: int | None = Field(default=None, ge=10, le=100)
    idle_compact_cache_aware: bool | None = None
    # Consent policy overrides for model switches (None inherits the global
    # llm_fallback_switch_mode / llm_refusal_swap_mode).
    fallback_switch_mode: Literal["auto", "ask"] | None = None
    refusal_swap_mode: Literal["off", "ask", "auto"] | None = None

    @field_validator("reasoning_effort")
    @classmethod
    def _validate_reasoning_effort(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        normalized = value.strip().lower()
        if normalized not in _VALID_REASONING_EFFORTS:
            raise ValueError(
                "reasoning_effort must be one of: off, low, medium, high, "
                "xhigh, max (or '' to inherit the global setting)"
            )
        return normalized

    @field_validator("thinking_display")
    @classmethod
    def _validate_thinking_display(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        normalized = value.strip().lower()
        if normalized not in {"summarized", "updates"}:
            raise ValueError(
                "thinking_display must be one of: summarized, updates "
                "(or '' to inherit the global setting)"
            )
        return normalized


class DreamingConfigRequest(BaseModel):
    """Partial dreaming-config update. Bookkeeping fields (last_dream_at,
    last_dream_thread_id) are intentionally excluded: only ``invoke_dream``
    writes them, at kickoff, for manual and scheduled runs alike.
    """

    enabled: bool | None = None
    min_interval_hours: int | None = Field(default=None, ge=1, le=168)
    min_idle_minutes: int | None = Field(default=None, ge=5, le=10080)
    min_turns_since_last: int | None = Field(default=None, ge=1, le=10000)
    model: str | None = None
    system_prompt: str | None = Field(default=None, max_length=50000)
    kickoff_prompt: str | None = Field(default=None, max_length=10000)


class ThreadConfigUpdateRequest(BaseModel):
    """Partial thread-configuration update."""

    instructions: str | None = Field(default=None, max_length=5000)
    disabled_tools: list[str] | None = None
    enabled_tools: list[str] | None = None
    enabled_skills: list[str] | None = None
    disabled_skills: list[str] | None = None
    llm_config: ThreadLLMConfigRequest | None = None
    system_prompt: str | None = Field(default=None, max_length=50000)
    callable: bool | None = None
    callable_name: str | None = Field(default=None, max_length=64)
    callable_description: str | None = Field(default=None, max_length=500)
    callable_max_iterations: int | None = Field(default=None, ge=1, le=1000)
    callable_team_id: str | None = Field(default=None, max_length=120)
    callable_team_name: str | None = Field(default=None, max_length=120)
    inject_todos_in_prompt: bool | None = None
    show_autonomous_prompts: bool | None = None
    show_prompt_metadata: bool | None = None
    telegram_autonomous_delivery: Literal["full", "notify_only", "off"] | None = None
    in_app_notification_level: Literal["notify_only", "all_autonomous", "off"] | None = None
    notification_profile: str | None = Field(default=None, max_length=120)
    memory_char_limit: int | None = Field(default=None, ge=1, le=2_000_000)
    image_window_size: int | None = Field(default=None, ge=1, le=3000)
    # Channel login the thread's twitch_* tools act in (None inherits TWITCH_CHANNEL).
    twitch_channel: str | None = Field(default=None, max_length=64)
    sequential_tool_execution: bool | None = None
    hooks_enabled: bool | None = None
    hook_overrides: dict[str, bool] | None = None
    claude_code_model: str | None = Field(default=None, max_length=200)
    # Friendly permission-mode token for the claude_code tool (plan, dont_ask,
    # accept_edits, bypass, ...). Validated against the bridge's alias set.
    claude_code_mode: str | None = Field(default=None, max_length=40)
    dreaming: DreamingConfigRequest | None = None
    clear_instructions: bool = False
    clear_disabled_tools: bool = False
    clear_enabled_tools: bool = False
    clear_enabled_skills: bool = False
    clear_disabled_skills: bool = False
    clear_llm_config: bool = False
    # Revert an active fallback hold (the GUI chip / Model-tab Revert, a
    # user's model command): clears active_llm_fallback and latches the
    # model-facing end note, mirroring /fallback revert. Without it the hold
    # ends only when this write changes the route (provider, model, base URL,
    # key, provider route, API mode); see core.agent_llm_config
    # .release_fallback_for_config_write.
    clear_active_fallback: bool = False
    # Keep an active hold through a route change: the config saves, the
    # outage safety net stays until a user ends it. Sent by every non-user
    # command actor's route commands (in-process in practice; over HTTP only
    # by API clients that choose to). clear_active_fallback wins when both
    # are set.
    keep_active_fallback: bool = False
    clear_system_prompt: bool = False
    clear_notification_profile: bool = False
    clear_memory_char_limit: bool = False
    clear_image_window_size: bool = False
    clear_twitch_channel: bool = False
    clear_sequential_tool_execution: bool = False
    clear_hooks_enabled: bool = False
    clear_hook_overrides: bool = False
    clear_claude_code_model: bool = False
    clear_claude_code_mode: bool = False
    clear_dreaming: bool = False

    @field_validator("claude_code_mode")
    @classmethod
    def _validate_claude_code_mode(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        # Reuse the bridge's single source of truth for valid mode tokens.
        from ...tools.claude_code_bridge import ClaudeCodeError, map_mode

        try:
            map_mode(value)
        except ClaudeCodeError as exc:
            raise ValueError(str(exc)) from exc
        return value.strip()


class NotepadUpdateRequest(BaseModel):
    """Write a thread's notepad: replace it (the default; blank content clears
    it) or append to it (the ``/notepad write`` default over HTTP)."""

    content: str = Field(default="", max_length=2_000_000)
    mode: Literal["replace", "append"] = "replace"


class ThreadTeamCreateRequest(BaseModel):
    """Create a callable visibility team (empty membership is legal)."""

    name: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    thread_ids: list[str] = Field(default_factory=list)


class ThreadTeamMemorySaveRequest(BaseModel):
    """Upsert one shared team memory entry (backlog #100 phase 3).

    The schema bound is permissive; the runtime truncates the value to the
    configured per-value cap and enforces the per-team aggregate budget
    (the global memory caps, applied per team).
    """

    key: str = Field(..., min_length=1, max_length=200)
    value: str = Field(..., max_length=2_000_000)


class ThreadTeamUpdateRequest(BaseModel):
    """Rename/describe a callable visibility team or replace membership.

    ``thread_ids: []`` unteams every member but keeps the team entity;
    ``description: ""`` clears the description.
    """

    name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    thread_ids: list[str] | None = None

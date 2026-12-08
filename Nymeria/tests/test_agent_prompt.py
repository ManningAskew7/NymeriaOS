"""Isolated unit tests for the agent_prompt cluster (Workstream B).

These exercise the extracted prompt/memory functions against a narrow,
fully typed ``PromptHost`` stub built WITHOUT a ``NymeriaAgent`` (and with no
``cast(Any, ...)``): the variable is declared as the Protocol, so pyrefly must
accept a plain non-agent host. That constructibility is the point of giving
the module a narrow typed input.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

import pytest

from nymeria.core.agent_prompt import (
    INTERIM_NOTES_HEADING,
    PromptHost,
    build_active_todos_section,
    build_full_system_prompt,
    build_user_profile_section,
    get_memory_hash,
    get_time_context_for_agent,
)


class _PromptHost:
    """Minimal, fully typed PromptHost stub (no NymeriaAgent)."""

    def __init__(
        self,
        *,
        profile: Any = None,
        thread_config: Any = None,
        base_system_prompt: str = "SOUL",
        todos: Any = None,
        role: str = "user",
    ) -> None:
        # A real profile by default: the production manager never answers
        # None, and the prompt build reads the #164 status rule off it.
        self._profile = profile if profile is not None else _profile()
        self._thread_config = thread_config
        self._base_system_prompt = base_system_prompt
        self._todos = todos
        self.profile_manager = SimpleNamespace(get_profile=lambda _uid: self._profile)
        self.todo_manager = SimpleNamespace(get_todos=lambda _uid: self._todos)
        self.thread_config_manager = SimpleNamespace(
            get_config=lambda _tid: self._thread_config
        )
        self.settings = SimpleNamespace(data_dir=None)
        # `get_memory_hash` folds the owner's role into the cache-freshness
        # token (#327), so the host surface includes the account lookup.
        self.accounts_repo = SimpleNamespace(
            get_user_by_id=lambda _uid: SimpleNamespace(role=role)
        )
        self._memory_indexes: dict = {}

    def _resolve_temporary_tools(self, tc: Any) -> set:
        return set()

    def _skills_fingerprint(self, user_id: str, thread_id: str) -> str:
        return ""

    def _build_user_profile_section(self, user_id: str) -> str:
        return build_user_profile_section(self, user_id)

    def _build_active_todos_section(self, user_id: str, thread_id: str = "") -> str:
        return build_active_todos_section(self, user_id, thread_id)

    def _get_memory_index(self, user_id: str) -> Any:
        return None


def _profile(*, memories=None, overrides=None, tool_preferences=None) -> Any:
    """A real ``UserProfile``, created now with the fresh defaults, so the
    prompt build and the hash read its #164 status rule as production does
    (nothing is new for it)."""
    from nymeria.core.user_profile import Memory, ToolPreferences, UserProfile
    from nymeria.tools import fresh_default_thread_tool_names

    return UserProfile(
        user_id="u1",
        memories=[Memory(key=key, value=value) for key, value in (memories or [])],
        personality_overrides=overrides or {},
        tool_preferences=tool_preferences
        or ToolPreferences(default_thread_tools=fresh_default_thread_tool_names()),
    )


def _thread_config(**overrides: Any) -> Any:
    base = dict(
        callable=False,
        system_prompt="",
        inject_profile_in_prompt=False,
        inject_todos_in_prompt=False,
        instructions="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_prompt_host_is_runtime_checkable():
    host = _PromptHost(profile=_profile())
    assert isinstance(host, PromptHost)


def test_build_user_profile_section_renders_facts_and_prefs():
    profile = _profile(
        memories=[("city", "Sydney")],
        overrides={"tone": "concise"},
    )
    # No cast: declared as the narrow Protocol.
    host: PromptHost = _PromptHost(profile=profile)

    section = build_user_profile_section(host, "u1")

    assert "## User Profile" in section
    assert "city" in section and "Sydney" in section
    assert "tone" in section and "concise" in section


def test_build_user_profile_section_empty_when_no_profile_data():
    host: PromptHost = _PromptHost(profile=_profile())
    assert build_user_profile_section(host, "u1") == ""


def test_build_full_system_prompt_returns_base_without_thread_config():
    host: PromptHost = _PromptHost(base_system_prompt="SOUL-BASE")
    # No thread_id -> no thread config -> plain base prompt.
    assert build_full_system_prompt(host, "u1", "") == "SOUL-BASE"


def test_build_full_system_prompt_appends_thread_instructions():
    tc = _thread_config(instructions="Be terse.")
    host: PromptHost = _PromptHost(
        base_system_prompt="SOUL-BASE", thread_config=tc
    )

    prompt = build_full_system_prompt(host, "u1", "thread-1")

    assert prompt.startswith("SOUL-BASE")
    assert "## Thread-Specific Instructions" in prompt
    assert "Be terse." in prompt


def test_get_time_context_for_agent_is_a_pure_host_free_leaf():
    # Takes no host at all; both call shapes return a non-empty string.
    interactive: Optional[str] = get_time_context_for_agent()
    autonomous: Optional[str] = get_time_context_for_agent(is_autonomous=True)

    assert isinstance(interactive, str) and interactive
    assert isinstance(autonomous, str) and autonomous


def _hash_host(*, role: str) -> Any:
    """A host whose profile carries the `tool_preferences` the hash reads
    (an uninitialized list, which resolves to the seed)."""
    from nymeria.core.user_profile import ToolPreferences

    profile = _profile(tool_preferences=ToolPreferences(default_thread_tools=None))
    return _PromptHost(profile=profile, role=role)


def test_get_memory_hash_tracks_the_owner_role():
    """#327: role is a cache-freshness input, proved on the fully typed host.

    The graph cache checks this hash before it will rebuild, and only a rebuild
    re-runs the role gate that strips admin-only tools. If two accounts that
    differ ONLY in role hash the same, a demotion is served the graph compiled
    while the account was still an admin.
    """
    as_admin = get_memory_hash(_hash_host(role="admin"), "u1", "")
    as_user = get_memory_hash(_hash_host(role="user"), "u1", "")

    assert as_admin != as_user


def test_get_memory_hash_is_stable_for_an_unchanged_role():
    # The over-correction guard: a term that varied per call would evict on
    # every lookup and turn the cache off rather than keep it honest.
    first = get_memory_hash(_hash_host(role="admin"), "u1", "")
    second = get_memory_hash(_hash_host(role="admin"), "u1", "")

    assert first == second


# #164: the agent learns which standard tools shipped after setup
# A real UserProfile and ThreadConfig on the typed stub host: the status rule
# and the thread lists are the inputs under test, so neither is faked.

HINT_HEADING = "## Standard Tools Not Enabled"


def _newest_seed_tool() -> str:
    from nymeria.tools import SEED_TOOL_PROMOTED, core_seed_tool_names

    return max(core_seed_tool_names(), key=lambda name: SEED_TOOL_PROMOTED[name])


def _discovery_profile(*, set_up_before: bool = True, declined=(), lacking=None) -> Any:
    from datetime import datetime, timedelta, timezone

    from nymeria.core.user_profile import ToolPreferences, UserProfile
    from nymeria.tools import SEED_TOOL_PROMOTED, fresh_default_thread_tool_names

    newest = _newest_seed_tool()
    missing = {newest} if lacking is None else set(lacking)
    promoted = datetime.combine(
        SEED_TOOL_PROMOTED[newest], datetime.min.time(), timezone.utc
    )
    return UserProfile(
        user_id="u1",
        created_at=promoted - timedelta(days=1) if set_up_before else datetime.now(timezone.utc),
        tool_preferences=ToolPreferences(
            default_thread_tools=[
                n for n in fresh_default_thread_tool_names() if n not in missing
            ],
            declined_core_tools=list(declined),
        ),
    )


class _TempToolsHost(_PromptHost):
    """A host whose thread has live TTL'd tools (a kit bind)."""

    def __init__(self, *, temporary: set, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._temporary = temporary

    def _resolve_temporary_tools(self, tc: Any) -> set:
        return set(self._temporary)


def _real_thread_config(**overrides: Any) -> Any:
    from nymeria.core.thread_config import ThreadConfig

    return ThreadConfig(thread_id="t1", **overrides)


def test_the_prompt_names_a_new_standard_tool_and_how_the_user_enables_it():
    """E2: the agent is told the tool exists, so it stops answering "I do not
    have that capability", and it only informs (N6)."""
    newest = _newest_seed_tool()
    host: PromptHost = _PromptHost(
        profile=_discovery_profile(),
        thread_config=_real_thread_config(instructions="Be terse."),
        base_system_prompt="SOUL-BASE",
    )

    prompt = build_full_system_prompt(host, "u1", "t1")

    assert HINT_HEADING in prompt
    hint = prompt[prompt.index(HINT_HEADING):prompt.index("## Thread-Specific Instructions")]
    assert f"- {newest}: " in hint
    assert "`/tools enable <name>`" in hint and "global" in hint
    assert "do not say the capability does not exist" in hint
    assert "Do not\nenable it yourself." in hint
    # After the base prompt, before the thread's own instructions.
    assert prompt.startswith("SOUL-BASE")


def test_a_fresh_account_gets_no_hint():
    """E1: nothing is new, so the section (and its tokens) is absent."""
    host: PromptHost = _PromptHost(
        profile=_discovery_profile(set_up_before=False, lacking=()),
        thread_config=_real_thread_config(),
        base_system_prompt="SOUL-BASE",
    )

    assert build_full_system_prompt(host, "u1", "t1") == "SOUL-BASE"


def test_an_account_set_up_after_the_promotion_gets_no_hint():
    """E6: lacking a tool it was offered is a removal, not news."""
    host: PromptHost = _PromptHost(
        profile=_discovery_profile(set_up_before=False),
        thread_config=_real_thread_config(),
    )

    assert HINT_HEADING not in build_full_system_prompt(host, "u1", "t1")


def test_a_declined_tool_is_never_hinted():
    """E4: the decline record silences the hint."""
    host: PromptHost = _PromptHost(
        profile=_discovery_profile(declined=[_newest_seed_tool()]),
        thread_config=_real_thread_config(),
    )

    assert HINT_HEADING not in build_full_system_prompt(host, "u1", "t1")


def test_a_thread_that_binds_or_disables_the_tool_gets_no_hint():
    """E3: bound here (enabled or a live TTL entry) needs no hint; disabled
    here was a deliberate choice for this thread."""
    newest = _newest_seed_tool()
    profile = _discovery_profile()
    enabled: PromptHost = _PromptHost(
        profile=profile, thread_config=_real_thread_config(enabled_tools=[newest])
    )
    disabled: PromptHost = _PromptHost(
        profile=profile, thread_config=_real_thread_config(disabled_tools=[newest])
    )
    temporary: PromptHost = _TempToolsHost(
        profile=profile, thread_config=_real_thread_config(), temporary={newest}
    )
    unrelated: PromptHost = _PromptHost(
        profile=profile, thread_config=_real_thread_config(enabled_tools=["web_search_brave"])
    )

    assert HINT_HEADING not in build_full_system_prompt(enabled, "u1", "t1")
    assert HINT_HEADING not in build_full_system_prompt(disabled, "u1", "t1")
    assert HINT_HEADING not in build_full_system_prompt(temporary, "u1", "t1")
    assert HINT_HEADING in build_full_system_prompt(unrelated, "u1", "t1")


def test_callable_threads_with_their_own_prompt_and_dream_threads_get_no_hint():
    profile = _discovery_profile()
    callable_host: PromptHost = _PromptHost(
        profile=profile,
        thread_config=_real_thread_config(
            callable=True, callable_name="helper", system_prompt="FOCUSED"
        ),
    )
    dream_host: PromptHost = _PromptHost(
        profile=profile,
        thread_config=_real_thread_config(system_prompt="DREAM", shadow_parent_id="t0"),
    )

    assert build_full_system_prompt(callable_host, "u1", "t1") == "FOCUSED"
    assert build_full_system_prompt(dream_host, "u1", "t1") == "DREAM"


def test_dismissing_the_tool_changes_the_graph_cache_hash():
    """The hint is part of the cached prompt, so a Dismiss (decline record
    only, the defaults list unchanged) must rebuild it once; an unchanged
    account must keep hitting the cache."""
    newest = _newest_seed_tool()
    tc = _real_thread_config()
    offered = get_memory_hash(_PromptHost(profile=_discovery_profile(), thread_config=tc), "u1", "t1")
    again = get_memory_hash(_PromptHost(profile=_discovery_profile(), thread_config=tc), "u1", "t1")
    dismissed = get_memory_hash(
        _PromptHost(profile=_discovery_profile(declined=[newest]), thread_config=tc),
        "u1",
        "t1",
    )

    assert offered == again
    assert offered != dismissed


def test_a_broken_status_read_fails_the_build_instead_of_hiding_the_hint(monkeypatch):
    """A regression in the status rule (a rename, a validator) must fail the
    prompt build and the cache lookup, which read it unguarded anyway, rather
    than silently drop the hint for every account: that silence is the very
    symptom #164 exists to fix."""
    from nymeria.core.user_profile import UserProfile

    def broken(self: Any, role: str) -> dict:
        raise AttributeError("core_tool_statuses went away")

    monkeypatch.setattr(UserProfile, "core_tool_statuses", broken)
    host: PromptHost = _PromptHost(
        profile=_discovery_profile(), thread_config=_real_thread_config()
    )

    with pytest.raises(AttributeError, match="went away"):
        build_full_system_prompt(host, "u1", "t1")
    with pytest.raises(AttributeError, match="went away"):
        get_memory_hash(host, "u1", "t1")


# The 200-character cap on notes between tool calls reaches only the models
# that turn a longer note into a summarized thinking block (harness report 19)


def _model_host(*, global_model: str, thread_config: Any = None, **kwargs: Any) -> Any:
    host = _PromptHost(thread_config=thread_config, **kwargs)
    host.settings = SimpleNamespace(
        data_dir=None, llm_provider="anthropic", llm_model=global_model
    )
    return host


def _thread_on(model: Optional[str], **overrides: Any) -> Any:
    from nymeria.core.thread_config import ThreadLLMConfig

    return _real_thread_config(llm_config=ThreadLLMConfig(model=model), **overrides)


def test_a_model_that_summarizes_long_notes_is_told_the_measured_character_limit():
    host: PromptHost = _model_host(
        global_model="gpt-5.5",
        thread_config=_thread_on("claude-fable-5-2"),
        base_system_prompt="SOUL-BASE",
    )

    prompt = build_full_system_prompt(host, "u1", "t1")

    assert prompt.startswith("SOUL-BASE")
    section = prompt.split(INTERIM_NOTES_HEADING, 1)[1]
    flat = " ".join(section.split())
    # The limit is the cutoff the API applies (200 bytes, measured), stated
    # as a number the model can aim at plus a word count with headroom, and
    # with the reason a non-Latin script has to stop sooner.
    assert "under 200 characters" in flat
    assert "25 words or fewer" in flat
    assert "The count is in bytes" in flat
    assert "a note of 200 or more is not delivered as written" in flat
    # The cap is on notes between tool calls only, and the model is told
    # where long content goes instead: the answer, after the last tool call.
    assert "final response, which has no such limit" in flat
    assert "after your last tool call" in flat


@pytest.mark.parametrize(
    "model",
    ["gpt-5.5", "gemini-3-pro", "grok-4.1", "claude-opus-4-8", "claude-haiku-5-5"],
)
def test_other_models_keep_an_uncapped_prompt(model):
    # Their text before a tool call arrives at any length, so the cap would
    # only handicap them: the prompt is byte-for-byte the base.
    host: PromptHost = _model_host(
        global_model=model,
        thread_config=_real_thread_config(),
        base_system_prompt="SOUL-BASE",
    )

    assert build_full_system_prompt(host, "u1", "t1") == "SOUL-BASE"
    assert build_full_system_prompt(host, "u1", "") == "SOUL-BASE"


def test_a_thread_without_its_own_model_follows_the_global_default():
    inheriting: PromptHost = _model_host(
        global_model="claude-sonnet-5-5", thread_config=_real_thread_config()
    )
    blank_override: PromptHost = _model_host(
        global_model="claude-sonnet-5-5", thread_config=_thread_on("")
    )
    no_thread: PromptHost = _model_host(global_model="claude-sonnet-5-5")

    assert INTERIM_NOTES_HEADING in build_full_system_prompt(inheriting, "u1", "t1")
    assert INTERIM_NOTES_HEADING in build_full_system_prompt(blank_override, "u1", "t1")
    assert INTERIM_NOTES_HEADING in build_full_system_prompt(no_thread, "u1", "")


def test_the_threads_own_model_decides_over_the_global_default():
    capped_global: PromptHost = _model_host(
        global_model="claude-fable-5-2", thread_config=_thread_on("gpt-5.5")
    )

    assert INTERIM_NOTES_HEADING not in build_full_system_prompt(
        capped_global, "u1", "t1"
    )


def test_a_custom_system_prompt_still_gets_the_cap_and_thread_instructions_come_last():
    host: PromptHost = _model_host(
        global_model="claude-opus-5-5",
        thread_config=_real_thread_config(
            system_prompt="CUSTOM-BASE", instructions="Be terse."
        ),
    )

    prompt = build_full_system_prompt(host, "u1", "t1")

    assert prompt.startswith("CUSTOM-BASE")
    assert "SOUL" not in prompt
    assert prompt.index(INTERIM_NOTES_HEADING) < prompt.index(
        "## Thread-Specific Instructions"
    )


def test_a_focused_callable_prompt_is_left_exactly_as_written():
    host: PromptHost = _model_host(
        global_model="claude-fable-5-2",
        thread_config=_real_thread_config(callable=True, system_prompt="FOCUSED"),
    )

    assert build_full_system_prompt(host, "u1", "t1") == "FOCUSED"


def test_switching_the_global_model_rebuilds_a_cached_prompt():
    # The graph cache serves the compiled prompt until this hash moves, and a
    # thread with no override has nothing else in the hash that a global
    # model switch touches.
    thread = _real_thread_config()
    before = get_memory_hash(
        _model_host(global_model="gpt-5.5", thread_config=thread), "u1", "t1"
    )
    after = get_memory_hash(
        _model_host(global_model="claude-fable-5-2", thread_config=thread), "u1", "t1"
    )
    same_behavior = get_memory_hash(
        _model_host(global_model="gemini-3-pro", thread_config=thread), "u1", "t1"
    )

    assert before != after
    # Only the answer to "does the cap apply" is hashed, not the model name.
    assert before == same_behavior


def test_the_cap_sits_with_the_base_guidance_ahead_of_the_profile_and_todos():
    host: PromptHost = _model_host(
        global_model="claude-fable-5-2",
        profile=_profile(memories=[("city", "Sydney")]),
        thread_config=_real_thread_config(inject_profile_in_prompt=True),
    )

    prompt = build_full_system_prompt(host, "u1", "t1")

    assert prompt.index(INTERIM_NOTES_HEADING) < prompt.index("## User Profile")


def _held_on(model: str, *, configured: str, expired: bool = False) -> Any:
    """A thread configured for one model and held on another by a fallback."""
    from datetime import timedelta

    from nymeria.core.thread_config import ActiveLLMFallback
    from nymeria.core.time_utils import utc_now

    hold = ActiveLLMFallback(
        provider="openai",
        model=model,
        source_provider="anthropic",
        source_model=configured,
        expires_at=utc_now() + timedelta(hours=-1 if expired else 1),
    )
    return _thread_on(configured, active_llm_fallback=hold)


def test_a_thread_held_on_another_provider_drops_the_cap_for_the_hold():
    # A hold lasts across turns and the graph is rebuilt when it starts, so
    # the prompt must describe the model actually answering.
    host: PromptHost = _model_host(
        global_model="claude-fable-5-2",
        thread_config=_held_on("gpt-5.5", configured="claude-sonnet-5-5"),
        base_system_prompt="SOUL-BASE",
    )

    assert build_full_system_prompt(host, "u1", "t1") == "SOUL-BASE"


def test_a_thread_held_on_a_summarizing_model_gains_the_cap():
    host: PromptHost = _model_host(
        global_model="gpt-5.5",
        thread_config=_held_on("claude-sonnet-5-5", configured="gpt-5.5"),
    )

    assert INTERIM_NOTES_HEADING in build_full_system_prompt(host, "u1", "t1")


def test_an_expired_hold_no_longer_decides():
    # Eviction is lazy: an expired record can still sit on the config.
    host: PromptHost = _model_host(
        global_model="gpt-5.5",
        thread_config=_held_on(
            "gpt-5.5", configured="claude-sonnet-5-5", expired=True
        ),
    )

    assert INTERIM_NOTES_HEADING in build_full_system_prompt(host, "u1", "t1")


def test_a_hold_starting_or_ending_changes_the_graph_cache_hash():
    configured = "claude-sonnet-5-5"
    plain = get_memory_hash(
        _model_host(global_model="gpt-5.5", thread_config=_thread_on(configured)),
        "u1",
        "t1",
    )
    held = get_memory_hash(
        _model_host(
            global_model="gpt-5.5",
            thread_config=_held_on("gpt-5.5", configured=configured),
        ),
        "u1",
        "t1",
    )

    assert plain != held

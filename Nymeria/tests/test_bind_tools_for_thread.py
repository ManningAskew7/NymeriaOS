"""Characterization tests for ``tool_search.bind_tools_for_thread``.

These lock the exact, byte-for-byte behavior of the tool-binding entry point
before/after the F1+F13 decomposition (slice 12): the result text is asserted
because the agent parses the reload sentinels, and the ``ToolBindingResult``
fields gate downstream callers.

NOTE: several expected strings below are VERBATIM captures of the live function
output, including a Unicode arrow (``→``) in the dynamic-binding notice that
originates in ``tool_search.py``. Do not "clean it up": the whole point of this
file is to detect any change to that output. (#415 replaced the notice's
batch-wide "earlier turns never had these" claim with per-tool history lines;
``_dynamic_notice`` builds the new text group by group.)
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from nymeria.core.agent import NymeriaAgent, set_current_agent
from nymeria.core.agent_tools import expiry_clock
from nymeria.core.thread_config import (
    ExpiredToolEntry,
    TemporaryToolEntry,
    ThreadConfig,
    ThreadConfigManager,
)
from nymeria.tools import CATALOG_TOOLS, SEED_TOOLS
from nymeria.tools.tool_search import bind_tools_for_thread, thread_tool_reachability

# The package re-exports a ``tool_search`` StructuredTool that shadows the
# module attribute; only ``sys.modules`` resolves the real module for patching.
tool_search_module = sys.modules["nymeria.tools.tool_search"]

_SEED_COUNT = len({t.name for t in SEED_TOOLS})


# ---------------------------------------------------------------------------
# Harness (mirrors test_skill_kits._FakeAgent, plus a ``settings`` attribute so
# the dynamic-binding result branch is reachable).
# ---------------------------------------------------------------------------


class _StubSettings:
    def __init__(self, dynamic_tool_binding: bool = False):
        self.dynamic_tool_binding = dynamic_tool_binding


class _FakeRegistry:
    def get_tool(self, name: str):
        return None


class _FakeAgent:
    MAX_TOOL_RELOADS_PER_TURN = 1

    def __init__(self, data_dir: Path, *, role: str = "admin", dynamic: bool = False):
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.tool_registry = _FakeRegistry()
        self._pending_tool_reload: dict = {}
        self._turn_reload_count: dict = {}
        # ``settings`` is load-bearing: should_emit_reload_command() reads
        # ``agent.settings.dynamic_tool_binding`` to pick the legacy-reload vs
        # dynamic-bound result message.
        self.settings = _StubSettings(dynamic_tool_binding=dynamic)
        self.accounts_repo = SimpleNamespace(
            get_user_by_id=lambda user_id: SimpleNamespace(role=role)
        )
        self.profile_manager = SimpleNamespace(
            get_profile=lambda user_id: SimpleNamespace(
                tool_preferences=SimpleNamespace(default_thread_tools=None)
            )
        )
        self.invalidated: list[str] = []

    def invalidate_thread_config_cache(self, thread_id: str) -> None:
        self.invalidated.append(thread_id)

    def _resolve_temporary_tools(self, tc):
        return NymeriaAgent._resolve_temporary_tools(self, tc)


@pytest.fixture(autouse=True)
def _reset_current_agent():
    """Never leak the process-global current agent across tests."""
    yield
    set_current_agent(None)


def _agent(tmp_path: Path, **kw) -> _FakeAgent:
    agent = _FakeAgent(tmp_path, **kw)
    set_current_agent(agent)
    return agent


def _dynamic_notice(
    prior: int,
    new: int,
    *,
    fresh: tuple[str, ...] = (),
    re_enabled: tuple[str, ...] = (),
    relapsed: tuple[str, ...] = (),
    disabled_then_lapsed: tuple[str, ...] = (),
) -> str:
    """Verbatim dynamic-binding notice (the arrow is from the source). The
    history lines come in a fixed order: re-bound after a lapse (each entry
    pre-rendered as ``name (detail)``), re-enabled, new to the thread."""
    delta = new - prior
    suffix = f" (+{delta} new binding)." if delta > 0 else "."

    def _it(names: tuple[str, ...]) -> str:
        return "it" if len(names) == 1 else "them"

    history = ""
    if relapsed:
        history += (
            f"Re-bound after a TTL lapse: {', '.join(relapsed)}; earlier turns had "
            f"{_it(relapsed)} until then.\n"
        )
    if disabled_then_lapsed:
        history += (
            f"Re-enabled and re-bound after a TTL lapse: {', '.join(disabled_then_lapsed)}; "
            f"{_it(disabled_then_lapsed)} sat in this thread's disabled list before the "
            f"lapse, so earlier turns had {_it(disabled_then_lapsed)} only until the disable.\n"
        )
    if re_enabled:
        history += (
            f"Re-enabled: {', '.join(re_enabled)} (was in this thread's disabled "
            f"list, so recent turns could not call {_it(re_enabled)}).\n"
        )
    if fresh:
        history += (
            f"New to this thread: {', '.join(fresh)} (not in its tool list before "
            f"this call; earlier turns did not have {_it(fresh)}).\n"
        )
    return (
        "[Tools bound; callable on the next model step]\n"
        + history
        + f"Your bound list: {prior} → {new} tool(s)"
        + suffix
        + " Callable immediately after this tool result, without a graph "
        "rebuild or resume; no further enable is needed."
    )


_RELOAD_QUEUED = (
    "[Tool reload queued - STOP NOW]\n"
    "The newly-loaded tools are NOT bound to the model in this "
    "iteration. Do not write a final answer, do not explain the "
    "enablement to the user, and do not call another tool now. This "
    "graph invocation is ending after this tool result so the system "
    "can rebuild the tool list. The system will automatically prompt "
    "you again with tool_reload_resume after the tools are bound; "
    "continue the user's task and call the new tools only after that "
    "automatic resume."
)

_UNLOADABLE_MEMORY = (
    "[Error]: Cannot enable 1 tool(s); they appear in search results but "
    "their backing source is not active:\n"
    "  Other unresolved: memory_clear_all\n"
    "  Names: memory_clear_all"
)


# ---------------------------------------------------------------------------
# Early guards
# ---------------------------------------------------------------------------


def test_no_active_agent_returns_error():
    set_current_agent(None)
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u")
    assert r.ok is False
    assert r.text == "[Error]: No active agent. Cannot modify thread config."
    # pre-ttl guard: dataclass defaults (DEFAULT_TTL / None)
    assert r.ttl_key == "2h"
    assert r.ttl_seconds is None


def test_bad_ttl_returns_error(tmp_path):
    _agent(tmp_path)
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="banana")
    assert r.ok is False
    assert r.text == (
        "[Error]: Invalid tool TTL 'banana'. Format: Nm, Nh, Nd, Nw, or "
        "'permanent' (alias 'never'). Examples: 30m, 2h, 7d, 4w, permanent."
    )
    assert r.ttl_key == "2h"
    assert r.ttl_seconds is None


def test_unknown_category_returns_error(tmp_path):
    _agent(tmp_path)
    r = bind_tools_for_thread([], "nonsense_cat", "thread-a", "u")
    assert r.ok is False
    assert r.text.startswith("[Error]: Unknown category 'nonsense_cat'. Available: ")
    # post-ttl guard carries the parsed ttl
    assert r.ttl_key == "2h"
    assert r.ttl_seconds == 7200


def test_no_tool_names_returns_error(tmp_path):
    _agent(tmp_path)
    r = bind_tools_for_thread([], "", "thread-a", "u")
    assert r.ok is False
    assert r.text == "[Error]: Provide tool names via 'tools' or a category via 'category'."
    assert r.ttl_seconds == 7200


# ---------------------------------------------------------------------------
# Success paths: each reload-state message
# ---------------------------------------------------------------------------


def _header(*, requested, newly, refreshed, promoted, undisabled, noop, ttl_desc):
    return (
        f"[Success]: {requested} requested. "
        f"{newly} newly loaded, {refreshed} TTL refreshed, {promoted} promoted, "
        f"{undisabled} un-disabled, {noop} no-op "
        f"(TTL for new/refreshed: {ttl_desc})"
    )


def test_newly_added_legacy_reload_queued(tmp_path):
    agent = _agent(tmp_path)  # dynamic=False -> legacy reload
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert r.ttl_key == "2h"
    assert r.ttl_seconds == 7200
    assert r.cap_hit is False
    assert r.reload_tools == ["memory_clear_all"]
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="2h")
        + "\n  Newly loaded: memory_clear_all\n\n"
        + _RELOAD_QUEUED
    )
    assert r.text == expected
    # side effects: pending reload queued, cache invalidated, config persisted
    assert agent._pending_tool_reload["thread-a"]["new_tools"] == ["memory_clear_all"]
    assert agent._pending_tool_reload["thread-a"]["ttl"] == "2h"
    assert agent.invalidated == ["thread-a"]
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "memory_clear_all" in tc.temporary_tools


def test_newly_added_dynamic_bound_message(tmp_path):
    agent = _agent(tmp_path, dynamic=True)
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert r.reload_tools == ["memory_clear_all"]
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="2h")
        + "\n  Newly loaded: memory_clear_all\n\n"
        + _dynamic_notice(_SEED_COUNT, _SEED_COUNT + 1, fresh=("memory_clear_all",))
    )
    assert r.text == expected
    # dynamic mode does NOT queue a legacy reload
    assert agent._pending_tool_reload == {}


def test_newly_added_permanent_ttl_desc(tmp_path):
    _agent(tmp_path)
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="never")
    assert r.ok is True
    assert r.ttl_key == "never"
    assert r.ttl_seconds is None
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="permanent")
        + "\n  Newly loaded: memory_clear_all\n\n"
        + _RELOAD_QUEUED
    )
    assert r.text == expected


def test_already_default_noop(tmp_path):
    _agent(tmp_path)  # bash_execute is a SEED member -> default-bound
    r = bind_tools_for_thread(["bash_execute"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert r.reload_tools == []
    expected = (
        _header(requested=1, newly=0, refreshed=0, promoted=0, undisabled=0,
                noop=1, ttl_desc="2h")
        + "\n  Already bound (default set, no change): bash_execute\n\n"
        + "No binding changes; nothing to reload."
    )
    assert r.text == expected


def test_reload_cap_hit_message(tmp_path):
    agent = _agent(tmp_path)  # legacy mode
    agent._turn_reload_count = {"thread-a": 1}  # already at the cap (1)
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert r.cap_hit is True
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="2h")
        + "\n  Newly loaded: memory_clear_all\n\n"
        + "[Reload cap hit]: this turn has already triggered 1/1 in-turn "
        "graph rebuilds. The new binding was persisted to this thread's "
        "config, but will NOT be bound to the model until the next user "
        "message. Do not attempt to call the newly-enabled tool(s) in this "
        "turn; answer only with that limitation if a response is needed."
    )
    assert r.text == expected
    # cap hit: persisted but no legacy reload queued
    assert agent._pending_tool_reload == {}


# ---------------------------------------------------------------------------
# Classification buckets (sequenced calls)
# ---------------------------------------------------------------------------


def test_ttl_refreshed_bucket(tmp_path):
    _agent(tmp_path, dynamic=True)
    bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="4h")
    assert r.ok is True
    assert r.reload_tools == []
    expected = (
        _header(requested=1, newly=0, refreshed=1, promoted=0, undisabled=0,
                noop=0, ttl_desc="4h")
        + "\n  TTL refreshed: memory_clear_all\n\n"
        + "No binding changes; nothing to reload."
    )
    assert r.text == expected


def test_promoted_bucket(tmp_path):
    _agent(tmp_path, dynamic=True)
    bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="never")
    assert r.ok is True
    expected = (
        _header(requested=1, newly=0, refreshed=0, promoted=1, undisabled=0,
                noop=0, ttl_desc="permanent")
        + "\n  Promoted to permanent: memory_clear_all\n\n"
        + "No binding changes; nothing to reload."
    )
    assert r.text == expected


def test_already_permanent_bucket(tmp_path):
    _agent(tmp_path, dynamic=True)
    bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="never")
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    expected = (
        _header(requested=1, newly=0, refreshed=0, promoted=0, undisabled=0,
                noop=1, ttl_desc="2h")
        + "\n  Already permanent (no change): memory_clear_all\n\n"
        + "No binding changes; nothing to reload."
    )
    assert r.text == expected


def test_un_disabled_bucket(tmp_path):
    agent = _agent(tmp_path, dynamic=True)
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="thread-a", disabled_tools=["memory_clear_all"])
    )
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert r.reload_tools == ["memory_clear_all"]
    expected = (
        _header(requested=1, newly=0, refreshed=0, promoted=0, undisabled=1,
                noop=0, ttl_desc="2h")
        + "\n  Un-disabled (removed from disabled list): memory_clear_all\n\n"
        + _dynamic_notice(_SEED_COUNT, _SEED_COUNT + 1, re_enabled=("memory_clear_all",))
    )
    assert r.text == expected
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None
    assert "memory_clear_all" not in tc.disabled_tools


# ---------------------------------------------------------------------------
# Invalid / unloadable / gating / strict / save-failure
# ---------------------------------------------------------------------------


def test_invalid_name_only(tmp_path):
    _agent(tmp_path)
    r = bind_tools_for_thread(["definitely_not_a_real_tool_xyz"], "", "thread-a", "u", ttl="2h")
    assert r.ok is False
    assert r.text == (
        "[Error]: No valid tools to enable. Unknown: definitely_not_a_real_tool_xyz"
    )
    assert r.ttl_seconds == 7200


def test_mixed_valid_and_invalid_dynamic(tmp_path):
    _agent(tmp_path, dynamic=True)
    r = bind_tools_for_thread(
        ["memory_clear_all", "definitely_not_a_real_tool_xyz"], "", "thread-a", "u", ttl="2h"
    )
    assert r.ok is True
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="2h")
        + "\n  Newly loaded: memory_clear_all"
        + "\n[Not found]: definitely_not_a_real_tool_xyz\n\n"
        + _dynamic_notice(_SEED_COUNT, _SEED_COUNT + 1, fresh=("memory_clear_all",))
    )
    assert r.text == expected


def test_developer_only_blocked_for_non_admin(tmp_path):
    _agent(tmp_path, role="user")  # hello_test is DEVELOPER_ONLY
    r = bind_tools_for_thread(["hello_test"], "", "thread-a", "u", ttl="2h")
    assert r.ok is False
    assert r.text == (
        "[Error]: Developer-only diagnostic tools cannot be enabled by this "
        "user: ['hello_test']."
    )
    assert r.ttl_seconds == 7200


def test_strict_abort_on_invalid_leaves_config_untouched(tmp_path):
    agent = _agent(tmp_path)
    r = bind_tools_for_thread(
        ["definitely_not_a_real_tool_xyz"], "", "thread-a", "u", ttl="2h", strict=True
    )
    assert r.ok is False
    assert r.text == (
        "[Error]: Tool dependency validation failed; no tools were bound.\n"
        "[Not found]: definitely_not_a_real_tool_xyz"
    )
    assert agent.thread_config_manager.get_config("thread-a") is None


def test_save_failure_rolls_back_and_errors(tmp_path):
    agent = _agent(tmp_path)
    agent.thread_config_manager.save_config = lambda config: False
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is False
    assert r.text == "[Error]: Failed to save thread config."
    assert r.ttl_seconds == 7200


def test_unloadable_only_returns_error(tmp_path, monkeypatch):
    _agent(tmp_path)
    real = tool_search_module._resolve_tool_object
    monkeypatch.setattr(
        tool_search_module,
        "_resolve_tool_object",
        lambda name, agent: None if name == "memory_clear_all" else real(name, agent),
    )
    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")
    assert r.ok is False
    assert r.text == _UNLOADABLE_MEMORY
    assert r.ttl_seconds == 7200


def test_mixed_valid_and_unloadable_success_lists_unloadable(tmp_path, monkeypatch):
    _agent(tmp_path, dynamic=True)
    real = tool_search_module._resolve_tool_object
    monkeypatch.setattr(
        tool_search_module,
        "_resolve_tool_object",
        lambda name, agent: None if name == "memory_clear_all" else real(name, agent),
    )
    # bash_execute resolves (already-default no-op); memory_clear_all unloadable
    r = bind_tools_for_thread(
        ["bash_execute", "memory_clear_all"], "", "thread-a", "u", ttl="2h"
    )
    assert r.ok is True
    expected = (
        _header(requested=1, newly=0, refreshed=0, promoted=0, undisabled=0,
                noop=1, ttl_desc="2h")
        + "\n  Already bound (default set, no change): bash_execute"
        + f"\n[Unloadable]: {_UNLOADABLE_MEMORY}\n\n"
        + "No binding changes; nothing to reload."
    )
    assert r.text == expected


def test_sensitive_tool_emits_warning(tmp_path):
    """If a SENSITIVE non-admin/dev catalog tool exists, enabling it warns."""
    from nymeria.tools import (
        ADMIN_ONLY_TOOL_NAMES,
        DEVELOPER_ONLY_TOOL_NAMES,
        static_tool_catalog,
    )
    from nymeria.tools.metadata import SecurityLevel, get_all_tool_metadata

    sensitive = None
    for name in sorted(static_tool_catalog()):
        if name in ADMIN_ONLY_TOOL_NAMES or name in DEVELOPER_ONLY_TOOL_NAMES:
            continue
        meta = get_all_tool_metadata(name)
        if meta and meta.security_level == SecurityLevel.SENSITIVE:
            sensitive = name
            break
    if sensitive is None:
        pytest.skip("no SENSITIVE non-admin/dev catalog tool available")

    _agent(tmp_path, dynamic=True)
    r = bind_tools_for_thread([sensitive], "", "thread-a", "u", ttl="2h")
    assert r.ok is True
    assert f"[Warning]: '{sensitive}' is SENSITIVE" in r.text


# ---------------------------------------------------------------------------
# thread_tool_reachability (backlog #170): resolves from the thread-config
# source, never the built tool list, so the defer path can trust it.
# ---------------------------------------------------------------------------


def _agent_with_defaults(tmp_path: Path, default_tools) -> _FakeAgent:
    """Agent whose profile carries a curated default_thread_tools list."""
    agent = _agent(tmp_path)
    agent.profile_manager = SimpleNamespace(
        get_profile=lambda user_id: SimpleNamespace(
            tool_preferences=SimpleNamespace(default_thread_tools=default_tools)
        )
    )
    return agent


def test_reachability_no_agent_is_unbound():
    set_current_agent(None)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "unbound"


def test_reachability_seed_defaults_are_bound(tmp_path):
    # default_thread_tools=None resolves to the seed set, which carries
    # tool_invoke on a fresh profile.
    _agent(tmp_path)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "bound"


def test_reachability_curated_defaults_without_tool_are_unbound(tmp_path):
    # The #164 shape: an account whose curated default_thread_tools predates
    # tool_invoke. SEED_TOOLS membership must NOT make it count as bound.
    _agent_with_defaults(tmp_path, ["bash_execute"])
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "unbound"


def test_reachability_enabled_tools_are_bound(tmp_path):
    agent = _agent_with_defaults(tmp_path, ["bash_execute"])
    tc = ThreadConfig(thread_id="thread-a")
    tc.enabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "bound"


def test_reachability_live_ttl_bound_expired_unbound(tmp_path):
    agent = _agent_with_defaults(tmp_path, ["bash_execute"])
    tc = ThreadConfig(thread_id="thread-a")
    tc.temporary_tools = {
        "tool_invoke": TemporaryToolEntry(
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
        )
    }
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "bound"

    tc.temporary_tools = {
        "tool_invoke": TemporaryToolEntry(
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)
        )
    }
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "unbound"


def test_reachability_disabled_wins_over_default_bound(tmp_path):
    # disabled_tools is authoritative at graph build, so it must win here too,
    # even when the seed defaults would otherwise carry the tool.
    agent = _agent(tmp_path)
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "disabled"


def test_reachability_disabled_wins_over_preserved_entries(tmp_path):
    # Disable is non-destructive: it leaves enabled_tools/temporary_tools
    # entries in place as preserved state. Reachability must still report
    # 'disabled' over both preserved shapes, or the defer path would treat a
    # disabled executor as callable (review F11).
    agent = _agent(tmp_path)
    tc = ThreadConfig(thread_id="thread-a")
    tc.disabled_tools = ["tool_invoke"]
    tc.enabled_tools = ["tool_invoke"]
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "disabled"

    tc.enabled_tools = []
    tc.temporary_tools = {
        "tool_invoke": TemporaryToolEntry(
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1)
        )
    }
    agent.thread_config_manager.save_config(tc)
    assert thread_tool_reachability("tool_invoke", "thread-a", "u") == "disabled"


# ---------------------------------------------------------------------------
# #415: the dynamic notice tells the truth about a tool's history
# ---------------------------------------------------------------------------


def _lapse_record(*, kit: str | None, ttl_seconds: int = 3600, expired_ago: int = 600) -> ExpiredToolEntry:
    expired_at = datetime.now(timezone.utc) - timedelta(seconds=expired_ago)
    return ExpiredToolEntry(
        expired_at=expired_at,
        enabled_at=expired_at - timedelta(seconds=ttl_seconds),
        source="skill_kit" if kit else "tool_manage",
        kit=kit,
    )


def test_rebind_after_a_lapse_names_the_lapse_not_a_missing_history(tmp_path):
    """The old notice said earlier turns never had the tool and told the model
    to trust that over its own memory. A lapsed tool WAS there until it lapsed:
    the bind now says so, with the clock and the kit window the expiry notice
    itself uses, and still clears the record."""
    agent = _agent(tmp_path, dynamic=True)
    record = _lapse_record(kit="tool-management", ttl_seconds=3600)
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="thread-a", expired_tools={"memory_clear_all": record})
    )

    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")

    assert r.ok is True and r.reload_tools == ["memory_clear_all"]
    detail = f"lapsed at {expiry_clock(record.expired_at)}, Skill Kit tool-management's 1h window"
    expected = (
        _header(requested=1, newly=1, refreshed=0, promoted=0, undisabled=0,
                noop=0, ttl_desc="2h")
        + "\n  Newly loaded: memory_clear_all\n\n"
        + _dynamic_notice(
            _SEED_COUNT, _SEED_COUNT + 1, relapsed=(f"memory_clear_all ({detail})",)
        )
    )
    assert r.text == expected
    assert "did not have" not in r.text and "Trust this result" not in r.text
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None and tc.expired_tools == {}  # the record still goes with the bind


def test_disabled_then_lapsed_tool_is_not_told_earlier_turns_had_it_until_the_lapse(tmp_path):
    """A tool disabled in this thread and later evicted by its TTL was callable
    only until the disable, not "until then" (the lapse): the bind names both
    facts in one line and never the bare lapse line or the bare re-enable line."""
    agent = _agent(tmp_path, dynamic=True)
    record = _lapse_record(kit="tool-management", ttl_seconds=3600)
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="thread-a",
            disabled_tools=["memory_clear_all"],
            expired_tools={"memory_clear_all": record},
        )
    )

    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")

    assert r.ok is True and r.reload_tools == ["memory_clear_all"]
    detail = f"lapsed at {expiry_clock(record.expired_at)}, Skill Kit tool-management's 1h window"
    assert (
        f"Re-enabled and re-bound after a TTL lapse: memory_clear_all ({detail}); it sat "
        "in this thread's disabled list before the lapse, so earlier turns had it only "
        "until the disable."
    ) in r.text
    assert "earlier turns had it until then" not in r.text
    assert "Re-enabled: memory_clear_all" not in r.text
    tc = agent.thread_config_manager.get_config("thread-a")
    assert tc is not None and tc.expired_tools == {} and tc.disabled_tools == []


def test_direct_bind_lapse_names_the_window_without_a_kit(tmp_path):
    agent = _agent(tmp_path, dynamic=True)
    record = _lapse_record(kit=None, ttl_seconds=1800)
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id="thread-a", expired_tools={"memory_clear_all": record})
    )

    r = bind_tools_for_thread(["memory_clear_all"], "", "thread-a", "u", ttl="2h")

    assert (
        f"Re-bound after a TTL lapse: memory_clear_all (lapsed at "
        f"{expiry_clock(record.expired_at)}, 30m window); earlier turns had it until then."
    ) in r.text


def test_mixed_batch_reports_each_tool_in_its_own_history_group(tmp_path):
    """One lapsed, one disabled, one genuinely new: three lines, in that order,
    and only the new one may be said to have been absent from earlier turns."""
    # Three optional catalog tools (none in the fake agent's default set).
    seed_names = {t.name for t in SEED_TOOLS}
    lapsed_tool, disabled_tool, fresh_tool = "memory_clear_all", "web_search_ddgs", "calculator"
    assert {lapsed_tool, disabled_tool, fresh_tool} <= set(CATALOG_TOOLS) - seed_names
    agent = _agent(tmp_path, dynamic=True)
    record = _lapse_record(kit="memory-kit", ttl_seconds=7200)
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="thread-a",
            disabled_tools=[disabled_tool],
            expired_tools={lapsed_tool: record},
        )
    )

    r = bind_tools_for_thread([fresh_tool, disabled_tool, lapsed_tool], "", "thread-a", "u", ttl="2h")

    assert r.ok is True
    detail = f"lapsed at {expiry_clock(record.expired_at)}, Skill Kit memory-kit's 2h window"
    notice = _dynamic_notice(
        _SEED_COUNT, _SEED_COUNT + 3,
        relapsed=(f"{lapsed_tool} ({detail})",),
        re_enabled=(disabled_tool,),
        fresh=(fresh_tool,),
    )
    assert r.text.endswith(notice)
    assert r.text.count("earlier turns") == 2  # the lapse line and the new line, never the re-enable


def test_search_marks_a_default_bound_tool_as_enabled(monkeypatch):
    """Adjacent #415 gap: default-bound tools carried no marker, so next to an
    [ENABLED permanent] neighbour they read as unbound."""
    from nymeria.core.tool_search_index import ToolSearchResponse, ToolSearchResult

    def _result(name: str, status: str) -> ToolSearchResult:
        return ToolSearchResult(
            name=name, description="d", category="memory", security_level="safe",
            tool_type="catalog", is_default=status == "default_enabled", status=status,
            score=1.0, enable_hint="hint",
        )

    response = ToolSearchResponse(
        query="q", mode="keyword", warning=None,
        results=[_result("memory_a", "default_enabled"), _result("memory_b", "enabled_permanent"), _result("memory_c", "available")],
    )
    # `_search` imports search_tools function-locally from the index module.
    monkeypatch.setattr("nymeria.core.tool_search_index.search_tools", lambda *a, **kw: response)

    text = tool_search_module._search("q", "", "thread-a", include_status=True)

    assert "  memory_a (memory, safe) [ENABLED default]\n" in text
    assert "  memory_b (memory, safe) [ENABLED permanent]\n" in text
    assert "  memory_c (memory, safe)\n" in text


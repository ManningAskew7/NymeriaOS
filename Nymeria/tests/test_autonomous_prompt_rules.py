"""Regression tests for autonomous prompt rules."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from nymeria.core.agent import NymeriaAgent
from nymeria.core.prompts import AUTONOMOUS_MODE_RULES, get_autonomous_tail_guidance
from nymeria.core.thread_config import ThreadConfig
from nymeria.core.thread_requests import ThreadRequest, format_request_prompt
from nymeria.core.todo_manager import TodoItem, TodoManager
from nymeria.core.user_profile import UserProfile
from nymeria.core.watchdog_sweep import WatchdogSweep


class FakeThreadConfigManager:
    def __init__(self, configs: dict[str, ThreadConfig] | None = None):
        self.configs = configs or {}

    def get_config(self, thread_id: str) -> ThreadConfig | None:
        return self.configs.get(thread_id)


def _agent_with_configs(configs: dict[str, ThreadConfig] | None = None) -> NymeriaAgent:
    agent = NymeriaAgent.__new__(NymeriaAgent)
    agent.thread_config_manager = FakeThreadConfigManager(configs)
    agent._base_system_prompt = "BASE PROMPT"
    # The prompt build reads the owner's role and profile for the #164
    # new-tool hint: an unknown account (role "user") with a fresh profile,
    # which has nothing new.
    doubles: Any = agent
    doubles.accounts_repo = SimpleNamespace(get_user_by_id=lambda _uid: None)
    doubles.profile_manager = SimpleNamespace(
        get_profile=lambda user_id: UserProfile(user_id=user_id)
    )
    return agent


def test_autonomous_rules_are_explicitly_non_silent():
    assert AUTONOMOUS_MODE_RULES.strip()
    assert "Do not end by choosing silence" in AUTONOMOUS_MODE_RULES
    assert "nothing to do" in AUTONOMOUS_MODE_RULES
    assert "nym_todo" in AUTONOMOUS_MODE_RULES


def test_rules_keep_the_three_block_shape_the_history_badge_cuts_on():
    blocks = AUTONOMOUS_MODE_RULES.strip().split("\n\n")
    assert (len(blocks), blocks[0], blocks[-1][:2]) == (
        3,
        "## Autonomous Run Rules",
        "- ",
    ), (
        "AUTONOMOUS_MODE_RULES must stay three blank-line-delimited blocks "
        "(the heading, one prose paragraph, one bullet list): "
        "agent_history._autonomous_message_body cuts every stored wake-up on "
        "that shape to badge its source (scheduler, watchdog, trigger). To "
        "change the shape, teach that function the new one as well; stored "
        "history keeps every older wording."
    )


# The general autonomous guidance now rides on the message tail (not the system
# prompt). get_autonomous_tail_guidance() gates it on the turn being autonomous.


def test_tail_guidance_empty_for_interactive_turns():
    assert get_autonomous_tail_guidance(False) == ""


def test_tail_guidance_carries_non_silence_rules_for_autonomous_turns():
    guidance = get_autonomous_tail_guidance(True)
    assert "## Autonomous Run Rules" in guidance
    assert "Do not end by choosing silence" in guidance
    assert "nym_todo" in guidance
    # Tail-friendly: no leading horizontal-rule separator (that was for the old
    # system-prompt append).
    assert not guidance.startswith("---")


def test_prefix_turn_metadata_appends_guidance_only_when_autonomous(monkeypatch):
    agent = _agent_with_configs()
    monkeypatch.setattr(
        agent, "_get_time_context", lambda **kwargs: "[Time: X]\n[Trigger: Y]"
    )

    autonomous = agent._prefix_turn_metadata(
        "do the thing", is_self_invoke=True, trigger_override=None, is_autonomous=True
    )
    assert autonomous.startswith("[Time: X]\n[Trigger: Y]")
    assert "## Autonomous Run Rules" in autonomous
    assert autonomous.endswith("do the thing")

    interactive = agent._prefix_turn_metadata(
        "say hi", is_self_invoke=False, trigger_override=None, is_autonomous=False
    )
    assert interactive == "[Time: X]\n[Trigger: Y]\n\nsay hi"
    assert "Autonomous Run Rules" not in interactive


# #419: a scheduled TODO whose task says "do not call any tools" was never
# closed: the task text arrives AFTER the rules, so recency won and the run
# ended without nym_todo, leaving the TODO in_progress for the watchdog.

_EXEMPTION = "make them even when the task says not to call tools"


def _scheduled_todo_bullet(guidance: str) -> str:
    return next(
        part for part in guidance.split("\n- ") if part.startswith("For scheduled TODOs")
    )


def test_todo_bookkeeping_is_exempt_from_a_no_tools_task():
    """The scheduled-TODO bullet itself says closing, rescheduling or deleting
    the TODO is run bookkeeping the task text cannot forbid."""
    bullet = _scheduled_todo_bullet(get_autonomous_tail_guidance(True))

    assert "run bookkeeping, not part of the task" in bullet
    assert _EXEMPTION in bullet
    # It names the calls it exempts, so "no tools" cannot be read as covering them.
    assert "`nym_todo`/`nym_todo_delete` calls" in bullet


def test_scheduled_wakeup_carries_the_exemption_before_the_task():
    """The real assembly for a ticker fire: metadata, then the rules with the
    exemption, then the task. Stripping the metadata (history views, RAG)
    leaves exactly the rules and the task."""
    from nymeria.core.agent_history import CONTEXT_PREFIX_PATTERN, strip_prompt_context

    agent = _agent_with_configs()
    task = "Work on TODO 583c2ced: Just reply pong. Do not call any tools."

    assembled = agent._prefix_turn_metadata(
        task,
        is_self_invoke=True,
        trigger_override=None,
        is_autonomous=True,
        source="ticker",
    )

    metadata = CONTEXT_PREFIX_PATTERN.match(assembled)
    assert metadata is not None
    exemption_at = assembled.index(_EXEMPTION)
    assert metadata.end() <= exemption_at < assembled.index(task)
    assert assembled.endswith(task)
    assert strip_prompt_context(assembled) == f"{AUTONOMOUS_MODE_RULES.strip()}\n\n{task}"


def test_request_metadata_block_explains_the_reply_contract():
    """Source-specific guidance rides in the request block, not the system
    prompt (backlog #357): the callee learns who asked, how to answer, and that
    its ordinary final message is not delivered to the asker."""
    req = ThreadRequest(
        id="req-abc12345",
        caller_thread_id="thread-42",
        caller_user_id="owner",
        caller_name="Planner",
        target_thread_id="thread-99",
        callable_name="Researcher",
        task="summarize the report",
        task_id="req-abc12345-Researcher",
    )
    prompt = format_request_prompt(task="summarize the report", req=req)
    # Routing facts the receiver needs to answer the source.
    assert prompt.startswith("[Request Metadata]\n")
    assert "request_id: req-abc12345" in prompt
    assert "source_thread_id: thread-42" in prompt
    assert "source_thread_name: Planner" in prompt
    assert "target_callable_name: Researcher" in prompt
    # Behavioural guidance: reply through the tool, the final message is not delivered.
    assert 'reply_to_thread(request_id="req-abc12345"' in prompt
    assert "your ordinary final message is not" in prompt
    assert "final=false" in prompt
    # The actual task still trails the metadata block.
    assert "[/Request Metadata]" in prompt
    assert prompt.rstrip().endswith("summarize the report")


def test_shipped_system_prompt_agrees_with_the_request_contract():
    """The shipped soul.md is in every thread's system prompt, so its guidance
    on who receives a turn's output must match the request contract: a
    thread-to-thread request is answered through the reply tool and the
    callee's final message is NOT delivered (backlog #357). It once said the
    reverse ("your final message is returned to the caller" for
    `[Trigger: Callable Thread]`), contradicting the request block on every
    request turn. Tied to the live block header, the reply-tool constant and
    the MCP client label, so renaming any of them fails here instead of
    leaving the soul stale. The "ordinary final message" phrase is a
    deliberate pin: it mirrors the request block's own wording."""
    from nymeria.config.settings import Settings
    from nymeria.core.prompts import TURN_CLIENT_LABELS
    from nymeria.core.thread_requests import REPLY_TOOL_NAME, format_request_block

    soul = Settings().soul_path.read_text(encoding="utf-8")
    block_header = format_request_block(
        ThreadRequest(
            id="req-hdr",
            caller_thread_id="thread-1",
            caller_user_id="owner",
            caller_name="Caller",
            target_thread_id="thread-2",
            callable_name="Callee",
            task="t",
            task_id="req-hdr-Callee",
        )
    ).splitlines()[0]

    assert block_header in soul
    assert f"`{REPLY_TOOL_NAME}`" in soul
    assert "your ordinary final message is not" in soul
    # The no-block case names a caller that really does read the final message.
    assert f"`Client: {TURN_CLIENT_LABELS['mcp']}`" in soul
    # The clients it is told to format for, and the internal label, are real.
    for client in ("cli", "telegram", "desktop", "internal"):
        assert f"`{TURN_CLIENT_LABELS[client]}`" in soul
    # A revert guard for the exact stale claim.
    assert "final message is returned to the caller" not in soul


# The system prompt no longer takes a turn-source argument, so it is structurally
# source-invariant. These tests guard that no mode rules and no embedded time/
# trigger metadata leak into it (that signal lives in the message tail instead),
# and that the build is deterministic (no timestamp creeps back in).


def test_default_prompt_omits_mode_rules_and_time():
    agent = _agent_with_configs()

    prompt = agent._build_full_system_prompt(user_id="default", thread_id="thread-1")

    assert "BASE PROMPT" in prompt
    assert "## Autonomous Run Rules" not in prompt
    # #419's exemption rides the message tail like the rest of the rules:
    # editing it never invalidates a cached system-prompt prefix.
    assert _EXEMPTION not in prompt
    assert "[Time:" not in prompt
    assert "[Trigger:" not in prompt
    # Deterministic: rebuilding yields the identical prefix.
    assert prompt == agent._build_full_system_prompt(
        user_id="default", thread_id="thread-1"
    )


def test_regular_custom_prompt_omits_mode_rules_and_time():
    config = ThreadConfig(thread_id="thread-1", system_prompt="CUSTOM PROMPT")
    agent = _agent_with_configs({"thread-1": config})

    prompt = agent._build_full_system_prompt(user_id="default", thread_id="thread-1")

    assert "CUSTOM PROMPT" in prompt
    assert "BASE PROMPT" not in prompt
    assert "## Autonomous Run Rules" not in prompt
    assert "[Time:" not in prompt
    assert "[Trigger:" not in prompt


def test_callable_custom_prompt_is_focused_and_omits_mode_rules_and_time():
    config = ThreadConfig(
        thread_id="callable-1",
        callable=True,
        callable_name="HelperAgent",
        system_prompt="CALLABLE PROMPT",
        inject_todos_in_prompt=True,
        inject_profile_in_prompt=True,
    )
    agent = _agent_with_configs({"callable-1": config})

    prompt = agent._build_full_system_prompt(user_id="default", thread_id="callable-1")

    assert "CALLABLE PROMPT" in prompt
    # Focused context: no soul.md, no profile/TODO injection.
    assert "BASE PROMPT" not in prompt
    assert "## Active TODOs" not in prompt
    assert "## User Profile" not in prompt
    # No mode rules and no embedded time/source: those live in the tail metadata.
    assert "## Autonomous Run Rules" not in prompt
    assert "[Time:" not in prompt
    assert "[Trigger:" not in prompt


def test_active_todos_section_uses_current_tool_names(tmp_path):
    agent = _agent_with_configs()
    agent.todo_manager = TodoManager(tmp_path)

    with agent.todo_manager.atomic_update("default") as todo_list:
        todo_list.add_item(
            "Review scheduled prompt behavior",
            scheduled_for=datetime.now(timezone.utc),
            thread_id="thread-1",
        )

    section = agent._build_active_todos_section("default", "thread-1")

    assert "nym_todo(todo_id=..., status='done')" in section
    assert "nym_todo_delete" in section
    assert "Use todo(todo_id=..., status='done')" not in section
    assert "Only todo_delete" not in section


def test_watchdog_nudge_uses_current_tool_names_and_no_silence_language():
    sweep = WatchdogSweep.__new__(WatchdogSweep)
    sweep.staleness_minutes = 20

    message = sweep._build_nudge_message(
        [
            TodoItem(
                id="abc12345",
                task="Check stale task",
                thread_id="thread-1",
                updated_at=datetime(2026, 4, 27, tzinfo=timezone.utc),
            )
        ]
    )

    # Current tool names, in the invocation form the message teaches. The
    # third repair (schedule/recurrence) replaced the notes rewrite that
    # re-armed the alert it was supposed to answer; test_watchdog_sweep.py
    # owns that pin.
    assert 'nym_todo (status="done")' in message
    assert "nym_todo_delete" in message
    assert "nym_todo (scheduled_for=..., plus recurrence=... if it repeats)" in message
    # The repair must prescribe a schedule, never a bare recurrence: an
    # unscheduled recurrence is watchdog-exempt but never fires.
    assert "an unscheduled recurrence never fires" in message
    assert "remain silent" not in message.lower()
    assert "stay silent" not in message.lower()


def test_shipped_system_prompt_says_thinking_is_never_shown():
    """2026-11-10 incident (intake a737): the model wrote a draft and its
    "reminder set" note inside an interleaved thinking block, sent only a
    closing line, and later told the user the text was "in my message
    above". The soul now says thinking is invisible. The claim is tied to the
    behavior it describes: chat-app bots receive a thinking event with no
    content, so a future thinking relay fails here and the sentence gets
    revisited instead of going quietly false."""
    import asyncio

    from nymeria.config.settings import Settings
    from nymeria.triggers.sse_consumer import dispatch_event

    soul = Settings().soul_path.read_text(encoding="utf-8")
    flat = " ".join(soul.split())
    assert "Your thinking is never shown to the user" in flat
    assert "goes in visible text" in flat

    seen: list[tuple] = []

    class _Handler:
        async def on_thinking(self, *args, **kwargs):
            seen.append((args, kwargs))

    asyncio.run(
        dispatch_event(
            {"type": "thinking", "content": "I've drafted a reply to Jordan"},
            _Handler(),  # type: ignore[arg-type]
            0,
        )
    )
    assert seen == [((), {})]


# #669: a curated or kit-bound thread may hold nym_todo without
# nym_todo_delete (one production thread did). Every piece of TODO
# guidance told it to delete with a tool it did not have, and the Active
# TODOs block said nothing else could stop a series.


def _todo_guidance_texts(tmp_path) -> dict[str, str]:
    agent = _agent_with_configs()
    agent.todo_manager = TodoManager(tmp_path)
    with agent.todo_manager.atomic_update("default") as todo_list:
        todo_list.add_item(
            "Daily check", scheduled_for=datetime.now(timezone.utc), thread_id="thread-1",
        )
    sweep = WatchdogSweep.__new__(WatchdogSweep)
    sweep.staleness_minutes = 20
    return {
        "autonomous rules": _scheduled_todo_bullet(get_autonomous_tail_guidance(True)),
        "active todos block": agent._build_active_todos_section("default", "thread-1"),
        "watchdog nudge": sweep._build_nudge_message(
            [
                TodoItem(
                    id="abc12345", task="Check stale task", thread_id="thread-1",
                    updated_at=datetime(2026, 4, 27, tzinfo=timezone.utc),
                )
            ]
        ),
    }


def test_every_todo_guidance_gives_a_way_to_close_a_todo_without_nym_todo_delete(tmp_path):
    for where, text in _todo_guidance_texts(tmp_path).items():
        assert "nym_todo_delete" in text, where
        # The route that needs only nym_todo, spelled as a call the agent can make.
        flat = " ".join(text.split())
        assert "clear_recurrence=true" in flat, where
        assert "no nym_todo_delete" in flat.replace("`", ""), where


def test_the_active_todos_block_no_longer_says_only_delete_stops_a_series(tmp_path):
    section = _todo_guidance_texts(tmp_path)["active todos block"]

    assert "Only nym_todo_delete" not in section
    assert "\u2014" not in section  # no em dash in a model-facing string


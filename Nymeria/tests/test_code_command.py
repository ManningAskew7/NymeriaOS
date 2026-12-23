"""Tests for the ``/code`` command (user-driven Claude Code, no model in the loop).

The command reuses the ``claude_code`` tool's run builder and background
watcher, so the run itself is faked at ``tools.claude_code.prepare_run`` (the
handler imports it function-locally, so the module attribute is the seam) and
no real Claude Code is ever spawned. What is pinned here is the command's own
contract: the gates, the flag semantics, the inline-or-ack decision, ``/stop``
reaching the run, and the model-free delivery (history record under the
thread hold, a real turn stream buffer opened BEFORE ``task_started`` so bots
attach to this turn and not the previous one, the bookends, and the
notification fallback), never a model completion turn.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

import nymeria.config as config_module
import nymeria.core.activity_log as activity_log_module
import nymeria.core.agent as agent_module
import nymeria.core.agent_memory_seed as memory_seed_module
import nymeria.core.claude_code_overrides as overrides_module
import nymeria.core.event_bus as event_bus_module
import nymeria.core.notification_dispatch as notification_module
import nymeria.tools.claude_code_background as bg
from nymeria.core import claude_code_delivery as delivery
from nymeria.core import command_executor_claude_code as code_cmd
from nymeria.core.command_service import CommandContext, CommandService
from nymeria.core.pending_prompt_queue import reset_pending_queue_for_tests
from nymeria.core.thread_lock_manager import ThreadLockManager
from nymeria.core.turn_stream_buffer import (
    STATE_DONE,
    get_turn_stream_registry,
    reset_turn_stream_registry,
)
from nymeria.tools.claude_code_bridge import ClaudeCodeResult

from tests.test_command_service import _FakeAccountsRepo  # shared fake

# The package re-exports the TOOL under the module's name, so the module
# itself (the handler's import target) is reached through importlib.
claude_module = importlib.import_module("nymeria.tools.claude_code")
PreparedRun = claude_module.PreparedRun

THREAD = "telegram_42"


def run(coro):
    return asyncio.run(coro)


def _ctx(**overrides) -> CommandContext:
    base: dict[str, Any] = dict(
        user_id="owner",
        thread_id=THREAD,
        actor="user",
        surface="telegram",
        is_admin=True,
    )
    base.update(overrides)
    return CommandContext(**base)


class _Graph:
    def __init__(self) -> None:
        self.updates: list[tuple[dict, dict]] = []
        self.existing: list[Any] = []  # messages already in the checkpoint
        self.get_state_raises = False

    def update_state(self, config, values):
        self.updates.append((config, values))

    def get_state(self, config):
        if self.get_state_raises:
            raise RuntimeError("state unavailable")
        written = [m for _, values in self.updates for m in values.get("messages", [])]
        return SimpleNamespace(values={"messages": [*self.existing, *written]})

    def messages_written(self) -> list[list[Any]]:
        return [list(values["messages"]) for _, values in self.updates]


class _Agent:
    """The slice of NymeriaAgent the command, the hold, and the tee touch."""

    def __init__(self) -> None:
        self._thread_locks = ThreadLockManager()
        self._default_graph = _Graph()
        self.thread_config_manager = None
        self.accounts_repo = _FakeAccountsRepo(default_role="admin")
        self.accounts_repo.owners[THREAD] = "owner"
        self.settings = SimpleNamespace(llm_model="test-model")
        self.patched: list[tuple[str, int]] = []  # (thread, updates-so-far)
        self.patch_raises = False
        self.aborted: list[str] = []
        # The REAL fresh-thread seeder (#341), over this fake's graph and
        # gates. The fixture marks THREAD seeded so the delivery tests see
        # only their own exchange; the seed tests clear that.
        self._memory_seeded_threads: set[str] = {THREAD}
        self.skip_seed = False

    _seed_memory_init_if_empty_sync = agent_module.NymeriaAgent._seed_memory_init_if_empty_sync

    def _thread_skip_memory_seed(self, thread_id):
        return self.skip_seed

    def _patch_dangling_tool_calls(self, graph, config):
        if self.patch_raises:
            raise RuntimeError("checkpoint unreadable")
        self.patched.append((config["configurable"]["thread_id"], len(graph.updates)))
        return 0

    def get_context_stats(self, thread_id):
        return {"total_tokens": 1}

    def _get_llm_config_for_thread(self, thread_id):
        return SimpleNamespace(model=None)

    def abort_with_cascade(self, thread_id, *, restore_queue=False):
        self.aborted.append(thread_id)
        return []


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Fake settings, agent, run builder, and event sinks around one test."""
    settings = SimpleNamespace(
        project_root=tmp_path,
        data_dir=tmp_path / "data",
        nymeria_claude_code_url=None,
        nymeria_claude_code_roots=None,
        nymeria_claude_code_model=None,
        user_timezone="UTC",
    )
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)
    agent = _Agent()
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: agent)
    monkeypatch.setattr(
        memory_seed_module,
        "build_init_seed_exchange",
        lambda user_id, thread_id: [
            HumanMessage(content=f"SEED {user_id} {thread_id}", id="seed-h"),
            AIMessage(content="seeded", id="seed-a"),
        ],
    )
    reset_turn_stream_registry()
    reset_pending_queue_for_tests()
    delivery.reset_registry_for_tests()

    events: list[dict] = []
    registry = get_turn_stream_registry()

    def fake_publish(**kw):
        # Pin what the bots will see when they attach on this event: the
        # thread's CURRENT buffer at publish time.
        current = registry.get(str(kw["thread_id"]))
        kw["buffer_at_publish"] = current.snapshot() if current else None
        events.append(kw)

    monkeypatch.setattr(event_bus_module, "publish_autonomous_event", fake_publish)
    chunks: list[dict] = []
    monkeypatch.setattr(
        event_bus_module,
        "publish_agent_stream_chunk",
        lambda chunk, **kw: chunks.append(chunk) or True,
    )
    activity: list[tuple] = []
    monkeypatch.setattr(
        activity_log_module,
        "log_activity",
        lambda *a, **kw: activity.append((a, kw)),
    )
    notifications: list[tuple] = []
    monkeypatch.setattr(
        notification_module,
        "create_in_app_notification",
        lambda *a, **kw: notifications.append((a, kw)) or "ok",
    )
    # The tool's model-relay path must never fire for /code.
    relays: list[Any] = []
    monkeypatch.setattr(bg, "_submit_completion_prompt", lambda job, report: relays.append(job))
    monkeypatch.setattr(bg, "INLINE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(bg, "END_TURN_SETTLE_SECONDS", 0.2)
    bg.reset_jobs_for_tests()
    monkeypatch.setattr(code_cmd, "INLINE_WAIT_SECONDS", 0.5)

    calls: list[dict] = []
    state = SimpleNamespace(
        result=ClaudeCodeResult(ok=True, result_text="PONG", session_id="sess-1"),
        release=threading.Event(),
        resume_session_id=None,
    )
    state.release.set()

    def fake_prepare_run(settings_arg, **kwargs):
        calls.append(dict(kwargs))
        cancel = kwargs["abort_event"]

        def producer():
            state.release.wait(5)
            if cancel.is_set():
                return ClaudeCodeResult(
                    ok=False, is_error=True, error="cancelled", subtype="cancelled"
                )
            return state.result

        return PreparedRun(
            producer=producer,
            persist=lambda r: None,
            run_cwd=str(tmp_path),
            resume_session_id=state.resume_session_id,
        )

    monkeypatch.setattr(claude_module, "prepare_run", fake_prepare_run)
    monkeypatch.setattr(claude_module, "stored_session_id", lambda s, t, d: "sess-stored")

    yield SimpleNamespace(
        settings=settings,
        agent=agent,
        events=events,
        chunks=chunks,
        activity=activity,
        notifications=notifications,
        relays=relays,
        calls=calls,
        state=state,
        registry=registry,
    )
    # Never leave a blocked producer behind for the next test.
    state.release.set()
    _wait_for(lambda: delivery.active_job(THREAD) is None, 3.0)
    delivery.reset_registry_for_tests()
    reset_turn_stream_registry()
    reset_pending_queue_for_tests()


def _execute(raw: str, ctx: CommandContext | None = None):
    # No ``api``: the service builds its in-process backend client over the
    # (faked) current agent, which is what ``/stop`` dispatches through.
    return run(CommandService().execute(ctx or _ctx(), raw))


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _completed(env) -> bool:
    return any(e["event_type"] == "task_completed" for e in env.events)


def _buffer_events(buffer) -> list[dict]:
    return [json.loads(payload) for _, _, payload in buffer._entries_after(0)]


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #


def test_code_is_refused_for_non_admins_agents_and_threadless_callers(env) -> None:
    denied = _execute("/code fix it", _ctx(is_admin=False))
    assert denied.success is False
    assert "requires an admin user" in denied.markdown

    # An agent without full command access (here: not an admin account).
    agent = _execute("/code fix it", _ctx(actor="agent", source="agent", is_admin=False))
    assert agent.success is False
    assert "needs full agent command access" in agent.markdown

    threadless = _execute("/code fix it", _ctx(thread_id=None))
    assert threadless.success is False
    assert "requires an active thread" in threadless.markdown

    assert env.calls == [], "no run may start behind a refused gate"


def test_unknown_admin_verdict_is_refused_by_the_handler(env) -> None:
    # The dispatcher only refuses a definite False; this command is host RCE,
    # so the handler itself refuses None (fail closed).
    unknown = _execute("/code fix it", _ctx(is_admin=None))
    assert unknown.success is False
    assert "requires an admin user" in unknown.markdown
    assert env.calls == []


# --------------------------------------------------------------------------- #
# Dispatch semantics
# --------------------------------------------------------------------------- #


def test_quick_run_replies_inline_and_records_history_under_the_hold(env) -> None:
    result = _execute("/code reply PONG")

    assert result.success is True, result.markdown
    assert "PONG" in result.markdown
    assert "session_id: sess-1" in result.markdown
    assert result.data["session_id"] == "sess-1"
    assert result.data.get("detached") is None

    (call,) = env.calls
    assert call["prompt"] == "reply PONG"
    assert call["cli_mode"] == "bypassPermissions"
    assert call["resume"] is True
    assert call["thread_id"] == THREAD
    # The run's cancel signal is its own event, not the thread abort flag.
    assert isinstance(call["abort_event"], threading.Event)
    assert call["abort_event"] is not env.agent._thread_locks.get_abort_event(THREAD)

    # The exchange is recorded: a hidden wake-up carrying the output as
    # data, then the relayed text as the assistant message, with dangling
    # tool calls patched BEFORE the write (the patch saw zero updates).
    (config, values) = env.agent._default_graph.updates[0]
    assert config["configurable"]["thread_id"] == THREAD
    human, ai = values["messages"]
    assert isinstance(human, HumanMessage)
    assert human.additional_kwargs.get("internal_type") == "autonomous_wakeup"
    assert "[Trigger: Claude Code | Client: N/A (Internal)]" in human.content
    assert "PONG" in human.content
    assert human.id
    assert isinstance(ai, AIMessage) and "PONG" in ai.content
    assert env.agent.patched == [(THREAD, 0)]

    # The hold is released cleanly and the ledger records the job.
    locks = env.agent._thread_locks
    assert locks.get_lock(THREAD).locked() is False
    assert locks.get_lock_info(THREAD) is None
    assert env.activity[0][0][0].value == "task_completed"
    assert delivery.last_outcome(THREAD) == (result.data["job_id"], "completed")

    # Inline replies publish no bookends and never wake the model.
    assert env.events == []
    assert env.relays == []


def test_thread_mode_override_beats_the_bypass_default_but_not_an_explicit_mode(
    env, monkeypatch
) -> None:
    monkeypatch.setattr(
        overrides_module,
        "get_effective_claude_code_mode",
        lambda thread_id, default, **kw: "dont_ask",
    )
    _execute("/code fix it")
    assert env.calls[-1]["cli_mode"] == "dontAsk"

    _execute("/code --mode bypass fix it")
    assert env.calls[-1]["cli_mode"] == "bypassPermissions"


def test_new_flag_mode_option_and_dir_reach_the_run_builder(env) -> None:
    result = _execute("/code --new --mode plan --dir sub/dir draft a plan for --verbose output")

    assert result.success is True, result.markdown
    (call,) = env.calls
    assert call["resume"] is False
    assert call["cli_mode"] == "plan"
    assert call["working_dir"] == "sub/dir"
    # Once the rest param starts, option-looking words belong to the prompt.
    assert call["prompt"] == "draft a plan for --verbose output"


def test_resume_flag_is_accepted_and_keeps_the_default(env) -> None:
    result = _execute("/code --resume yes, do it")
    assert result.success is True, result.markdown
    assert env.calls[0]["resume"] is True
    assert env.calls[0]["prompt"] == "yes, do it"


def test_invalid_mode_is_rejected_before_any_run(env) -> None:
    result = _execute("/code --mode yolo fix it")
    assert result.success is False
    assert env.calls == []


def test_failed_run_is_an_error_reply(env) -> None:
    env.state.result = ClaudeCodeResult(ok=False, is_error=True, error="runner unreachable")
    result = _execute("/code fix it")
    assert result.success is False
    assert "failed" in result.markdown
    assert "runner unreachable" in result.markdown
    assert delivery.last_outcome(THREAD)[1] == "failed"


def test_inline_record_is_skipped_when_a_turn_holds_the_thread(env, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "INLINE_HOLD_SECONDS", 0.1)
    lock = env.agent._thread_locks.get_lock(THREAD)
    assert lock.acquire(blocking=False)
    try:
        result = _execute("/code fix it")
        assert result.success is True, result.markdown
        assert "PONG" in result.markdown
        assert env.agent._default_graph.updates == []
        assert env.activity[0][1]["metadata"]["history"] is False
    finally:
        lock.release()


# --------------------------------------------------------------------------- #
# Long runs: ack, then model-free delivery as a holder turn
# --------------------------------------------------------------------------- #


def test_long_run_acks_then_delivers_as_a_holder_turn_without_a_model(env) -> None:
    env.state.release.clear()
    env.state.resume_session_id = "sess-prev"

    ack = _execute("/code refactor everything")

    assert ack.success is True, ack.markdown
    assert ack.data["detached"] is True
    job_id = ack.data["job_id"]
    assert f"job {job_id}" in ack.markdown
    assert "resuming session sess-prev" in ack.markdown
    assert "/code <reply>" in ack.markdown
    assert env.events == [], "nothing is published until the run finishes"
    assert delivery.active_job(THREAD) is not None

    env.state.result = ClaudeCodeResult(
        ok=True, result_text="Plan: 1. do X. Shall I proceed?", session_id="sess-2"
    )
    env.state.release.set()
    assert _wait_for(lambda: _completed(env))

    started, completed = env.events
    task_id = f"claude-code-{job_id}"
    assert started["event_type"] == "task_started"
    assert (started["thread_id"], started["task_id"]) == (THREAD, task_id)
    assert started["data"]["source"] == "claude_code"
    assert completed["task_id"] == task_id
    assert "Shall I proceed?" in completed["data"]["content"]
    assert completed["data"]["session_id"] == "sess-2"
    assert "error" not in completed["data"]

    # The turn stream buffer (what bots and the desktop attach to) is THIS
    # turn, opened before task_started went out, and holds the result.
    buffer = env.registry.get(THREAD)
    assert buffer is not None
    assert started["buffer_at_publish"]["turn_id"] == buffer.turn_id
    assert started["buffer_at_publish"]["state"] == "live"
    snap = buffer.snapshot()
    assert snap["state"] == STATE_DONE
    assert snap["holder_kind"] == "autonomous"
    assert snap["user_message_internal"] is True
    wire = _buffer_events(buffer)
    assert [e["type"] for e in wire] == ["turn_started", "response", "done"]
    assert "Shall I proceed?" in wire[1]["content"]
    # The legacy firehose path saw the same chunk.
    assert env.chunks == [{"type": "response", "content": completed["data"]["content"]}]

    # History was written under the hold, anchored to the buffer.
    (_, values) = env.agent._default_graph.updates[0]
    human, ai = values["messages"]
    assert human.id == snap["user_message_id"]
    assert "Shall I proceed?" in ai.content

    locks = env.agent._thread_locks
    assert locks.get_lock(THREAD).locked() is False
    assert locks.get_lock_info(THREAD) is None
    assert env.relays == []
    assert env.notifications == []
    assert env.activity and env.activity[0][0][0].value == "task_completed"
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (job_id, "completed")


def test_delivery_replaces_a_retained_previous_turn_buffer(env) -> None:
    # A chat turn finished moments ago: its buffer is retained, and a bot
    # attaching on task_started with no turn_id gets the thread's CURRENT
    # buffer. Delivery must have replaced it with the /code turn by then.
    previous = env.registry.begin_turn(THREAD, "owner", holder_kind="user")
    previous.append({"type": "response", "content": "PREVIOUS TURN TEXT"})
    previous.finish(STATE_DONE)

    env.state.release.clear()
    _execute("/code fix it")
    env.state.release.set()
    assert _wait_for(lambda: _completed(env))

    started = env.events[0]
    assert started["buffer_at_publish"]["turn_id"] != previous.turn_id
    current = env.registry.get(THREAD)
    assert current is not previous
    assert "PREVIOUS TURN TEXT" not in json.dumps(_buffer_events(current))
    assert "PONG" in _buffer_events(current)[1]["content"]


def test_failed_long_run_delivers_the_failure_as_content(env) -> None:
    env.state.release.clear()
    _execute("/code fix it")
    env.state.result = ClaudeCodeResult(ok=False, is_error=True, error="budget exceeded")
    env.state.release.set()
    assert _wait_for(lambda: _completed(env))

    completed = env.events[-1]
    assert "failed" in completed["data"]["content"]
    assert "budget exceeded" in completed["data"]["content"]
    # The delivery itself succeeded: the ledger, not the bookend, carries
    # the job outcome.
    assert "error" not in completed["data"]
    assert env.activity[0][0][0].value == "task_failed"
    assert _wait_for(lambda: (delivery.last_outcome(THREAD) or ("", ""))[1] == "failed")


def test_stop_cancels_the_run_and_the_result_stays_silent(env) -> None:
    env.state.release.clear()
    ack = _execute("/code fix it")
    job_id = ack.data["job_id"]

    stopped = _execute("/stop")
    assert stopped.success is True, stopped.markdown
    assert f"Claude Code job {job_id}" in stopped.markdown
    # No turn held the thread, so nothing was abort-cascaded; the run's own
    # cancel event carried the stop.
    assert env.agent.aborted == []
    assert env.calls[0]["abort_event"].is_set()

    env.state.release.set()
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    time.sleep(0.2)
    assert env.events == []
    assert env.notifications == []
    assert env.agent._default_graph.updates == []
    assert delivery.last_outcome(THREAD) == (job_id, "cancelled")

    idle = _execute("/stop")
    assert "idle" in idle.markdown.lower()


def test_busy_thread_falls_back_to_a_notification(env, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "IDLE_WAIT_SECONDS", 0.1)
    lock = env.agent._thread_locks.get_lock(THREAD)
    assert lock.acquire(blocking=False)
    try:
        env.state.release.clear()
        _execute("/code fix it")
        env.state.release.set()
        assert _wait_for(lambda: bool(env.notifications))
        assert _wait_for(lambda: any(e["event_type"] == "notification" for e in env.events))
    finally:
        lock.release()

    # Never a turn interleaved into the live one, never silent.
    assert not any(e["event_type"] in ("task_started", "task_completed") for e in env.events)
    assert env.agent._default_graph.updates == []
    (args, kwargs) = env.notifications[0]
    assert "PONG" in args[0] and args[1] == "owner" and args[2] == THREAD
    bus = next(e for e in env.events if e["event_type"] == "notification")
    assert "PONG" in bus["data"]["message"]
    assert "in_app_only" not in bus["data"]


def test_delivery_waits_for_a_live_turn_to_end(env, monkeypatch) -> None:
    monkeypatch.setattr(delivery, "IDLE_WAIT_SECONDS", 3.0)
    lock = env.agent._thread_locks.get_lock(THREAD)
    assert lock.acquire(blocking=False)
    env.state.release.clear()
    _execute("/code fix it")
    env.state.release.set()
    time.sleep(0.3)
    assert env.events == [], "must not publish while the turn holds the lock"
    lock.release()
    assert _wait_for(lambda: _completed(env))
    assert env.notifications == []
    assert len(env.agent._default_graph.updates) == 1


def test_unrepairable_tail_skips_the_history_write_but_still_delivers(env) -> None:
    env.agent.patch_raises = True
    env.state.release.clear()
    _execute("/code fix it")
    env.state.release.set()
    assert _wait_for(lambda: _completed(env))
    assert env.agent._default_graph.updates == []
    assert "PONG" in env.events[-1]["data"]["content"]
    assert [e["type"] for e in _buffer_events(env.registry.get(THREAD))] == [
        "turn_started",
        "response",
        "done",
    ]


def test_the_slot_is_held_until_the_final_delivery_lands(env, monkeypatch) -> None:
    """#340: the registry settles AFTER the delivery wait, not before it.
    While a live turn holds the thread and the finished run waits to
    deliver, the thread is NOT idle: bare /code says so, a second /code is
    refused (it would fork the session), and /status/turns counts the run."""
    monkeypatch.setattr(delivery, "IDLE_WAIT_SECONDS", 30.0)
    lock = env.agent._thread_locks.get_lock(THREAD)
    assert lock.acquire(blocking=False)
    env.state.release.clear()
    ack = _execute("/code fix it")
    job_id = ack.data["job_id"]
    job = delivery.active_job(THREAD)
    env.state.release.set()
    assert _wait_for(lambda: job.done.is_set())
    time.sleep(0.3)  # the watcher is now inside the delivery wait
    assert env.events == []

    assert delivery.active_job(THREAD) is job
    assert delivery.active_work_count() == 1
    overview = _execute("/code")
    assert f"job {job_id} is delivering its result" in overview.markdown
    assert overview.data["active_job"]["done"] is True
    refused = _execute("/code and this too")
    assert refused.success is False
    assert f"job {job_id}" in refused.markdown and "is delivering its result" in refused.markdown
    assert "`/stop` cannot cancel" in refused.markdown
    assert "/stop` to cancel it" not in refused.markdown
    assert len(env.calls) == 1, "no second run started against the session"
    # /stop leaves a finished run alone: nothing to cancel, its delivery lands.
    stopped = _execute("/stop")
    assert "idle" in stopped.markdown.lower()
    assert not env.calls[0]["abort_event"].is_set()

    lock.release()
    assert _wait_for(lambda: _completed(env))
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (job_id, "completed")
    assert env.notifications == []


def test_a_crashed_detached_delivery_still_releases_the_slot(env, monkeypatch) -> None:
    """A report that cannot be rendered still reaches the dispatcher (a
    notification naming the failure, with the raw result), and the slot
    must not stay pinned behind it."""
    env.state.release.clear()
    ack = _execute("/code fix it")
    job_id = ack.data["job_id"]

    def boom(job, report=None):
        raise RuntimeError("renderer broke")

    monkeypatch.setattr(delivery, "render_result_markdown", boom)
    env.state.release.set()
    assert _wait_for(lambda: bool(env.notifications))
    ((args, _),) = env.notifications
    assert "renderer broke" in args[0] and f"job {job_id}" in args[0] and "PONG" in args[0]
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (job_id, "completed")
    assert not _completed(env), "no holder turn without a rendered report"


def test_an_inline_render_failure_on_a_final_report_releases_the_slot(env, monkeypatch) -> None:
    real_render = delivery.render_result_markdown

    def boom(job, report=None):
        raise RuntimeError("renderer broke")

    monkeypatch.setattr(delivery, "render_result_markdown", boom)
    failed = _execute("/code fix it")
    assert failed.success is False
    assert delivery.active_job(THREAD) is None
    assert delivery.last_outcome(THREAD)[1] == "completed"
    monkeypatch.setattr(delivery, "render_result_markdown", real_render)
    admitted = _execute("/code fix it")
    assert admitted.success is True, admitted.markdown


def test_an_inline_render_failure_on_an_interim_report_keeps_the_slot(env, monkeypatch) -> None:
    """The run is still going: the watcher's FINAL settles the slot, so a
    second /code must stay refused until then."""
    from nymeria.tools.claude_code_bridge import RunObserver

    second = threading.Event()

    def streaming_prepare_run(settings_arg, **kwargs):
        env.calls.append(dict(kwargs))
        observer = RunObserver()

        def producer():
            observer.feed_event({"type": "system", "subtype": "init", "session_id": "sess-i"})
            observer.feed_event({"type": "result", "subtype": "success", "result": "step one"})
            second.wait(5)
            observer.feed_event({"type": "result", "subtype": "success", "result": "all done"})
            return ClaudeCodeResult(ok=True, result_text="all done", session_id="sess-i",
                                    end_turns=observer.turns_after(0))

        return PreparedRun(producer=producer, persist=lambda r: None, run_cwd="/repo",
                           resume_session_id=None, observer=observer)

    monkeypatch.setattr(claude_module, "prepare_run", streaming_prepare_run)
    monkeypatch.setattr(bg, "END_TURN_SETTLE_SECONDS", 0.05)
    real_render = delivery.render_result_markdown

    def boom(job, report=None):
        raise RuntimeError("renderer broke")

    monkeypatch.setattr(delivery, "render_result_markdown", boom)
    first = _execute("/code fix it")
    assert first.success is False
    job = delivery.active_job(THREAD)
    assert job is not None and job.running, "the run is still in flight"
    refused = _execute("/code and more")
    assert refused.success is False and f"job {job.id}" in refused.markdown
    assert len(env.calls) == 1

    monkeypatch.setattr(delivery, "render_result_markdown", real_render)
    second.set()
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (job.id, "completed")


# --------------------------------------------------------------------------- #
# Fresh-thread memory seed (#341)
# --------------------------------------------------------------------------- #


def _seed_and_exchange(env) -> tuple[list[Any], list[Any]]:
    written = env.agent._default_graph.messages_written()
    assert len(written) == 2, written
    return written[0], written[1]


def test_a_detached_code_on_a_fresh_thread_seeds_memory_before_its_exchange(env) -> None:
    """The delivery's history write is the thread's first: the memory-init
    seed must land ahead of it, or the thread's first model turn finds a
    non-empty checkpoint and the agent never loads its memory there."""
    env.agent._memory_seeded_threads.clear()
    env.state.release.clear()
    _execute("/code fix it")
    env.state.release.set()
    assert _wait_for(lambda: _completed(env))
    seed, exchange = _seed_and_exchange(env)
    assert [m.id for m in seed] == ["seed-h", "seed-a"]
    assert f"SEED owner {THREAD}" in seed[0].content
    human, ai = exchange
    assert human.additional_kwargs.get("internal_type") == "autonomous_wakeup"
    assert "PONG" in ai.content
    assert THREAD in env.agent._memory_seeded_threads


def test_an_inline_code_on_a_fresh_thread_seeds_memory_before_its_exchange(env) -> None:
    env.agent._memory_seeded_threads.clear()
    reply = _execute("/code fix it")
    assert reply.success is True and "PONG" in reply.markdown
    seed, exchange = _seed_and_exchange(env)
    assert [m.id for m in seed] == ["seed-h", "seed-a"]
    assert "PONG" in exchange[1].content


def test_a_thread_with_history_is_not_reseeded_by_a_code_write(env) -> None:
    env.agent._memory_seeded_threads.clear()
    env.agent._default_graph.existing = [HumanMessage(content="earlier chat", id="h0")]
    reply = _execute("/code fix it")
    assert "PONG" in reply.markdown, "the run must have replied inline"
    written = env.agent._default_graph.messages_written()
    assert len(written) == 1 and "PONG" in written[0][1].content
    assert THREAD in env.agent._memory_seeded_threads


def test_a_second_code_run_does_not_seed_again(env) -> None:
    env.agent._memory_seeded_threads.clear()
    assert "PONG" in _execute("/code fix it").markdown
    assert "PONG" in _execute("/code and again").markdown
    written = env.agent._default_graph.messages_written()
    assert [m.id for m in written[0]] == ["seed-h", "seed-a"]
    assert len(written) == 3, "seed, then one exchange per run"
    assert all("PONG" in batch[1].content for batch in written[1:])


def test_a_failed_seed_state_check_still_records_the_exchange(env) -> None:
    env.agent._memory_seeded_threads.clear()
    env.agent._default_graph.get_state_raises = True
    reply = _execute("/code fix it")
    assert "PONG" in reply.markdown, "the run must have replied inline"
    written = env.agent._default_graph.messages_written()
    assert len(written) == 1 and "PONG" in written[0][1].content
    # A failed state read does NOT mark the thread seeded: the next write
    # retries, exactly as the chat pre-flight does. (The retry then finds a
    # non-empty checkpoint, so the seed is gone for good on this thread:
    # that is the pre-existing chat behavior on a state-read failure.)
    assert THREAD not in env.agent._memory_seeded_threads
    env.agent._default_graph.get_state_raises = False
    assert "PONG" in _execute("/code again").markdown
    assert THREAD in env.agent._memory_seeded_threads, "the retry ran the gate"
    assert len(env.agent._default_graph.messages_written()) == 2


def test_a_shadow_thread_is_not_seeded_by_a_code_write(env) -> None:
    env.agent._memory_seeded_threads.clear()
    env.agent.skip_seed = True
    reply = _execute("/code fix it")
    assert "PONG" in reply.markdown, "the run must have replied inline"
    written = env.agent._default_graph.messages_written()
    assert len(written) == 1 and "PONG" in written[0][1].content
    assert THREAD in env.agent._memory_seeded_threads, "the skip is recorded as seeded"


def test_second_dispatch_is_refused_while_a_run_is_in_flight(env) -> None:
    env.state.release.clear()
    first = _execute("/code fix it")
    assert first.data["detached"] is True

    second = _execute("/code and this too")
    assert second.success is False
    assert f"job {first.data['job_id']} is still running" in second.markdown
    assert len(env.calls) == 1

    env.state.release.set()
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)


def test_claim_is_atomic_across_a_concurrent_dispatch(env, monkeypatch) -> None:
    # A job claimed by another dispatch after this one's active check must
    # still refuse this one at the claim (check-and-set under one lock).
    other = bg.ClaudeCodeJob(
        id="other1",
        thread_id=THREAD,
        user_id="owner",
        prompt="x",
        cwd="/",
        mode="plan",
        started_at=time.time(),
        detached_message="",
    )
    original_active = delivery.active_job

    def active_then_claimed(thread_id):
        found = original_active(thread_id)
        if found is None:
            delivery.claim(other)
        return found

    monkeypatch.setattr(delivery, "active_job", active_then_claimed)
    result = _execute("/code fix it")
    assert result.success is False
    assert "job other1" in result.markdown
    assert env.events == []


def test_code_is_refused_while_the_agents_tool_run_is_live(env) -> None:
    """The agent's tool runs live in the shared registry, not this command's:
    a /code that resumed the session one of them is on would fork it."""
    tool_job = bg.ClaudeCodeJob(
        id="t00l",
        thread_id=THREAD,
        user_id="owner",
        prompt="agent work",
        cwd="/repo",
        mode="dontAsk",
        started_at=time.time() - 5,
        detached_message="",
    )
    bg.register(tool_job)
    refused = _execute("/code fix it")
    assert refused.success is False
    assert "job t00l" in refused.markdown and "still running" in refused.markdown
    assert env.calls == []

    overview = _execute("/code")
    assert "job t00l (started by the agent's tool) is running" in overview.markdown
    assert overview.data["active_job"]["id"] == "t00l"
    assert overview.data["active_job"]["via"] == "tool"

    tool_job.done.set()
    admitted = _execute("/code fix it")
    assert admitted.success is True, admitted.markdown
    assert len(env.calls) == 1


def test_a_code_followup_takes_the_registry_slot_and_stop_reaches_it(env) -> None:
    """A prompt queued on a live /code session (the tool's resume=<job>) runs
    as a follow-up that IS a /code run: bare /code shows it, a second /code is
    refused while it runs, /stop cancels it, and the FINAL of the run it was
    queued on names it."""
    env.state.release.clear()
    first_release = env.state.release
    ack = _execute("/code first task")
    first_id = ack.data["job_id"]
    first_job = delivery.active_job(THREAD)
    assert first_job is not None
    first_job.observer.set_session_id("sess-live")
    assert first_job.queue_followup("and then this") == 1
    # The follow-up must block so its in-flight state is observable.
    env.state.release = threading.Event()
    first_release.set()
    assert _wait_for(lambda: len(env.calls) == 2)
    assert env.calls[1]["resume"] == "sess-live"
    assert "and then this" in env.calls[1]["prompt"]

    assert _wait_for(lambda: delivery.active_job(THREAD) is not None
                     and delivery.active_job(THREAD).id != first_id)
    followup = delivery.active_job(THREAD)
    assert followup.running and followup.resumed_session_id == "sess-live"
    # The first run's delivered FINAL carries the follow-up's job id, and
    # settles the first run's outcome without touching the follow-up's slot.
    assert _wait_for(lambda: bool(env.agent._default_graph.updates))
    (_, values) = env.agent._default_graph.updates[0]
    assert f"started as job {followup.id}" in values["messages"][1].content
    # The first run's outcome is recorded once its delivery lands (#340), and
    # settling it never evicts the follow-up from the slot it took.
    assert _wait_for(lambda: delivery.last_outcome(THREAD) == (first_id, "completed"))
    assert delivery.active_job(THREAD) is followup

    refused = _execute("/code a third thing")
    assert refused.success is False and f"job {followup.id}" in refused.markdown
    overview = _execute("/code")
    assert f"job {followup.id} is running" in overview.markdown

    stopped = _execute("/stop")
    assert f"Claude Code job {followup.id}" in stopped.markdown
    assert env.calls[1]["abort_event"].is_set()
    env.state.release.set()
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (followup.id, "cancelled")


def test_a_delayed_first_delivery_does_not_overwrite_the_followups_outcome(env, monkeypatch) -> None:
    """#340 review: outcomes are recorded when KNOWN, the slot released when
    the delivery lands. The first run's delivery is held behind a live turn
    while its follow-up finishes and delivers first (the follow-up holds the
    slot); once the first run's delivery lands, the last-run record must
    still name the follow-up, and the slot must be empty."""
    monkeypatch.setattr(delivery, "IDLE_WAIT_SECONDS", 30.0)
    env.state.release.clear()
    first_release = env.state.release
    ack = _execute("/code first task")
    first_id = ack.data["job_id"]
    first_job = delivery.active_job(THREAD)
    first_job.observer.set_session_id("sess-live")
    assert first_job.queue_followup("and then this") == 1
    followup_release = threading.Event()
    env.state.release = followup_release
    lock = env.agent._thread_locks.get_lock(THREAD)
    assert lock.acquire(blocking=False)
    first_release.set()  # first run ends; its FINAL waits behind the lock
    assert _wait_for(lambda: len(env.calls) == 2)
    assert _wait_for(lambda: delivery.active_job(THREAD) is not None
                     and delivery.active_job(THREAD).id != first_id)
    followup = delivery.active_job(THREAD)
    # The first run's outcome is on record as soon as it is known (the
    # watcher records it right after starting the follow-up, so wait).
    assert _wait_for(lambda: delivery.last_outcome(THREAD) == (first_id, "completed"))
    followup_release.set()
    assert _wait_for(lambda: followup.done.is_set())
    time.sleep(0.3)
    assert env.events == [], "both FINALs wait behind the live turn"
    # The follow-up's outcome supersedes the first run's, delivery or not.
    assert delivery.last_outcome(THREAD) == (followup.id, "completed")
    lock.release()
    assert _wait_for(lambda: len([e for e in env.events if e["event_type"] == "task_completed"]) == 2)
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (followup.id, "completed")


def test_result_is_a_notification_when_no_agent_is_running(env, monkeypatch) -> None:
    """No agent means no holder turn; the notification path needs none, and
    the user asked for this output."""
    env.state.release.clear()
    _execute("/code fix it")
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: None)
    env.state.release.set()
    assert _wait_for(lambda: bool(env.notifications))
    ((args, _),) = env.notifications
    assert "PONG" in args[0] and args[1] == "owner" and args[2] == THREAD
    assert any(e["event_type"] == "notification" for e in env.events)
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)


def test_a_dropped_holder_turn_falls_back_to_a_notification(env) -> None:
    """An admin's /code on a thread another user owns: the thread-state guard
    refuses the holder turn, and the run's output still reaches whoever
    dispatched it instead of being logged away."""
    env.state.release.clear()
    _execute("/code fix it")
    env.agent.accounts_repo.owners[THREAD] = "someone-else"
    env.state.release.set()
    assert _wait_for(lambda: bool(env.notifications))
    ((args, _),) = env.notifications
    assert "PONG" in args[0] and args[1] == "owner"
    assert not _completed(env), "no holder turn was fired on the foreign thread"
    # The bots route bus notifications by THREAD, which would post the output
    # into the other user's chat: the dispatcher gets the in-app item only.
    time.sleep(0.2)
    assert env.events == []


def test_a_failed_code_final_still_names_its_dropped_followups(env) -> None:
    """The failed-final text takes its own branch; the fate of the queued
    follow-ups must ride it all the same."""
    env.state.release.clear()
    env.state.result = ClaudeCodeResult(ok=False, is_error=True, error="runner died")
    _execute("/code fix it")
    first_job = delivery.active_job(THREAD)
    assert first_job.queue_followup("and then this") == 1
    env.state.release.set()
    assert _wait_for(lambda: bool(env.agent._default_graph.updates))
    (_, values) = env.agent._default_graph.updates[0]
    text = values["messages"][1].content
    assert "failed after" in text and "runner died" in text
    assert "DROPPED" in text and "'and then this'" in text
    assert len(env.calls) == 1, "no follow-up started without a session id"


def test_a_start_failure_does_not_pin_the_code_slot(env, monkeypatch) -> None:
    def cannot_start(job, producer, on_complete=None):
        raise RuntimeError("can't start new thread")

    real_start_job = bg.start_job
    monkeypatch.setattr(bg, "start_job", cannot_start)
    failed = _execute("/code fix it")
    assert failed.success is False
    assert delivery.active_job(THREAD) is None
    monkeypatch.setattr(bg, "start_job", real_start_job)
    admitted = _execute("/code fix it")
    assert admitted.success is True, admitted.markdown


# --------------------------------------------------------------------------- #
# Overview
# --------------------------------------------------------------------------- #


def test_bare_code_reports_session_and_run_state(env) -> None:
    idle = _execute("/code")
    assert idle.success is True, idle.markdown
    assert "No Claude Code run is in flight" in idle.markdown
    assert "resumes session sess-stored" in idle.markdown
    assert idle.data["session_id"] == "sess-stored"
    assert env.calls == []

    env.state.release.clear()
    ack = _execute("/code fix it")
    running = _execute("/code")
    assert f"job {ack.data['job_id']} is running" in running.markdown
    assert running.data["active_job"]["id"] == ack.data["job_id"]

    env.state.release.set()
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    done = _execute("/code")
    assert f"Last job {ack.data['job_id']} completed" in done.markdown


def test_help_lists_code_with_its_flags() -> None:
    card = _execute("/help code")
    assert card.success is True, card.markdown
    assert "## /code" in card.markdown
    assert "--new" in card.markdown
    assert "--mode" in card.markdown


def test_every_end_turn_of_a_long_run_is_relayed_without_a_model(env, monkeypatch) -> None:
    """A /code run that ends a turn early ("suite running, will pick up") and
    a second one at exit delivers BOTH to the chat, each as its own
    model-free holder turn, tagged interim then final."""
    from nymeria.tools.claude_code_bridge import RunObserver

    second = threading.Event()

    def streaming_prepare_run(settings_arg, **kwargs):
        observer = RunObserver()

        def producer():
            observer.feed_event({"type": "system", "subtype": "init", "session_id": "sess-multi"})
            observer.feed_event({"type": "result", "subtype": "success",
                                 "result": "suite running, will pick up"})
            second.wait(5)
            observer.feed_event({"type": "result", "subtype": "success", "result": "all green"})
            return ClaudeCodeResult(ok=True, result_text="all green", session_id="sess-multi",
                                    end_turns=observer.turns_after(0))

        return PreparedRun(
            producer=producer, persist=lambda r: None, run_cwd="/repo",
            resume_session_id=None, observer=observer,
        )

    monkeypatch.setattr(claude_module, "prepare_run", streaming_prepare_run)
    # The first end-turn settles only after the command's inline wait.
    monkeypatch.setattr(code_cmd, "INLINE_WAIT_SECONDS", 0.05)
    ack = _execute("/code long job")
    assert ack.data["detached"] is True
    job_id = ack.data["job_id"]

    assert _wait_for(lambda: len(env.events) >= 2)
    started, completed = env.events[:2]
    assert started["task_id"] == f"claude-code-{job_id}-t1"
    assert started["data"]["report"] == "interim"
    assert "interim end-turn 1" in completed["data"]["content"]
    assert "suite running, will pick up" in completed["data"]["content"]
    assert f"job {job_id} (session sess-multi)" in completed["data"]["content"]
    assert delivery.active_job(THREAD) is not None, "the run is still in flight"
    # The interim exchange is in history, framed as data with the tag line.
    (_, values) = env.agent._default_graph.updates[0]
    human, _ai = values["messages"]
    assert "INTERIM end-turn 1" in human.content and "/code" in human.content

    second.set()
    assert _wait_for(lambda: len(env.events) >= 4)
    started2, completed2 = env.events[2:4]
    assert started2["task_id"] == f"claude-code-{job_id}"
    assert started2["data"]["report"] == "final"
    assert "finished after" in completed2["data"]["content"]
    assert "2 end-turn(s)" in completed2["data"]["content"]
    assert "all green" in completed2["data"]["content"]
    assert "suite running" not in completed2["data"]["content"]
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)
    assert delivery.last_outcome(THREAD) == (job_id, "completed")
    assert env.relays == [] and env.notifications == []


def test_quick_interim_reply_is_info_and_the_final_still_lands(env, monkeypatch) -> None:
    """The command's 20s wait can return an INTERIM end-turn: the reply says
    so, the registry keeps the run, and the final is delivered later."""
    from nymeria.tools.claude_code_bridge import RunObserver

    finish = threading.Event()

    def streaming_prepare_run(settings_arg, **kwargs):
        observer = RunObserver()

        def producer():
            observer.feed_event({"type": "result", "subtype": "success",
                                 "result": "reviewers running", "session_id": "sess-q"})
            finish.wait(5)
            return ClaudeCodeResult(ok=True, result_text="reviewers running", session_id="sess-q",
                                    end_turns=observer.turns_after(0))

        return PreparedRun(
            producer=producer, persist=lambda r: None, run_cwd="/repo",
            resume_session_id=None, observer=observer,
        )

    monkeypatch.setattr(claude_module, "prepare_run", streaming_prepare_run)
    monkeypatch.setattr(code_cmd, "INLINE_WAIT_SECONDS", 2.0)
    reply = _execute("/code review this")
    assert reply.success is True
    assert reply.data.get("interim") is True and reply.data["session_id"] == "sess-q"
    assert "interim end-turn 1" in reply.markdown and "reviewers running" in reply.markdown
    assert delivery.active_job(THREAD) is not None
    assert env.events == []

    finish.set()
    assert _wait_for(lambda: _completed(env))
    final = [e for e in env.events if e["event_type"] == "task_completed"][0]
    assert "final message was end-turn 1, delivered earlier" in final["data"]["content"]
    assert _wait_for(lambda: delivery.active_job(THREAD) is None)

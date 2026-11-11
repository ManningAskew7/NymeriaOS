"""Test that TriggerManager.check_triggers enqueues busy-thread events
to the pending-prompt queue (sub-turn steering) instead of stashing
them in trigger.pending_events (the legacy defer path)."""

from __future__ import annotations

from typing import Literal

import pytest

from nymeria.core.pending_prompt_queue import (
    create_pending_queue,
    reset_pending_queue_for_tests,
    set_pending_queue,
)
from nymeria.core.trigger_manager import (
    TriggerAction,
    TriggerDefinition,
    TriggerManager,
)


class _FakeThreadLocks:
    """Minimal lock manager surface used by TriggerManager.check_triggers."""

    def __init__(self, busy_threads: set[str] | None = None) -> None:
        self._busy = busy_threads or set()
        self._lock_info: dict[str, dict] = {}

    def is_thread_busy(self, thread_id: str) -> bool:
        return thread_id in self._busy

    def get_lock_info(self, thread_id: str) -> dict:
        return self._lock_info.get(thread_id, {"holder": "autonomous", "held_seconds": 5.0})


class _FakeAgent:
    def __init__(self, busy_threads: set[str] | None = None) -> None:
        self._thread_locks = _FakeThreadLocks(busy_threads)


class _StaticSource:
    """A trigger source that returns a fixed list of events on check."""

    def __init__(self, events: list[dict]) -> None:
        self._events = list(events)
        self.seen_thread_ids: list[str | None] = []

    def check(
        self,
        source_config: dict,
        state: dict,
        user_id: str = "",
        thread_id: str | None = None,
    ) -> list[dict]:
        self.seen_thread_ids.append(thread_id)
        return list(self._events)


@pytest.fixture
def isolated_queue():
    backend = create_pending_queue(None)
    set_pending_queue(backend)
    try:
        yield backend
    finally:
        reset_pending_queue_for_tests()


@pytest.fixture
def patched_sources(monkeypatch):
    """Wire AVAILABLE_SOURCES so ``get_source`` returns our fake."""
    from nymeria.triggers import sources as sources_module

    holder: dict[str, _StaticSource] = {}

    def _get_source(name: str):
        return holder.get(name)

    monkeypatch.setattr(sources_module, "get_source", _get_source)
    monkeypatch.setattr(
        sources_module,
        "AVAILABLE_SOURCES",
        holder,  # name -> source map
        raising=False,
    )
    return holder


def _make_trigger(
    *,
    thread_id: str = "t1",
    action_type: Literal["agent_prompt", "create_todo", "notify"] = "agent_prompt",
):
    return TriggerDefinition(
        id="trig-1",
        name="My Trigger",
        source_type="static",
        source_config={},
        action=TriggerAction(
            type=action_type,
            config={"prompt_template": "Event: {body}", "thread_id": thread_id},
        ),
        thread_id=thread_id,
        enabled=True,
    )


def test_busy_thread_enqueues_pending_prompts(tmp_path, isolated_queue, patched_sources):
    patched_sources["static"] = _StaticSource([
        {"body": "hello"},
        {"body": "world"},
    ])

    tm = TriggerManager(tmp_path)
    user_id = "u1"
    trigger = _make_trigger(thread_id="t1")
    with tm.atomic_update(user_id) as store:
        store.triggers.append(trigger)

    agent = _FakeAgent(busy_threads={"t1"})

    results = tm.check_triggers(user_id=user_id, agent=agent)  # type: ignore[bad-argument-type]
    # No fire_action call should happen for this trigger; check_triggers
    # returned no actionable (trigger, events) pairs.
    assert results == []
    # The source is told which thread it polls for, so per-thread credential
    # bindings (an Outlook mailbox bound to the trigger's thread) apply.
    assert patched_sources["static"].seen_thread_ids == ["t1"]

    # Two prompts should be sitting in the queue under thread "t1".
    assert isolated_queue.size("t1") == 2
    drained = isolated_queue.drain("t1")
    assert [p.message for p in drained] == ["Event: hello", "Event: world"]
    assert all(p.source == "trigger" for p in drained)
    assert all(p.source_id == trigger.id for p in drained)
    assert all(p.source_label == trigger.name for p in drained)
    assert all(p.is_autonomous for p in drained)


def test_idle_thread_returns_events_for_fire_action(tmp_path, isolated_queue, patched_sources):
    patched_sources["static"] = _StaticSource([
        {"body": "tick"},
    ])

    tm = TriggerManager(tmp_path)
    user_id = "u1"
    trigger = _make_trigger(thread_id="t-idle")
    with tm.atomic_update(user_id) as store:
        store.triggers.append(trigger)

    # No agent passed -> thread-busy check is skipped entirely.
    results = tm.check_triggers(user_id=user_id, agent=None)
    assert len(results) == 1
    returned_trigger, events = results[0]
    assert returned_trigger.id == trigger.id
    assert events == [{"body": "tick"}]
    # Nothing was queued -- the caller will fire_action_batch instead.
    assert isolated_queue.size("t-idle") == 0


class _LegacySource:
    """A source plugin authored before ``check`` grew ``thread_id``."""

    def __init__(self, events: list[dict]) -> None:
        self._events = list(events)
        self.checks = 0

    def check(self, source_config: dict, state: dict, user_id: str = "") -> list[dict]:
        self.checks += 1
        return list(self._events)


def test_legacy_source_without_thread_id_is_still_polled(
    tmp_path, isolated_queue, patched_sources
):
    """Sources are hot-reloadable plugin files, so one written against the
    older ``check(config, state, user_id)`` contract must keep producing
    events rather than failing every poll with a TypeError."""
    legacy = _LegacySource([{"body": "old"}])
    patched_sources["static"] = legacy

    tm = TriggerManager(tmp_path)
    user_id = "u1"
    trigger = _make_trigger(thread_id="t-legacy")
    with tm.atomic_update(user_id) as store:
        store.triggers.append(trigger)

    results = tm.check_triggers(user_id=user_id, agent=None)

    assert legacy.checks == 1
    assert [events for _, events in results] == [[{"body": "old"}]]
    with tm.atomic_update(user_id) as store:
        stored = store.triggers[0]
    assert stored.consecutive_errors == 0
    assert stored.last_error is None


def test_atomic_update_skips_write_on_noop_poll(
    tmp_path, isolated_queue, patched_sources
):
    """A poll that produces no events and no state change must not rewrite
    the trigger JSON (F1: dirty-aware ``atomic_update``)."""
    # Source returns nothing and does not touch trigger.state.
    patched_sources["static"] = _StaticSource([])

    tm = TriggerManager(tmp_path)
    user_id = "u1"
    trigger = _make_trigger(thread_id="t-idle")
    with tm.atomic_update(user_id) as store:
        store.triggers.append(trigger)

    # Spy on _save to count disk writes from here on.
    saves = {"n": 0}
    original_save = tm._save

    def _counting_save(store_arg):
        saves["n"] += 1
        return original_save(store_arg)

    tm._save = _counting_save  # type: ignore[method-assign]

    # No-op poll: no events fire and no trigger state changes -> no write.
    results = tm.check_triggers(user_id=user_id, agent=None)
    assert results == []
    assert saves["n"] == 0

    # A poll that fires mutates last_fired/fire_count -> exactly one write.
    patched_sources["static"] = _StaticSource([{"body": "tick"}])
    results = tm.check_triggers(user_id=user_id, agent=None)
    assert len(results) == 1
    assert saves["n"] == 1


def test_non_agent_actions_fire_even_when_thread_is_busy(
    tmp_path, isolated_queue, patched_sources
):
    patched_sources["static"] = _StaticSource([
        {"body": "alert"},
    ])

    tm = TriggerManager(tmp_path)
    user_id = "u1"
    trigger = _make_trigger(thread_id="t1", action_type="notify")
    trigger.action.config = {"message_template": "fired"}
    with tm.atomic_update(user_id) as store:
        store.triggers.append(trigger)

    agent = _FakeAgent(busy_threads={"t1"})
    results = tm.check_triggers(user_id=user_id, agent=agent)  # type: ignore[bad-argument-type]
    # notify actions don't need a thread lock -> still returned for firing.
    assert len(results) == 1
    # Nothing queued (the queue is only used for agent_prompt actions).
    assert isolated_queue.size("t1") == 0


def test_atomic_update_raises_on_save_failure(tmp_path):
    """F11: a failed save inside ``atomic_update`` raises instead of silently
    dropping the mutation."""
    tm = TriggerManager(tmp_path)
    tm._save = lambda store: False  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Failed to persist triggers"):
        with tm.atomic_update("u1") as store:
            store.triggers.append(_make_trigger())


def test_atomic_update_no_raise_on_noop_even_when_save_would_fail(tmp_path):
    """F11 + F1: a no-op block must neither save nor raise, even when ``_save``
    would fail (dirty-aware short-circuit happens before the save check)."""
    tm = TriggerManager(tmp_path)
    tm._save = lambda store: False  # type: ignore[method-assign]

    # No mutation -> snapshot unchanged -> no save attempted -> no raise.
    with tm.atomic_update("u1"):
        pass


def test_create_todo_action_reuses_canonical_singleton(tmp_path, monkeypatch):
    """F9: ``_fire_create_todo`` routes through the canonical
    ``tools.todo._get_todo_manager`` singleton instead of constructing a fresh
    ``TodoManager`` (mkdir + log) on every fire."""
    from nymeria.core.todo_manager import TodoManager
    from nymeria.tools import todo as todo_tools

    singleton = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", singleton)

    calls = {"get": 0}
    real_get = todo_tools._get_todo_manager

    def _spy_get():
        calls["get"] += 1
        return real_get()

    monkeypatch.setattr(todo_tools, "_get_todo_manager", _spy_get)

    tm = TriggerManager(tmp_path)
    tm._fire_create_todo(
        config={"task_template": "Triggered: {trigger_name}"},
        template_vars={"trigger_name": "My Trigger", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    # Routed through the canonical accessor exactly once...
    assert calls["get"] == 1
    # ...and the TODO landed in that singleton's store.
    items = singleton.get_todos("u1").items
    assert len(items) == 1
    assert items[0].task == "Triggered: My Trigger"
    assert items[0].created_by == "trigger"


def _stub_todo_env(tmp_path, monkeypatch):
    """Point the create_todo fire path's TodoManager singleton and the schedule
    DB at ``tmp_path``. Returns the singleton manager.

    ``_fire_create_todo`` builds the schedule DB from
    ``get_settings().data_dir`` and parses absolute times via
    ``get_settings().user_timezone``, so the fake settings supplies both.
    """
    import types

    from nymeria.core.todo_manager import TodoManager
    from nymeria.tools import todo as todo_tools

    singleton = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", singleton)
    monkeypatch.setattr(
        "nymeria.config.get_settings",
        lambda: types.SimpleNamespace(data_dir=tmp_path, user_timezone="UTC"),
    )
    return singleton


def test_create_todo_scheduled_registers_in_schedule_index(tmp_path, monkeypatch):
    """A ``create_todo`` trigger with ``scheduled_for`` must register the TODO
    in the ticker's SQLite schedule index, not just the per-user JSON. The
    ticker polls only that index (``schedule_db.get_due``), so without the
    registration the scheduled work never fires until a restart rebuilds the
    index from disk (regression guard for the born-buggy trigger path)."""
    from nymeria.core.todo_schedule_db import TodoScheduleDB

    singleton = _stub_todo_env(tmp_path, monkeypatch)

    tm = TriggerManager(tmp_path)
    tm._fire_create_todo(
        config={"task_template": "Do {trigger_name}", "scheduled_for": "1h"},
        template_vars={"trigger_name": "Nightly", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    # The TODO exists and carries scheduled_for...
    items = singleton.get_todos("u1").items
    assert len(items) == 1
    todo_id = items[0].id
    assert items[0].scheduled_for is not None

    # ...and, crucially, it is indexed where the ticker will actually see it.
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    entry = schedule_db.get_entry(todo_id)
    assert entry is not None
    assert entry.todo_id == todo_id
    assert entry.user_id == "u1"
    # ...under the bound thread, not the pseudo thread (#411).
    assert entry.thread_id == "t1"


def test_create_todo_unscheduled_does_not_touch_schedule_index(tmp_path, monkeypatch):
    """An unscheduled ``create_todo`` fire must not create a schedule-index
    entry (guards against over-indexing every trigger-created TODO)."""
    from nymeria.core.todo_schedule_db import TodoScheduleDB

    singleton = _stub_todo_env(tmp_path, monkeypatch)

    tm = TriggerManager(tmp_path)
    tm._fire_create_todo(
        config={"task_template": "Do {trigger_name}"},
        template_vars={"trigger_name": "Ad-hoc", "trigger_id": "trig-2"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    items = singleton.get_todos("u1").items
    assert len(items) == 1
    assert items[0].scheduled_for is None

    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    assert schedule_db.get_entry(items[0].id) is None


def test_create_todo_invalid_scheduled_for_creates_unscheduled(tmp_path, monkeypatch):
    """An invalid ``scheduled_for`` must not raise in the fire path; the TODO is
    created unscheduled and nothing lands in the schedule index."""
    from nymeria.core.todo_schedule_db import TodoScheduleDB

    singleton = _stub_todo_env(tmp_path, monkeypatch)

    tm = TriggerManager(tmp_path)
    tm._fire_create_todo(
        config={"task_template": "Do it", "scheduled_for": "not-a-time"},
        template_vars={"trigger_name": "X", "trigger_id": "trig-3"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    items = singleton.get_todos("u1").items
    assert len(items) == 1
    assert items[0].scheduled_for is None

    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    assert schedule_db.get_entry(items[0].id) is None


def _thread_config(thread_id: str) -> dict:
    return {"configurable": {"user_id": "u1", "thread_id": thread_id}}


def test_create_todo_files_on_the_bound_thread_where_the_agent_sees_it(
    tmp_path, monkeypatch
):
    """#411: the TODO lands on the trigger's bound thread, so that thread's
    thread-scoped tools list it, work it and close it. Before, it went under
    a ``trigger_<id>`` pseudo thread no thread resolved: invisible to
    ``nym_todo_list`` and undeletable, yet counted toward MAX_TODOS."""
    from nymeria.core.todo_manager import TodoStatus
    from nymeria.tools import todo as todo_tools

    singleton = _stub_todo_env(tmp_path, monkeypatch)
    tm = TriggerManager(tmp_path)

    summary = tm._fire_create_todo(
        config={"task_template": "Do {trigger_name}"},
        template_vars={"trigger_name": "Nightly", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo", thread_id="t1"),
    )

    items = singleton.get_todos("u1").items
    assert len(items) == 1
    assert items[0].thread_id == "t1"
    assert summary == f"TODO {items[0].id} on thread t1"
    listed = todo_tools.nym_todo_list.func(config=_thread_config("t1"))  # type: ignore[missing-attribute]
    assert "Do Nightly" in listed
    assert "Do Nightly" not in todo_tools.nym_todo_list.func(  # type: ignore[missing-attribute]
        config=_thread_config("elsewhere")
    )
    closed = todo_tools.nym_todo.func(  # type: ignore[missing-attribute]
        todo_id=items[0].id, status="done", config=_thread_config("t1")
    )
    assert closed.startswith("[Completed]")
    assert singleton.get_todos("u1").get_item(items[0].id).status == TodoStatus.DONE  # type: ignore[missing-attribute]


def test_create_todo_without_a_bound_thread_uses_the_actions_shared_fallback(
    tmp_path, monkeypatch
):
    """An empty trigger thread falls back to ``trigger-<id>`` (hyphen), the
    same id every other action derives, never the old ``trigger_<id>``."""
    singleton = _stub_todo_env(tmp_path, monkeypatch)
    tm = TriggerManager(tmp_path)

    tm._fire_create_todo(
        config={"task_template": "Do it"},
        template_vars={"trigger_name": "X", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo", thread_id=""),
    )

    assert [item.thread_id for item in singleton.get_todos("u1").items] == ["trigger-trig-1"]


def test_create_todo_renders_notes_template(tmp_path, monkeypatch):
    """``notes_template`` renders with the same placeholders as the task and
    lands in ``notes``; without it the TODO has no notes."""
    singleton = _stub_todo_env(tmp_path, monkeypatch)
    tm = TriggerManager(tmp_path)
    trigger = _make_trigger(action_type="create_todo")

    tm._fire_create_todo(
        config={
            "task_template": "Review {title}",
            "notes_template": "From {trigger_name} ({trigger_id}): {link}",
        },
        template_vars={
            "trigger_name": "Feed",
            "trigger_id": "trig-1",
            "title": "Release 2.0",
            "link": "https://example.test/2",
        },
        user_id="u1",
        trigger=trigger,
    )
    tm._fire_create_todo(
        config={"task_template": "Plain"},
        template_vars={"trigger_name": "Feed", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=trigger,
    )

    by_task = {item.task: item for item in singleton.get_todos("u1").items}
    assert by_task["Review Release 2.0"].notes == (
        "From Feed (trig-1): https://example.test/2"
    )
    assert by_task["Plain"].notes is None


def test_create_todo_at_the_limit_records_an_error_and_parks_the_event(
    tmp_path, monkeypatch, patched_sources
):
    """A refused ``add_item`` (active-TODO limit) is a FAILED fire: the history
    row says error and names the limit, the event is parked for the next poll
    (#265) and no TODO exists. Before #411 the fire logged a warning and
    recorded success for a TODO that was never created."""
    singleton = _stub_todo_env(tmp_path, monkeypatch)
    with singleton.atomic_update("u1") as todo_list:
        for n in range(todo_list.MAX_TODOS):
            assert todo_list.add_item(f"filler {n}", thread_id="t1") is not None
    patched_sources["static"] = _StaticSource([])
    monkeypatch.setattr(
        _StaticSource, "validate_config", lambda self, cfg: (True, ""), raising=False
    )
    tm = TriggerManager(tmp_path)
    stored = tm.add_trigger(
        user_id="u1",
        name="Limit",
        source_type="static",
        source_config={},
        action=TriggerAction(type="create_todo", config={"task_template": "Do {body}"}),
        thread_id="t1",
    )
    assert stored is not None

    tm.fire_action(stored, {"body": "x"}, None, "u1")  # type: ignore[bad-argument-type]

    assert all(item.task.startswith("filler") for item in singleton.get_todos("u1").items)
    executions = tm.get_executions("u1")
    assert executions and executions[0]["status"] == "error"
    assert "active TODOs" in (executions[0].get("error_message") or "")
    refreshed = tm.get_trigger("u1", stored.id)
    assert refreshed is not None
    assert len(refreshed.failed_events) == 1


def test_create_todo_success_history_names_the_todo_and_thread(
    tmp_path, monkeypatch, patched_sources
):
    singleton = _stub_todo_env(tmp_path, monkeypatch)
    patched_sources["static"] = _StaticSource([])
    monkeypatch.setattr(
        _StaticSource, "validate_config", lambda self, cfg: (True, ""), raising=False
    )
    tm = TriggerManager(tmp_path)
    stored = tm.add_trigger(
        user_id="u1",
        name="Feed",
        source_type="static",
        source_config={},
        action=TriggerAction(type="create_todo", config={"task_template": "Do {body}"}),
        thread_id="t1",
    )
    assert stored is not None

    tm.fire_action(stored, {"body": "x"}, None, "u1")  # type: ignore[bad-argument-type]

    items = singleton.get_todos("u1").items
    assert [item.task for item in items] == ["Do x"]
    executions = tm.get_executions("u1")
    assert executions and executions[0]["status"] == "success"
    assert executions[0]["response_summary"] == f"TODO {items[0].id} on thread t1"
    # ...and the agent's history view prints it, so "where did it go" is
    # answerable from the thread, not only from the GUI panel.
    from nymeria.tools import triggers as trigger_tools

    assert f"Response: TODO {items[0].id} on thread t1" in trigger_tools._inspect_history(
        tm, "u1", stored.id, 5
    )


def test_create_todo_keeps_the_fire_a_success_when_the_schedule_index_write_fails(
    tmp_path, monkeypatch
):
    """The TODO is saved before the index write. Raising here would park the
    event (#265) and the retry would file a duplicate TODO; the index is
    rebuilt from disk on restart, so the fire stays a success and says so."""
    singleton = _stub_todo_env(tmp_path, monkeypatch)

    def _boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(singleton, "sync_schedule_to_db", _boom)
    tm = TriggerManager(tmp_path)

    summary = tm._fire_create_todo(
        config={"task_template": "Do {trigger_name}", "scheduled_for": "1h"},
        template_vars={"trigger_name": "Nightly", "trigger_id": "trig-1"},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    items = singleton.get_todos("u1").items
    assert len(items) == 1
    assert items[0].scheduled_for is not None
    assert summary.startswith(f"TODO {items[0].id} on thread t1")
    assert "schedule index write failed" in summary


def test_create_todo_cuts_an_over_cap_render_with_a_visible_marker(tmp_path, monkeypatch):
    """A rendered payload past the TODO caps is cut WITH a marker naming what
    was dropped, never silently (a bare slice reads as the whole text)."""
    singleton = _stub_todo_env(tmp_path, monkeypatch)
    tm = TriggerManager(tmp_path)

    tm._fire_create_todo(
        config={"task_template": "Handle {subject}", "notes_template": "{body}"},
        template_vars={"subject": "s" * 600, "body": "b" * 1500},
        user_id="u1",
        trigger=_make_trigger(action_type="create_todo"),
    )

    (item,) = singleton.get_todos("u1").items
    assert len(item.task) <= 500 and len(item.notes) <= 1000
    # As much text as fits is kept (the marker's width may shrink by a digit).
    assert len(item.task) >= 498 and len(item.notes) >= 998
    assert item.task.startswith("Handle sss")
    task_kept = len(item.task.split(" ...[cut:")[0])
    assert item.task.endswith(
        f" ...[cut: {len('Handle ') + 600 - task_kept} more chars did not fit the 500-char limit]"
    )
    notes_kept = len(item.notes.split(" ...[cut:")[0])
    assert item.notes.endswith(
        f" ...[cut: {1500 - notes_kept} more chars did not fit the 1000-char limit]"
    )

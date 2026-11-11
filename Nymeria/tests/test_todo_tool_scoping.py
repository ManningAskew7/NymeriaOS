from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nymeria.core.activity_log import ActivityType
from nymeria.core.time_utils import utc_now
from nymeria.core.todo_manager import TodoManager, TodoStatus
from nymeria.core.todo_schedule_db import TodoScheduleDB
from nymeria.tools import todo as todo_tools


def _config(thread_id: str) -> dict:
    return {"configurable": {"user_id": "owner", "thread_id": thread_id}}


def test_nym_todo_list_is_scoped_to_current_thread(
    tmp_path: Path,
    monkeypatch,
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    with manager.atomic_update("owner") as todo_list:
        current_active = todo_list.add_item("Current thread active", thread_id="thread-a")
        current_done = todo_list.add_item("Current thread done", thread_id="thread-a")
        other_active = todo_list.add_item("Other thread active", thread_id="thread-b")
        other_done = todo_list.add_item("Other thread done", thread_id="thread-b")

        assert current_active is not None
        assert current_done is not None
        assert other_active is not None
        assert other_done is not None

        todo_list.update_item(current_done.id, status=TodoStatus.DONE)
        todo_list.update_item(other_done.id, status=TodoStatus.DONE)

    default_result = todo_tools.nym_todo_list.func(config=_config("thread-a"))
    assert "Current thread active" in default_result
    assert "Current thread done" not in default_result
    assert "Other thread active" not in default_result
    assert "Other thread done" not in default_result

    all_result = todo_tools.nym_todo_list.func(
        filter_status="all",
        config=_config("thread-a"),
    )
    assert "Current thread active" in all_result
    assert "Current thread done" in all_result
    assert "Other thread active" not in all_result
    assert "Other thread done" not in all_result

    done_result = todo_tools.nym_todo_list.func(
        filter_status="done",
        config=_config("thread-a"),
    )
    assert "Current thread active" not in done_result
    assert "Current thread done" in done_result
    assert "Other thread done" not in done_result


def test_nym_todo_list_empty_message_mentions_current_thread(
    tmp_path: Path,
    monkeypatch,
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    with manager.atomic_update("owner") as todo_list:
        assert todo_list.add_item("Other thread active", thread_id="thread-b") is not None

    result = todo_tools.nym_todo_list.func(config=_config("thread-a"))

    assert result == "[Info]: No active TODOs for this thread. Use nym_todo to create tasks."


def test_nym_todo_update_cannot_modify_another_thread(
    tmp_path: Path,
    monkeypatch,
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    with manager.atomic_update("owner") as todo_list:
        current = todo_list.add_item("Current thread task", thread_id="thread-a")
        other = todo_list.add_item("Other thread task", thread_id="thread-b")
        assert current is not None
        assert other is not None

    wrong_thread_result = todo_tools.nym_todo.func(
        todo_id=other.id,
        status="done",
        config=_config("thread-a"),
    )
    assert wrong_thread_result == (
        f"[Error]: TODO '{other.id}' not found for this thread. "
        "Use nym_todo_list to see available TODOs."
    )

    todo_list = manager.get_todos("owner")
    assert todo_list.get_item(other.id).status == TodoStatus.PENDING

    current_result = todo_tools.nym_todo.func(
        todo_id=current.id,
        status="done",
        config=_config("thread-a"),
    )
    assert current_result.startswith(f"[Completed]: TODO {current.id}")
    assert manager.get_todos("owner").get_item(current.id).status == TodoStatus.DONE


@pytest.mark.parametrize(
    ("recurrence", "delta"),
    [
        ("hourly", timedelta(hours=1)),
        ("2h", timedelta(hours=2)),
    ],
)
def test_nym_todo_recurring_done_preserves_scheduled_anchor(
    tmp_path: Path,
    monkeypatch,
    recurrence: str,
    delta: timedelta,
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    scheduled_anchor = utc_now() - timedelta(minutes=3)

    with manager.atomic_update("owner") as todo_list:
        recurring = todo_list.add_item(
            "Recurring task",
            scheduled_for=scheduled_anchor,
            thread_id="thread-a",
            recurrence=recurrence,
        )
        assert recurring is not None

    result = todo_tools.nym_todo.func(
        todo_id=recurring.id,
        status="done",
        config=_config("thread-a"),
    )

    updated = manager.get_todos("owner").get_item(recurring.id)
    assert result.startswith(f"[Completed]: TODO {recurring.id}")
    assert updated.status == TodoStatus.PENDING
    assert updated.scheduled_for == scheduled_anchor + delta
    # The set time stays where the series was created; the done does not
    # write the ticker's fire-start stamp (#295).
    assert updated.recurrence_anchor == scheduled_anchor
    assert updated.last_execution is None


def _seed_rearmed_recurring(
    manager: TodoManager,
    schedule_db: TodoScheduleDB,
    *,
    slot: datetime,
    last_execution: datetime | None,
):
    """Seed one daily recurring TODO plus its schedule-index row at ``slot``."""
    with manager.atomic_update("owner") as todo_list:
        recurring = todo_list.add_item(
            "Hound Alex about his meds",
            scheduled_for=slot,
            thread_id="thread-a",
            recurrence="1d",
        )
        assert recurring is not None
        recurring.last_execution = last_execution
    schedule_db.add_scheduled(
        todo_id=recurring.id,
        user_id="owner",
        scheduled_for=slot,
        task_preview="Hound Alex about his meds",
        thread_id="thread-a",
    )
    return recurring.id


def _row_time(schedule_db: TodoScheduleDB, todo_id: str) -> datetime:
    entry = schedule_db.get_entry(todo_id)
    assert entry is not None, "TODO fell out of the schedule index"
    return datetime.fromtimestamp(entry.scheduled_for, timezone.utc)


def test_nym_todo_recurring_done_after_ticker_rearm_keeps_the_armed_slot(
    tmp_path: Path,
    monkeypatch,
):
    """A late "done" must not advance a schedule the ticker already advanced.

    The ticker re-arms on every successful run (``Ticker._handle_recurrence``),
    so an agent that marks the occurrence done AFTER the turn finalized is a
    SECOND writer for the SAME occurrence. Anchoring on the schedule row (or on
    ``item.scheduled_for``, which the re-arm moved too) advanced day N+1 to day
    N+2 and consumed day N+1 without ever dispatching it: five medication
    reminders were silently skipped in production before 2026-08-26.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)

    day_n = utc_now().replace(microsecond=0) - timedelta(hours=3)
    day_n_plus_1 = day_n + timedelta(days=1)
    todo_id = _seed_rearmed_recurring(
        manager, schedule_db, slot=day_n_plus_1, last_execution=day_n
    )

    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="done",
        notes="confirmed taken, 50 minutes late",
        config=_config("thread-a"),
    )

    updated = manager.get_todos("owner").get_item(todo_id)
    assert result.startswith(f"[Completed]: TODO {todo_id}")
    assert updated.status == TodoStatus.PENDING
    # Day N+1 survives, in the item AND in the index the ticker actually polls.
    assert updated.scheduled_for == day_n_plus_1
    assert updated.last_execution == day_n
    assert _row_time(schedule_db, todo_id) == day_n_plus_1


def test_nym_todo_recurring_done_before_ticker_rearm_lands_the_same_slot(
    tmp_path: Path,
    monkeypatch,
):
    """A done on a due slot whose ``last_execution`` is still day N-1.

    This is the UNSTAMPED shape: the day N slot is due but the ticker has not
    fired it (a fired turn now has ``last_execution`` = day N from fire
    start; the full-ticker tests in test_todo_execution_guard.py pin that).
    Advancing from an ON-cadence day N-1 lands on day N, already past, so
    ``calculate_next_recurrence_time``'s skip-forward normalizes it to day
    N+1, the same slot the late ordering reaches. Off-cadence history breaks
    that normalization (one interval can land later the same day), which is
    why the fired path no longer relies on it.

    Teeth: this pins the advance HAPPENING (red if the done-path stops
    rescheduling). It cannot discriminate the anchor choice, because here
    both anchors land the same slot by design; the late-done test above and
    the frozen-clock origin test in test_api_todos_router.py carry that
    regression.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)

    day_n = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(
        manager,
        schedule_db,
        slot=day_n,
        last_execution=day_n - timedelta(days=1),
    )

    todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="done",
        config=_config("thread-a"),
    )

    updated = manager.get_todos("owner").get_item(todo_id)
    assert updated.status == TodoStatus.PENDING
    assert updated.scheduled_for == day_n + timedelta(days=1)
    assert updated.last_execution == day_n - timedelta(days=1)
    assert _row_time(schedule_db, todo_id) == day_n + timedelta(days=1)


def test_nym_todo_done_with_scheduled_for_advances_from_the_pre_call_slot(
    tmp_path: Path,
    monkeypatch,
):
    """A done that also passes ``scheduled_for`` lands where a plain done does.

    The series has never run and its slot is due, so the next set-time slot
    after now is one day on from the slot it held BEFORE this call. The
    done-path used to resolve its anchor after ``update_item`` had applied
    the call's own "1d" (now + 1 day), then add another interval on top: an
    occurrence was skipped and the series moved to a now-derived, off-cadence
    time. Since #295 the call's ``scheduled_for`` is IGNORED on a series
    (neither a snooze nor a new set time, so the habitual "1d" cannot drift
    the series by the turn's latency) and the reply says so. The future-slot
    case is ``test_nym_todo_early_done_keeps_the_armed_first_slot`` (#396).
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)

    slot = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(
        manager, schedule_db, slot=slot, last_execution=None
    )

    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="done",
        scheduled_for="1d",
        recurrence="1d",
        config=_config("thread-a"),
    )

    updated = manager.get_todos("owner").get_item(todo_id)
    assert result.startswith(f"[Completed]: TODO {todo_id}")
    assert "auto-rescheduled" in result
    assert "scheduled_for ignored" in result
    assert updated.status == TodoStatus.PENDING
    assert updated.scheduled_for == slot + timedelta(days=1)
    assert updated.recurrence_anchor == slot
    assert updated.last_execution is None
    assert _row_time(schedule_db, todo_id) == slot + timedelta(days=1)


def test_nym_todo_done_with_scheduled_for_on_a_paused_series_says_it_is_ignored(
    tmp_path: Path,
    monkeypatch,
):
    """#154 x #295: a done takes no scheduled_for on a series, a paused one
    included, so it cannot be a disguised resume. The TODO completes, stays
    paused, and the reply names the ignored wake and the real resume lever."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    set_time = utc_now().replace(microsecond=0) - timedelta(hours=3)
    todo_id = _seed_rearmed_recurring(
        manager, schedule_db, slot=set_time, last_execution=set_time
    )
    with manager.atomic_update("owner") as todo_list:
        paused = todo_list.get_item(todo_id)
        paused.schedule_paused_at = utc_now()
        paused.consecutive_failures = 3
        paused.scheduled_for = None
    schedule_db.remove_scheduled(todo_id)

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, status="done", scheduled_for="1d", config=_config("thread-a")
    )

    item = manager.get_todos("owner").get_item(todo_id)
    assert result.startswith(f"[Completed]: TODO {todo_id}")
    assert "scheduled_for ignored: the series is auto-paused" in result
    assert "pass scheduled_for alone" in result
    assert item.status == TodoStatus.DONE
    assert item.schedule_paused_at is not None
    assert item.scheduled_for is None
    assert item.recurrence_anchor == set_time
    assert schedule_db.get_entry(todo_id) is None


def test_nym_todo_done_with_clear_recurrence_keeps_its_scheduled_for(
    tmp_path: Path,
    monkeypatch,
):
    """With clear_recurrence in the same call the item stops being a series,
    so the call's scheduled_for is written (as a one-shot done's is) and the
    reply does not call it ignored."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=None)

    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="done",
        scheduled_for="1d",
        clear_recurrence=True,
        config=_config("thread-a"),
    )

    item = manager.get_todos("owner").get_item(todo_id)
    assert "scheduled_for ignored" not in result
    assert "(recurrence cleared)" in result
    assert item.status == TodoStatus.DONE
    assert item.recurrence is None and item.recurrence_anchor is None
    assert item.scheduled_for is not None
    assert item.scheduled_for > slot + timedelta(hours=23)


def test_nym_todo_done_on_paused_schedule_does_not_resume(
    tmp_path: Path,
    monkeypatch,
):
    """#154: "done" on an auto-paused recurring TODO must not re-arm it.

    The reschedule would write ``scheduled_for``, and ``update_item``'s
    resume-clear would then erase the pause marker and the failure streak:
    completion must not be a silent resume. Mirrors the guards the REST
    complete path and ``/todos complete`` already carry, which this tool
    path had drifted from.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)

    day_n = utc_now().replace(microsecond=0) - timedelta(hours=3)
    day_n_plus_1 = day_n + timedelta(days=1)
    todo_id = _seed_rearmed_recurring(
        manager, schedule_db, slot=day_n_plus_1, last_execution=day_n
    )
    paused_at = utc_now().replace(microsecond=0)
    with manager.atomic_update("owner") as todo_list:
        todo_list.get_item(todo_id).schedule_paused_at = paused_at

    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="done",
        config=_config("thread-a"),
    )

    updated = manager.get_todos("owner").get_item(todo_id)
    assert result.startswith(f"[Completed]: TODO {todo_id}")
    # Completed as DONE with the pause intact: no PENDING flip, no re-arm,
    # no erased pause marker. Resume stays an explicit reschedule.
    assert updated.status == TodoStatus.DONE
    assert updated.schedule_paused_at == paused_at
    assert updated.scheduled_for == day_n_plus_1
    assert updated.last_execution == day_n


def test_todo_complete_internal_reschedules_recurring(
    tmp_path: Path,
    monkeypatch,
):
    """``_todo_complete_internal`` shares the one done-advance with the nym_todo
    update path, so a recurring TODO completed through it lands on the next
    set-time slot with the set time kept (and no fire-start stamp written)."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    scheduled_anchor = utc_now() - timedelta(minutes=3)

    with manager.atomic_update("owner") as todo_list:
        recurring = todo_list.add_item(
            "Recurring task",
            scheduled_for=scheduled_anchor,
            thread_id="thread-a",
            recurrence="2h",
        )
        assert recurring is not None

    result = todo_tools._todo_complete_internal(recurring.id, "owner")

    updated = manager.get_todos("owner").get_item(recurring.id)
    assert result.startswith("[Completed]:")
    assert "auto-rescheduled" in result.lower()
    assert updated.status == TodoStatus.PENDING
    assert updated.scheduled_for == scheduled_anchor + timedelta(hours=2)
    assert updated.recurrence_anchor == scheduled_anchor
    assert updated.last_execution is None


def test_nym_todo_delete_cannot_remove_another_thread(
    tmp_path: Path,
    monkeypatch,
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    with manager.atomic_update("owner") as todo_list:
        current = todo_list.add_item("Current thread task", thread_id="thread-a")
        other = todo_list.add_item("Other thread task", thread_id="thread-b")
        assert current is not None
        assert other is not None

    wrong_thread_result = todo_tools.nym_todo_delete.func(
        todo_id=other.id,
        config=_config("thread-a"),
    )
    assert wrong_thread_result == (
        f"[Error]: TODO '{other.id}' not found for this thread. "
        "Use nym_todo_list to see available TODOs."
    )

    todo_list = manager.get_todos("owner")
    assert todo_list.get_item(current.id) is not None
    assert todo_list.get_item(other.id) is not None

    current_result = todo_tools.nym_todo_delete.func(
        todo_id=current.id,
        config=_config("thread-a"),
    )
    assert current_result == "[Deleted]: Current thread task"

    todo_list = manager.get_todos("owner")
    assert todo_list.get_item(current.id) is None
    assert todo_list.get_item(other.id) is not None


def test_todo_activity_entries_carry_thread_id(
    tmp_path: Path,
    monkeypatch,
):
    """Every todo activity event (added/updated/completed/deleted) is tagged with
    the todo's thread so the dashboard activity feed can resolve a thread badge
    and per-thread activity views include them (parity with trigger/scheduled
    runs, which already pass thread_id)."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    calls: list[tuple] = []

    def _capture(activity_type, message, **kwargs):
        calls.append((activity_type, kwargs))

    monkeypatch.setattr(todo_tools, "log_activity", _capture)

    def _thread_id_for(activity_type) -> object:
        matches = [kw for at, kw in calls if at is activity_type]
        assert matches, f"no {activity_type} activity recorded"
        return matches[-1].get("thread_id")

    add_result = todo_tools.nym_todo.func(
        task="Buy milk",
        scheduled_for="1h",
        config=_config("thread-a"),
    )
    assert add_result.startswith("[Added]:")
    assert _thread_id_for(ActivityType.TODO_ADDED) == "thread-a"

    todo_id = [kw for at, kw in calls if at is ActivityType.TODO_ADDED][-1][
        "metadata"
    ]["todo_id"]

    todo_tools.nym_todo.func(
        todo_id=todo_id,
        status="in_progress",
        config=_config("thread-a"),
    )
    assert _thread_id_for(ActivityType.TODO_UPDATED) == "thread-a"

    # Completion via the MCP internal path (no thread in scope) tags from the
    # item's own thread_id.
    todo_tools._todo_complete_internal(todo_id, "owner")
    assert _thread_id_for(ActivityType.TODO_COMPLETED) == "thread-a"

    todo_tools.nym_todo_delete.func(todo_id=todo_id, config=_config("thread-a"))
    assert _thread_id_for(ActivityType.TODO_DELETED) == "thread-a"


def test_nym_todo_workflow_binding_is_create_only(tmp_path: Path, monkeypatch):
    """Phase 4: nym_todo validates workflow bindings at create time and
    refuses to change them on update."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    monkeypatch.setattr(
        "nymeria.core.workflows.tool_runtime.workflow_binding_error",
        lambda wf, p, *, allow_event=False: "no published workflow tool named 'wf_x'",
    )
    rejected = todo_tools.nym_todo.func(
        task="Run report",
        scheduled_for="30m",
        workflow_id="wf_x",
        config=_config("thread-a"),
    )
    assert rejected.startswith("[Error]:")
    assert "no published workflow tool" in rejected

    monkeypatch.setattr(
        "nymeria.core.workflows.tool_runtime.workflow_binding_error",
        lambda wf, p, *, allow_event=False: None,
    )
    created = todo_tools.nym_todo.func(
        task="Run report",
        scheduled_for="30m",
        workflow_id="wf_x",
        workflow_params={"channel": "ops"},
        config=_config("thread-a"),
    )
    assert created.startswith("[Added]:")
    assert "runs workflow 'wf_x'" in created
    todo_id = created.split("TODO ")[1].split(":")[0]

    item = manager.get_todo_by_id("owner", todo_id)
    assert item.workflow_id == "wf_x"
    assert item.workflow_params == {"channel": "ops"}

    update = todo_tools.nym_todo.func(
        todo_id=todo_id,
        workflow_id="wf_other",
        config=_config("thread-a"),
    )
    assert "create-only" in update
    assert manager.get_todo_by_id("owner", todo_id).workflow_id == "wf_x"


def _write_raw_store(manager: TodoManager, user_id: str, payload: dict) -> None:
    """Write a TODO store JSON straight to disk, bypassing the models."""
    path = manager.todos_dir / f"{user_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_legacy_goal_id_todo_still_loads_lists_and_completes(
    tmp_path: Path,
    monkeypatch,
):
    """A store written before the /goal subsystem was removed carries a
    serialized ``goal_id`` on its items. That key must not strand the item:
    the whole store still loads (a validation failure would silently return
    an EMPTY list from get_todos and lose every other TODO with it), the
    item lists, and marking it done succeeds now that the supervisor lock
    is gone.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)

    _write_raw_store(
        manager,
        "owner",
        {
            "user_id": "owner",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "items": [
                {
                    "id": "legacy01",
                    "task": "Legacy goal-locked work",
                    "status": "pending",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                    "thread_id": "thread-a",
                    "goal_id": "goal-abc123",
                },
                {
                    "id": "plain001",
                    "task": "Ordinary neighbour",
                    "status": "pending",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                    "thread_id": "thread-a",
                },
            ],
        },
    )

    # Loads: both items survive the round trip, so the neighbour is not
    # collateral damage of an unknown key on the first item.
    loaded = manager.get_todos("owner")
    assert [item.id for item in loaded.items] == ["legacy01", "plain001"]
    legacy = loaded.get_item("legacy01")
    assert legacy is not None
    assert legacy.task == "Legacy goal-locked work"

    # Lists: the tool surface shows it like any other pending TODO.
    listing = todo_tools.nym_todo_list.func(config=_config("thread-a"))
    assert "Legacy goal-locked work" in listing
    assert "Ordinary neighbour" in listing

    # Completes: no supervisor exists any more, so the done transition must
    # go through rather than be refused.
    result = todo_tools.nym_todo.func(
        todo_id="legacy01",
        status="done",
        config=_config("thread-a"),
    )
    assert "[Error]" not in result
    completed = manager.get_todos("owner").get_item("legacy01")
    assert completed is not None
    assert completed.status == TodoStatus.DONE


def test_todo_atomic_update_raises_on_save_failure(tmp_path: Path):
    """F11: a failed save inside ``TodoManager.atomic_update`` raises instead of
    silently dropping the mutation."""
    tm = TodoManager(tmp_path)
    tm.save_todos = lambda todo_list: False  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="Failed to persist TODOs"):
        with tm.atomic_update("u1") as todo_list:
            todo_list.add_item("task", created_by="user", thread_id="t1")


def test_todo_atomic_update_does_not_mask_body_exception(tmp_path: Path):
    """F11: an exception raised inside the block propagates (not masked by the
    save-failure check), and the save is still attempted in ``finally``."""
    tm = TodoManager(tmp_path)
    saves = {"n": 0}
    real_save = tm.save_todos

    def _counting_save(todo_list):
        saves["n"] += 1
        return real_save(todo_list)

    tm.save_todos = _counting_save  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="boom"):
        with tm.atomic_update("u1"):
            raise ValueError("boom")
    # The save still ran in ``finally`` despite the body exception.
    assert saves["n"] == 1


def test_nym_todo_partial_update_preserves_omitted_schedule_and_recurrence(
    tmp_path: Path,
    monkeypatch,
):
    """PATCH semantics on update: an omitted field is left alone.

    Intake 20260828-044238Z reported a status-only ``nym_todo`` update wiping
    a future ``scheduled_for`` (the wake was a medication ping that would
    never have fired). The tool never had that defect: the real killer was the
    ticker's post-run finalize overwriting a mid-run re-arm, fixed 2026-08-29
    (``shipped/06``). This pins the tool contract the report expected, on the
    JSON record AND the schedule index the ticker actually fires from:
    status-only, notes-only, task-only, and recurrence-only updates keep the
    schedule, a schedule-only update keeps the recurrence, and ``clear_*`` is
    the only way either field goes away.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = (utc_now() + timedelta(hours=2)).replace(microsecond=0)
    todo_id = _seed_rearmed_recurring(
        manager, schedule_db, slot=slot, last_execution=None
    )

    def item():
        return manager.get_todos("owner").get_item(todo_id)

    for kwargs in (
        {"status": "in_progress"},
        {"status": "pending"},
        {"notes": "took #2 at 13:45"},
        {"task": "Ping about dose #3"},
        {"recurrence": "2d"},
    ):
        result = todo_tools.nym_todo.func(
            todo_id=todo_id, config=_config("thread-a"), **kwargs
        )
        assert result.startswith(f"[Updated]: TODO {todo_id}"), kwargs
        assert "(scheduled)" in result, kwargs
        assert item().scheduled_for == slot, kwargs
        assert _row_time(schedule_db, todo_id) == slot, kwargs
    assert item().recurrence == "2d"
    assert item().notes == "took #2 at 13:45"
    assert item().task == "Ping about dose #3"

    # A schedule-only update moves the slot and keeps the recurrence. On a
    # series that is a snooze (#295): the set time stays and the reply says
    # how to move the series instead.
    result = todo_tools.nym_todo.func(
        todo_id=todo_id, scheduled_for="3h", config=_config("thread-a")
    )
    assert "(recurring: 2d;" in result
    assert "next wake only" in result
    assert "series unchanged: every 2d at" in result
    assert "Pass recurrence with scheduled_for to move the series" in result
    moved = item()
    assert moved.scheduled_for != slot
    assert moved.recurrence == "2d"
    assert moved.recurrence_anchor == slot
    assert _row_time(schedule_db, todo_id) == moved.scheduled_for

    # clear_recurrence is the only thing that drops the recurrence, and it
    # leaves the schedule armed.
    result = todo_tools.nym_todo.func(
        todo_id=todo_id, clear_recurrence=True, config=_config("thread-a")
    )
    assert "(recurrence cleared)" in result
    assert item().recurrence is None
    assert item().scheduled_for == moved.scheduled_for
    assert _row_time(schedule_db, todo_id) == moved.scheduled_for

    # clear_schedule is the only thing that drops the schedule, JSON and index
    # both; a scheduled_for passed alongside it does not resurrect it.
    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        scheduled_for="4h",
        clear_schedule=True,
        config=_config("thread-a"),
    )
    assert "(schedule cleared)" in result
    assert item().scheduled_for is None
    assert schedule_db.get_entry(todo_id) is None


# --- #409: the reply to a done transition says completed, never "(scheduled)"


def _seed_one_shot(manager: TodoManager, schedule_db: TodoScheduleDB, slot: datetime) -> str:
    with manager.atomic_update("owner") as todo_list:
        item = todo_list.add_item(
            "Write the delta paragraph", scheduled_for=slot, thread_id="thread-a"
        )
        assert item is not None
    schedule_db.add_scheduled(
        todo_id=item.id,
        user_id="owner",
        scheduled_for=slot,
        task_preview=item.task,
        thread_id="thread-a",
    )
    return item.id


def test_closing_a_scheduled_one_shot_replies_completed_and_not_scheduled(
    tmp_path: Path, monkeypatch
):
    """A scheduled run that closes its own TODO was told "[Updated] ...
    (status: done) (scheduled)", so it re-listed its TODOs and filed a report
    (intake 20260924-145201Z). The TODO will never run again: say so."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    todo_id = _seed_one_shot(manager, schedule_db, utc_now() - timedelta(minutes=5))

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, status="done", config=_config("thread-a")
    )

    assert result == f"[Completed]: TODO {todo_id} - Write the delta paragraph"
    assert schedule_db.get_entry(todo_id) is None
    assert manager.get_todos("owner").get_item(todo_id).status == TodoStatus.DONE


def test_closing_a_recurring_todo_replies_completed_with_its_next_slot(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = utc_now().replace(microsecond=0) - timedelta(minutes=5)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=None)

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, status="done", config=_config("thread-a")
    )

    assert result.startswith(f"[Completed]: TODO {todo_id} - Hound Alex")
    assert "(auto-rescheduled: recurring 1d; next " in result
    assert "; series every 1d at " in result
    assert "(scheduled)" not in result
    assert _row_time(schedule_db, todo_id) == slot + timedelta(days=1)


def test_nym_todo_early_done_keeps_the_armed_first_slot(tmp_path: Path, monkeypatch):
    """#396: a done BEFORE a never-fired series' first slot keeps that slot.

    Under the set-time model a done lands on the first series slot after
    now, and the armed first slot IS that slot, so nothing is consumed: the
    worst case is a redundant reminder, never a silently skipped one. The
    reply names the kept slot so the agent can tell.
    """
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = (utc_now() + timedelta(hours=2)).replace(microsecond=0)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=None)

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, status="done", config=_config("thread-a")
    )

    updated = manager.get_todos("owner").get_item(todo_id)
    assert updated.status == TodoStatus.PENDING
    assert updated.scheduled_for == slot
    assert updated.recurrence_anchor == slot
    assert _row_time(schedule_db, todo_id) == slot
    assert "(auto-rescheduled: recurring 1d; next " in result


def test_nym_todo_snooze_then_done_returns_to_the_series(tmp_path: Path, monkeypatch):
    """#295/#399: a lone scheduled_for moves one wake; the done after it
    lands on the series' next set-time slot, not snooze + interval."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=None)

    snoozed = todo_tools.nym_todo.func(
        todo_id=todo_id, scheduled_for="3h", config=_config("thread-a")
    )
    item = manager.get_todos("owner").get_item(todo_id)
    assert "next wake only" in snoozed
    assert item.recurrence_anchor == slot
    assert item.scheduled_for != slot
    assert _row_time(schedule_db, todo_id) == item.scheduled_for

    todo_tools.nym_todo.func(todo_id=todo_id, status="done", config=_config("thread-a"))
    item = manager.get_todos("owner").get_item(todo_id)
    assert item.scheduled_for == slot + timedelta(days=1)
    assert item.recurrence_anchor == slot
    assert _row_time(schedule_db, todo_id) == slot + timedelta(days=1)


def test_nym_todo_scheduled_for_with_recurrence_moves_the_series(
    tmp_path: Path, monkeypatch
):
    """#399: the pair re-anchors the series on the written wake, and says so."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=None)

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, scheduled_for="5h", recurrence="1d", config=_config("thread-a")
    )

    item = manager.get_todos("owner").get_item(todo_id)
    assert item.recurrence_anchor == item.scheduled_for
    assert item.recurrence_anchor != slot
    assert "series set: every 1d at" in result
    assert "next wake only" not in result


def test_nym_todo_done_on_a_legacy_series_adopts_the_pre_call_slot(
    tmp_path: Path, monkeypatch
):
    """A row written before #295 (recurrence, no set time) adopts the slot
    the ticker last started as its set time on its first done."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    slot = utc_now().replace(microsecond=0) - timedelta(minutes=3)
    todo_id = _seed_rearmed_recurring(manager, schedule_db, slot=slot, last_execution=slot)
    with manager.atomic_update("owner") as todo_list:
        todo_list.get_item(todo_id).recurrence_anchor = None

    todo_tools.nym_todo.func(todo_id=todo_id, status="done", config=_config("thread-a"))

    item = manager.get_todos("owner").get_item(todo_id)
    assert item.recurrence_anchor == slot
    assert item.scheduled_for == slot + timedelta(days=1)


def test_an_update_says_scheduled_only_while_the_todo_is_armed(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    schedule_db = TodoScheduleDB(tmp_path / "todo_schedule.db")
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: schedule_db)
    todo_id = _seed_one_shot(manager, schedule_db, utc_now() - timedelta(minutes=5))
    todo_tools.nym_todo.func(todo_id=todo_id, status="done", config=_config("thread-a"))

    # The done one-shot keeps its old scheduled_for; a later edit is not armed.
    noted = todo_tools.nym_todo.func(
        todo_id=todo_id, notes="closed by the run", config=_config("thread-a")
    )
    assert noted.startswith(f"[Updated]: TODO {todo_id}")
    assert "(scheduled)" not in noted

    # Re-arming it is, and says so.
    rearmed = todo_tools.nym_todo.func(
        todo_id=todo_id, status="pending", scheduled_for="2h", config=_config("thread-a")
    )
    assert "(scheduled)" in rearmed
    assert schedule_db.get_entry(todo_id) is not None


def test_without_a_schedule_index_a_done_todo_is_not_reported_scheduled(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)
    with manager.atomic_update("owner") as todo_list:
        item = todo_list.add_item(
            "Offline task", scheduled_for=utc_now() + timedelta(hours=1), thread_id="thread-a"
        )
        assert item is not None

    pending = todo_tools.nym_todo.func(
        todo_id=item.id, notes="n", config=_config("thread-a")
    )
    done = todo_tools.nym_todo.func(
        todo_id=item.id, status="done", config=_config("thread-a")
    )

    assert "(scheduled)" in pending
    assert done == f"[Completed]: TODO {item.id} - Offline task"


# --- over-cap task/notes are refused, never cut (harness report 2026-11-06) ---
#
# The store used to slice notes to 1000 and task to 500 chars on WRITE without
# saying so; the agent then read the cut notes back as a display truncation and
# could not tell the stored text was incomplete.


def _seed_with_notes(manager: TodoManager, notes: str) -> str:
    with manager.atomic_update("owner") as todo_list:
        item = todo_list.add_item(
            "Seeded task",
            scheduled_for=utc_now() + timedelta(hours=1),
            thread_id="thread-a",
            notes=notes,
        )
        assert item is not None
    return item.id


def test_nym_todo_update_refuses_over_cap_notes_and_keeps_the_stored_notes(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)
    todo_id = _seed_with_notes(manager, "original notes")

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, notes="x" * 1001, config=_config("thread-a")
    )

    assert result.startswith("[Error]: notes is 1001 chars; the limit is 1000.")
    assert "Nothing was saved" in result
    assert manager.get_todos("owner").get_item(todo_id).notes == "original notes"


def test_nym_todo_update_refuses_over_cap_task_and_changes_nothing_else(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)
    todo_id = _seed_with_notes(manager, "original notes")

    result = todo_tools.nym_todo.func(
        todo_id=todo_id,
        task="t" * 501,
        status="in_progress",
        notes="short",
        config=_config("thread-a"),
    )

    assert result.startswith("[Error]: task is 501 chars; the limit is 500.")
    item = manager.get_todos("owner").get_item(todo_id)
    # All-or-nothing: the in-range fields of the refused call did not land.
    assert (item.task, item.status, item.notes) == (
        "Seeded task",
        TodoStatus.PENDING,
        "original notes",
    )


@pytest.mark.parametrize(
    "kwargs, field",
    [
        ({"task": "t" * 501}, "task is 501 chars"),
        ({"task": "ok", "notes": "n" * 1001}, "notes is 1001 chars"),
    ],
)
def test_nym_todo_create_refuses_over_cap_text_and_creates_nothing(
    tmp_path: Path, monkeypatch, kwargs, field
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)

    result = todo_tools.nym_todo.func(
        scheduled_for="1h", config=_config("thread-a"), **kwargs
    )

    assert result.startswith(f"[Error]: {field}")
    assert manager.get_todos("owner").items == []


def test_notes_at_the_cap_are_stored_whole_and_listed_whole(
    tmp_path: Path, monkeypatch
):
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)
    todo_id = _seed_with_notes(manager, "seed")
    notes = "a" * 990 + "TAIL-MARK!"  # exactly 1000 chars, distinctive ending
    assert len(notes) == 1000

    result = todo_tools.nym_todo.func(
        todo_id=todo_id, notes=notes, config=_config("thread-a")
    )
    listing = todo_tools.nym_todo_list.func(config=_config("thread-a"))

    assert result.startswith(f"[Updated]: TODO {todo_id}")
    assert manager.get_todos("owner").get_item(todo_id).notes == notes
    assert f"Notes: {notes}" in listing


def test_nym_todo_docstring_states_the_enforced_caps():
    from nymeria.core.todo_manager import TODO_NOTES_MAX_CHARS, TODO_TASK_MAX_CHARS

    doc = todo_tools.nym_todo.description
    assert f"At most {TODO_TASK_MAX_CHARS} chars" in doc
    assert f"at most {TODO_NOTES_MAX_CHARS} chars" in doc
    assert "REPLACES the" in doc


def test_nym_todo_create_stores_the_notes_it_was_given(tmp_path: Path, monkeypatch):
    """Create used to drop ``notes`` entirely (never passed to the store)."""
    manager = TodoManager(tmp_path)
    monkeypatch.setattr(todo_tools, "_todo_manager", manager)
    monkeypatch.setattr(todo_tools, "_get_schedule_db", lambda: None)

    result = todo_tools.nym_todo.func(
        task="Call the supplier",
        scheduled_for="1h",
        notes="ask about the lift; quote ref Q-17",
        config=_config("thread-a"),
    )

    assert result.startswith("[Added]: TODO ")
    (item,) = manager.get_todos("owner").items
    assert item.notes == "ask about the lift; quote ref Q-17"
    listing = todo_tools.nym_todo_list.func(config=_config("thread-a"))
    assert "Notes: ask about the lift; quote ref Q-17" in listing

"""Tests for the /triggers backend commands added in Phase 2a.3."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from cli_fixtures import run
import nymeria.core.agent as agent_module
from nymeria.core.command_service import CommandContext, CommandService


def _make_trigger(
    trigger_id: str,
    *,
    name: str = "",
    source_type: str = "webhook",
    action_type: str = "send_message",
    enabled: bool = True,
    thread_id: str = "thread-1",
    health_status: str = "healthy",
    consecutive_errors: int = 0,
    action_failures: int = 0,
    auto_paused_at: Any = None,
    failed_events: list[Any] | None = None,
) -> SimpleNamespace:
    # Health and #264 policy fields are part of every real TriggerDefinition,
    # so the fake carries them too: a double that omits them lets a listing
    # that reads them pass here and fail in production.
    return SimpleNamespace(
        id=trigger_id,
        name=name or trigger_id,
        source_type=source_type,
        enabled=enabled,
        thread_id=thread_id,
        action=SimpleNamespace(type=action_type),
        health_status=health_status,
        consecutive_errors=consecutive_errors,
        action_failures=action_failures,
        auto_paused_at=auto_paused_at,
        failed_events=list(failed_events or []),
    )


class _FakeTriggerManager:
    def __init__(self, triggers: list[SimpleNamespace] | None = None) -> None:
        self.store: dict[str, dict[str, SimpleNamespace]] = {}
        for trigger in triggers or []:
            self.store.setdefault("alice", {})[trigger.id] = trigger
        self.executions: dict[str, list[dict[str, Any]]] = {}
        self.deletion_log: list[tuple[str, str]] = []
        self.executions_cleared: list[tuple[str, tuple[str, ...]]] = []
        self.resume_calls: list[tuple[str, str]] = []

    def get_triggers(self, user_id: str) -> list[SimpleNamespace]:
        return list(self.store.get(user_id, {}).values())

    def get_trigger(self, user_id: str, trigger_id: str) -> SimpleNamespace | None:
        return self.store.get(user_id, {}).get(trigger_id)

    def update_trigger(self, user_id: str, trigger_id: str, **kwargs) -> bool:
        triggers = self.store.get(user_id, {})
        trigger = triggers.get(trigger_id)
        if trigger is None:
            return False
        for key, value in kwargs.items():
            setattr(trigger, key, value)
        return True

    def resume_trigger(self, user_id: str, trigger_id: str) -> dict | None:
        """Record the call and return a summary; do NOT reimplement the clear.

        A double that re-does the work under test verifies itself: an
        earlier version of this fake silently diverged from the real
        manager (it forgot to clear `last_error*`), and the tests stayed
        green. What the command layer owns is calling this once with the
        right id and rendering the summary honestly, so that is all these
        tests assert. `TriggerManager.resume_trigger`'s own state contract
        is pinned in tests/test_scheduled_failure_policy.py.
        """
        self.resume_calls.append((user_id, trigger_id))
        trigger = self.store.get(user_id, {}).get(trigger_id)
        if trigger is None:
            return None
        return {
            "was_paused": trigger.auto_paused_at is not None,
            "action_failures": trigger.action_failures,
            "consecutive_errors": trigger.consecutive_errors,
            "previous_health": trigger.health_status,
            "enabled": trigger.enabled,
        }

    def delete_trigger(self, user_id: str, trigger_id: str) -> bool:
        triggers = self.store.get(user_id, {})
        if trigger_id in triggers:
            self.deletion_log.append((user_id, trigger_id))
            del triggers[trigger_id]
            return True
        return False

    def delete_executions_for_triggers(
        self,
        user_id: str,
        trigger_ids: list[str],
    ) -> int:
        self.executions_cleared.append((user_id, tuple(trigger_ids)))
        return len(trigger_ids)

    def get_executions(
        self,
        user_id: str,
        trigger_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        all_executions = self.executions.get(user_id, [])
        if trigger_id:
            all_executions = [
                e for e in all_executions if e.get("trigger_id") == trigger_id
            ]
        return list(reversed(all_executions[-limit:]))


class _FakeAccountsRepo:
    def get_user_by_id(self, user_id: str):
        return SimpleNamespace(
            id=user_id,
            email=f"{user_id}@example.test",
            display_name=user_id,
            role="admin",
        )


@pytest.fixture(autouse=True)
def patched_agent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        agent_module,
        "get_current_agent",
        lambda: SimpleNamespace(accounts_repo=_FakeAccountsRepo()),
    )


@pytest.fixture
def patched_manager(monkeypatch: pytest.MonkeyPatch):
    """Patch ``tools.triggers._get_trigger_manager`` with a controllable fake."""

    def install(manager: _FakeTriggerManager) -> _FakeTriggerManager:
        monkeypatch.setattr(
            "nymeria.tools.triggers._get_trigger_manager",
            lambda: manager,
        )
        return manager

    return install


def _ctx(thread_id: str | None = "thread-1") -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id=thread_id or "",
        actor="user",
        surface="cli",
        is_admin=True,
    )


def test_triggers_list_renders_table(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("t1", name="Webhook A"),
        _make_trigger("t2", name="Cron B", source_type="rss", enabled=False),
    ]))

    result = run(CommandService().execute(_ctx(), "/triggers list"))

    assert result.success is True, result.markdown
    assert "Webhook A" in result.markdown
    assert "Cron B" in result.markdown
    assert "| ID | Status | Health | Source | Action | Name |" in result.markdown


def test_triggers_list_shows_auto_paused_apart_from_enabled(
    patched_manager,
) -> None:
    """#264 behavior 19. An auto-paused trigger is still `enabled`, so a
    listing that prints only the toggle would report a trigger that cannot
    run as one that does."""
    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("healthy1", name="Fine"),
        _make_trigger(
            "stopped1",
            name="Broken watcher",
            enabled=True,
            health_status="failing",
            action_failures=5,
            auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        ),
    ]))

    result = run(CommandService().execute(_ctx(), "/triggers list"))

    assert result.success is True, result.markdown
    row = next(
        line for line in result.markdown.splitlines() if "Broken watcher" in line
    )
    assert "paused" in row
    assert "enabled" not in row  # the toggle must not be what this row says
    assert "5 fails" in row
    # And the reader is told how to undo it.
    assert "/triggers resume" in result.markdown

    healthy_row = next(
        line for line in result.markdown.splitlines() if "Fine" in line
    )
    assert "enabled" in healthy_row
    assert "paused" not in healthy_row


def test_triggers_list_shows_failed_events_waiting_for_a_retry(
    patched_manager,
) -> None:
    """#265: events whose action failed are kept for a retry; the owner's
    listing says how many, on both a paused and a running trigger. An event
    that was never attempted (deferred on a busy thread, or held by a pause)
    is not called failed: it is deliverable, and "failed" invites a discard."""
    from nymeria.core.trigger_manager import ParkedTriggerEvent

    def failed(attempts: int = 1) -> ParkedTriggerEvent:
        return ParkedTriggerEvent(event={}, attempts=attempts)

    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("fine1", name="Fine"),
        _make_trigger("flaky1", name="Flaky", failed_events=[failed(), failed(3)]),
        _make_trigger(
            "stopped1",
            name="Stopped",
            action_failures=5,
            auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
            failed_events=[failed(), failed(), failed(0)],
        ),
    ]))

    result = run(CommandService().execute(_ctx(), "/triggers list"))

    rows = {
        name: next(line for line in result.markdown.splitlines() if name in line)
        for name in ("Fine", "Flaky", "Stopped")
    }
    assert "failed event" not in rows["Fine"]
    assert "2 failed event(s) waiting" in rows["Flaky"]
    assert "3 event(s) (2 failed, 1 not yet attempted) waiting" in rows["Stopped"]


def test_triggers_resume_clears_the_pause(patched_manager) -> None:
    """#264 behavior 12 on the slash surface."""
    manager = _FakeTriggerManager(triggers=[
        _make_trigger(
            "stopped1",
            health_status="failing",
            action_failures=5,
            consecutive_errors=5,
            auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        ),
    ])
    patched_manager(manager)

    result = run(CommandService().execute(_ctx(), "/triggers resume stopped1"))

    assert result.success is True, result.markdown
    assert "5 failed action" in result.markdown
    assert manager.resume_calls == [("alice", "stopped1")]


def test_triggers_resume_says_so_when_the_trigger_is_still_disabled(
    patched_manager,
) -> None:
    """#264 behavior 15: resume never touches the user's toggle, so it must
    not let the caller believe the trigger is now running."""
    manager = _FakeTriggerManager(triggers=[
        _make_trigger(
            "stopped1",
            enabled=False,
            health_status="failing",
            action_failures=5,
            auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        ),
    ])
    patched_manager(manager)

    result = run(CommandService().execute(_ctx(), "/triggers resume stopped1"))

    assert result.success is True, result.markdown
    assert "still disabled" in result.markdown.lower()
    assert manager.resume_calls == [("alice", "stopped1")]


def test_triggers_resume_reports_an_unknown_trigger(patched_manager) -> None:
    patched_manager(_FakeTriggerManager())

    result = run(CommandService().execute(_ctx(), "/triggers resume nope"))

    assert result.success is False
    assert "not found" in result.markdown


def test_triggers_list_filters_enabled_only(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("active", enabled=True),
        _make_trigger("paused", enabled=False),
    ]))

    result = run(
        CommandService().execute(_ctx(), "/triggers list --enabled-only")
    )

    assert "active" in result.markdown
    assert "paused" not in result.markdown


def test_triggers_list_filters_by_thread(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("alpha", thread_id="thread-1"),
        _make_trigger("bravo", thread_id="thread-2"),
    ]))

    result = run(
        CommandService().execute(_ctx(), "/triggers list --thread thread-2")
    )

    assert "bravo" in result.markdown
    assert "alpha" not in result.markdown


def test_triggers_list_reports_empty(patched_manager) -> None:
    patched_manager(_FakeTriggerManager())

    result = run(CommandService().execute(_ctx(), "/triggers list"))
    assert result.success is True
    assert "No triggers found" in result.markdown


def test_triggers_enable_sets_flag(patched_manager) -> None:
    trigger = _make_trigger("t1", enabled=False)
    manager = patched_manager(_FakeTriggerManager(triggers=[trigger]))

    result = run(CommandService().execute(_ctx(), "/triggers enable t1"))

    assert result.success is True, result.markdown
    assert "Enabled" in result.markdown
    assert manager.store["alice"]["t1"].enabled is True


def test_triggers_disable_sets_flag(patched_manager) -> None:
    trigger = _make_trigger("t1", enabled=True)
    manager = patched_manager(_FakeTriggerManager(triggers=[trigger]))

    result = run(CommandService().execute(_ctx(), "/triggers disable t1"))

    assert result.success is True, result.markdown
    assert manager.store["alice"]["t1"].enabled is False


def test_triggers_enable_reports_unknown(patched_manager) -> None:
    patched_manager(_FakeTriggerManager())

    result = run(CommandService().execute(_ctx(), "/triggers enable missing"))
    assert result.success is False
    assert "not found" in result.markdown


def test_triggers_delete_removes_and_clears_executions(patched_manager) -> None:
    manager = patched_manager(_FakeTriggerManager(triggers=[_make_trigger("t1")]))

    result = run(CommandService().execute(_ctx(), "/triggers delete t1"))

    assert result.success is True, result.markdown
    assert manager.deletion_log == [("alice", "t1")]
    assert manager.executions_cleared == [("alice", ("t1",))]


def test_triggers_history_filters_by_trigger_id_and_limit(patched_manager) -> None:
    manager = patched_manager(_FakeTriggerManager())
    manager.executions["alice"] = [
        {"trigger_id": "t1", "timestamp": "2026-05-18T10:00:00", "status": "ok", "events_summary": "first"},
        {"trigger_id": "t2", "timestamp": "2026-05-18T11:00:00", "status": "ok", "events_summary": "other"},
        {"trigger_id": "t1", "timestamp": "2026-05-18T12:00:00", "status": "ok", "events_summary": "second"},
    ]

    result = run(
        CommandService().execute(_ctx(), "/triggers history t1 --limit 5")
    )

    assert result.success is True, result.markdown
    assert "first" in result.markdown
    assert "second" in result.markdown
    assert "other" not in result.markdown


def test_triggers_history_says_why_a_run_failed(patched_manager) -> None:
    """Rows as the store writes them. The handler read two field names no
    record has, so every reason was blank, and the rows in this file were
    hand-written with those same names."""
    from nymeria.core.trigger_manager import TriggerExecution

    manager = patched_manager(_FakeTriggerManager())
    manager.executions["alice"] = [
        TriggerExecution(
            trigger_id="t1",
            status="error",
            events_summary="1 new mail",
            error_message="401 from the model provider",
        ).model_dump(mode="json"),
        TriggerExecution(
            trigger_id="t1", status="success", events_summary="2 new items"
        ).model_dump(mode="json"),
    ]

    result = run(CommandService().execute(_ctx(), "/triggers history t1"))

    assert "error: 401 from the model provider" in result.markdown
    assert "success: 2 new items" in result.markdown


def test_triggers_history_empty_state(patched_manager) -> None:
    patched_manager(_FakeTriggerManager())

    result = run(CommandService().execute(_ctx(), "/triggers history"))
    assert result.success is True
    assert "No trigger executions" in result.markdown


# ── #129 wave 2a: declared params ────────────────────────────────────────────


def test_triggers_history_accepts_the_equals_form_limit(patched_manager) -> None:
    # The old _consume_option rejected --limit=N outright; the binder accepts
    # both spellings everywhere.
    manager = patched_manager(_FakeTriggerManager())
    manager.executions["alice"] = [
        {"trigger_id": "t1", "timestamp": f"2026-05-18T{hour:02d}:00:00", "events_summary": f"run {hour}"}
        for hour in range(10)
    ]

    result = run(CommandService().execute(_ctx(), "/triggers history --limit=2"))

    assert result.success is True, result.markdown
    assert "Trigger executions: 2" in result.markdown
    assert "run 9" in result.markdown
    assert "run 7" not in result.markdown


def test_triggers_history_rejects_a_non_integer_limit(patched_manager) -> None:
    manager = patched_manager(_FakeTriggerManager())
    manager.executions["alice"] = [
        {"trigger_id": "t1", "timestamp": "2026-05-18T10:00:00", "events_summary": "only"}
    ]

    result = run(CommandService().execute(_ctx(), "/triggers history --limit lots"))

    assert result.success is False
    assert "--limit must be an integer, got `lots`" in result.markdown
    assert "only" not in result.markdown


def test_triggers_list_rejects_an_unknown_option(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[_make_trigger("t1", name="Webhook A")]))

    result = run(CommandService().execute(_ctx(), "/triggers list --enabled"))

    # /triggers create and edit take a webhook secret, so the family never
    # quotes back a token that does not fit: it may be that secret.
    assert result.success is False
    assert "Those arguments do not fit this command." in result.markdown
    assert "Usage: `/triggers list [--enabled-only] [--thread id|current]`" in result.markdown
    assert "Webhook A" not in result.markdown


def test_triggers_list_accepts_the_equals_form_thread(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("alpha", thread_id="thread-1"),
        _make_trigger("bravo", thread_id="thread-2"),
    ]))

    result = run(CommandService().execute(_ctx(), "/triggers list --thread=thread-2"))

    assert result.success is True, result.markdown
    assert "bravo" in result.markdown
    assert "alpha" not in result.markdown


def test_triggers_enable_rejects_a_second_trigger_id(patched_manager) -> None:
    manager = patched_manager(_FakeTriggerManager(triggers=[
        _make_trigger("t1", enabled=False),
        _make_trigger("t2", enabled=False),
    ]))

    result = run(CommandService().execute(_ctx(), "/triggers enable t1 t2"))

    assert result.success is False
    assert "Those arguments do not fit this command." in result.markdown
    assert "`t2`" not in result.markdown
    assert manager.store["alice"]["t1"].enabled is False


def test_triggers_delete_requires_an_id(patched_manager) -> None:
    manager = patched_manager(_FakeTriggerManager(triggers=[_make_trigger("t1")]))

    result = run(CommandService().execute(_ctx(), "/triggers delete"))

    assert result.success is False
    assert "Missing required argument: trigger-id" in result.markdown
    assert manager.deletion_log == []


def test_triggers_root_lists_and_guides_a_typo(patched_manager) -> None:
    patched_manager(_FakeTriggerManager(triggers=[_make_trigger("t1", name="Webhook A")]))

    listed = run(CommandService().execute(_ctx(), "/triggers"))
    assert listed.success is True, listed.markdown
    assert "Webhook A" in listed.markdown

    typo = run(CommandService().execute(_ctx(), "/triggers histry"))
    assert typo.success is False
    assert "Those arguments do not fit this command." in typo.markdown
    assert "`histry`" not in typo.markdown
    assert "Did you mean `/triggers history`" in typo.markdown
    assert (
        "Valid subcommands: create, delete, disable, edit, enable, history, "
        "list, resume, test." in typo.markdown
    )
    assert "Usage: `/triggers`." in typo.markdown
    assert "See `/help triggers`." in typo.markdown

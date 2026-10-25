"""#504: deleting a trigger that owns its ``trigger-<uuid>`` thread removes
that thread, TODOs included, through every delete door.

Before, the REST route dropped only the thread's metadata row, the tool and
the slash command dropped nothing: the TODOs the trigger's ``create_todo``
fires had filed stayed active on a thread the desktop never lists (still
counting toward ``MAX_TODOS``, still nudged by the watchdog, scheduled ones
still running). Now the one shared path (``core/trigger_deletion.py``) runs
the full thread-deletion cascade for an owned thread and says what happened.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import nymeria.core.agent as agent_module
import nymeria.core.event_bus as event_bus_module
from cli_fixtures import run
from nymeria.core.accounts import AccountsRepo
from nymeria.core.chat_bindings import ChatBindingsRepo
from nymeria.core.command_service import CommandContext, CommandService
from nymeria.core.thread_config import ThreadConfigManager
from nymeria.core.thread_lock_manager import ThreadLockManager
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.core.todo_manager import TodoManager
from nymeria.core.todo_schedule_db import TodoScheduleDB
from nymeria.core.trigger_deletion import delete_trigger_with_owned_thread
from nymeria.core.trigger_manager import (
    TriggerAction,
    TriggerDefinition,
    TriggerExecution,
    TriggerManager,
)
from nymeria.tools import triggers as trigger_tools
from nymeria.triggers import trigger_api as trigger_api_module

OWNER = "owner"
OWN_THREAD = "trigger-0f3a9c2e-5b1d-4e7a-9c3b-2d4f6a8b0c1e"  # the minted shape
SHARED_THREAD = "trigger-7a1b2c3d-4e5f-4a6b-8c9d-0e1f2a3b4c5d"
SELF_THREAD = "trigger-9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"


class CascadeAgent:
    """Enough of NymeriaAgent for cascade_delete_thread, over the real stores."""

    def __init__(self, data_dir: Path):
        self.thread_metadata_manager = ThreadMetadataManager(data_dir)
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.todo_manager = TodoManager(data_dir)
        self.trigger_manager = TriggerManager(data_dir)
        accounts_db = data_dir / "accounts.db"
        self.accounts_repo = AccountsRepo(accounts_db)
        self.chat_bindings_repo = ChatBindingsRepo(accounts_db)
        self._schedule_db = TodoScheduleDB(data_dir / "todo_schedule.db")
        self._thread_locks = ThreadLockManager()
        self.aborted: list[str] = []

    def abort_with_cascade(self, thread_id: str) -> None:
        self.aborted.append(thread_id)
        self._thread_locks.signal_abort(thread_id)

    def invalidate_thread_config_cache(self, thread_id: str) -> None:
        pass

    def sync_agent_tools(self) -> None:
        pass

    def _get_memory_index(self, user_id: str):
        return None


def _cascade_agent(data_dir: Path) -> Any:
    """Typed Any on purpose: the helper is annotated for the real agent and
    the fake only has to satisfy the cascade's duck-typed surface."""
    return CascadeAgent(data_dir)


def _definition(trigger_id: str, thread_id: str) -> TriggerDefinition:
    return TriggerDefinition(
        id=trigger_id,
        name=f"Trigger {trigger_id}",
        source_type="webhook",
        source_config={"secret": "s"},
        action=TriggerAction(type="create_todo", config={"task_template": "Handle {message}"}),
        thread_id=thread_id,
        created_by="user",
    )


def _seed_trigger(manager: TriggerManager, trigger_id: str, thread_id: str, *, user_id: str = OWNER) -> None:
    with manager.atomic_update(user_id) as store:
        store.triggers.append(_definition(trigger_id, thread_id))
    manager.log_execution(user_id, TriggerExecution(trigger_id=trigger_id, status="success"))


def _seed_thread(agent: CascadeAgent, thread_id: str, *, user_id: str = OWNER) -> list[str]:
    """The state an owned thread accumulates: two TODOs the trigger filed (one
    scheduled, with its schedule row) and the metadata row the create route
    writes. Returns the TODO ids."""
    when = datetime.now(timezone.utc) + timedelta(hours=1)
    with agent.todo_manager.atomic_update(user_id) as todo_list:
        plain = todo_list.add_item("Handle one", thread_id=thread_id, created_by="trigger")
        scheduled = todo_list.add_item(
            "Handle two", scheduled_for=when, thread_id=thread_id, created_by="trigger"
        )
    assert plain is not None and scheduled is not None
    agent._schedule_db.add_scheduled(scheduled.id, user_id, when, "Handle two", thread_id=thread_id)
    agent.thread_metadata_manager.upsert_thread(user_id, thread_id, title=f"Trigger: {thread_id}")
    return [plain.id, scheduled.id]


def _thread_state(agent: CascadeAgent, thread_id: str, *, user_id: str = OWNER) -> dict:
    return {
        "active_todos": len(agent.todo_manager.get_todos(user_id).get_active_todos_for_thread(thread_id)),
        "schedule_rows": sum(
            1 for entry in agent._schedule_db.get_for_user(user_id) if entry.thread_id == thread_id
        ),
        "metadata": agent.thread_metadata_manager.get_thread(user_id, thread_id) is not None,
    }


@pytest.fixture
def published(monkeypatch):
    events: list[tuple[str, str]] = []

    def _publish(event_type, thread_id, user_id, data, origin_client_id=""):
        events.append((event_type, thread_id))

    monkeypatch.setattr(event_bus_module, "publish_sync_event", _publish)
    return events


# --- the shared path -----------------------------------------------------------


def test_owned_thread_goes_with_its_trigger(tmp_path: Path, api_client_builder, published):
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)
    assert _thread_state(agent, OWN_THREAD) == {"active_todos": 2, "schedule_rows": 1, "metadata": True}

    result = delete_trigger_with_owned_thread(agent, settings, agent.trigger_manager, OWNER, "own")

    assert result is not None
    assert result.owned_thread is True and result.thread_deleted is True
    assert result.thread_note is None
    assert result.todos_deleted == 2
    assert result.executions_deleted == 1
    assert result.thread_deletion is not None
    assert result.thread_deletion.deleted["scheduled_todos_deleted"] == 1
    assert _thread_state(agent, OWN_THREAD) == {"active_todos": 0, "schedule_rows": 0, "metadata": False}
    assert agent.trigger_manager.get_trigger(OWNER, "own") is None
    assert agent.trigger_manager.get_executions(OWNER) == []
    assert agent.aborted == [OWN_THREAD]  # a running turn there is stopped, as DELETE /threads does
    assert published == [("thread_deleted", OWN_THREAD)]
    assert result.summary() == f"Trigger own deleted, with its own thread {OWN_THREAD} (2 TODOs removed)."


@pytest.mark.parametrize(
    "thread_id",
    ["telegram_12345", "my-notes", "trigger", "triggers-weekly", "trigger-testing", "trigger-abc-123"],
)
def test_bound_thread_is_left_alone(tmp_path: Path, api_client_builder, published, thread_id: str):
    """Only the exact minted shape (`trigger-<uuid4>`) marks an owned thread: a
    platform thread, a user-named thread, a near-miss, and a thread a USER
    named `trigger-...` and bound a trigger to are all bound, not owned."""
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "bound", thread_id)
    _seed_thread(agent, thread_id)

    result = delete_trigger_with_owned_thread(agent, settings, agent.trigger_manager, OWNER, "bound")

    assert result is not None
    assert result.owned_thread is False and result.thread_deleted is False
    assert result.thread_note is None and result.todos_deleted == 0
    assert result.executions_deleted == 1  # the trigger's own log still goes
    assert _thread_state(agent, thread_id) == {"active_todos": 2, "schedule_rows": 1, "metadata": True}
    assert agent.aborted == [] and published == []
    assert result.summary() == "Trigger bound deleted."


def test_unknown_trigger_returns_none_and_changes_nothing(tmp_path: Path, api_client_builder, published):
    agent = _cascade_agent(tmp_path)
    _seed_thread(agent, OWN_THREAD)

    assert delete_trigger_with_owned_thread(
        agent, api_client_builder.settings(tmp_path), agent.trigger_manager, OWNER, "nope"
    ) is None
    assert _thread_state(agent, OWN_THREAD)["active_todos"] == 2 and published == []


def test_shared_own_thread_is_kept_until_its_last_trigger_goes(tmp_path: Path, api_client_builder, published):
    """A PATCH re-point can put two triggers on one `trigger-*` thread (even
    another user's); deleting one must not take the other's thread away."""
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "a", SHARED_THREAD)
    _seed_trigger(agent.trigger_manager, "b", SHARED_THREAD, user_id="someone-else")
    _seed_thread(agent, SHARED_THREAD)

    first = delete_trigger_with_owned_thread(agent, settings, agent.trigger_manager, OWNER, "a")

    assert first is not None and first.owned_thread is False and first.thread_deleted is False
    assert first.thread_note == f"Thread {SHARED_THREAD} is kept: trigger(s) b still run there."
    assert _thread_state(agent, SHARED_THREAD)["active_todos"] == 2
    assert published == []

    second = delete_trigger_with_owned_thread(
        agent, settings, agent.trigger_manager, "someone-else", "b"
    )

    assert second is not None and second.thread_deleted is True
    assert _thread_state(agent, SHARED_THREAD)["active_todos"] == 0
    assert published == [("thread_deleted", SHARED_THREAD)]


def test_delete_from_inside_the_owned_thread_keeps_the_thread(tmp_path: Path, api_client_builder, published):
    """The cascade would abort the very turn making the call and then wait on
    the lock that turn holds: never cascade from inside the thread."""
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)

    result = delete_trigger_with_owned_thread(
        agent, settings, agent.trigger_manager, OWNER, "own", calling_thread_ids={OWN_THREAD}
    )

    assert result is not None and result.owned_thread is True and result.thread_deleted is False
    assert result.thread_note is not None and "ran inside it" in result.thread_note
    assert "recovered thread" in result.thread_note
    assert agent.aborted == []  # the caller's own turn was not stopped
    assert _thread_state(agent, OWN_THREAD)["active_todos"] == 2
    assert agent.trigger_manager.get_trigger(OWNER, "own") is None
    assert published == []


def test_busy_owned_thread_still_deletes_the_trigger_and_says_why(tmp_path: Path, api_client_builder, published):
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)
    lock = agent._thread_locks.get_lock(OWN_THREAD)
    lock.acquire()  # a turn holds the thread
    try:
        result = delete_trigger_with_owned_thread(
            agent, settings, agent.trigger_manager, OWNER, "own", lock_timeout_seconds=0.1
        )
    finally:
        lock.release()

    assert result is not None and result.owned_thread is True and result.thread_deleted is False
    assert result.thread_note is not None
    assert "could not be locked in time" in result.thread_note
    assert "Run the delete again" in result.thread_note
    assert agent.trigger_manager.get_trigger(OWNER, "own") is None
    assert _thread_state(agent, OWN_THREAD)["active_todos"] == 2  # not half-deleted
    assert published == []


def test_no_agent_keeps_the_thread_and_says_so(tmp_path: Path, api_client_builder, published):
    manager = TriggerManager(tmp_path)
    _seed_trigger(manager, "own", OWN_THREAD)

    result = delete_trigger_with_owned_thread(
        None, api_client_builder.settings(tmp_path), manager, OWNER, "own"
    )

    assert result is not None and result.owned_thread is True and result.thread_deleted is False
    assert result.thread_note is not None and "no agent" in result.thread_note
    assert manager.get_trigger(OWNER, "own") is None


def test_cascade_failure_is_reported_and_never_raised(tmp_path: Path, api_client_builder, published):
    """The trigger row is already gone when the cascade runs, so a failure
    there must come back as a note, not an exception the door turns into 500."""
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)

    class BrokenConfigs:
        def get_config(self, thread_id):
            return SimpleNamespace(callable=False)  # "exists"

        def delete_config(self, thread_id):
            return False  # ...but cannot be deleted: the cascade raises RuntimeError

    agent.thread_config_manager = BrokenConfigs()

    result = delete_trigger_with_owned_thread(agent, settings, agent.trigger_manager, OWNER, "own")

    assert result is not None and result.owned_thread is True and result.thread_deleted is False
    assert result.thread_note is not None
    assert result.thread_note.startswith(f"Thread {OWN_THREAD} cleanup failed (RuntimeError:")
    assert "Delete the thread separately" in result.thread_note
    assert agent.trigger_manager.get_trigger(OWNER, "own") is None
    assert published == []


# --- the three doors ------------------------------------------------------------


def test_rest_delete_returns_the_outcome_and_removes_the_owned_thread(
    tmp_path: Path, api_client_builder, monkeypatch, published
):
    settings = api_client_builder.settings(tmp_path)
    settings.nymeria_service_token = None
    settings.api_port = 8000
    monkeypatch.setattr(trigger_api_module, "get_settings", lambda: settings)
    agent = _cascade_agent(tmp_path)
    client = api_client_builder.client(agent, settings)
    agent.accounts_repo.create_user(OWNER, "owner@example.com", "Owner")
    token = agent.accounts_repo.issue_token(OWNER)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)

    response = client.delete(
        "/triggers/own", headers=api_client_builder.auth(token, **{"x-nymeria-client-id": "desk-1"})
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trigger_id"] == "own" and body["deleted"] is True
    assert body["thread_id"] == OWN_THREAD
    assert body["owned_thread"] is True and body["thread_deleted"] is True
    assert body["thread_note"] is None
    assert body["executions_deleted"] == 1
    assert body["thread_deletion"]["thread_id"] == OWN_THREAD
    assert body["thread_deletion"]["deleted"]["todos_deleted"] == 2
    assert _thread_state(agent, OWN_THREAD) == {"active_todos": 0, "schedule_rows": 0, "metadata": False}
    assert published == [("thread_deleted", OWN_THREAD)]
    assert client.delete("/triggers/own", headers=api_client_builder.auth(token)).status_code == 404


def test_tool_delete_names_the_removed_thread_and_refuses_to_cascade_from_inside_it(
    tmp_path: Path, api_client_builder, monkeypatch, published
):
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    monkeypatch.setattr(trigger_tools, "_get_trigger_manager", lambda: agent.trigger_manager)
    monkeypatch.setattr("nymeria.config.get_settings", lambda: settings)
    monkeypatch.setattr(agent_module, "_current_agent", agent)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)
    _seed_trigger(agent.trigger_manager, "self", SELF_THREAD)
    _seed_thread(agent, SELF_THREAD)

    from_elsewhere = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="delete",
        trigger_id="own",
        config={"configurable": {"user_id": OWNER, "thread_id": "thread-1"}},
    )
    from_inside = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="delete",
        trigger_id="self",
        config={"configurable": {"user_id": OWNER, "thread_id": SELF_THREAD}},
    )
    missing = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="delete",
        trigger_id="own",
        config={"configurable": {"user_id": OWNER, "thread_id": "thread-1"}},
    )

    assert from_elsewhere == (
        f"[Success]: Trigger own deleted, with its own thread {OWN_THREAD} (2 TODOs removed)."
    )
    assert _thread_state(agent, OWN_THREAD)["active_todos"] == 0
    assert from_inside.startswith(f"[Success]: Trigger self deleted. Thread {SELF_THREAD} is kept")
    assert "ran inside it" in from_inside
    assert _thread_state(agent, SELF_THREAD)["active_todos"] == 2
    assert agent.trigger_manager.get_trigger(OWNER, "self") is None
    assert missing == "[Error]: Trigger 'own' not found."
    assert published == [("thread_deleted", OWN_THREAD)]


def test_tool_delete_from_a_dream_shadow_cannot_cascade_its_parent(
    tmp_path: Path, api_client_builder, monkeypatch, published
):
    """A dream turn runs on a shadow thread whose thread-scoped tools act on
    the parent (`get_effective_thread_id`): deleting the parent's trigger from
    the dream must not cascade the parent out from under the running shadow."""
    from nymeria.core.thread_config import ThreadConfig

    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    monkeypatch.setattr(trigger_tools, "_get_trigger_manager", lambda: agent.trigger_manager)
    monkeypatch.setattr("nymeria.config.get_settings", lambda: settings)
    monkeypatch.setattr(agent_module, "_current_agent", agent)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD)
    _seed_thread(agent, OWN_THREAD)
    shadow = f"dream-{OWN_THREAD}-1"
    assert agent.thread_config_manager.save_config(
        ThreadConfig(thread_id=shadow, shadow_parent_id=OWN_THREAD)
    )

    out = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="delete",
        trigger_id="own",
        config={"configurable": {"user_id": OWNER, "thread_id": shadow}},
    )

    assert out.startswith(f"[Success]: Trigger own deleted. Thread {OWN_THREAD} is kept")
    assert _thread_state(agent, OWN_THREAD)["active_todos"] == 2
    assert agent.aborted == [] and published == []


def test_slash_delete_reports_the_removed_thread(tmp_path: Path, api_client_builder, monkeypatch, published):
    settings = api_client_builder.settings(tmp_path)
    agent = _cascade_agent(tmp_path)
    monkeypatch.setattr(trigger_tools, "_get_trigger_manager", lambda: agent.trigger_manager)
    monkeypatch.setattr("nymeria.core.command_service.get_settings", lambda: settings)
    monkeypatch.setattr(agent_module, "_current_agent", agent)
    _seed_trigger(agent.trigger_manager, "own", OWN_THREAD, user_id="alice")
    _seed_thread(agent, OWN_THREAD, user_id="alice")
    ctx = CommandContext(user_id="alice", thread_id="thread-1", actor="user", surface="cli", is_admin=True)

    result = run(CommandService().execute(ctx, "/triggers delete own"))

    assert result.success is True, result.markdown
    assert f"Deleted trigger `own` with its own thread `{OWN_THREAD}` (2 TODOs removed)." in result.markdown
    assert _thread_state(agent, OWN_THREAD, user_id="alice")["active_todos"] == 0
    assert published == [("thread_deleted", OWN_THREAD)]

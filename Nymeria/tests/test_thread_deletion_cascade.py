"""Regression tests for full thread deletion cleanup."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from nymeria.core.accounts import AccountsRepo
from nymeria.core.chat_bindings import ChatBindingsRepo
from nymeria.core.activity_log import ActivityLog, ActivityType
from nymeria.core.fcm import load_tokens, save_tokens
from nymeria.core.hook_manager import HookManager
from nymeria.core.notifications import NotificationStore
from nymeria.core.thread_config import ThreadConfig, ThreadConfigManager
from nymeria.core.thread_deletion import ThreadDeletionResult, cascade_delete_thread
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.core.todo_manager import TodoManager
from nymeria.core.todo_schedule_db import TodoScheduleDB
from nymeria.core.agent_compaction import CompactionManager
from nymeria.core.token_tracker import TokenTracker
from nymeria.core.trigger_manager import (
    TriggerAction,
    TriggerDefinition,
    TriggerExecution,
    TriggerManager,
    TriggerStore,
)


class FakeThreadLocks:
    def __init__(self):
        self._locks: dict[str, threading.Lock] = {}
        self._events: dict[str, threading.Event] = {}
        self._info: dict[str, str] = {}

    def get_lock(self, thread_id: str) -> threading.Lock:
        self._locks.setdefault(thread_id, threading.Lock())
        return self._locks[thread_id]

    def set_lock_info(self, thread_id: str, holder: str, task_id: str | None = None):
        self._info[thread_id] = holder

    def clear_lock_info(self, thread_id: str):
        self._info.pop(thread_id, None)

    def signal_abort(self, thread_id: str):
        self._events.setdefault(thread_id, threading.Event()).set()

    def clear_abort(self, thread_id: str):
        self._events.setdefault(thread_id, threading.Event()).clear()


class FakeMemoryIndex:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def delete_by_thread(self, user_id: str, thread_id: str) -> int:
        self.calls.append((user_id, thread_id))
        return 3


class FakeAgent:
    def __init__(self, data_dir: Path):
        self.thread_metadata_manager = ThreadMetadataManager(data_dir)
        self.thread_config_manager = ThreadConfigManager(data_dir)
        self.todo_manager = TodoManager(data_dir)
        self.trigger_manager = TriggerManager(data_dir)
        accounts_db = data_dir / "accounts.db"
        self.accounts_repo = AccountsRepo(accounts_db)
        self.chat_bindings_repo = ChatBindingsRepo(accounts_db)
        self._schedule_db = TodoScheduleDB(data_dir / "todo_schedule.db")
        self._thread_locks = FakeThreadLocks()
        self._token_tracker = TokenTracker()
        self._compaction = CompactionManager(self)
        self._pending_tool_reload = {}
        self._turn_reload_count = {}
        self._user_graphs = {}
        self._async_user_graphs = {}
        self._graph_cache_lock = threading.Lock()
        self.memory_index = FakeMemoryIndex()
        self.aborted: list[str] = []
        self.invalidated: list[str] = []
        self.synced_tools = 0

    def abort_with_cascade(self, thread_id: str):
        self.aborted.append(thread_id)
        self._thread_locks.signal_abort(thread_id)

    def invalidate_thread_config_cache(self, thread_id: str):
        self.invalidated.append(thread_id)

    def sync_agent_tools(self):
        self.synced_tools += 1

    def _get_memory_index(self, user_id: str):
        return self.memory_index


# The tables LangGraph's SQLite saver creates. These fixtures once spelled the
# Postgres saver's names, which the cleaner also (wrongly) used on SQLite, so
# the cascade passed while real `writes` rows were orphaned (backlog #512).
SQLITE_SAVER_TABLES = ("checkpoints", "writes")


def _create_checkpoint_rows(db_path: Path, target: str, survivor: str) -> None:
    with sqlite3.connect(db_path) as conn:
        for table in SQLITE_SAVER_TABLES:
            conn.execute(f"CREATE TABLE {table} (thread_id TEXT, payload TEXT)")
            conn.execute(
                f"INSERT INTO {table} (thread_id, payload) VALUES (?, ?)",
                (target, "delete-me"),
            )
            conn.execute(
                f"INSERT INTO {table} (thread_id, payload) VALUES (?, ?)",
                (survivor, "keep-me"),
            )
        conn.commit()


def _count_rows(db_path: Path, table: str, thread_id: str) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()[0]
        )


def test_thread_deletion_result_requires_explicit_counts():
    result = ThreadDeletionResult(thread_id="thread-1", user_id="default")

    with pytest.raises(TypeError):
        result.set("thread_owners_deleted", True)

    with pytest.raises(TypeError):
        result.inc("thread_owners_deleted", False)


def test_cascade_delete_thread_removes_active_and_ui_resources(tmp_path: Path, api_client_builder):
    target = "telegram_5551234567"
    survivor = "survivor-thread"
    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)

    _create_checkpoint_rows(settings.db_path, target, survivor)

    agent.accounts_repo.create_user("default", "owner@example.com", "Owner", role="admin")
    agent.accounts_repo.claim_thread(target, "default")
    agent.accounts_repo.claim_thread(survivor, "default")
    agent.accounts_repo.link_platform("telegram", "5551234567", "default")
    bot = agent.chat_bindings_repo.register_user_telegram_bot(
        owner_user_id="default",
        bot_username="NymeriaV1Bot",
        bot_token_ciphertext="ciphertext",
    )
    agent.chat_bindings_repo.create_thread_binding(
        thread_id=target,
        provider="telegram",
        platform_chat_id="5551234567",
        user_id="default",
        user_telegram_bot_id=bot.id,
    )
    agent.chat_bindings_repo.issue_bind_code(
        kind="thread_bind",
        provider="telegram",
        user_id="default",
        thread_id=target,
    )

    agent.thread_metadata_manager.upsert_thread("default", target, title="Delete me")
    agent.thread_metadata_manager.upsert_thread("default", survivor, title="Keep me")
    agent.thread_config_manager.save_config(
        ThreadConfig(thread_id=target, callable=True, callable_name="old_bot")
    )
    notes_dir = tmp_path / "thread_notes"
    notes_dir.mkdir()
    (notes_dir / f"{target}.md").write_text("old notes", encoding="utf-8")

    with agent.todo_manager.atomic_update("default") as todo_list:
        doomed = todo_list.add_item("Daily briefing", thread_id=target)
        kept = todo_list.add_item("Keep task", thread_id=survivor)
    agent._schedule_db.add_scheduled(
        todo_id=doomed.id,
        user_id="default",
        scheduled_for=doomed.created_at,
        task_preview=doomed.task,
        thread_id=target,
    )
    agent._schedule_db.add_scheduled(
        todo_id=kept.id,
        user_id="default",
        scheduled_for=kept.created_at,
        task_preview=kept.task,
        thread_id=survivor,
    )

    trigger = TriggerDefinition(
        id="trigdead",
        name="Old trigger",
        source_type="webhook",
        source_config={},
        action=TriggerAction(type="agent_prompt", config={"prompt": "run"}),
        thread_id=target,
    )
    survivor_trigger = TriggerDefinition(
        id="trigkeep",
        name="Keep trigger",
        source_type="webhook",
        source_config={},
        action=TriggerAction(type="agent_prompt", config={"prompt": "run"}),
        thread_id=survivor,
    )
    agent.trigger_manager._save(
        TriggerStore(user_id="default", triggers=[trigger, survivor_trigger])
    )
    agent.trigger_manager.log_execution(
        "default",
        TriggerExecution(trigger_id=trigger.id, trigger_name=trigger.name),
    )

    # Lifecycle hooks: a thread-scoped hook on the doomed thread (removed), plus a
    # global hook and a survivor-thread hook (both kept). Exercises the fallback
    # HookManager construction (agent has no hook_manager).
    hook_manager = HookManager(tmp_path)
    doomed_hook = hook_manager.add_hook(
        "default", name="doomed", event="done", text="x", scope="thread", thread_id=target
    )
    hook_manager.add_hook(
        "default", name="global", event="done", text="x", scope="global"
    )
    hook_manager.add_hook(
        "default", name="kept", event="done", text="x", scope="thread", thread_id=survivor
    )

    ActivityLog(tmp_path).log(ActivityType.TASK_COMPLETED, "old", "default", thread_id=target)
    ActivityLog(tmp_path).log(ActivityType.TASK_COMPLETED, "new", "default", thread_id=survivor)
    NotificationStore(tmp_path).create("default", "old", thread_id=target)
    NotificationStore(tmp_path).create("default", "new", thread_id=survivor)
    save_tokens(
        str(tmp_path),
        [
            {"token": "t1", "platform": "android", "user_id": "default", "thread_ids": [target, survivor]},
            {"token": "t2", "platform": "android", "user_id": "default"},
        ],
    )

    agent._pending_tool_reload[target] = {"new_tools": ["x"]}
    agent._turn_reload_count[target] = 1
    agent._user_graphs[("default", target)] = object()
    agent._user_graphs[("default", survivor)] = object()
    agent._async_user_graphs[("default", target)] = object()
    agent._token_tracker.record_turn(target, turn_input_tokens=100, turn_output_tokens=10, context_tokens=100)

    trigger_manager = agent.trigger_manager
    delattr(agent, "trigger_manager")

    result = cascade_delete_thread(agent, settings, "default", target)

    assert result.warnings == []
    assert result.deleted["todos_deleted"] == 1
    assert result.deleted["scheduled_todos_deleted"] == 1
    assert result.deleted["triggers_deleted"] == 1
    assert result.deleted["chat_bindings_deleted"] == 1
    assert result.deleted["bind_codes_deleted"] == 1
    assert result.deleted["thread_owners_deleted"] == 1
    assert result.deleted["checkpoint_rows_remaining"] == 0
    assert result.deleted["activity_entries_deleted"] == 1
    assert result.deleted["notifications_deleted"] == 1
    assert result.deleted["fcm_filters_updated"] == 1
    assert result.deleted["rag_chunks_deleted"] == 3
    assert result.deleted["in_memory_entries_deleted"] == 4

    for table in SQLITE_SAVER_TABLES:
        assert _count_rows(settings.db_path, table, target) == 0
        assert _count_rows(settings.db_path, table, survivor) == 1

    assert agent.thread_metadata_manager.get_thread("default", target) is None
    assert agent.thread_metadata_manager.get_thread("default", survivor) is not None
    assert agent.thread_config_manager.get_config(target) is None
    assert not (notes_dir / f"{target}.md").exists()

    remaining_todos = agent.todo_manager.get_todos("default")
    assert remaining_todos.get_item(doomed.id) is None
    assert remaining_todos.get_item(kept.id) is not None
    assert agent._schedule_db.get_entry(doomed.id) is None
    assert agent._schedule_db.get_entry(kept.id) is not None

    assert trigger_manager.get_trigger("default", trigger.id) is None
    assert trigger_manager.get_trigger("default", survivor_trigger.id) is not None
    assert trigger_manager.get_executions("default", trigger_id=trigger.id) == []

    assert result.deleted["hooks_deleted"] == 1
    assert hook_manager.get_hook("default", doomed_hook.id) is None
    # The virtual system turn-metadata hook always lists alongside user hooks.
    remaining_hooks = {h.name for h in hook_manager.get_hooks("default")}
    assert remaining_hooks == {"global", "kept", "Turn metadata"}

    assert agent.accounts_repo.get_thread_owner(target) is None
    assert agent.accounts_repo.get_thread_owner(survivor) == "default"
    assert agent.chat_bindings_repo.lookup_thread_binding_by_thread("telegram", target) is None
    assert agent.accounts_repo.resolve_platform("telegram", "5551234567") == "default"
    assert agent.chat_bindings_repo.get_user_telegram_bot(bot.id) is not None

    assert ActivityLog(tmp_path).get_entries("default", thread_id=target) == []
    assert len(ActivityLog(tmp_path).get_entries("default", thread_id=survivor)) == 1
    assert NotificationStore(tmp_path).get_all("default")[0].thread_id == survivor
    assert load_tokens(str(tmp_path))[0]["thread_ids"] == [survivor]

    assert target in agent.aborted
    assert target in agent.invalidated
    assert agent.synced_tools == 1
    assert agent.memory_index.calls == [("default", target)]
    assert ("default", target) not in agent._user_graphs
    assert ("default", survivor) in agent._user_graphs
    assert agent._token_tracker.get_usage(target).total_tokens == 0


def test_cascade_delete_thread_reports_missing_thread_owner_as_zero(tmp_path: Path, api_client_builder):
    target = "orphan-thread"
    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)

    result = cascade_delete_thread(agent, settings, "default", target)

    assert result.warnings == []
    assert result.deleted["thread_owners_deleted"] == 0
    assert agent.accounts_repo.get_thread_owner(target) is None


def test_cascade_delete_cancels_pending_index_writes(tmp_path, api_client_builder):
    import asyncio

    from nymeria.core.embedding_jobs import schedule_embedding_job, wait_for_pending_embedding_jobs
    from nymeria.core.memory_index import MemoryIndex

    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)
    index = MemoryIndex(tmp_path / "index.db", embedding_provider="none")
    agent.memory_index = index
    entered = threading.Event()
    release = threading.Event()

    def blocked():
        entered.set()
        assert release.wait(5)

    schedule_embedding_job(blocked, site="test.other", thread_key="other")
    try:
        assert entered.wait(5)
        schedule_embedding_job(index.add_chunk, "deleted content", {}, "conversation", "default", "gone",
                               site="test.gone", thread_key="gone")
        schedule_embedding_job(index.add_chunk, "kept content", {}, "conversation", "default", "kept",
                               site="test.kept", thread_key="kept")
        result = cascade_delete_thread(agent, settings, "default", "gone")
        assert result.warnings == []
    finally:
        release.set()
    try:
        asyncio.run(wait_for_pending_embedding_jobs())
        rows = index._get_connection().execute("SELECT thread_id, content FROM chunks").fetchall()
        assert [(row["thread_id"], row["content"]) for row in rows] == [("kept", "kept content")]
    finally:
        index.close()


@pytest.mark.parametrize("operation", ["clear", "delete"])
def test_stale_maintenance_cannot_modify_a_recreated_thread(operation, tmp_path, api_client_builder):
    import asyncio
    from types import SimpleNamespace

    from nymeria.core.thread_deletion import ThreadDeletionBusy, clear_thread_history
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion, get_thread_epoch

    target = "recreated-maintenance"
    old_epoch = get_thread_epoch(target)
    begin_thread_deletion(target)
    end_thread_deletion(target)
    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)
    agent.accounts_repo.create_user("default", "owner@example.test", "Owner")
    agent.accounts_repo.claim_thread(target, "default")
    agent.thread_metadata_manager.upsert_thread("default", target, title="Fresh thread")

    async def state(config):
        return SimpleNamespace(values={"messages": []})

    agent._default_async_graph = SimpleNamespace(aget_state=state)
    with pytest.raises(ThreadDeletionBusy, match="Retry in a new thread"):
        if operation == "clear":
            asyncio.run(clear_thread_history(agent, settings, "default", target, _thread_epoch=old_epoch))
        else:
            cascade_delete_thread(agent, settings, "default", target, _thread_epoch=old_epoch)
    assert agent.accounts_repo.get_thread_owner(target) == "default"
    assert agent.thread_metadata_manager.get_thread("default", target).title == "Fresh thread"
    assert agent.aborted == []
    assert not agent._thread_locks.get_lock(target).locked()


def test_busy_delete_says_it_aborted_the_turn_and_that_nothing_was_deleted(tmp_path: Path):
    """A refused delete is not a no-op: it aborts the running turn first.

    ``cascade_delete_thread`` calls ``abort_with_cascade`` BEFORE taking the
    lock, so when the lock cannot be acquired the caller is told the delete
    failed while their in-flight turn has already been killed. Measured live
    2026-08-26: /thread delete on a thread running a 45s bash tool returned
    "busy and could not be locked for deletion", and the turn went to
    state=aborted anyway. The abort itself is correct (it is how the delete
    ever wins a busy thread); the silence about it is the defect.
    """
    from nymeria.config import get_settings
    from nymeria.core.thread_deletion import ThreadDeletionBusy, cascade_delete_thread

    agent = FakeAgent(tmp_path)
    thread_id = "busy-thread"
    # Hold the lock the way a live turn does, so the acquire below fails.
    held = agent._thread_locks.get_lock(thread_id)
    assert held.acquire(blocking=False)
    try:
        with pytest.raises(ThreadDeletionBusy) as excinfo:
            cascade_delete_thread(
                agent,
                get_settings(),
                user_id="alice",
                thread_id=thread_id,
                lock_timeout_seconds=0.05,
            )
    finally:
        held.release()

    # The abort really did happen, which is what makes the silence misleading.
    assert agent.aborted == [thread_id]

    message = str(excinfo.value)
    assert thread_id in message
    # Says the turn was stopped...
    assert "stopp" in message.lower() or "abort" in message.lower()
    # ...that the thread survived...
    assert "not deleted" in message.lower()
    # ...and what to do about it.
    assert "again" in message.lower()


# -- /clear is a context reset, not a partial delete --------------------------
#
# A clear deletes the conversation (checkpoints) and nothing that makes the
# thread a thread: its metadata row stays (the listing and every by-name
# command resolve against it, #272), and the next turn is seeded with the same
# memory-read exchange a fresh thread gets.


def _clearable_agent(tmp_path: Path, target: str) -> FakeAgent:
    from types import SimpleNamespace

    agent = FakeAgent(tmp_path)
    agent.accounts_repo.create_user("default", "owner@example.test", "Owner")
    agent.accounts_repo.claim_thread(target, "default")

    async def state(config):
        return SimpleNamespace(values={"messages": []})

    agent._default_async_graph = SimpleNamespace(aget_state=state)
    agent._flush_memories_before_trim = lambda *args: None
    agent._memory_seeded_threads = set()
    agent._thread_skip_memory_seed = lambda thread_id: False
    return agent


def test_clear_keeps_the_threads_row_untouched_and_drops_only_its_history(
    tmp_path: Path, api_client_builder
):
    import asyncio

    from nymeria.core.command_executor_threads import resolve_thread_reference
    from nymeria.core.thread_deletion import clear_thread_history

    target, survivor = "cleared-thread", "other-thread"
    settings = api_client_builder.settings(tmp_path)
    _create_checkpoint_rows(settings.db_path, target, survivor)
    agent = _clearable_agent(tmp_path, target)
    metadata = agent.thread_metadata_manager
    metadata.upsert_thread("default", target, title="Browser demo", title_source="user", pinned=True)
    metadata.upsert_thread("default", survivor, title="Untouched")
    before = metadata.get_thread("default", target).model_dump()
    agent.thread_config_manager.save_config(ThreadConfig(thread_id=target, callable_name="kept_bot"))
    notes_dir = tmp_path / "thread_notes"
    notes_dir.mkdir()
    (notes_dir / f"{target}.md").write_text("kept notes", encoding="utf-8")

    asyncio.run(clear_thread_history(agent, settings, "default", target))

    # History gone, for this thread only.
    for table in SQLITE_SAVER_TABLES:
        assert _count_rows(settings.db_path, table, target) == 0
        assert _count_rows(settings.db_path, table, survivor) == 1
    # The row is byte-for-byte what it was: title, its source, pin, timestamps, cost.
    assert metadata.get_thread("default", target).model_dump() == before
    # Config, notepad and ownership survive.
    assert agent.thread_config_manager.get_config(target).callable_name == "kept_bot"
    assert (notes_dir / f"{target}.md").read_text(encoding="utf-8") == "kept notes"
    assert agent.accounts_repo.get_thread_owner(target) == "default"
    # And it is still addressable by id, the way /thread switch and --resume look it up.
    rows = [{"thread_id": m.thread_id, "title": m.title} for m in metadata.list_threads("default")]
    assert resolve_thread_reference(rows, target).thread == {"thread_id": target, "title": "Browser demo"}


def test_clear_gives_a_thread_without_a_row_a_default_one(tmp_path: Path, api_client_builder):
    import asyncio

    from nymeria.core.thread_deletion import clear_thread_history

    target = "never-titled"
    settings = api_client_builder.settings(tmp_path)
    agent = _clearable_agent(tmp_path, target)
    assert agent.thread_metadata_manager.get_thread("default", target) is None

    asyncio.run(clear_thread_history(agent, settings, "default", target))

    row = agent.thread_metadata_manager.get_thread("default", target)
    assert row is not None
    assert (row.title, row.title_source) == ("New Chat", "default")


def test_the_turn_after_a_clear_is_seeded_with_the_memory_reads_again(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """The seed guard is in-memory and once-per-thread; a clear must re-arm it
    or the next turn in the same process starts with no memory reads."""
    import asyncio
    from types import SimpleNamespace

    from langchain_core.messages import HumanMessage

    from nymeria.core import agent_memory_seed
    from nymeria.core.agent import NymeriaAgent
    from nymeria.core.thread_deletion import clear_thread_history

    target = "reseeded-thread"
    settings = api_client_builder.settings(tmp_path)
    agent = _clearable_agent(tmp_path, target)
    seed = [HumanMessage(content="seed", additional_kwargs={"internal": True, "internal_type": "memory_init"})]
    monkeypatch.setattr(agent_memory_seed, "build_init_seed_exchange", lambda user_id, thread_id: list(seed))

    class Graph:
        def __init__(self):
            self.messages: list = []

        async def aget_state(self, config):
            return SimpleNamespace(values={"messages": list(self.messages)})

        async def aupdate_state(self, config, payload):
            self.messages.extend(payload["messages"])

    graph = Graph()
    agent._default_async_graph = graph
    # The thread's first turn seeds it.
    assert asyncio.run(NymeriaAgent._seed_memory_init_if_empty(agent, graph, {}, target, "default")) is True

    graph.messages = []  # what the checkpoint delete leaves behind
    asyncio.run(clear_thread_history(agent, settings, "default", target))

    assert asyncio.run(NymeriaAgent._seed_memory_init_if_empty(agent, graph, {}, target, "default")) is True
    assert graph.messages == seed


def test_a_cleared_thread_stays_in_the_thread_list_over_rest(tmp_path: Path, api_client_builder):
    from types import SimpleNamespace

    target = "rest-cleared"
    settings = api_client_builder.settings(tmp_path)
    _create_checkpoint_rows(settings.db_path, target, "rest-other")
    agent = FakeAgent(tmp_path)

    async def state(config):
        return SimpleNamespace(values={"messages": []})

    agent._default_async_graph = SimpleNamespace(aget_state=state)
    agent._flush_memories_before_trim = lambda *args: None
    agent._memory_seeded_threads = set()
    client, token = api_client_builder.authenticated_client(agent, settings, user_id="default")
    agent.accounts_repo.claim_thread(target, "default")
    agent.thread_metadata_manager.upsert_thread("default", target, title="Keep listing me")
    headers = api_client_builder.auth(token)

    response = client.post(f"/threads/{target}/clear", headers=headers)
    assert response.status_code == 200, response.text

    listed = {row["thread_id"]: row for row in client.get("/threads", headers=headers).json()["threads"]}
    assert listed[target]["title"] == "Keep listing me"


def test_clear_resets_the_measured_context_so_a_stale_figure_cannot_drive_the_next_turn(
    tmp_path: Path, api_client_builder
):
    import asyncio

    from nymeria.core.thread_deletion import clear_thread_history

    target, other = "measured-thread", "other-measured"
    settings = api_client_builder.settings(tmp_path)
    agent = _clearable_agent(tmp_path, target)
    for thread_id in (target, other):
        agent._token_tracker.seed_rehydrated(
            thread_id, total_input_tokens=900_000, total_output_tokens=4_000,
            context_tokens=190_000, message_index=60,
        )
    assert agent._token_tracker.should_compact(target, 200_000, 0.9)

    asyncio.run(clear_thread_history(agent, settings, "default", target))

    usage = agent._token_tracker.get_usage(target)
    assert usage.context_tokens == 0
    assert usage.last_recorded_message_index == 0  # post-clear turns are billed from message 0
    assert not agent._token_tracker.should_compact(target, 200_000, 0.9)
    assert agent._token_tracker.get_usage(other).context_tokens == 190_000

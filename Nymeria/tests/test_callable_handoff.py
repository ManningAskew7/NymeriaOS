"""The callable tool's schema and the request path's scheduled and busy shapes.

Every callable-thread call is a request (backlog #357): the tool exposes
``task`` / ``wait_seconds`` / ``scheduled_for`` / ``if_busy`` and no ``mode``;
a scheduled request lands as a TODO on the target carrying the request block;
``if_busy="error"`` on a busy target neither schedules nor starts work.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from nymeria.agents.tool_factory import create_callable_thread_tool
from nymeria.core import thread_agent_executor as ex
from nymeria.core import thread_requests as tr
from nymeria.core.agent import set_current_agent
from nymeria.core.thread_agent_executor import handoff, request
from nymeria.core.thread_config import ThreadConfig
from nymeria.core.todo_manager import TodoManager
from nymeria.core.todo_schedule_db import TodoScheduleDB


class FakeThreadConfigManager:
    def __init__(self, target_thread_id: str):
        self.target_thread_id = target_thread_id

    def get_config(self, thread_id: str):
        if thread_id != self.target_thread_id:
            return None
        return ThreadConfig(
            thread_id=thread_id,
            callable=True,
            callable_name="UserAgent",
        )


class FakeThreadLocks:
    def __init__(self, busy: bool = False):
        self.busy = busy

    def is_thread_busy(self, thread_id: str) -> bool:
        return self.busy


class FakeAgent:
    def __init__(self, data_dir: Path, target_thread_id: str, busy: bool = False):
        self.thread_config_manager = FakeThreadConfigManager(target_thread_id)
        self.todo_manager = TodoManager(data_dir)
        self._schedule_db = TodoScheduleDB(data_dir / "todo_schedule.db")
        self._thread_locks = FakeThreadLocks(busy=busy)


@pytest.fixture(autouse=True)
def _fresh_ledger():
    tr.reset_for_tests()
    yield
    tr.reset_for_tests()
    set_current_agent(None)


def test_callable_tool_schema_is_request_shaped():
    tool = create_callable_thread_tool(
        ThreadConfig(
            thread_id="user-agent-thread",
            callable=True,
            callable_name="UserAgent",
        )
    )

    assert tool.name == "UserAgent"
    assert sorted(tool.args.keys()) == ["if_busy", "scheduled_for", "task", "wait_seconds"]
    assert "mode" not in tool.args


def test_scheduled_request_creates_a_todo_on_the_target_carrying_the_request_block(tmp_path: Path):
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    receipt, req = request(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        "UserAgent",
        caller_thread_id="outlook-agent-thread",
        caller_name="OutlookAgent",
        scheduled_for="30s",
    )

    assert receipt.startswith("[Requested]:")
    assert "todo_id=" in receipt and "request_id=req-" in receipt
    assert "NOTE:" not in receipt  # the task fits: nothing to warn about
    assert req is None  # nothing dispatched now; the TODO fires it

    todos = agent.todo_manager.get_todos("owner").items
    assert len(todos) == 1
    assert todos[0].thread_id == "user-agent-thread"
    assert "Tell the user an important email arrived." in todos[0].task
    # The note carries the metadata block ALONE (the ticker prompts with the
    # TODO's task text plus the note), intact within the note's 1000-char cap.
    assert todos[0].notes is not None
    assert todos[0].notes.startswith("[Request Metadata]\n")
    assert todos[0].notes.rstrip().endswith("[/Request Metadata]")
    assert "Tell the user an important email arrived." not in todos[0].notes
    assert "source_thread_id: outlook-agent-thread" in todos[0].notes
    assert "source_thread_name: OutlookAgent" in todos[0].notes
    assert "reply_to_thread" in todos[0].notes

    scheduled = agent._schedule_db.get_for_user("owner")
    assert len(scheduled) == 1
    assert scheduled[0].todo_id == todos[0].id
    assert scheduled[0].thread_id == "user-agent-thread"

    # The ledger holds the request, clocked from the scheduled time: nothing
    # is owed by the target before the TODO is due.
    awaited = tr.requests_awaited_by("outlook-agent-thread")
    assert len(awaited) == 1 and awaited[0].id in receipt
    assert awaited[0].scheduled is True
    assert awaited[0].opened_at > time.time() + 20
    assert tr.requests_owed_by("user-agent-thread") == []
    assert tr.unreplied_request_reminder("user-agent-thread") is None
    assert tr.requests_owed_by("user-agent-thread", now=awaited[0].opened_at + 1) == [awaited[0]]


def test_a_scheduled_request_with_a_long_task_marks_the_cut_in_the_todo(tmp_path: Path):
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    receipt, _ = request(
        "user-agent-thread",
        "Summarise this: " + "word " * 200,
        "owner",
        "UserAgent",
        caller_thread_id="outlook-agent-thread",
        caller_name="OutlookAgent",
        scheduled_for="30s",
    )

    (todo,) = agent.todo_manager.get_todos("owner").items
    assert len(todo.task) <= 500
    assert todo.task.startswith("Request req-")
    assert "more chars did not fit the 500-char limit]" in todo.task
    # The caller is told, so it can send the rest another way: the callee
    # cannot ask for text it never saw.
    assert receipt.startswith("[Requested]:")
    assert "NOTE: the task did not fit a scheduled TODO's 500-char limit" in receipt
    assert "UserAgent will see it cut, with a marker" in receipt
    # It must not invite a duplicate: this request still runs.
    assert "a second, shorter one would run as well, not instead" in receipt


def test_a_scheduled_workflow_handoff_with_a_long_task_marks_the_cut_too(tmp_path: Path):
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)

    receipt = handoff(
        "user-agent-thread",
        "Digest these rows: " + "row " * 200,
        "owner",
        "UserAgent",
        caller_thread_id=None,
        scheduled_for="30s",
    )

    (todo,) = agent.todo_manager.get_todos("owner").items
    assert len(todo.task) <= 500
    assert todo.task.startswith("Handoff from a workflow: Digest these rows: row row")
    assert todo.task.endswith("more chars did not fit the 500-char limit]")
    assert receipt.startswith("[Dispatched]:")
    assert "NOTE: the task did not fit a scheduled TODO's 500-char limit" in receipt


def test_a_long_caller_name_is_shortened_so_the_request_block_stays_whole(tmp_path: Path, monkeypatch):
    # With the cannot-reply note the block is near the note's 1000-char cap;
    # a long display name used to push the closing tag (and, before that, the
    # tail of the reply instruction) off the end.
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    monkeypatch.setattr(ex, "target_can_reply", lambda *args, **kwargs: False)
    long_name = "Quarterly Reporting Coordinator for the Western Region Office"

    request(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        "UserAgent",
        caller_thread_id="outlook-agent-thread",
        caller_name=long_name,
        scheduled_for="30s",
    )

    (todo,) = agent.todo_manager.get_todos("owner").items
    notes = todo.notes or ""
    assert len(notes) <= 1000
    assert notes.startswith("[Request Metadata]\n")
    assert notes.endswith("[/Request Metadata]")
    assert "reply_to_thread is NOT enabled on this thread" in notes
    assert "Do not call the source back with the same content." in notes
    # The id routes the reply and is kept whole; only the display name gives.
    assert "source_thread_id: outlook-agent-thread\n" in notes
    name_line = next(line for line in notes.splitlines() if line.startswith("source_thread_name: "))
    shown = name_line.removeprefix("source_thread_name: ")
    assert shown.endswith("...") and long_name.startswith(shown[:-3]) and len(shown) > 10
    assert "did not fit" not in notes


def test_a_long_callable_name_gives_way_before_the_callers_name(tmp_path: Path, monkeypatch):
    # The callee knows its own name; the caller's is what tells it who asked.
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    monkeypatch.setattr(ex, "target_can_reply", lambda *args, **kwargs: False)
    long_callable = "Western_Region_Quarterly_Reporting_Coordinator_Agent_for_Finance"
    caller = "Mail triage for the sales team inbox"  # long enough to be shortened itself
    assert len(long_callable) == 64  # the longest a callable name may be

    request(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        long_callable,
        caller_thread_id="outlook-agent-thread",
        caller_name=caller,
        scheduled_for="30s",
    )

    (todo,) = agent.todo_manager.get_todos("owner").items
    notes = todo.notes or ""
    (awaited,) = tr.requests_awaited_by("outlook-agent-thread")
    assert len(tr.format_request_block(awaited)) > 1000  # unshortened, it would not fit
    assert len(notes) <= 1000
    assert notes.endswith("[/Request Metadata]") and "did not fit" not in notes
    assert f"source_thread_name: {caller}\n" in notes  # untouched: the callee's name absorbed it
    target_line = next(line for line in notes.splitlines() if line.startswith("target_callable_name: "))
    shown = target_line.removeprefix("target_callable_name: ")
    assert shown.endswith("...") and long_callable.startswith(shown[:-3]) and len(shown) >= 15


def test_a_block_no_name_can_rescue_is_cut_with_a_marker_not_silently(tmp_path: Path, monkeypatch):
    # The ids are never shortened (they route the reply), so a block they
    # alone push past the cap falls to the marker cut: visible, never a bare
    # slice that reads as a whole block.
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    monkeypatch.setattr(ex, "target_can_reply", lambda *args, **kwargs: False)

    request(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        "UserAgent",
        caller_thread_id="outlook-agent-thread-" + "x" * 300,
        caller_name="Mail triage",
        scheduled_for="30s",
    )

    (todo,) = agent.todo_manager.get_todos("owner").items
    notes = todo.notes or ""
    assert len(notes) <= 1000
    assert notes.startswith("[Request Metadata]\n")
    assert notes.endswith("more chars did not fit the 1000-char limit]")


def test_a_handoff_with_no_calling_thread_dispatches_the_bare_task_without_a_record(tmp_path: Path, monkeypatch):
    """A headless workflow's ``nym.thread`` handoff has no thread a reply could
    reach: the callee gets the plain task, the caller a [Dispatched] receipt,
    and the ledger records nothing (nothing to remind, nudge, or expire)."""
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread")
    set_current_agent(agent)
    calls: list[dict] = []
    monkeypatch.setattr(ex, "_run_callable_stream", lambda **kwargs: calls.append(kwargs) or "")

    result = handoff(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        "UserAgent",
        caller_thread_id=None,
    )

    assert result.startswith("[Dispatched]:") and "no calling thread" in result
    deadline = time.time() + 5
    while time.time() < deadline and not calls:
        time.sleep(0.02)
    assert len(calls) == 1
    assert calls[0]["task"] == "Tell the user an important email arrived."
    assert "[Request Metadata]" not in calls[0]["task"]
    assert calls[0]["event_metadata"] == {"source": "handoff"}
    assert tr.open_requests() == []


def test_busy_target_with_if_busy_error_neither_schedules_nor_starts_work(tmp_path: Path):
    agent = FakeAgent(tmp_path, target_thread_id="user-agent-thread", busy=True)
    set_current_agent(agent)
    result = handoff(
        "user-agent-thread",
        "Tell the user an important email arrived.",
        "owner",
        "UserAgent",
        caller_thread_id="outlook-agent-thread",
        caller_name="OutlookAgent",
        if_busy="error",
    )

    assert result.startswith("[Busy]:")
    assert agent.todo_manager.get_todos("owner").items == []
    assert agent._schedule_db.get_for_user("owner") == []
    assert tr.open_requests() == []

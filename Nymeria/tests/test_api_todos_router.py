from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


from nymeria.core.todo_constants import advance_recurring_done, resolve_done_recurrence_anchor
from nymeria.core.accounts import AccountsRepo
from nymeria.core.todo_manager import TodoList, TodoManager, TodoStatus


class FakeAgent:
    def __init__(self, data_dir: Path):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.synced_tools = 0

    def sync_agent_tools(self):
        self.synced_tools += 1


def _client(tmp_path: Path, api_client_builder):
    settings = api_client_builder.settings(tmp_path)
    agent = FakeAgent(tmp_path)
    return api_client_builder.client(agent, settings), agent


def _create_user(agent: FakeAgent, user_id: str, *, role: str = "user") -> str:
    agent.accounts_repo.create_user(
        user_id,
        f"{user_id}@example.com",
        user_id.title(),
        role=role,
    )
    return agent.accounts_repo.issue_token(user_id)


def _scheduled_row_count(data_dir: Path, todo_id: str) -> int:
    with sqlite3.connect(data_dir / "todo_schedule.db") as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM scheduled_todos WHERE todo_id = ?",
            (todo_id,),
        ).fetchone()
    return row[0]


def _scheduled_row_time(data_dir: Path, todo_id: str) -> datetime:
    """The armed slot as the ticker's ``get_due`` sees it, not as the JSON says."""
    with sqlite3.connect(data_dir / "todo_schedule.db") as conn:
        row = conn.execute(
            "SELECT scheduled_for FROM scheduled_todos WHERE todo_id = ?",
            (todo_id,),
        ).fetchone()
    assert row is not None, "TODO fell out of the schedule index"
    return datetime.fromtimestamp(row[0], timezone.utc)


def test_advance_recurring_done_adopts_and_pins_month_origin(
    tmp_path: Path,
    api_client_builder,
    monkeypatch,
):
    """The REST complete / PATCH-to-done reschedule path (shared with the
    slash-command completion) must derive month-end slots from a stable origin,
    not the previous clamped slot. Regression guard for the drift bug on the
    primary user-facing "mark done" flow."""
    _client(tmp_path, api_client_builder)  # initialises settings/data_dir
    tm = TodoManager(tmp_path)
    jan31 = datetime(2026, 1, 31, 11, 0, tzinfo=timezone.utc)
    # Freeze the clock mid-September: the next origin-pinned slot (Sep 30) is
    # CLAMPED (origin day 31), so the origin-vs-creep arithmetic below stays
    # discriminating on every date this suite runs, not only in clamped
    # months. Unfrozen, the expected slots drift with the wall clock and in
    # six months of the year the creep implementation gives the same answer.
    frozen_now = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "nymeria.core.todo_constants.utc_now", lambda: frozen_now
    )
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Month-end report",
            scheduled_for=jan31,
            thread_id="thread-1",
            recurrence="1mo",
        )
    assert created is not None
    todo_id = created.id

    with tm.atomic_update("owner") as todo_list:
        item = todo_list.get_item(todo_id)
        advance_recurring_done(
            todo_list, item, anchor=resolve_done_recurrence_anchor(item)
        )
        first_slot = item.scheduled_for
        # Deterministic under the frozen clock: the first future slot in the
        # jan31 monthly series is Sep 30 (origin day 31 clamped to 30).
        assert first_slot == datetime(2026, 9, 30, 11, 0, tzinfo=timezone.utc)
        # The set time was stored at creation (#295) and the done keeps it.
        assert item.recurrence_anchor == jan31

    # Completing again at the same clock recomputes the SAME slot: the slot
    # is a function of the stored origin and now, so a second "done" for one
    # occurrence never consumes a second slot. Before the 2026-08-26 anchor
    # fix this advanced again, which is the same arithmetic that ate a day
    # whenever the ticker's re-arm got there first.
    with tm.atomic_update("owner") as todo_list:
        item = todo_list.get_item(todo_id)
        advance_recurring_done(
            todo_list, item, anchor=resolve_done_recurrence_anchor(item)
        )
        assert item.recurrence_anchor == jan31
        assert item.scheduled_for == first_slot

    # A real second occurrence (the ticker fired first_slot, stamped it as
    # last_execution, and the clock has moved past it) does advance, by
    # exactly one calendar month, and must NOT re-adopt the origin to the
    # clamped slot: the series stays pinned to the Jan-31 origin so
    # month-end slots cannot creep downward.
    monkeypatch.setattr(
        "nymeria.core.todo_constants.utc_now",
        lambda: datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc),
    )
    with tm.atomic_update("owner") as todo_list:
        item = todo_list.get_item(todo_id)
        item.last_execution = first_slot
        advance_recurring_done(
            todo_list, item, anchor=resolve_done_recurrence_anchor(item)
        )
        assert item.recurrence_anchor == jan31
        # Origin-pinned: the slot after Sep 30 is Oct 31 (origin day 31).
        # The clamp-creep this test guards (origin re-adopted from the
        # clamped slot, or anchor plus one month) lands Oct 30 instead.
        assert item.scheduled_for == datetime(
            2026, 10, 31, 11, 0, tzinfo=timezone.utc
        )


def test_paused_todo_state_is_wire_visible_and_done_does_not_resume(
    tmp_path: Path,
    api_client_builder,
):
    """#154: the failure-policy fields ride the response (api.md documents
    them), and completing a paused recurring TODO must NOT silently resume
    it (the done re-arm writes scheduled_for, which would trip the
    resume-clear and erase the pause marker plus the streak)."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)
    tm = TodoManager(tmp_path)
    now = datetime.now(timezone.utc)
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Morning briefing",
            thread_id="thread-1",
            recurrence="1d",
            notes="Include weather",
        )
        assert created is not None
        item = todo_list.get_item(created.id)
        item.consecutive_failures = 5
        item.last_failure = "provider exploded"
        item.last_failure_at = now
        item.schedule_paused_at = now
    todo_id = created.id

    listed = client.get("/todos", headers=headers)
    assert listed.status_code == 200
    row = next(i for i in listed.json()["items"] if i["id"] == todo_id)
    assert row["consecutive_failures"] == 5
    assert row["last_failure"] == "provider exploded"
    assert row["last_failure_at"] is not None
    assert row["schedule_paused_at"] is not None

    done = client.post(f"/todos/{todo_id}/complete", headers=headers)
    assert done.status_code == 200
    body = done.json()
    assert body["status"] == "done"
    assert body["schedule_paused_at"] is not None
    assert body["consecutive_failures"] == 5
    assert body["scheduled_for"] is None
    assert _scheduled_row_count(tmp_path, todo_id) == 0


def test_a_todo_starts_the_thread_it_is_set_on(tmp_path: Path, api_client_builder):
    """A thread that begins with a TODO is the user's, not an ownerless one the
    thread list can only show as "Recovered thread"."""
    client, agent = _client(tmp_path, api_client_builder)
    owner = api_client_builder.auth(_create_user(agent, "owner"))
    admin = api_client_builder.auth(_create_user(agent, "root", role="admin"))
    owner_of = agent.accounts_repo.get_thread_owner

    def create(headers, **fields):
        body = {"task": "Report", "scheduled_for": "30m", **fields}
        return client.post("/todos", headers=headers, json=body)

    assert create(owner, thread_id="new-1", recurrence="weekdays").status_code == 400
    assert owner_of("new-1") is None, "a refused TODO starts nothing"

    created = create(owner, thread_id="new-1")
    assert created.status_code == 200
    assert owner_of("new-1") == "owner"

    moved = client.patch(
        f"/todos/{created.json()['id']}", headers=owner, json={"thread_id": "new-2"}
    )
    assert moved.status_code == 200
    assert owner_of("new-2") == "owner"

    # A bot acts for its user: the thread is that user's.
    assert create({**admin, "X-Nymeria-Act-As": "owner"}, thread_id="new-3").status_code == 200
    assert owner_of("new-3") == "owner"


def test_todo_crud_routes_filter_reschedule_and_sync_schedule_db(
    tmp_path: Path,
    api_client_builder,
):
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    created = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Check inbox",
            "notes": "Use dashboard route",
            "scheduled_for": "30m",
            "recurrence": "daily",
            "thread_id": "thread-1",
        },
    )
    assert created.status_code == 200
    body = created.json()
    todo_id = body["id"]
    assert body["task"] == "Check inbox"
    assert body["status"] == "pending"
    assert body["created_by"] == "user"
    assert body["thread_id"] == "thread-1"
    assert body["scheduled_for"] is not None
    assert _scheduled_row_count(tmp_path, todo_id) == 1

    counts = client.get("/todos/thread-counts", headers=headers)
    filtered = client.get(
        "/todos",
        headers=headers,
        params={"thread_id": "thread-1"},
    )
    invalid_filter = client.get(
        "/todos",
        headers=headers,
        params={"filter_status": "bogus"},
    )

    assert counts.status_code == 200
    assert counts.json() == {"thread-1": 1}
    assert filtered.status_code == 200
    assert filtered.json()["user_id"] == "owner"
    assert [item["id"] for item in filtered.json()["items"]] == [todo_id]
    assert invalid_filter.status_code == 400
    assert invalid_filter.json()["detail"] == "Invalid status filter 'bogus'"

    # Legacy "daily" alias is stored in canonical form ("1d").
    assert body["recurrence"] == "1d"

    completed = client.post(f"/todos/{todo_id}/complete", headers=headers)
    assert completed.status_code == 200
    completed_body = completed.json()
    assert completed_body["id"] == todo_id
    assert completed_body["status"] == "pending"
    assert completed_body["recurrence"] == "1d"
    # #396: the first slot (30m out) had not fired, so the early done keeps
    # it; the set time rides the wire (#295) and no fire-start stamp does.
    assert completed_body["scheduled_for"] == body["scheduled_for"]
    assert completed_body["recurrence_anchor"] == body["scheduled_for"]
    assert completed_body["last_execution"] is None
    assert _scheduled_row_count(tmp_path, todo_id) == 1

    deleted = client.delete(f"/todos/{todo_id}", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "ok", "deleted_id": todo_id}
    assert _scheduled_row_count(tmp_path, todo_id) == 0


def test_todo_routes_accept_arbitrary_recurrence_interval(
    tmp_path: Path,
    api_client_builder,
):
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    created = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Custom cadence",
            "scheduled_for": "30m",
            "recurrence": "2h",
            "thread_id": "thread-1",
        },
    )
    assert created.status_code == 200
    assert created.json()["recurrence"] == "2h"

    too_short = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Too fast",
            "scheduled_for": "30m",
            "recurrence": "30s",
        },
    )
    assert too_short.status_code == 400
    assert "60" in too_short.json()["detail"]


def test_todo_routes_are_effective_user_scoped_and_users_endpoint_remains(
    tmp_path: Path,
    api_client_builder,
):
    client, agent = _client(tmp_path, api_client_builder)
    owner_token = _create_user(agent, "owner")
    other_token = _create_user(agent, "other")
    admin_token = _create_user(agent, "admin", role="admin")
    owner_headers = api_client_builder.auth(owner_token)
    other_headers = api_client_builder.auth(other_token)
    admin_headers = api_client_builder.auth(admin_token)

    owner_todo = client.post(
        "/todos",
        headers=owner_headers,
        json={"task": "Owner task", "thread_id": "owner-thread"},
    )
    other_todo = client.post(
        "/todos",
        headers=other_headers,
        json={"task": "Other task", "thread_id": "other-thread"},
    )
    assert owner_todo.status_code == 200
    assert other_todo.status_code == 200
    manager = TodoManager(tmp_path)
    manager.save_todos(TodoList(user_id="empty-legacy"))

    owner_list_with_ignored_query = client.get(
        "/todos",
        headers=owner_headers,
        params={"user_id": "other", "filter_status": "all"},
    )
    users_denied = client.get("/todos/users", headers=owner_headers)
    users_with_todos = client.get("/todos/users", headers=admin_headers)

    assert owner_list_with_ignored_query.status_code == 200
    listed = owner_list_with_ignored_query.json()
    assert listed["user_id"] == "owner"
    assert [item["task"] for item in listed["items"]] == ["Owner task"]
    assert users_denied.status_code == 403
    assert users_with_todos.status_code == 200
    assert set(users_with_todos.json()) == {"owner", "other"}

    assert manager.get_todos("other").get_item(other_todo.json()["id"]) is not None


def test_patch_to_done_reschedules_recurring_todo(
    tmp_path: Path,
    api_client_builder,
):
    # The PATCH status=done path shares the recurrence-rollover helper with the
    # /complete path; assert it rolls the recurring TODO forward instead of
    # leaving it done (the call site that had no prior coverage).
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    created = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Recurring via patch",
            "scheduled_for": "30m",
            "recurrence": "daily",
            "thread_id": "thread-1",
        },
    )
    assert created.status_code == 200
    todo_id = created.json()["id"]
    assert _scheduled_row_count(tmp_path, todo_id) == 1

    patched = client.patch(
        f"/todos/{todo_id}",
        headers=headers,
        json={"status": "done"},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["status"] == "pending"
    assert body["recurrence"] == "1d"
    # #396: the series had never fired and its first slot (30m out) is still
    # ahead, so the early done keeps that slot rather than consuming it; the
    # wire carries the set time (#295) and no fire-start stamp.
    assert body["scheduled_for"] == created.json()["scheduled_for"]
    assert body["recurrence_anchor"] == created.json()["scheduled_for"]
    assert body["last_execution"] is None
    # Still scheduled after the rollover.
    assert _scheduled_row_count(tmp_path, todo_id) == 1


def test_patch_partial_update_preserves_omitted_schedule_and_recurrence(
    tmp_path: Path,
    api_client_builder,
):
    """REST twin of the nym_todo PATCH-semantics pin (intake 20260828-044238Z):
    a status-only, notes-only, task-only, or recurrence-only PATCH keeps
    ``scheduled_for`` on the record and in the schedule index; only
    ``clear_schedule`` / ``clear_recurrence`` remove a field."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    created = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Ping about dose #3",
            "scheduled_for": "2h",
            "recurrence": "1d",
            "thread_id": "thread-1",
        },
    )
    assert created.status_code == 200
    todo_id = created.json()["id"]
    slot = created.json()["scheduled_for"]
    assert slot is not None
    slot_row = _scheduled_row_time(tmp_path, todo_id)

    for patch in (
        {"status": "in_progress"},
        {"status": "pending"},
        {"notes": "took #2 at 13:45"},
        {"task": "Ping about dose #4"},
        {"recurrence": "2d"},
    ):
        patched = client.patch(f"/todos/{todo_id}", headers=headers, json=patch)
        assert patched.status_code == 200, patch
        assert patched.json()["scheduled_for"] == slot, patch
        assert _scheduled_row_time(tmp_path, todo_id) == slot_row, patch
    body = patched.json()
    assert body["recurrence"] == "2d"
    assert body["notes"] == "took #2 at 13:45"
    assert body["task"] == "Ping about dose #4"

    moved = client.patch(
        f"/todos/{todo_id}", headers=headers, json={"scheduled_for": "3h"}
    ).json()
    assert moved["scheduled_for"] != slot
    assert moved["recurrence"] == "2d"
    assert _scheduled_row_time(tmp_path, todo_id) != slot_row

    cleared_rec = client.patch(
        f"/todos/{todo_id}", headers=headers, json={"clear_recurrence": True}
    ).json()
    assert cleared_rec["recurrence"] is None
    assert cleared_rec["scheduled_for"] == moved["scheduled_for"]
    assert _scheduled_row_count(tmp_path, todo_id) == 1

    cleared = client.patch(
        f"/todos/{todo_id}",
        headers=headers,
        json={"scheduled_for": "4h", "clear_schedule": True},
    ).json()
    assert cleared["scheduled_for"] is None
    assert _scheduled_row_count(tmp_path, todo_id) == 0


def test_patch_to_done_after_ticker_rearm_does_not_consume_the_armed_slot(
    tmp_path: Path,
    api_client_builder,
):
    """The REST done-path shares the late-completion defect with the tool path.

    Once the ticker has re-armed a recurring TODO (``scheduled_for`` already at
    day N+1, ``last_execution`` at the day N occurrence just run), a PATCH to
    ``done`` anchored on ``scheduled_for`` advanced to day N+2 and silently ate
    day N+1. The anchor is the occurrence being completed, so the armed slot
    must survive untouched. Covers ``POST /todos/{id}/complete`` too: both call
    ``advance_recurring_done``.
    """
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)
    tm = TodoManager(tmp_path)

    day_n = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
    day_n_plus_1 = day_n + timedelta(days=1)
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Hound Alex about his meds",
            scheduled_for=day_n_plus_1,
            thread_id="thread-1",
            recurrence="1d",
        )
        assert created is not None
        created.last_execution = day_n
    todo_id = created.id

    patched = client.patch(
        f"/todos/{todo_id}",
        headers=headers,
        json={"status": "done"},
    )

    assert patched.status_code == 200
    body = patched.json()
    assert body["status"] == "pending"
    stored = tm.get_todos("owner").get_item(todo_id)
    assert stored is not None
    assert stored.scheduled_for == day_n_plus_1
    assert stored.last_execution == day_n
    assert _scheduled_row_count(tmp_path, todo_id) == 1
    assert _scheduled_row_time(tmp_path, todo_id) == day_n_plus_1


def test_patch_to_done_with_scheduled_for_advances_from_the_pre_request_slot(
    tmp_path: Path,
    api_client_builder,
):
    """A PATCH carrying ``status=done`` AND ``scheduled_for`` lands where a
    plain done does. The series has never run and its slot is due, so the
    next set-time slot is one day on from the slot it held before the
    request. The anchor used to be resolved after ``update_item`` applied
    the request's own "1d" (now + 1 day), then advanced a further day: one
    occurrence skipped, the series moved to a now-derived time, and
    ``last_execution`` stamped in the future. Since #295 the request's
    ``scheduled_for`` is ignored on a series. Reachable from the MCP
    todo-update tool."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)
    tm = TodoManager(tmp_path)

    slot = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=3)
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Check the gold bar rate",
            scheduled_for=slot,
            thread_id="thread-1",
            recurrence="1d",
        )
        assert created is not None
    todo_id = created.id

    patched = client.patch(
        f"/todos/{todo_id}",
        headers=headers,
        json={"status": "done", "scheduled_for": "1d"},
    )

    assert patched.status_code == 200
    stored = tm.get_todos("owner").get_item(todo_id)
    assert stored is not None
    assert stored.status == TodoStatus.PENDING
    assert stored.scheduled_for == slot + timedelta(days=1)
    assert stored.recurrence_anchor == slot
    assert stored.last_execution is None
    assert _scheduled_row_time(tmp_path, todo_id) == slot + timedelta(days=1)


def test_patch_done_with_scheduled_for_never_resumes_a_paused_series(
    tmp_path: Path,
    api_client_builder,
):
    """#154 x #295: a done on an auto-paused series takes no scheduled_for,
    so it cannot be a disguised resume. The TODO completes, stays paused,
    and the wake the request carried is not written. Resume remains a
    scheduled_for ALONE, which clears the pause and keeps the set time."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)
    tm = TodoManager(tmp_path)
    set_time = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=3)
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Flaky series", scheduled_for=set_time, thread_id="thread-1", recurrence="1d"
        )
        assert created is not None
        created.schedule_paused_at = datetime.now(timezone.utc)
        created.consecutive_failures = 3
        created.scheduled_for = None
    todo_id = created.id

    done = client.patch(
        f"/todos/{todo_id}", headers=headers, json={"status": "done", "scheduled_for": "1d"}
    )
    assert done.status_code == 200
    body = done.json()
    assert body["status"] == "done"
    assert body["scheduled_for"] is None
    assert body["schedule_paused_at"] is not None
    assert body["recurrence_anchor"] is not None

    resumed = client.patch(f"/todos/{todo_id}", headers=headers, json={"scheduled_for": "2h"})
    assert resumed.status_code == 200
    assert resumed.json()["schedule_paused_at"] is None
    assert resumed.json()["scheduled_for"] is not None
    stored = tm.get_todos("owner").get_item(todo_id)
    assert stored is not None and stored.recurrence_anchor == set_time


def test_patch_done_with_clear_recurrence_keeps_its_scheduled_for(
    tmp_path: Path,
    api_client_builder,
):
    """With clear_recurrence in the same request the item stops being a
    series, so the request's scheduled_for is written like a one-shot's."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)
    tm = TodoManager(tmp_path)
    slot = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=3)
    with tm.atomic_update("owner") as todo_list:
        created = todo_list.add_item(
            "Last one", scheduled_for=slot, thread_id="thread-1", recurrence="1d"
        )
        assert created is not None
    todo_id = created.id

    patched = client.patch(
        f"/todos/{todo_id}",
        headers=headers,
        json={"status": "done", "scheduled_for": "1d", "clear_recurrence": True},
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["status"] == "done"
    assert body["recurrence"] is None
    assert body["recurrence_anchor"] is None
    stored = tm.get_todos("owner").get_item(todo_id)
    assert stored is not None
    assert stored.scheduled_for is not None
    assert stored.scheduled_for > slot + timedelta(hours=23)


def test_patch_scheduled_for_alone_snoozes_and_with_recurrence_moves_the_series(
    tmp_path: Path,
    api_client_builder,
):
    """#295/#399 on the wire: a PATCH with ``scheduled_for`` alone moves only
    the next wake (the response's ``recurrence_anchor`` still names the set
    time); a PATCH carrying ``recurrence`` too re-anchors the series."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    created = client.post(
        "/todos",
        headers=headers,
        json={"task": "Series", "scheduled_for": "2h", "recurrence": "1d", "thread_id": "thread-1"},
    )
    assert created.status_code == 200
    todo_id = created.json()["id"]
    set_time = created.json()["scheduled_for"]
    assert created.json()["recurrence_anchor"] == set_time

    snoozed = client.patch(f"/todos/{todo_id}", headers=headers, json={"scheduled_for": "4h"})
    assert snoozed.status_code == 200
    assert snoozed.json()["scheduled_for"] != set_time
    assert snoozed.json()["recurrence_anchor"] == set_time

    moved = client.patch(
        f"/todos/{todo_id}", headers=headers, json={"scheduled_for": "6h", "recurrence": "1d"}
    )
    assert moved.status_code == 200
    assert moved.json()["recurrence_anchor"] == moved.json()["scheduled_for"]
    assert moved.json()["recurrence_anchor"] != set_time


def test_advance_recurring_done_rolls_forward_and_records_the_set_time():
    todo_list = TodoList(user_id="owner")
    past_anchor = datetime.now(timezone.utc) - timedelta(hours=2)
    item = todo_list.add_item(task="ping", scheduled_for=past_anchor, recurrence="1h")
    assert item is not None
    original_schedule = item.scheduled_for
    item.status = TodoStatus.DONE

    advance_recurring_done(todo_list, item, anchor=resolve_done_recurrence_anchor(item))

    # Live in-list item is rolled forward to a future PENDING slot; the set
    # time stays the original schedule and the ticker's fire-start stamp is
    # not the done's to write (#295).
    assert item.status == TodoStatus.PENDING
    assert item.recurrence_anchor == original_schedule
    assert item.last_execution is None
    assert item.scheduled_for is not None
    assert item.scheduled_for > original_schedule
    # The caller's reference and the stored item are the same object.
    assert todo_list.get_item(item.id) is item


def test_advance_recurring_done_is_noop_without_recurrence():
    todo_list = TodoList(user_id="owner")
    anchor = datetime.now(timezone.utc) - timedelta(hours=2)
    item = todo_list.add_item(task="ping", scheduled_for=anchor)
    assert item is not None
    item.status = TodoStatus.DONE

    advance_recurring_done(todo_list, item, anchor=resolve_done_recurrence_anchor(item))

    assert item.status == TodoStatus.DONE
    assert item.last_execution is None
    assert item.scheduled_for == anchor


def test_todo_create_workflow_binding_validation(
    tmp_path: Path,
    api_client_builder,
    monkeypatch,
):
    """Phase 4: workflow TODOs validate the binding at create time (400) and
    round-trip workflow_id/workflow_params through the response model."""
    client, agent = _client(tmp_path, api_client_builder)
    token = _create_user(agent, "owner")
    headers = api_client_builder.auth(token)

    monkeypatch.setattr(
        "nymeria.core.workflows.tool_runtime.workflow_binding_error",
        lambda wf, p, *, allow_event=False: f"no published workflow tool named {wf!r}",
    )
    rejected = client.post(
        "/todos",
        headers=headers,
        json={"task": "Run report", "scheduled_for": "30m", "workflow_id": "wf_x"},
    )
    assert rejected.status_code == 400
    assert "no published workflow tool" in rejected.json()["detail"]

    monkeypatch.setattr(
        "nymeria.core.workflows.tool_runtime.workflow_binding_error",
        lambda wf, p, *, allow_event=False: None,
    )
    created = client.post(
        "/todos",
        headers=headers,
        json={
            "task": "Run report",
            "scheduled_for": "30m",
            "workflow_id": "wf_x",
            "workflow_params": {"channel": "ops"},
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["workflow_id"] == "wf_x"
    assert body["workflow_params"] == {"channel": "ops"}

    listed = client.get("/todos", headers=headers).json()
    assert listed["items"][0]["workflow_id"] == "wf_x"


def test_todo_routes_refuse_text_over_the_caps_and_store_nothing(
    tmp_path: Path,
    api_client_builder,
):
    """REST holds the same caps as the agent tools (one pair of constants):
    over-cap text is a 422, never a silent cut, and an at-cap value is kept
    whole."""
    from nymeria.core.todo_manager import TODO_NOTES_MAX_CHARS, TODO_TASK_MAX_CHARS

    client, agent = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(_create_user(agent, "owner"))

    long_task = client.post(
        "/todos", headers=headers, json={"task": "t" * (TODO_TASK_MAX_CHARS + 1)}
    )
    long_notes = client.post(
        "/todos",
        headers=headers,
        json={"task": "ok", "notes": "n" * (TODO_NOTES_MAX_CHARS + 1)},
    )
    assert long_task.status_code == 422 and long_notes.status_code == 422
    assert client.get("/todos", headers=headers).json()["items"] == []

    at_cap = client.post(
        "/todos",
        headers=headers,
        json={"task": "t" * TODO_TASK_MAX_CHARS, "notes": "n" * TODO_NOTES_MAX_CHARS},
    )
    assert at_cap.status_code == 200
    (stored,) = client.get("/todos", headers=headers).json()["items"]
    assert stored["task"] == "t" * TODO_TASK_MAX_CHARS
    assert stored["notes"] == "n" * TODO_NOTES_MAX_CHARS

    patched = client.patch(
        f"/todos/{stored['id']}",
        headers=headers,
        json={"notes": "n" * (TODO_NOTES_MAX_CHARS + 1)},
    )
    assert patched.status_code == 422
    (after,) = client.get("/todos", headers=headers).json()["items"]
    assert after["notes"] == "n" * TODO_NOTES_MAX_CHARS


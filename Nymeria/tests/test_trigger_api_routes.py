"""REST-surface tests for the trigger routes: the #264 pause/resume verbs
and the #266 PATCH honesty.

``PATCH /triggers/{id}`` had no test at all before this file, which is part
of why #266 (a thread_id that vanished at the Pydantic parse) survived so
long.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from nymeria.core.accounts import AccountsRepo
from nymeria.core.trigger_manager import (
    ParkedTriggerEvent,
    TriggerAction,
    TriggerCondition,
    TriggerDefinition,
    TriggerManager,
)
from nymeria.triggers import trigger_api as trigger_api_module


class FakeAgent:
    def __init__(self, data_dir: Path):
        self.accounts_repo = AccountsRepo(data_dir / "accounts.db")
        self.thread_metadata_manager = SimpleNamespace(
            upsert_thread=lambda *args, **kwargs: None,
            delete_thread=lambda *args, **kwargs: None,
        )

    def sync_agent_tools(self):
        pass


def _client(tmp_path: Path, api_client_builder, monkeypatch):
    settings = api_client_builder.settings(tmp_path)
    settings.nymeria_service_token = None
    settings.api_port = 8000
    monkeypatch.setattr(trigger_api_module, "get_settings", lambda: settings)
    agent = FakeAgent(tmp_path)
    client = api_client_builder.client(agent, settings)
    agent.accounts_repo.create_user("owner", "owner@example.com", "Owner")
    token = agent.accounts_repo.issue_token("owner")
    return client, token, agent


def _insert_trigger(
    data_dir: Path,
    *,
    trigger_id: str = "trig1",
    user_id: str = "owner",
    thread_id: str = "thread-old",
    source_type: str = "webhook",
    source_config: dict | None = None,
    auto_paused_at: datetime | None = None,
    action_failures: int = 0,
    health_status: Any = "healthy",
    consecutive_errors: int = 0,
    failed_events: list[dict] | None = None,
    conditions: list[TriggerCondition] | None = None,
) -> None:
    manager = TriggerManager(data_dir)
    trigger = TriggerDefinition(
        id=trigger_id,
        name="Mail sweep",
        source_type=source_type,
        source_config=source_config if source_config is not None else {"secret": "s"},
        action=TriggerAction(
            type="agent_prompt", config={"prompt_template": "Handle {message}"}
        ),
        thread_id=thread_id,
        created_by="user",
        state={"trigger_id": trigger_id},
        conditions=conditions or [],
        auto_paused_at=auto_paused_at,
        action_failures=action_failures,
        health_status=health_status,
        consecutive_errors=consecutive_errors,
        failed_events=[
            ParkedTriggerEvent(event=event, attempts=1)
            for event in (failed_events or [])
        ],
    )
    with manager.atomic_update(user_id) as store:
        store.triggers.append(trigger)


# --- #266: the PATCH capability and the PATCH honesty --------------------


def test_patch_repoints_a_trigger_at_a_different_thread(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#266 behavior 16. Re-pointing is the natural repair when a bound
    thread dies or is branched; before this the only routes were
    delete-and-recreate or hand-editing the store."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path, thread_id="thread-old")

    response = client.patch(
        "/triggers/trig1",
        json={"thread_id": "thread-new"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200, response.text
    assert response.json()["thread_id"] == "thread-new"
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.thread_id == "thread-new"


def test_patch_rejects_an_unknown_key_instead_of_dropping_it(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#266 behavior 17. extra="ignore" dropped unknown keys at the parse,
    so the caller got a 200 and a full echo for a write that never
    happened."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path)

    response = client.patch(
        "/triggers/trig1",
        json={"souce_type": "rss"},  # typo for source_type
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 422, response.text
    assert "souce_type" in response.text


def test_patch_applies_nothing_when_an_unknown_key_rides_along(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#266 behavior 17, the reported shape: the unknown key travelling with
    a recognized one is what produced a silent 200. The valid half must NOT
    land either, or the caller is told 'failed' about a partial write."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path)

    response = client.patch(
        "/triggers/trig1",
        json={"name": "Renamed", "not_a_field": "x"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 422, response.text
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.name == "Mail sweep"  # the valid half did not land


def test_patch_repoint_is_gated_by_the_same_thread_access_check_as_create(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """Re-pointing must not be the create route's thread-access gate in two
    steps: create on a thread you own, then PATCH onto a guessed
    ``discord_<g>_<c>`` id and fire it through the unauthenticated webhook
    route. The gate's own comment on create_trigger describes that attack.
    """
    from nymeria.triggers import api as triggers_api_module

    checked: list[str] = []

    def _deny(user, thread_id: str, **kwargs) -> None:
        checked.append(thread_id)
        raise HTTPException(status_code=403, detail="Thread not yours")

    # Patch BEFORE the app is built: create_api_app passes this module-level
    # function into create_trigger_router, so the router closes over whatever
    # it resolves to at build time.
    monkeypatch.setattr(triggers_api_module, "_require_thread_access", _deny)

    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path, thread_id="thread-mine")

    response = client.patch(
        "/triggers/trig1",
        json={"thread_id": "discord_999_888"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 403, response.text
    assert checked == ["discord_999_888"]  # the route consulted the guard
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.thread_id == "thread-mine"  # unmoved


def test_deleting_a_repointed_trigger_keeps_the_bound_thread(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#266 made re-pointing the RECOMMENDED repair, which walked into a
    pre-existing hazard: delete_trigger cleaned up "its" thread metadata
    unconditionally, so deleting a trigger you had re-pointed onto a real
    chat thread stripped that thread's title/platform/pin row.

    Thread cleanup applies only to the throwaway `trigger-<uuid>` thread the
    trigger made for itself (the owned half, now the full cascade, is pinned
    in test_trigger_deletion.py); a bound thread is never touched, and the
    200 body says so.
    """
    touched: list[str] = []

    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _agent.thread_metadata_manager = SimpleNamespace(
        upsert_thread=lambda *a, **kw: None,
        delete_thread=lambda user_id, thread_id: touched.append(thread_id),
        delete_thread_globally=lambda thread_id: touched.append(thread_id),
    )

    _insert_trigger(tmp_path, trigger_id="bound", thread_id="telegram_12345")

    response = client.delete("/triggers/bound", headers=api_client_builder.auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trigger_id"] == "bound" and body["deleted"] is True
    assert body["thread_id"] == "telegram_12345"
    assert body["owned_thread"] is False and body["thread_deleted"] is False
    assert body["thread_note"] is None
    assert touched == []  # a thread the trigger did not own is left alone
    assert TriggerManager(tmp_path).get_trigger("owner", "bound") is None
    assert client.delete(
        "/triggers/bound", headers=api_client_builder.auth(token)
    ).status_code == 404


def test_patch_rejects_an_empty_thread_id(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """An empty string skipped the access check and then got silently
    re-assigned a fresh `trigger-<uuid>` by the store's backfill, orphaning
    whatever the trigger was bound to."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path, thread_id="thread-mine")

    response = client.patch(
        "/triggers/trig1",
        json={"thread_id": "   "},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 400, response.text
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.thread_id == "thread-mine"


# --- #264: pause enforcement and the resume verb -------------------------


def test_webhook_fire_refuses_an_auto_paused_trigger(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#264 behavior 4. A webhook fire is autonomous action on an external
    clock, so the pause governs it exactly as it governs the poll loop."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        source_config={"secret": "shared"},
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
    )

    response = client.post(
        "/triggers/fire/trig1?user_id=owner",
        json={"message": "hello"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 409, response.text
    body = response.text
    assert "paused" in body
    assert "resume" in body.lower()  # the refusal says how to undo it


def _record_dispatches(monkeypatch) -> list[dict]:
    """Replace the daemon-thread body with a recorder, so a fire is observable
    without a live /chat relay."""
    dispatched: list[dict] = []
    monkeypatch.setattr(
        trigger_api_module,
        "_dispatch_trigger_fire",
        lambda **kwargs: dispatched.append(kwargs),
    )
    return dispatched


def _wait_for_fire_threads() -> None:
    import threading

    for thread in threading.enumerate():
        if thread.name.startswith("trigger-fire-"):
            thread.join(timeout=5)


def test_webhook_delivery_that_fails_the_conditions_is_filtered_not_fired(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """A webhook trigger's conditions gate a live delivery the way they gate
    a polled event. Before the fix every delivery fired while the test route
    reported the filter as applied."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    dispatched = _record_dispatches(monkeypatch)
    _insert_trigger(
        tmp_path,
        source_config={"secret": "shared"},
        conditions=[
            TriggerCondition(field="status", operator="equals", value="failed")
        ],
    )

    response = client.post(
        "/triggers/fire/trig1?user_id=owner",
        json={"status": "passed", "message": "build 41"},
        headers=api_client_builder.auth(token),
    )
    _wait_for_fire_threads()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "filtered"
    assert dispatched == []
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    # A filtered delivery spends neither the fire count nor the cooldown.
    assert stored.fire_count == 0
    assert stored.last_fired is None


def test_webhook_delivery_that_meets_the_conditions_fires(
    tmp_path: Path, api_client_builder, monkeypatch
):
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    dispatched = _record_dispatches(monkeypatch)
    _insert_trigger(
        tmp_path,
        source_config={"secret": "shared"},
        conditions=[
            TriggerCondition(field="status", operator="equals", value="failed")
        ],
    )

    response = client.post(
        "/triggers/fire/trig1?user_id=owner",
        json={"status": "failed", "message": "build 42"},
        headers=api_client_builder.auth(token),
    )
    _wait_for_fire_threads()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "fired"
    assert [d["prompt"] for d in dispatched] == ["Handle build 42"]
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.fire_count == 1


def test_filtered_webhook_delivery_is_judged_before_the_cooldown(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """The order matters: a delivery that fails the conditions answers
    "filtered" even while a cooldown is running (the sender must not see a 429
    and retry something that would never fire), a matching one is still held
    by the cooldown, and neither moves the fire count. The anonymous
    shared-secret door filters the same way as the signed-in one."""
    from nymeria.core.time_utils import utc_now

    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    dispatched = _record_dispatches(monkeypatch)
    _insert_trigger(
        tmp_path,
        source_config={"secret": "shared"},
        conditions=[
            TriggerCondition(field="status", operator="equals", value="failed")
        ],
    )
    manager = TriggerManager(tmp_path)
    with manager.atomic_update("owner") as store:
        live = store.get_trigger("trig1")
        assert live is not None
        live.cooldown_seconds = 600
        live.last_fired = utc_now()
        live.fire_count = 1

    non_matching = client.post(
        "/triggers/fire/trig1?user_id=owner",
        json={"status": "passed"},
        headers=api_client_builder.auth(token),
    )
    matching = client.post(
        "/triggers/fire/trig1?user_id=owner",
        json={"status": "failed"},
        headers=api_client_builder.auth(token),
    )
    anonymous = client.post("/triggers/fire/trig1?secret=shared", json={"status": "passed"})
    _wait_for_fire_threads()

    assert (non_matching.status_code, non_matching.json()["status"]) == (200, "filtered")
    assert matching.status_code == 429, matching.text
    assert (anonymous.status_code, anonymous.json()["status"]) == (200, "filtered")
    assert dispatched == []
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None and stored.fire_count == 1


@pytest.mark.parametrize("raw_body", [b"[1, 2]", b"null", b'"text"'])
def test_webhook_json_body_that_is_not_an_object_fires_with_no_fields(
    tmp_path: Path, api_client_builder, monkeypatch, raw_body: bytes
):
    """A list, a string or null is valid JSON with no keys. It used to raise
    while the event was built: a 500 on a route anyone with the URL can post
    to. It now fires like a body that is not JSON at all."""
    client, _token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    dispatched = _record_dispatches(monkeypatch)
    _insert_trigger(tmp_path, source_config={"secret": "shared"})

    response = client.post(
        "/triggers/fire/trig1?secret=shared",
        content=raw_body,
        headers={"content-type": "application/json"},
    )
    _wait_for_fire_threads()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "fired"
    assert len(dispatched) == 1


def test_test_route_still_works_on_a_paused_trigger(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#264 behavior 5. The test route is a dry run that executes no action
    and touches no health, and it is how an operator verifies a repair
    BEFORE resuming. Gating it would make the repair loop untestable."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        source_config={"secret": "shared"},
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
    )

    response = client.post(
        "/triggers/trig1/test?user_id=owner",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200, response.text
    assert "rendered_output" in response.json()


def test_resume_route_clears_the_pause_and_the_counters(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#264 behavior 12."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
        consecutive_errors=7,
        health_status="failing",
    )

    response = client.post(
        "/triggers/trig1/resume",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auto_paused_at"] is None
    assert body["action_failures"] == 0
    assert body["health_status"] == "healthy"
    assert body["consecutive_errors"] == 0

    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.auto_paused_at is None
    assert stored.last_error is None


def test_resume_route_answers_404_for_an_unknown_trigger(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#264 behavior 14."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)

    response = client.post(
        "/triggers/nope/resume",
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 404, response.text


def test_trigger_listing_exposes_the_paused_state(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """#264 behavior 19 on the REST surface. `enabled` alone no longer says
    whether a trigger runs, so a client rendering only the toggle would
    misreport a stopped trigger."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
    )

    response = client.get(
        "/triggers", headers=api_client_builder.auth(token)
    )

    assert response.status_code == 200, response.text
    row = response.json()[0]
    assert row["enabled"] is True  # the policy never touched the toggle
    assert row["auto_paused_at"] is not None
    assert row["action_failures"] == 5


# --- #265: failed events are kept; the discard route drops them ----------


def test_discard_route_drops_parked_events_and_leaves_the_pause(
    tmp_path: Path, api_client_builder, monkeypatch
):
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
        failed_events=[{"message": "a"}, {"message": "b"}],
    )
    listed = client.get("/triggers", headers=api_client_builder.auth(token))
    assert listed.json()[0]["failed_events"] == 2

    response = client.delete(
        "/triggers/trig1/failed-events", headers=api_client_builder.auth(token)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["failed_events"] == 0
    assert body["auto_paused_at"] is not None  # discard is not resume
    assert body["action_failures"] == 5
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None and stored.failed_events == []


def test_discard_route_answers_404_for_an_unknown_trigger(
    tmp_path: Path, api_client_builder, monkeypatch
):
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)

    response = client.delete(
        "/triggers/nope/failed-events", headers=api_client_builder.auth(token)
    )

    assert response.status_code == 404, response.text


def test_resume_route_keeps_parked_events_for_the_next_poll(
    tmp_path: Path, api_client_builder, monkeypatch
):
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(
        tmp_path,
        auto_paused_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
        action_failures=5,
        failed_events=[{"message": "a"}],
    )

    response = client.post(
        "/triggers/trig1/resume", headers=api_client_builder.auth(token)
    )

    assert response.status_code == 200, response.text
    assert response.json()["failed_events"] == 1


# --- #411: create_todo binds only with a task_template ---------------------


def test_create_refuses_a_create_todo_trigger_without_a_task_template(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """Without the bind-time check the fire filed a placeholder
    "Triggered: <name>" TODO and reported success."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    body = {
        "name": "Mail sweep",
        "source_type": "webhook",
        "source_config": {"secret": "s"},
        "action_type": "create_todo",
        "action_config": {"scheduled_for": "2026-11-01T09:00:00+00:00"},
    }

    refused = client.post(
        "/triggers", json=body, headers=api_client_builder.auth(token)
    )
    accepted = client.post(
        "/triggers",
        json={**body, "action_config": {"task_template": "Handle {message}"}},
        headers=api_client_builder.auth(token),
    )

    assert refused.status_code == 400, refused.text
    assert "task_template" in refused.json()["detail"]
    assert accepted.status_code == 201, accepted.text
    stored = TriggerManager(tmp_path).get_triggers("owner")
    assert [t.action.config for t in stored] == [{"task_template": "Handle {message}"}]


def test_patch_refuses_swapping_in_create_todo_without_a_task_template(
    tmp_path: Path, api_client_builder, monkeypatch
):
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    _insert_trigger(tmp_path)

    refused = client.patch(
        "/triggers/trig1",
        json={"action_type": "create_todo", "action_config": {}},
        headers=api_client_builder.auth(token),
    )

    assert refused.status_code == 400, refused.text
    assert "task_template" in refused.json()["detail"]
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.action.type == "agent_prompt"

    accepted = client.patch(
        "/triggers/trig1",
        json={
            "action_type": "create_todo",
            "action_config": {"task_template": "Handle {message}"},
        },
        headers=api_client_builder.auth(token),
    )

    assert accepted.status_code == 200, accepted.text
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.action.type == "create_todo"


def test_create_refuses_non_string_create_todo_values(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """A non-string value passed the old truthiness check and poisoned every
    fire (an int task_template reaches ``add_item``'s slice; an int
    scheduled_for reaches ``str.strip``), so the trigger failed, parked,
    alerted and paused on config alone."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    body = {
        "name": "Mail sweep",
        "source_type": "webhook",
        "source_config": {"secret": "s"},
        "action_type": "create_todo",
    }

    int_task = client.post(
        "/triggers",
        json={**body, "action_config": {"task_template": 123}},
        headers=api_client_builder.auth(token),
    )
    int_schedule = client.post(
        "/triggers",
        json={**body, "action_config": {"task_template": "Handle it", "scheduled_for": 3600}},
        headers=api_client_builder.auth(token),
    )

    assert int_task.status_code == 400, int_task.text
    assert "task_template" in int_task.json()["detail"]
    assert int_schedule.status_code == 400, int_schedule.text
    assert "scheduled_for" in int_schedule.json()["detail"]
    assert TriggerManager(tmp_path).get_triggers("owner") == []


def test_patch_that_leaves_the_action_alone_keeps_working_on_a_legacy_create_todo_config(
    tmp_path: Path, api_client_builder, monkeypatch
):
    """The task_template check is scoped to action edits: a pre-#411 trigger
    stored without one can still be renamed, toggled or re-pointed."""
    client, token, _agent = _client(tmp_path, api_client_builder, monkeypatch)
    manager = TriggerManager(tmp_path)
    legacy = TriggerDefinition(
        id="trig1",
        name="Mail sweep",
        source_type="webhook",
        source_config={"secret": "s"},
        action=TriggerAction(type="create_todo", config={}),
        thread_id="thread-old",
        created_by="user",
        state={"trigger_id": "trig1"},
    )
    with manager.atomic_update("owner") as store:
        store.triggers.append(legacy)

    response = client.patch(
        "/triggers/trig1",
        json={"name": "Renamed sweep"},
        headers=api_client_builder.auth(token),
    )

    assert response.status_code == 200, response.text
    stored = TriggerManager(tmp_path).get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.name == "Renamed sweep"
    assert stored.action.config == {}

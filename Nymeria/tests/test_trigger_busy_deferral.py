"""A trigger fire that cannot take its thread's lock is a DEFERRAL, not an
action failure, and trigger owner alerts name the bound thread.

The 2026-11-23 incident: a holder turn's post-turn compaction sat on the
thread lock for six minutes behind the global embedding queue, two trigger
fires timed out on the lock (``astream`` answered "Thread is busy"), and the
#264 policy scored them as two action failures and emailed the owner about a
trigger with nothing wrong with it. Now the busy error carries the code
``thread_busy`` (the two lock-timeout yields in ``astream``, carried by
stream_bridge as ``RuntimeError.code``), and a fire that sees it, or the
image-attachment refusal of a busy thread, parks its events unattempted,
moves no counter, sends no policy alert, never pauses and opens no task for
clients to render. A run of deferrals that lasts
``TRIGGER_BUSY_ALERT_AFTER_MINUTES`` earns one alert naming the busy thread;
any fire that actually ran, a resume, or switching the trigger off or on ends
the run.

Harness as in test_trigger_event_parking.py: a real ``TriggerManager`` on
``tmp_path`` with a scripted source and the agent turn replaced at
``_stream_live``, plus one end-to-end case that drives the real
``_stream_live`` -> ``stream_and_collect`` chain from a fake ``astream``
yielding the busy error chunk, in process (``LocalAgentExecutor``) and over
the Docker worker's relay (``APIClientExecutor`` fed SSE wire lines).

Edges deliberately not covered here: the slim shape's pre-fire busy check in
``check_triggers`` (its own deferral, test_trigger_manager_queue.py), and
the webhook fire route (parks nothing; documented coverage gap).
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import nymeria.core.event_bus as event_bus_module
import nymeria.core.trigger_manager as trigger_manager_module
from nymeria.core import activity_log as activity_log_module
from nymeria.core import notification_dispatch as dispatch_module
from nymeria.core.activity_log import ActivityLog
from nymeria.core.notifications import NOTIFICATION_SUMMARY_MAX_CHARS
from nymeria.core.thread_metadata import ThreadMetadataManager
from nymeria.core.trigger_manager import (
    IMAGE_QUEUE_BUSY_ERROR_CODE,
    THREAD_BUSY_ERROR_CODE,
    ParkedTriggerEvent,
    TriggerAction,
    TriggerDefinition,
    TriggerManager,
)
from nymeria.core.turn_executor import APIClientExecutor, LocalAgentExecutor
from nymeria.triggers.sse_consumer import parse_sse_data_line

USER = "owner"
THREAD = "trig-thread"
TEMPLATE = "Mail: {subject}"
T0 = datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)


class _Settings:
    data_dir: Path
    trigger_failure_alert_after = 2
    trigger_failure_pause_after = 5
    trigger_failure_alert_cooldown_minutes = 0
    trigger_busy_alert_after_minutes = 30
    harness_report_instance_label = None
    notification_level = "none"


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    current = _Settings()
    current.data_dir = tmp_path
    import nymeria.config as config_pkg

    monkeypatch.setattr(config_pkg, "get_settings", lambda: current)
    monkeypatch.setattr(activity_log_module, "_activity_log", ActivityLog(tmp_path))
    return current


@pytest.fixture
def alerts(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(
        dispatch_module,
        "send_owner_alert",
        lambda message, _settings, **kw: sent.append(message),
    )
    return sent


@pytest.fixture
def bus(monkeypatch):
    """Autonomous SSE events as (event_type, data), in order."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        event_bus_module,
        "publish_autonomous_event",
        lambda event_type, thread_id, user_id, task_id, data: events.append(
            (event_type, dict(data))
        ),
    )
    monkeypatch.setattr(event_bus_module, "publish_agent_stream_chunk", lambda *a, **kw: None)
    return events


@pytest.fixture
def clock(monkeypatch):
    """The manager's clock, advanced by the test (``clock.at(minutes)``)."""
    state = SimpleNamespace(now=T0)
    monkeypatch.setattr(trigger_manager_module, "utc_now", lambda: state.now)
    state.at = lambda minutes: setattr(state, "now", T0 + timedelta(minutes=minutes))
    return state


class _ScriptedSource:
    def __init__(self, batches: list[list[dict]]):
        self.batches = [list(b) for b in batches]

    def check(self, source_config, state, user_id="", thread_id=None):
        return self.batches.pop(0) if self.batches else []


@pytest.fixture
def source(monkeypatch):
    from nymeria.triggers import sources as sources_module

    holder: dict[str, _ScriptedSource] = {}
    monkeypatch.setattr(sources_module, "get_source", lambda name: holder.get("s"))

    def wire(batches: list[list[dict]]) -> _ScriptedSource:
        holder["s"] = _ScriptedSource(batches)
        return holder["s"]

    return wire


BUSY = "busy"


class _Turns:
    """Stand-in for ``_stream_live``: per turn, ``BUSY`` fails it the way a
    lock timeout does, another string fails it for real, None succeeds."""

    def __init__(self, outcomes: list[str | None]):
        self.outcomes = list(outcomes)
        self.prompts: list[str] = []
        self.succeeded: list[str] = []

    def __call__(self, agent, prompt, thread_id, user_id, task_id, **kw):
        self.prompts.append(prompt)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome == BUSY:
            error = RuntimeError("Thread is busy. Please try again.")
            error.code = THREAD_BUSY_ERROR_CODE  # type: ignore[attr-defined]
            raise error
        if outcome is not None:
            raise RuntimeError(outcome)
        self.succeeded.append(prompt)
        return (["done"], [], False, False)


def _add(manager: TriggerManager, name: str = "Mail sweep", **fields) -> TriggerDefinition:
    trigger = TriggerDefinition(
        id="trig-1",
        name=name,
        source_type="static",
        source_config={},
        action=TriggerAction(type="agent_prompt", config={"prompt_template": TEMPLATE}),
        thread_id=THREAD,
        enabled=True,
        **fields,
    )
    with manager.atomic_update(USER) as store:
        store.triggers.append(trigger)
    return trigger


def _poll_and_fire(manager: TriggerManager) -> int:
    fired = manager.check_triggers(USER)
    for trigger, events in fired:
        manager.fire_action_batch(trigger, events, object(), USER)  # type: ignore[arg-type]
    return len(fired)


def _stored(tmp_path: Path) -> TriggerDefinition:
    """Read back through a FRESH manager: the state must be on disk."""
    trigger = TriggerManager(tmp_path).get_trigger(USER, "trig-1")
    assert trigger is not None
    return trigger


def _mail(*subjects: str) -> list[dict]:
    return [{"subject": s} for s in subjects]


def _title(tmp_path: Path, title: str) -> None:
    ThreadMetadataManager(tmp_path).upsert_thread(USER, THREAD, title=title)


def _activity_messages(tmp_path: Path) -> list[str]:
    return [e.message for e in ActivityLog(tmp_path).get_entries(USER, limit=50)]


# ------------------------------------------------------------------
# Behaviour 1: a busy thread defers the fire and counts nothing
# ------------------------------------------------------------------


@pytest.mark.parametrize("subjects", [("a",), ("a", "b")], ids=["single", "batch"])
def test_a_busy_thread_defers_the_fire_and_counts_nothing(
    tmp_path, source, alerts, bus, monkeypatch, subjects
):
    """Both fire paths: ``fire_action`` (one event) and the batched turn."""
    source([_mail(*subjects), []])
    manager = TriggerManager(tmp_path)
    _add(manager)
    turns = _Turns([BUSY, None])
    monkeypatch.setattr(manager, "_stream_live", turns)

    _poll_and_fire(manager)

    stored = _stored(tmp_path)
    # Kept for the next poll, as a first try: nothing ran.
    assert [(p.event, p.attempts, p.last_error) for p in stored.failed_events] == [
        ({"subject": s}, 0, "") for s in subjects
    ]
    # Neither plane moved.
    assert stored.action_failures == 0
    assert stored.consecutive_errors == 0
    assert stored.health_status == "healthy"
    assert stored.last_error is None
    assert stored.auto_paused_at is None
    assert stored.busy_since is not None
    assert alerts == []
    # Logged as a deferral, not an error.
    (execution,) = manager.get_executions(USER)
    assert execution["status"] == "deferred"
    assert execution["error_message"] is None
    assert "kept for the next poll" in execution["response_summary"]
    assert not any("error" in m for m in _activity_messages(tmp_path))
    # Nothing ran, so clients are told nothing.
    assert bus == []

    _poll_and_fire(manager)  # the thread is free: the kept events fire

    assert len(turns.succeeded) == 1
    assert all(f"Mail: {s}" in turns.succeeded[0] for s in subjects)
    assert "retry" not in turns.succeeded[0].lower()  # a first try, not a retry
    assert _stored(tmp_path).failed_events == []
    assert _stored(tmp_path).busy_since is None


def test_a_deferred_retry_keeps_its_attempt_count(tmp_path, source, alerts, monkeypatch):
    first_failed = T0 - timedelta(hours=1)
    source([[]])
    manager = TriggerManager(tmp_path)
    _add(
        manager,
        failed_events=[
            ParkedTriggerEvent(
                event={"subject": "old"},
                attempts=2,
                last_error="relay 502",
                first_failed_at=first_failed,
            )
        ],
    )
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY]))

    _poll_and_fire(manager)

    (parked,) = _stored(tmp_path).failed_events
    assert (parked.event, parked.attempts, parked.last_error) == (
        {"subject": "old"}, 2, "relay 502"
    )
    assert parked.first_failed_at == first_failed
    assert _stored(tmp_path).action_failures == 0


def test_a_busy_error_after_the_prompt_was_queued_is_not_a_deferral(
    tmp_path, source, bus, monkeypatch
):
    """A fire that saw ``prompt_queued`` handed its prompt to the running
    turn. Whatever error follows, the events may already be delivered, so
    they are never kept as a first try: the fire is scored as it always was
    (and its bookend keeps the fanout mark consumers drop mirrors by)."""
    source([_mail("a")])
    manager = TriggerManager(tmp_path)
    _add(manager)

    def queued_then_busy(*a, **kw):
        error = RuntimeError("Thread is busy. Please try again.")
        error.code = THREAD_BUSY_ERROR_CODE  # type: ignore[attr-defined]
        error.fanout_observed = True  # type: ignore[attr-defined]
        raise error

    monkeypatch.setattr(manager, "_stream_live", queued_then_busy)

    _poll_and_fire(manager)

    stored = _stored(tmp_path)
    assert stored.action_failures == 1
    assert [p.attempts for p in stored.failed_events] == [1]
    assert stored.busy_since is None
    (closing,) = [data for kind, data in bus if kind == "task_completed"]
    assert closing["fanout"] is True
    assert closing["status"] == "error"


# ------------------------------------------------------------------
# Behaviour 2: a long busy run alerts once, naming the thread
# ------------------------------------------------------------------


def test_a_long_busy_run_alerts_once_and_names_the_busy_thread(
    tmp_path, source, alerts, clock, monkeypatch
):
    _title(tmp_path, "Inbox watcher")
    source([_mail(f"e{i}") for i in range(8)])
    manager = TriggerManager(tmp_path)
    _add(manager)
    turns = _Turns([BUSY, BUSY, BUSY, BUSY, None, BUSY, BUSY, BUSY])
    monkeypatch.setattr(manager, "_stream_live", turns)

    clock.at(0)
    _poll_and_fire(manager)
    clock.at(29)
    _poll_and_fire(manager)
    assert alerts == []  # under the threshold: nothing yet

    clock.at(31)
    _poll_and_fire(manager)
    assert len(alerts) == 1
    message = alerts[0]
    row = message[:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert row.startswith('[TRIGGER WAITING] Trigger "Mail sweep" (trig-1)')
    assert "busy on every fire for 31 minutes" in row
    assert "send /stop in it" in row  # the remedy is about the thread
    assert "is not paused" in message
    assert "its 3 waiting event(s) are kept (the newest 200 at most)" in message
    assert "nothing is lost" not in message  # not a promise the cap can keep
    assert message.endswith('Thread: "Inbox watcher" (trig-thread).')
    assert "resume" not in message  # nothing to resume
    stored = _stored(tmp_path)
    assert stored.busy_alerted_at == T0 + timedelta(minutes=31)
    assert stored.auto_paused_at is None
    assert stored.action_failures == 0

    clock.at(90)
    _poll_and_fire(manager)
    assert len(alerts) == 1  # one alert per run, however long it goes on

    clock.at(95)
    _poll_and_fire(manager)  # the thread is free: this fire runs
    assert len(turns.succeeded) == 1
    stored = _stored(tmp_path)
    assert stored.busy_since is None and stored.busy_alerted_at is None
    assert stored.failed_events == []

    # A new run starts from this deferral and may alert again.
    clock.at(100)
    _poll_and_fire(manager)
    assert _stored(tmp_path).busy_since == T0 + timedelta(minutes=100)
    clock.at(129)
    _poll_and_fire(manager)
    assert len(alerts) == 1
    clock.at(131)
    _poll_and_fire(manager)
    assert len(alerts) == 2
    assert "busy on every fire for 31 minutes" in alerts[1]


def test_the_busy_alert_is_disabled_at_zero(tmp_path, source, alerts, clock, monkeypatch):
    import nymeria.config as config_pkg

    config_pkg.get_settings().trigger_busy_alert_after_minutes = 0
    source([_mail("a")] * 3)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY] * 3))

    for minutes in (0, 60, 600):
        clock.at(minutes)
        _poll_and_fire(manager)

    assert alerts == []
    stored = _stored(tmp_path)
    assert stored.busy_since == T0  # the run is still tracked
    assert stored.busy_alerted_at is None
    assert stored.auto_paused_at is None


def test_an_unpersisted_busy_stamp_sends_no_alert(
    tmp_path, source, alerts, clock, monkeypatch
):
    """Unpersisted state must not drive policy (the #264 rule): if the write
    that stamps ``busy_alerted_at`` fails, no alert goes out, or the next
    deferral would alert again and "once per run" would be a lie."""
    source([_mail("a")] * 2)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY] * 2))
    clock.at(0)
    _poll_and_fire(manager)

    clock.at(45)
    fired = manager.check_triggers(USER)  # the poll's own write still lands
    with monkeypatch.context() as failing_disk:
        failing_disk.setattr(manager, "_save", lambda store: False)
        for trigger, events in fired:
            manager.fire_action_batch(trigger, events, object(), USER)  # type: ignore[arg-type]

    assert alerts == []
    assert _stored(tmp_path).busy_alerted_at is None


@pytest.mark.parametrize(
    "state",
    [{"enabled": False}, {"auto_paused_at": T0}],
    ids=["disabled", "paused"],
)
def test_a_trigger_that_is_no_longer_firing_sends_no_busy_alert(
    tmp_path, source, alerts, clock, monkeypatch, state
):
    """A fire already in flight can be deferred after the trigger was paused
    or disabled. The alert says "not paused, fired again on each poll", which
    would be false, so it is not sent (and the run stays unalerted)."""
    source([_mail("a")])
    manager = TriggerManager(tmp_path)
    _add(manager, busy_since=T0)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY]))
    clock.at(45)
    fired = manager.check_triggers(USER)
    with manager.atomic_update(USER) as store:
        for key, value in state.items():
            setattr(store.get_trigger("trig-1"), key, value)

    for trigger, events in fired:
        manager.fire_action_batch(trigger, events, object(), USER)  # type: ignore[arg-type]

    assert alerts == []
    stored = _stored(tmp_path)
    assert stored.busy_alerted_at is None
    assert [p.attempts for p in stored.failed_events] == [0]  # still kept


def test_switching_a_trigger_off_and_on_ends_a_busy_run(
    tmp_path, source, alerts, clock, monkeypatch
):
    """Otherwise the first deferral after re-enabling alerts at once,
    counting the hours the trigger was off as time spent busy."""
    source([_mail("a"), _mail("b")])
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY, BUSY]))
    clock.at(0)
    _poll_and_fire(manager)
    assert _stored(tmp_path).busy_since == T0

    manager.update_trigger(USER, "trig-1", enabled=False)
    assert _stored(tmp_path).busy_since is None
    manager.update_trigger(USER, "trig-1", enabled=True)

    clock.at(300)
    _poll_and_fire(manager)
    assert alerts == []
    assert _stored(tmp_path).busy_since == T0 + timedelta(minutes=300)


def test_an_edit_that_leaves_the_trigger_on_keeps_its_busy_run(
    tmp_path, source, clock, monkeypatch
):
    source([_mail("a")])
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY]))
    clock.at(0)
    _poll_and_fire(manager)

    manager.update_trigger(USER, "trig-1", name="Renamed", enabled=True)

    assert _stored(tmp_path).busy_since == T0


def test_resume_ends_a_busy_run(tmp_path, source, alerts, clock, monkeypatch):
    source([_mail("a")] * 3)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns([BUSY] * 3))

    clock.at(0)
    _poll_and_fire(manager)
    assert _stored(tmp_path).busy_since == T0

    manager.resume_trigger(USER, "trig-1")
    assert _stored(tmp_path).busy_since is None
    # The parked events survive the resume (#265) and are not re-counted.
    assert [p.attempts for p in _stored(tmp_path).failed_events] == [0]

    clock.at(40)
    _poll_and_fire(manager)  # 40 minutes after T0, but a NEW run: no alert
    assert alerts == []
    assert _stored(tmp_path).busy_since == T0 + timedelta(minutes=40)


# ------------------------------------------------------------------
# Behaviour 3: a genuine failure counts, alerts and ends a busy run
# ------------------------------------------------------------------


def test_a_genuine_failure_still_counts_and_ends_the_busy_run(
    tmp_path, source, alerts, clock, monkeypatch
):
    source([_mail("a")] * 5)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(
        manager, "_stream_live", _Turns([BUSY, "relay 502", BUSY, BUSY, "relay 502"])
    )

    clock.at(0)
    _poll_and_fire(manager)  # busy: the run starts
    clock.at(5)
    _poll_and_fire(manager)  # a real failure: counted as today, and it ran
    stored = _stored(tmp_path)
    assert stored.action_failures == 1
    assert stored.consecutive_errors == 1
    assert "relay 502" in (stored.last_error or "")
    assert stored.busy_since is None
    assert [p.attempts for p in stored.failed_events] == [1, 1]  # a and the retried a
    assert alerts == []

    clock.at(10)
    _poll_and_fire(manager)  # busy again: a new run, counted from here
    assert _stored(tmp_path).busy_since == T0 + timedelta(minutes=10)
    assert _stored(tmp_path).action_failures == 1  # untouched by the deferral
    clock.at(35)
    _poll_and_fire(manager)  # 35 min after T0 but 25 into this run
    assert alerts == []

    clock.at(36)
    _poll_and_fire(manager)  # the second real failure: the #264 alert, as today
    stored = _stored(tmp_path)
    assert stored.action_failures == 2
    assert stored.busy_since is None
    assert len(alerts) == 1
    assert alerts[0].startswith('[TRIGGER ALERT] Trigger "Mail sweep" (trig-1)')
    assert "failed its action 2 times in a row" in alerts[0]


# ------------------------------------------------------------------
# Behaviour 4: every trigger alert names the bound thread, and the instance
# ------------------------------------------------------------------


def test_action_policy_alerts_name_the_bound_thread_after_the_error(
    tmp_path, source, alerts, monkeypatch
):
    _title(tmp_path, "Inbox  watcher\n(FA)")  # whitespace collapses to one line
    source([_mail("a")] * 5)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns(["relay 502"] * 5))

    for _ in range(5):
        _poll_and_fire(manager)

    alert, paused = alerts
    assert alert.startswith("[TRIGGER ALERT]")
    assert paused.startswith("[TRIGGER PAUSED]")
    for message in (alert, paused):
        assert message.endswith('Last error: relay 502. Thread: "Inbox watcher (FA)" (trig-thread).')
    # The lead keeps the verdict and remedy: the thread is detail, at the end.
    row = paused[:NOTIFICATION_SUMMARY_MAX_CHARS]
    assert "Fix the cause, then /triggers resume trig-1." in row


def test_an_untitled_thread_is_named_by_id_alone(tmp_path, source, alerts, monkeypatch):
    source([_mail("a")] * 2)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns(["relay 502"] * 2))

    for _ in range(2):
        _poll_and_fire(manager)

    (alert,) = alerts
    assert alert.endswith("Last error: relay 502. Thread: trig-thread.")


def test_source_alerts_name_the_bound_thread(tmp_path, source, alerts, monkeypatch):
    _title(tmp_path, "Inbox watcher")
    feed = source([])

    def broken(*args, **kwargs):
        raise RuntimeError("feed down")

    feed.check = broken  # type: ignore[method-assign]
    manager = TriggerManager(tmp_path)
    _add(manager)

    for _ in range(5):
        manager.check_triggers(USER)

    (failing,) = alerts
    assert failing.startswith("[TRIGGER FAILING]")
    assert failing.endswith('Last error: feed down. Thread: "Inbox watcher" (trig-thread).')


def test_an_unreadable_thread_list_does_not_cost_the_alert(
    tmp_path, source, alerts, monkeypatch
):
    def broken_lookup(self, user_id, thread_id):
        raise RuntimeError("thread list unreadable")

    monkeypatch.setattr(ThreadMetadataManager, "get_thread", broken_lookup)
    source([_mail("a")] * 2)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns(["relay 502"] * 2))

    for _ in range(2):
        _poll_and_fire(manager)

    (alert,) = alerts
    assert alert.endswith("Thread: trig-thread.")


def test_a_long_trigger_name_still_closes_with_the_thread_then_the_full_name(
    tmp_path, source, alerts, monkeypatch
):
    """#406's full-name tail stays the very last thing; the thread sits
    between the error and it."""
    long_name = ("Sweep the shared accounts mailbox for supplier invoices " * 4)[:200]
    source([_mail("a")] * 2)
    manager = TriggerManager(tmp_path)
    _add(manager, name=long_name)
    monkeypatch.setattr(manager, "_stream_live", _Turns(["relay 502"] * 2))

    for _ in range(2):
        _poll_and_fire(manager)

    (alert,) = alerts
    assert alert.endswith(f'Thread: trig-thread. Full name: "{long_name}".')


@pytest.mark.parametrize(
    ("label", "tail"),
    [
        ("docker-work", "Thread: trig-thread. Instance: docker-work."),
        (None, "Thread: trig-thread."),
        ("", "Thread: trig-thread."),
    ],
    ids=["configured", "unset", "empty"],
)
def test_the_instance_label_closes_a_trigger_alert_only_when_configured(
    tmp_path, source, monkeypatch, label, tail
):
    """Through the real send_owner_alert: the label is appended by the one
    dispatch seam, after the thread, and only when one is configured."""
    import nymeria.config as config_pkg

    config_pkg.get_settings().harness_report_instance_label = label
    delivered: list[str] = []
    monkeypatch.setattr(
        dispatch_module, "send_via_profile", lambda **kw: delivered.append(kw["message"])
    )
    source([_mail("a")] * 2)
    manager = TriggerManager(tmp_path)
    _add(manager)
    monkeypatch.setattr(manager, "_stream_live", _Turns(["relay 502"] * 2))

    for _ in range(2):
        _poll_and_fire(manager)

    (message,) = delivered
    assert message.startswith("[TRIGGER ALERT]")
    assert message.endswith(tail)


# ------------------------------------------------------------------
# The code is the contract: the astream yields and the bridge carry it
# ------------------------------------------------------------------


def test_every_busy_yield_in_astream_carries_the_right_code():
    """Ratchet over ``core/agent.py``: each ``astream`` yield whose content
    is the lock-timeout message must carry a code. The two lock timeouts say
    ``thread_busy`` (nothing was queued, nothing ran), or the trigger plane
    scores that fire as a broken action again. The queue-wait timeout must
    NOT: its prompt is still queued, and a caller told ``thread_busy`` would
    send it a second time."""
    path = Path(trigger_manager_module.__file__).with_name("agent.py")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    busy_yields: list[dict] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        fields = {
            key.value: value.value
            for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
        }
        if fields.get("content") == "Thread is busy. Please try again.":
            busy_yields.append(fields)
    assert sorted(str(fields.get("code")) for fields in busy_yields) == [
        "queue_wait_timeout",  # the fire-and-forget queue wait
        THREAD_BUSY_ERROR_CODE,  # the lock, behind a releasing turn
        THREAD_BUSY_ERROR_CODE,  # the lock, behind a queue that just closed
    ], busy_yields


class _BusyAgent:
    """An agent whose turn answers exactly as ``astream`` does on a lock
    timeout: the queued receipt, then the coded error."""

    def __init__(self, code: str | None = THREAD_BUSY_ERROR_CODE):
        self.code = code

    async def astream(self, **kwargs):
        yield {"type": "queued", "content": "Waiting for current turn to finish..."}
        chunk = {"type": "error", "content": "Thread is busy. Please try again."}
        if self.code is not None:
            chunk["code"] = self.code
        yield chunk


class _RelayClient:
    """The API client as the Docker worker sees it: each chunk crosses the
    wire as an SSE ``data:`` line and comes back through the real parser."""

    def __init__(self, agent: _BusyAgent):
        self.agent = agent

    async def chat_stream(self, **kwargs):
        async for chunk in self.agent.astream():
            parsed = parse_sse_data_line(f"data: {json.dumps({**chunk, 'thread_id': THREAD})}")
            assert parsed is not None
            yield parsed

    async def aclose(self):
        return None


def _in_process(agent: _BusyAgent):
    return LocalAgentExecutor(agent)  # type: ignore[arg-type]


def _docker_relay(agent: _BusyAgent):
    return APIClientExecutor(_RelayClient(agent))  # type: ignore[arg-type]


@pytest.mark.parametrize("executor", [_in_process, _docker_relay], ids=["slim", "docker"])
@pytest.mark.parametrize("code", [THREAD_BUSY_ERROR_CODE, IMAGE_QUEUE_BUSY_ERROR_CODE])
def test_a_busy_turn_is_deferred_end_to_end_through_the_stream_bridge(
    tmp_path, alerts, bus, executor, code
):
    """The real ``_stream_live`` -> stream_and_collect chain, in process and
    over the worker's relay to the API (the path the 2026-11-23 alert took):
    the chunk's code reaches the fire path as ``RuntimeError.code``. Both
    busy refusals defer: the lock timeout, and a busy thread whose queue
    cannot carry the prompt's image attachments."""
    manager = TriggerManager(tmp_path)
    trigger = _add(manager)

    manager.fire_action_batch(trigger, _mail("a", "b"), executor(_BusyAgent(code)), USER)

    stored = _stored(tmp_path)
    assert [(p.event, p.attempts) for p in stored.failed_events] == [
        ({"subject": "a"}, 0),
        ({"subject": "b"}, 0),
    ]
    assert stored.action_failures == 0
    assert stored.busy_since is not None
    assert alerts == []
    # No task was opened for a turn that never ran, so there is nothing for
    # a client to render, close or mark unread.
    assert bus == []


def test_the_busy_text_without_the_code_is_still_a_failure(tmp_path, alerts, bus):
    """The code is the signal, never the wording: an uncoded error that
    happens to read "Thread is busy" is counted like any other failure."""
    manager = TriggerManager(tmp_path)
    trigger = _add(manager)

    manager.fire_action_batch(
        trigger, _mail("a", "b"), LocalAgentExecutor(_BusyAgent(code=None)), USER  # type: ignore[arg-type]
    )

    stored = _stored(tmp_path)
    assert stored.action_failures == 1
    assert [p.attempts for p in stored.failed_events] == [1, 1]
    assert stored.busy_since is None
    assert [kind for kind, _ in bus] == ["task_started", "task_completed"]
    assert bus[-1][1]["status"] == "error"


# ------------------------------------------------------------------
# Backward compatibility of the store
# ------------------------------------------------------------------


def test_a_store_written_before_the_busy_fields_existed_loads(tmp_path):
    manager = TriggerManager(tmp_path)
    _add(manager)
    path = tmp_path / "triggers" / f"{USER}.json"
    raw = json.loads(path.read_text())
    del raw["triggers"][0]["busy_since"]
    del raw["triggers"][0]["busy_alerted_at"]
    path.write_text(json.dumps(raw))

    loaded = TriggerManager(tmp_path).get_trigger(USER, "trig-1")
    assert loaded is not None
    assert loaded.busy_since is None and loaded.busy_alerted_at is None

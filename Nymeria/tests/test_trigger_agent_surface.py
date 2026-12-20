"""Agent-tool surface for triggers: does it tell the agent the truth about a
trigger the #264 policy stopped?

An auto-paused trigger keeps ``enabled=True``, so any view that renders only
that flag reports a trigger which cannot run as one that does. The agent
reads these strings and acts on them, so both the list and the detail view
have to say PAUSED.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nymeria.core.trigger_manager import (
    TriggerAction,
    TriggerDefinition,
    TriggerManager,
)
from nymeria.tools import triggers as trigger_tools

CONFIG = {"configurable": {"user_id": "owner", "thread_id": "thread-1"}}


@pytest.fixture
def manager(tmp_path: Path, monkeypatch):
    mgr = TriggerManager(tmp_path)
    monkeypatch.setattr(trigger_tools, "_get_trigger_manager", lambda: mgr)
    return mgr


def _add(
    mgr: TriggerManager,
    *,
    paused: bool,
    enabled: bool = True,
    action_failures: int | None = None,
    consecutive_errors: int = 0,
    last_error: str | None = None,
    last_error_at: datetime | None = None,
) -> str:
    trigger = TriggerDefinition(
        id="trig1",
        name="Mail sweep",
        source_type="webhook",
        source_config={},
        action=TriggerAction(
            type="agent_prompt", config={"prompt_template": "Handle {message}"}
        ),
        thread_id="thread-1",
        enabled=enabled,
        health_status="failing" if paused else "healthy",
        action_failures=(5 if paused else 0)
        if action_failures is None
        else action_failures,
        consecutive_errors=consecutive_errors,
        last_error=last_error,
        last_error_at=last_error_at,
        auto_paused_at=(
            datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc) if paused else None
        ),
    )
    with mgr.atomic_update("owner") as store:
        store.triggers.append(trigger)
    return trigger.id


def test_listing_reports_a_paused_trigger_as_paused_not_on(manager):
    _add(manager, paused=True)

    out = trigger_tools._trigger_list(config=CONFIG)

    assert "PAUSED" in out
    assert "| ON |" not in out and "] ON " not in out
    assert "5 failed action" in out
    assert 'action="resume"' in out  # the agent is told how to undo it


def test_listing_still_reports_a_running_trigger_as_on(manager):
    _add(manager, paused=False)

    out = trigger_tools._trigger_list(config=CONFIG)

    assert "ON" in out
    assert "PAUSED" not in out


def test_detail_reports_a_paused_trigger_as_paused_not_enabled(manager):
    _add(manager, paused=True)

    out = trigger_tools._trigger_inspect(
        trigger_id="trig1", action="detail", limit=10, config=CONFIG
    )

    assert "Status: PAUSED" in out
    assert "Status: ENABLED" not in out
    assert "Auto-paused" in out
    assert "still enabled" in out  # names the flag that is misleading on its own


def test_detail_names_the_plane_of_each_failure_counter(manager):
    """The two counters must not read as a contradiction.

    ``action_failures`` (what auto-paused it) and ``consecutive_errors``
    (polling) count different planes, so a paused trigger legitimately shows
    "5 failed actions" beside a source counter of 0. Unlabelled, that reads
    as a bug: a live probe reported it as one.
    """
    _add(
        manager,
        paused=True,
        consecutive_errors=0,
        last_error="boom",
        last_error_at=datetime(2026, 8, 31, 9, 0, tzinfo=timezone.utc),
    )

    out = trigger_tools._trigger_inspect(
        trigger_id="trig1", action="detail", limit=10, config=CONFIG
    )

    assert "Consecutive source errors: 0" in out
    assert "Consecutive errors:" not in out.replace("Consecutive source errors:", "")


def test_detail_omits_the_timestamp_when_the_error_has_none(manager):
    _add(manager, paused=True, last_error="boom", last_error_at=None)

    out = trigger_tools._trigger_inspect(
        trigger_id="trig1", action="detail", limit=10, config=CONFIG
    )

    assert "Last error: boom" in out
    assert "(?)" not in out


def test_detail_shows_action_failures_before_they_reach_the_pause_threshold(manager):
    """A trigger part-way to auto-pause has to say so, with the threshold.

    Without this the only visible failure counter is the SOURCE one, which
    stays 0, so a trigger three action failures deep looks perfectly healthy
    right up until it stops.
    """
    _add(manager, paused=False, action_failures=3)

    out = trigger_tools._trigger_inspect(
        trigger_id="trig1", action="detail", limit=10, config=CONFIG
    )

    assert "Action failures: 3" in out
    assert "auto-pauses at 5" in out
    assert "Auto-paused" not in out  # it has NOT been paused


def test_detail_stays_quiet_about_action_failures_on_a_clean_trigger(manager):
    _add(manager, paused=False)

    out = trigger_tools._trigger_inspect(
        trigger_id="trig1", action="detail", limit=10, config=CONFIG
    )

    assert "Action failures" not in out


def test_resume_action_clears_the_pause(manager):
    _add(manager, paused=True)

    out = trigger_tools._trigger_resume(trigger_id="trig1", config=CONFIG)

    assert out.startswith("[Success]")
    assert "5 failed action" in out
    stored = manager.get_trigger("owner", "trig1")
    assert stored is not None
    assert stored.auto_paused_at is None
    assert stored.action_failures == 0
    assert stored.health_status == "healthy"


def test_resume_warns_when_the_trigger_is_also_disabled(manager):
    _add(manager, paused=True, enabled=False)

    out = trigger_tools._trigger_resume(trigger_id="trig1", config=CONFIG)

    assert out.startswith("[Success]")
    assert "DISABLED" in out  # resuming did not make it run


def test_resume_reports_an_unknown_trigger(manager):
    out = trigger_tools._trigger_resume(trigger_id="nope", config=CONFIG)

    assert out.startswith("[Error]")
    assert "not found" in out


def test_trigger_config_rejects_resume_without_an_id(manager):
    out = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="resume", config=CONFIG
    )

    assert out.startswith("[Error]")
    assert "trigger_id" in out


# --- #411: create_todo on the tool surface ---------------------------------


def test_update_refuses_swapping_in_create_todo_without_a_task_template(manager):
    """The create path already demanded a task_template; an update that swaps
    the action in slipped past it, and the fire then filed a placeholder
    "Triggered: <name>" TODO."""
    trigger_id = _add(manager, paused=False)

    out = trigger_tools.trigger_config.func(  # type: ignore[attr-defined]
        action="update",
        trigger_id=trigger_id,
        action_type="create_todo",
        action_config={"scheduled_for": "2026-11-01T09:00:00+00:00"},
        config=CONFIG,
    )

    assert out.startswith("[Error]")
    assert "task_template" in out
    stored = manager.get_trigger("owner", trigger_id)
    assert stored is not None
    assert stored.action.type == "agent_prompt"


def test_dry_run_renders_the_notes_template_alongside_the_task(manager):
    trigger = TriggerDefinition(
        id="trig2",
        name="Mail sweep",
        source_type="webhook",
        source_config={},
        action=TriggerAction(
            type="create_todo",
            config={
                "task_template": "Review {trigger_name}",
                "notes_template": "Filed by trigger {trigger_id}",
            },
        ),
        thread_id="thread-1",
        created_by="user",
        state={"trigger_id": "trig2"},
    )
    with manager.atomic_update("owner") as store:
        store.triggers.append(trigger)

    out = trigger_tools.trigger_info.func(  # type: ignore[attr-defined]
        action="test", trigger_id="trig2", config=CONFIG
    )

    assert "Review Mail sweep" in out
    assert "Notes: Filed by trigger trig2" in out
    assert "Target thread: thread-1" in out


# --- kit correction pass (2026-11-27): the tool tells the truth by itself ---


def _add_poll(mgr: TriggerManager) -> str:
    trigger = TriggerDefinition(
        id="poll1",
        name="Status watch",
        source_type="http_poll",
        source_config={
            "url": "https://status.example.com/api",
            "fire_on": "contains",
            "contains_text": "down",
        },
        action=TriggerAction(
            type="notify", config={"message_template": "Status: {status_code}"}
        ),
        thread_id="thread-1",
    )
    with mgr.atomic_update("owner") as store:
        store.triggers.append(trigger)
    return trigger.id


def test_update_refuses_a_source_config_that_drops_a_required_field(manager):
    """source_config replaces the stored dict whole. An agent that sends only
    the field it wants changed would otherwise store a config with no URL."""
    _add_poll(manager)

    out = trigger_tools.trigger_config.func(
        action="update",
        trigger_id="poll1",
        source_config={"fire_on": "always"},
        config=CONFIG,
    )

    assert out.startswith("[Error]"), out
    assert "url" in out
    assert "replaces the whole stored config" in out
    stored = manager.get_trigger("owner", "poll1")
    assert stored is not None
    assert stored.source_config["url"] == "https://status.example.com/api"
    assert stored.source_config["fire_on"] == "contains"


def test_update_accepts_a_complete_source_config(manager):
    _add_poll(manager)

    out = trigger_tools.trigger_config.func(
        action="update",
        trigger_id="poll1",
        source_config={"url": "https://status.example.com/v2", "fire_on": "change"},
        config=CONFIG,
    )

    assert out.startswith("[Success]"), out
    stored = manager.get_trigger("owner", "poll1")
    assert stored is not None
    assert stored.source_config == {
        "url": "https://status.example.com/v2",
        "fire_on": "change",
    }


@pytest.mark.parametrize("action", ["create", "update"])
def test_http_poll_refuses_a_fire_on_value_its_poll_loop_has_no_branch_for(
    manager, action
):
    """A trigger stored with an unknown fire_on was accepted and then never
    fired. The refusal names the real choices."""
    _add_poll(manager)
    bad = {"url": "https://status.example.com/api", "fire_on": "status_changed"}

    if action == "create":
        out = trigger_tools.trigger_config.func(
            action="create",
            name="Bad poll",
            source_type="http_poll",
            action_type="notify",
            action_config={"message_template": "x"},
            source_config=bad,
            config=CONFIG,
        )
    else:
        out = trigger_tools.trigger_config.func(
            action="update", trigger_id="poll1", source_config=bad, config=CONFIG
        )

    assert out.startswith("[Error]"), out
    # The whole list, in one piece: a per-word check would be satisfied by the
    # echoed bad value ("status_changed" contains "change").
    assert "fire_on must be one of change, status_code, contains, always" in out
    assert [t.id for t in manager.get_triggers("owner")] == ["poll1"]
    assert manager.get_trigger("owner", "poll1").source_config["fire_on"] == "contains"


@pytest.mark.parametrize("action", ["create", "update"])
def test_an_unknown_action_type_is_refused_in_plain_words(manager, action):
    _add_poll(manager)
    if action == "create":
        out = trigger_tools.trigger_config.func(
            action="create",
            name="Mail me",
            source_type="http_poll",
            action_type="email_me",
            action_config={"message_template": "x"},
            source_config={"url": "https://status.example.com/api"},
            config=CONFIG,
        )
    else:
        out = trigger_tools.trigger_config.func(
            action="update",
            trigger_id="poll1",
            action_type="email_me",
            action_config={"message_template": "x"},
            config=CONFIG,
        )

    assert out.startswith("[Error]"), out
    assert "action_type must be one of agent_prompt, notify, create_todo, run_workflow" in out
    assert [t.id for t in manager.get_triggers("owner")] == ["poll1"]
    assert manager.get_trigger("owner", "poll1").action.type == "notify"


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("extra", [{}, {"contains_text": ""}])
def test_http_poll_refuses_contains_with_nothing_to_look_for(manager, action, extra):
    """fire_on="contains" with no text is never true in the poll loop, so it
    was accepted and never fired, like an unknown fire_on."""
    _add_poll(manager)
    bad = {"url": "https://status.example.com/api", "fire_on": "contains", **extra}

    if action == "create":
        out = trigger_tools.trigger_config.func(
            action="create",
            name="Bad poll",
            source_type="http_poll",
            action_type="notify",
            action_config={"message_template": "x"},
            source_config=bad,
            config=CONFIG,
        )
    else:
        out = trigger_tools.trigger_config.func(
            action="update", trigger_id="poll1", source_config=bad, config=CONFIG
        )

    assert out.startswith("[Error]"), out
    assert "contains_text" in out
    assert [t.id for t in manager.get_triggers("owner")] == ["poll1"]
    assert manager.get_trigger("owner", "poll1").source_config["contains_text"] == "down"


def _add_prompt_trigger(mgr: TriggerManager) -> str:
    trigger = TriggerDefinition(
        id="feed1",
        name="Release feed",
        source_type="rss",
        source_config={"url": "https://example.com/feed.xml"},
        action=TriggerAction(
            type="agent_prompt", config={"prompt_template": "New item: {title}"}
        ),
        thread_id="thread-1",
    )
    with mgr.atomic_update("owner") as store:
        store.triggers.append(trigger)
    return trigger.id


@pytest.mark.parametrize(
    "new_type, needs",
    [("notify", "message_template"), ("agent_prompt", "prompt_template")],
)
def test_update_refuses_a_new_action_type_that_inherits_the_wrong_config(
    manager, new_type, needs
):
    """Changing only action_type keeps the stored config of the OLD type. A
    trigger switched to notify that way used to be saved and then send the
    placeholder "Trigger X fired." on every fire."""
    if new_type == "notify":
        _add_prompt_trigger(manager)
        trigger_id = "feed1"
    else:
        _add_poll(manager)  # a notify trigger
        trigger_id = "poll1"
    before = manager.get_trigger("owner", trigger_id)
    assert before is not None

    out = trigger_tools.trigger_config.func(
        action="update", trigger_id=trigger_id, action_type=new_type, config=CONFIG
    )

    assert out.startswith("[Error]"), out
    assert needs in out
    assert "complete action_config" in out
    after = manager.get_trigger("owner", trigger_id)
    assert after is not None
    assert after.action.type == before.action.type
    assert after.action.config == before.action.config


def test_update_swaps_the_action_when_the_new_config_comes_with_it(manager):
    _add_prompt_trigger(manager)

    out = trigger_tools.trigger_config.func(
        action="update",
        trigger_id="feed1",
        action_type="notify",
        action_config={"message_template": "Posted: {title}"},
        config=CONFIG,
    )

    assert not out.startswith("[Error]"), out
    stored = manager.get_trigger("owner", "feed1")
    assert stored is not None
    assert stored.action.type == "notify"
    assert stored.action.config == {"message_template": "Posted: {title}"}


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize(
    "bad_condition",
    [
        {"field": "title", "operator": "includes", "value": "release"},
        {"field": "count", "operator": "gt", "value": 5},
    ],
    ids=["unknown-operator", "numeric-value"],
)
def test_a_malformed_condition_is_an_error_string_not_an_exception(
    manager, action, bad_condition
):
    """The model reads tool results, not tracebacks: an operator outside the
    set or a number where a string belongs must come back as an [Error] that
    names the accepted shape."""
    _add_prompt_trigger(manager)
    if action == "create":
        out = trigger_tools.trigger_config.func(
            action="create",
            name="Second feed",
            source_type="rss",
            source_config={"url": "https://example.com/other.xml"},
            action_type="notify",
            action_config={"message_template": "{title}"},
            conditions=[bad_condition],
            config=CONFIG,
        )
    else:
        out = trigger_tools.trigger_config.func(
            action="update", trigger_id="feed1", conditions=[bad_condition], config=CONFIG
        )

    assert out.startswith("[Error]: Invalid conditions"), out
    assert "matches_regex" in out and "a string" in out
    names = sorted(t.name for t in manager.get_triggers("owner"))
    assert names == ["Release feed"]
    stored = manager.get_trigger("owner", "feed1")
    assert stored is not None and stored.conditions == []


def test_sources_listing_tells_a_webhook_author_where_its_fields_come_from():
    """The webhook's event is whatever the sender posts, so its declared
    template variables say almost nothing; the listing has to say the body's
    keys are the fields, and how the secret travels."""
    out = trigger_tools.trigger_info.func(action="sources", config=CONFIG)
    webhook = out.split("## webhook", 1)[1].split("\n## ", 1)[0]
    assert "keys of the JSON body" in webhook
    assert "`secret` query parameter" in webhook


def test_sources_listing_warns_which_http_poll_modes_fire_on_every_poll():
    out = trigger_tools.trigger_info.func(action="sources", config=CONFIG)
    poll = out.split("## http_poll", 1)[1].split("\n## ", 1)[0]
    fire_on = next(line for line in poll.splitlines() if "- fire_on" in line)
    assert "fire on every poll" in fire_on and "cooldown_seconds" in fire_on
    assert "WHOLE body" in fire_on


def test_sources_listing_prints_the_allowed_values_of_a_choice_field():
    out = trigger_tools.trigger_info.func(action="sources", config=CONFIG)

    fire_on_line = next(line for line in out.splitlines() if "- fire_on" in line)
    assert "[one of: change, status_code, contains, always]" in fire_on_line


def test_sources_listing_calls_only_a_validated_choice_a_closed_set():
    """A mail folder also takes a custom folder name and nothing checks an
    HTTP method, so listing those as "one of" would have the agent refuse a
    request the source supports."""
    out = trigger_tools.trigger_info.func(action="sources", config=CONFIG)

    folder = next(line for line in out.splitlines() if "- folder" in line)
    assert "[common values: inbox," in folder and "one of" not in folder
    poll = out.split("## http_poll", 1)[1].split("\n## ", 1)[0]
    method = next(line for line in poll.splitlines() if "- method" in line)
    assert "[common values: GET, POST, HEAD]" in method and "one of" not in method


def test_trigger_config_description_stands_alone():
    """The tool is bindable without the trigger-management kit body, so the
    contract lives here (the tools and kits co-design rule 1)."""
    description = " ".join(trigger_tools.trigger_config.description.split())

    # every action type that the tool accepts is named with its config shape
    for action_type in ("agent_prompt", "notify", "create_todo", "run_workflow"):
        assert f'"{action_type}"' in description
    assert '"workflow_id"' in description
    # the condition object and its whole operator set
    from typing import get_args

    from nymeria.core.conditions import ConditionOperator

    # Whole words, and only inside the operator sentence: a plain substring
    # test over the description finds "contains", "lt" and "lte" in unrelated
    # prose even with the operator list deleted.
    operator_sentence = description.split("operator is one of", 1)[1].split(";", 1)[0]
    named = set(re.findall(r"[a-z_]+", operator_sentence))
    assert set(get_args(ConditionOperator)) <= named, operator_sentence
    assert '"field"' in description and '"value"' in description
    # no clock source exists: the description must route clock work away
    assert "nym_todo" in description
    assert "no clock or schedule source" in description
    # where a trigger lands, and that an update replaces the source config
    assert "binds to the thread it is created from" in description
    assert "REPLACES the whole stored config" in description


# --- the tool stores only what the store can load ---------------------------


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"name": "n" * 201}, "name: String should have at most 200 characters"),
        ({"name": "   "}, "name: cannot be blank"),
        ({"cooldown_seconds": -5}, "cooldown_seconds: Input should be greater than or equal to 0"),
    ],
    ids=["name-too-long", "name-blank", "cooldown-negative"],
)
def test_update_refuses_a_value_the_store_could_not_load(manager, tmp_path, change, expected):
    """Assignment does not validate, and the store validates the whole file
    on load: one bad value quarantined every trigger the user had."""
    _add(manager, paused=False)

    out = trigger_tools.trigger_config.func(
        action="update", trigger_id="trig1", config=CONFIG, **change
    )

    assert out.startswith("[Error]: Invalid trigger:"), out
    assert expected in out
    assert "nnnnnnnnnn" not in out
    [stored] = TriggerManager(tmp_path).get_triggers("owner")
    assert (stored.name, stored.cooldown_seconds) == ("Mail sweep", 0)


def test_create_refuses_a_name_the_store_could_not_load(manager, tmp_path):
    out = trigger_tools.trigger_config.func(
        action="create",
        name="n" * 201,
        source_type="webhook",
        source_config={"secret": "s3cret-value"},
        action_type="notify",
        action_config={"message_template": "{message}"},
        config=CONFIG,
    )

    assert out.startswith("[Error]: Invalid trigger:"), out
    assert "name: String should have at most 200 characters" in out
    assert TriggerManager(tmp_path).get_triggers("owner") == []

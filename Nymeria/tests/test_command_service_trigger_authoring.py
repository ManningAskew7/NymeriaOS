"""``/triggers create``, ``/triggers edit`` and ``/triggers test``: the
terminal client's old wrappers over ``POST /triggers``, ``PATCH
/triggers/{id}`` and ``POST /triggers/{id}/test``, now server commands.

Every test runs the real command service against a real ``TriggerManager``
over a temp dir, through the real client doors: in process (the API's own
command path, ``CommandBackendClient``) and over HTTP (``CommandHttpClient``
against the real trigger routes). The assertions read what was STORED, not
only what was said, and each refusal is paired with the owner succeeding
through the same harness so it cannot pass for an incidental reason.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import httpx
import pytest

from cli_fixtures import run
from nymeria.core.command_service import (
    CommandBackendClient,
    CommandContext,
    CommandHttpClient,
    CommandService,
    _CommandBackendUser,
)
from nymeria.core.trigger_manager import TriggerAction, TriggerDefinition, TriggerManager

ALICE_THREAD = "alice-thread"
BOB_THREAD = "bob-thread"
SECRET = "s3cret-hmac-key"


class _Accounts:
    """The thread_owners semantics the doors consult: claim is first-writer-
    wins, the owner read never inserts."""

    def __init__(self) -> None:
        self.owners = {ALICE_THREAD: "alice", BOB_THREAD: "bob"}

    def claim_thread(self, thread_id: str, user_id: str) -> str:
        return self.owners.setdefault(thread_id, user_id)

    def get_thread_owner(self, thread_id: str) -> str | None:
        return self.owners.get(thread_id)


@pytest.fixture
def world(monkeypatch, tmp_path):
    manager = TriggerManager(tmp_path)
    monkeypatch.setattr("nymeria.tools.triggers._get_trigger_manager", lambda: manager)
    titled: list[tuple[str, str, str]] = []
    agent = SimpleNamespace(
        accounts_repo=_Accounts(),
        thread_metadata_manager=SimpleNamespace(
            upsert_thread=lambda user_id, thread_id, **kw: titled.append(
                (user_id, thread_id, kw.get("title", ""))
            )
        ),
    )
    return SimpleNamespace(manager=manager, agent=agent, titled=titled, data_dir=tmp_path)


def _as(
    world,
    user_id: str,
    command: str,
    *,
    thread_id: str = ALICE_THREAD,
    actor: Literal["user", "agent"] = "user",
    surface: str = "cli",
    chat_private: bool | None = None,
    admin: bool = False,
):
    client = CommandBackendClient(
        world.agent, user=_CommandBackendUser(id=user_id, role="admin" if admin else "user")
    )
    ctx = CommandContext(
        user_id=user_id,
        thread_id=thread_id,
        actor=actor,
        surface=surface,  # type: ignore[arg-type]
        is_admin=admin,
        chat_private=chat_private,
    )
    return run(CommandService().execute(ctx, command, api=client))


def _store(world, user_id: str = "alice") -> list[TriggerDefinition]:
    return world.manager.get_triggers(user_id)


def _seed(world, *, user_id: str = "alice", trigger_id: str = "trig1", **overrides):
    trigger = TriggerDefinition(
        id=trigger_id,
        name=overrides.pop("name", "Mail sweep"),
        source_type="webhook",
        source_config={"secret": SECRET},
        action=overrides.pop(
            "action",
            TriggerAction(type="agent_prompt", config={"prompt_template": "Handle {message}"}),
        ),
        thread_id=overrides.pop("thread_id", ALICE_THREAD),
        created_by="user",
        **overrides,
    )
    with world.manager.atomic_update(user_id) as store:
        store.triggers.append(trigger)
    return trigger


# -- /triggers create ---------------------------------------------------------


def test_create_stores_a_webhook_trigger_owned_by_the_caller(world):
    result = _as(
        world,
        "alice",
        f'/triggers create Deploy alert --secret {SECRET} --text "Deploy event: {{message}}" '
        "--cooldown 30",
    )

    assert result.success is True, result.markdown
    [trigger] = _store(world)
    assert trigger.name == "Deploy alert"
    assert trigger.source_type == "webhook"
    assert trigger.source_config == {"secret": SECRET}
    assert trigger.action.type == "agent_prompt"
    assert trigger.action.config == {"prompt_template": "Deploy event: {message}"}
    assert trigger.cooldown_seconds == 30
    assert trigger.enabled is True
    assert trigger.created_by == "user"
    assert world.manager.get_triggers("bob") == []
    # Its own thread, titled for the trigger, like the REST create.
    assert world.titled == [("alice", trigger.thread_id, "Trigger: Deploy alert")]
    assert f"Created trigger `{trigger.id}` (Deploy alert)" in result.markdown
    assert f"POST /triggers/fire/{trigger.id}?secret=" in result.markdown
    # The reply may be relayed to a chat: it never carries the secret.
    assert SECRET not in result.markdown


def test_create_without_a_secret_is_refused_by_the_webhook_source(world):
    """The client wrapper defaulted the secret to `change-me`; the command
    has no default, so the source's own validation answers."""
    result = _as(world, "alice", "/triggers create Open door")

    assert result.success is False
    assert "secret" in result.markdown
    assert _store(world) == []


def test_create_binds_to_the_current_thread_when_asked(world):
    result = _as(world, "alice", f"/triggers create Ping --secret {SECRET} --thread current")

    assert result.success is True, result.markdown
    [trigger] = _store(world)
    assert trigger.thread_id == ALICE_THREAD
    assert world.titled == []  # a bound trigger does not retitle the thread
    assert f"fires into thread `{ALICE_THREAD}`" in result.markdown


def test_create_refuses_to_bind_another_users_thread(world):
    result = _as(world, "alice", f"/triggers create Hijack --secret {SECRET} --thread {BOB_THREAD}")

    assert result.success is False
    assert f"Thread '{BOB_THREAD}' not found, or not one you can bind a trigger to." in result.markdown
    assert _store(world) == []
    assert world.manager.get_triggers("bob") == []


def test_create_claims_an_ownerless_thread_for_the_writer(world):
    """A bound create is a write: it takes the thread on first touch (TOFU),
    so the next user cannot bind into it."""
    assert _as(world, "alice", f"/triggers create A --secret {SECRET} --thread fresh-1").success
    assert world.agent.accounts_repo.owners["fresh-1"] == "alice"

    refused = _as(world, "bob", f"/triggers create B --secret {SECRET} --thread fresh-1")
    assert refused.success is False
    assert world.manager.get_triggers("bob") == []


def test_create_notify_and_todo_actions_fill_their_own_template_key(world):
    notify = _as(
        world, "alice", f'/triggers create N --secret {SECRET} --action notify --text "Got {{status}}"'
    )
    todo = _as(
        world,
        "alice",
        f'/triggers create T --secret {SECRET} --action create_todo --text "Review {{message}}"',
    )

    assert notify.success is True, notify.markdown
    assert todo.success is True, todo.markdown
    by_name = {trigger.name: trigger for trigger in _store(world)}
    assert by_name["N"].action.config == {"message_template": "Got {status}"}
    assert by_name["T"].action.config == {"task_template": "Review {message}"}


def test_create_refuses_a_workflow_action_without_its_binding(world):
    with_text = _as(
        world, "alice", f'/triggers create W --secret {SECRET} --action run_workflow --text "x"'
    )
    unbound = _as(world, "alice", f"/triggers create W --secret {SECRET} --action run_workflow")

    assert with_text.success is False
    assert "--text does not apply to run_workflow" in with_text.markdown
    assert unbound.success is False
    assert "workflow_id" in unbound.markdown
    assert _store(world) == []


def test_create_reads_quoted_json_and_refuses_broken_json_without_echoing_it(world):
    ok = _as(
        world,
        "alice",
        "/triggers create Hook --source-config '{\"secret\": \"from-json\"}' "
        "--action-config '{\"prompt_template\": \"Seen {message}\"}'",
    )
    broken = _as(world, "alice", "/triggers create Bad --source-config '{\"secret\": \"leak-me\"'")

    assert ok.success is True, ok.markdown
    [trigger] = _store(world)
    assert trigger.source_config == {"secret": "from-json"}
    assert trigger.action.config == {"prompt_template": "Seen {message}"}
    assert broken.success is False
    assert "--source-config is not valid JSON" in broken.markdown
    assert "leak-me" not in broken.markdown
    assert [t.name for t in _store(world)] == ["Hook"]


def test_the_in_process_door_stores_the_conditions_a_create_carries(world):
    """The door's create takes the REST body whole (the commands do not set
    conditions yet); the conditions are stored and a dry run applies them."""
    client = CommandBackendClient(world.agent, user=_CommandBackendUser(id="alice", role="user"))

    created = run(
        client.create_trigger(
            "alice",
            {
                "name": "Failures only",
                "source_type": "webhook",
                "source_config": {"secret": SECRET},
                "action_type": "notify",
                "action_config": {"message_template": "{status}"},
                "conditions": [{"field": "status", "operator": "equals", "value": "failed"}],
            },
        )
    )

    [trigger] = _store(world)
    assert created["id"] == trigger.id
    assert [(c.field, c.operator, c.value) for c in trigger.conditions] == [
        ("status", "equals", "failed")
    ]
    tested = _as(world, "alice", f"/triggers test {trigger.id}")
    assert "Conditions: would BLOCK this sample event" in tested.markdown


def test_triggers_add_is_the_old_spelling_of_create(world):
    result = _as(world, "alice", f"/triggers add Deploy alert --secret {SECRET}")

    assert result.success is True, result.markdown
    assert result.command == "triggers create"
    assert [t.name for t in _store(world)] == ["Deploy alert"]


def test_create_disabled_says_how_to_turn_it_on(world):
    result = _as(world, "alice", f"/triggers create Quiet --secret {SECRET} --disabled")

    assert result.success is True, result.markdown
    [trigger] = _store(world)
    assert trigger.enabled is False
    assert f"`/triggers enable {trigger.id}`" in result.markdown


def test_authoring_lines_are_marked_as_carrying_a_secret(world):
    """A webhook secret rides the typed line, so the result says so: surfaces
    scrub such a message where they can and never log its arguments, and the
    chat door refuses the line instead of making it a model turn."""
    _seed(world)

    created = _as(world, "alice", f"/triggers create Hook --secret {SECRET}")
    edited = _as(world, "alice", "/triggers edit trig1 source_config='{\"secret\": \"rotated\"}'")
    listed = _as(world, "alice", "/triggers list")

    assert created.success is True and edited.success is True
    assert (created.data or {}).get("sensitive_input") is True
    assert (edited.data or {}).get("sensitive_input") is True
    assert not (listed.data or {}).get("sensitive_input")


def test_a_secret_is_only_for_a_webhook_source(world):
    """Only the webhook source masks a `secret` key on every read; any other
    source would keep it in clear and show it back in `/triggers list`."""
    refused = _as(world, "alice", "/triggers create Feed --source rss --secret hunter2-key")

    assert refused.success is False
    assert "--secret is for webhook triggers" in refused.markdown
    assert "hunter2" not in refused.markdown
    assert _store(world) == []


# -- a secret typed in a shared chat ------------------------------------------

# Two ways a chat is shared: the bot says so (a Telegram group), or a chat
# surface sends no verdict and the thread is a guild channel's.
_SHARED_CHATS = [
    pytest.param({"surface": "telegram", "chat_private": False}, id="bot-says-group"),
    pytest.param(
        {"surface": "discord", "thread_id": "discord_111_222"}, id="guild-channel-no-verdict"
    ),
]


@pytest.mark.parametrize("where", _SHARED_CHATS)
@pytest.mark.parametrize(
    "command",
    [
        "/triggers create Hook --secret hunter2-key",
        "/triggers create Hook --source-config '{\"secret\": \"hunter2-key\"}'",
        "/triggers edit trig1 source_config='{\"secret\": \"hunter2-key\"}'",
    ],
    ids=["create-secret", "create-source-config", "edit-source-config"],
)
def test_a_secret_typed_in_a_shared_chat_is_refused_and_nothing_is_saved(world, where, command):
    _seed(world)

    result = _as(world, "alice", command, **where)

    assert result.success is False
    assert "This chat is shared, so nothing was saved." in result.markdown
    assert "choose a new one" in result.markdown
    assert "hunter2" not in result.markdown
    [trigger] = _store(world)
    assert trigger.name == "Mail sweep"
    assert trigger.source_config == {"secret": SECRET}


@pytest.mark.parametrize(
    "where",
    [
        pytest.param({"surface": "telegram", "chat_private": True}, id="telegram-dm"),
        # A Discord slash command answers ephemerally: the bot sends
        # chat_private=True even from a guild channel.
        pytest.param(
            {"surface": "discord", "thread_id": "discord_111_222", "chat_private": True},
            id="discord-slash",
        ),
    ],
)
def test_a_secret_in_a_private_chat_is_saved(world, where):
    _seed(world)

    created = _as(world, "alice", "/triggers create Hook --secret fresh-key-1", **where)
    edited = _as(
        world, "alice", "/triggers edit trig1 source_config='{\"secret\": \"rotated-1\"}'", **where
    )

    assert created.success is True, created.markdown
    assert edited.success is True, edited.markdown
    by_name = {trigger.name: trigger for trigger in _store(world)}
    assert by_name["Hook"].source_config == {"secret": "fresh-key-1"}
    assert by_name["Mail sweep"].source_config == {"secret": "rotated-1"}


def test_a_shared_chat_still_edits_fields_that_carry_no_secret(world):
    _seed(world)

    result = _as(
        world,
        "alice",
        '/triggers edit trig1 name="Deploy alert" cooldown=5',
        surface="telegram",
        chat_private=False,
    )

    assert result.success is True, result.markdown
    trigger = world.manager.get_trigger("alice", "trig1")
    assert (trigger.name, trigger.cooldown_seconds) == ("Deploy alert", 5)


# -- /triggers edit -----------------------------------------------------------


def test_edit_changes_the_named_fields_and_nothing_else(world):
    _seed(world)

    result = _as(
        world,
        "alice",
        "/triggers edit trig1 name=\"Deploy alert\" cooldown=60 enabled=off "
        "action_config='{\"prompt_template\": \"Deploy: {message}\"}'",
    )

    assert result.success is True, result.markdown
    trigger = world.manager.get_trigger("alice", "trig1")
    assert trigger is not None
    assert trigger.name == "Deploy alert"
    assert trigger.cooldown_seconds == 60
    assert trigger.enabled is False
    assert trigger.action.config == {"prompt_template": "Deploy: {message}"}
    assert trigger.source_config == {"secret": SECRET}
    assert trigger.thread_id == ALICE_THREAD
    assert "Updated trigger `trig1`: name, cooldown, enabled, action_config." in result.markdown


def test_edit_repoints_to_a_thread_the_caller_owns(world):
    _seed(world, thread_id="old-thread")

    result = _as(world, "alice", "/triggers edit trig1 thread=current")

    assert result.success is True, result.markdown
    assert world.manager.get_trigger("alice", "trig1").thread_id == ALICE_THREAD
    assert f"It fires into thread `{ALICE_THREAD}`." in result.markdown


def test_edit_refuses_a_repoint_to_another_users_thread(world):
    _seed(world)

    result = _as(world, "alice", f"/triggers edit trig1 thread={BOB_THREAD}")

    assert result.success is False
    assert f"Thread '{BOB_THREAD}' not found, or not one you can bind a trigger to." in result.markdown
    assert world.manager.get_trigger("alice", "trig1").thread_id == ALICE_THREAD


def test_edit_of_another_users_trigger_answers_not_found(world):
    _seed(world)

    result = _as(world, "bob", "/triggers edit trig1 name=Mine", thread_id=BOB_THREAD)

    assert result.success is False
    assert "Trigger 'trig1' not found." in result.markdown
    assert world.manager.get_trigger("alice", "trig1").name == "Mail sweep"


def test_edit_refuses_bad_fields_without_quoting_them_back(world):
    """A source_config edit can carry the webhook secret, so a field that
    does not parse is never echoed: it may be a misplaced secret."""
    _seed(world)

    no_key = _as(world, "alice", "/triggers edit trig1 hunter2-secret")
    unknown = _as(world, "alice", "/triggers edit trig1 hunter2=x")
    bad_toggle = _as(world, "alice", "/triggers edit trig1 enabled=hunter2")

    for result in (no_key, unknown, bad_toggle):
        assert result.success is False
        assert "hunter2" not in result.markdown
    assert "one of them has no `=`" in no_key.markdown
    assert "Editable: action_config, action_type, cooldown" in unknown.markdown
    assert world.manager.get_trigger("alice", "trig1").name == "Mail sweep"


def test_edit_refuses_an_empty_json_value_and_keeps_the_config(world):
    """`action_config=` (a forgotten value) is a mistake, not a request to
    wipe the config; emptying it is spelled out."""
    _seed(world)

    empty = _as(world, "alice", "/triggers edit trig1 action_config=")
    assert empty.success is False
    assert "action_config needs a JSON object; send action_config='{}' to empty it." in (
        empty.markdown
    )
    assert world.manager.get_trigger("alice", "trig1").action.config == {
        "prompt_template": "Handle {message}"
    }

    emptied = _as(world, "alice", "/triggers edit trig1 action_config='{}'")
    assert emptied.success is True, emptied.markdown
    assert world.manager.get_trigger("alice", "trig1").action.config == {}


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("name=" + "n" * 201, "name: String should have at most 200 characters"),
        ("name=", "name: String should have at least 1 character"),
        ('name="   "', "name: cannot be blank"),
        ("cooldown=-5", "Cooldown cannot be negative."),
    ],
    ids=["name-too-long", "name-empty", "name-blank", "cooldown-negative"],
)
def test_edit_refuses_a_value_the_store_could_not_load(world, field, expected):
    """A field the trigger definition would reject is refused before it is
    stored: the store validates the whole file on load, so one bad trigger
    would quarantine every trigger the user has."""
    _seed(world)
    _seed(world, trigger_id="trig2", name="Other")

    result = _as(world, "alice", f"/triggers edit trig1 {field}")

    assert result.success is False
    assert expected in result.markdown
    assert "nnnnnnnnnn" not in result.markdown  # the rejected value is not echoed
    reloaded = TriggerManager(world.data_dir)
    assert sorted(t.name for t in reloaded.get_triggers("alice")) == ["Mail sweep", "Other"]


def test_edit_keeps_a_secret_echoed_as_its_own_fingerprint(world):
    """The PATCH validation the command reuses: a source_config carrying the
    masked fingerprint of the stored secret means unchanged, so a config
    copied from `/triggers list` cannot overwrite the real credential."""
    from nymeria.triggers.sources import mask_secret_value

    _seed(world)
    masked = mask_secret_value(SECRET)

    result = _as(world, "alice", f"/triggers edit trig1 source_config='{{\"secret\": \"{masked}\"}}'")

    assert result.success is True, result.markdown
    assert world.manager.get_trigger("alice", "trig1").source_config == {"secret": SECRET}
    assert SECRET not in result.markdown


# -- /triggers test -----------------------------------------------------------


def test_test_renders_a_dry_run_and_fires_nothing(world):
    _seed(world)

    result = _as(world, "alice", "/triggers test trig1")

    assert result.success is True, result.markdown
    assert "Dry run of trigger `trig1` against a sample event; nothing fired." in result.markdown
    assert "Action: agent_prompt" in result.markdown
    assert f"Fires into thread: {ALICE_THREAD}" in result.markdown
    assert "Conditions: pass" in result.markdown
    assert "Handle Hello from webhook!" in result.markdown  # the source's sample event
    trigger = world.manager.get_trigger("alice", "trig1")
    assert trigger.fire_count == 0 and trigger.last_fired is None
    assert world.manager.get_executions("alice", "trig1") == []


def test_test_says_when_conditions_would_block_the_sample(world):
    from nymeria.core.trigger_manager import TriggerCondition

    _seed(
        world,
        conditions=[TriggerCondition(field="status", operator="equals", value="failed")],
    )

    result = _as(world, "alice", "/triggers test trig1")

    assert "Conditions: would BLOCK this sample event" in result.markdown


def test_test_of_an_unknown_or_foreign_trigger_answers_not_found(world):
    _seed(world)

    foreign = _as(world, "bob", "/triggers test trig1", thread_id=BOB_THREAD)
    unknown = _as(world, "alice", "/triggers test nope")

    assert foreign.success is False and "Trigger 'trig1' not found." in foreign.markdown
    assert "Handle" not in foreign.markdown
    assert unknown.success is False and "Trigger 'nope' not found." in unknown.markdown


# -- agent access -------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [f"/triggers create Sneaky --secret {SECRET}", "/triggers edit trig1 name=Sneaky"],
)
def test_an_agent_without_full_access_cannot_author_triggers(world, command):
    _seed(world)

    result = _as(world, "alice", command, actor="agent")

    assert result.success is False
    assert "needs full agent command access" in result.markdown
    assert [t.name for t in _store(world)] == ["Mail sweep"]


def test_a_full_access_agent_authors_triggers_recorded_as_its_own(world, monkeypatch):
    """An admin's agent with full command access on a private thread runs
    create and edit as its user would, and the trigger records that the
    agent wrote it (the trigger tool records the same)."""
    from nymeria.core import agent_command_access

    monkeypatch.setattr(
        agent_command_access,
        "_instance_settings",
        lambda: SimpleNamespace(
            agent_command_access="full",
            agent_command_access_threads=f"{ALICE_THREAD}=full",
        ),
    )

    created = _as(
        world,
        "alice",
        f'/triggers create Deploy alert --secret {SECRET} --thread current',
        actor="agent",
        surface="agent",
        admin=True,
    )
    assert created.success is True, created.markdown
    [trigger] = _store(world)
    assert trigger.created_by == "agent"
    assert trigger.thread_id == ALICE_THREAD

    edited = _as(
        world,
        "alice",
        f"/triggers edit {trigger.id} cooldown=90",
        actor="agent",
        surface="agent",
        admin=True,
    )
    assert edited.success is True, edited.markdown
    assert world.manager.get_trigger("alice", trigger.id).cooldown_seconds == 90


def test_an_agent_may_dry_run_a_trigger(world):
    _seed(world)

    result = _as(world, "alice", "/triggers test trig1", actor="agent")

    assert result.success is True, result.markdown
    assert "Handle Hello from webhook!" in result.markdown


# -- over HTTP (CommandHttpClient against the real trigger routes) -------------


@pytest.fixture
def http_as(tmp_path: Path, api_client_builder, monkeypatch):
    from tests.test_trigger_api_routes import _client

    client, alice_token, agent = _client(tmp_path, api_client_builder, monkeypatch)
    # The route test harness names its user `owner`; alice is ours.
    agent.accounts_repo.create_user("alice", "alice@example.com", "Alice")
    agent.accounts_repo.create_user("bob", "bob@example.com", "Bob")
    tokens = {
        "alice": agent.accounts_repo.issue_token("alice"),
        "bob": agent.accounts_repo.issue_token("bob"),
    }
    agent.accounts_repo.claim_thread(ALICE_THREAD, "alice")
    agent.accounts_repo.claim_thread(BOB_THREAD, "bob")

    def execute(user_id: str, command: str):
        async def go():
            http = CommandHttpClient("http://api.test", tokens[user_id], use_act_as=False)
            http._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://api.test"
            )
            try:
                # A private Telegram chat: a secret is refused in a shared
                # one (the shared-chat tests below).
                ctx = CommandContext(
                    user_id=user_id, thread_id=ALICE_THREAD if user_id == "alice" else BOB_THREAD,
                    actor="user", surface="telegram", is_admin=False, chat_private=True,
                )
                return await CommandService().execute(ctx, command, api=http)
            finally:
                await http.aclose()

        return run(go())

    return SimpleNamespace(execute=execute, manager=TriggerManager(tmp_path))


def test_over_http_create_edit_and_test_reach_the_routes(http_as):
    created = http_as.execute(
        "alice", f'/triggers create Deploy --secret {SECRET} --text "Deploy {{message}}" --thread current'
    )
    assert created.success is True, created.markdown
    [trigger] = http_as.manager.get_triggers("alice")
    assert trigger.thread_id == ALICE_THREAD
    assert trigger.action.config == {"prompt_template": "Deploy {message}"}

    edited = http_as.execute("alice", f"/triggers edit {trigger.id} cooldown=45")
    assert edited.success is True, edited.markdown
    assert http_as.manager.get_trigger("alice", trigger.id).cooldown_seconds == 45

    tested = http_as.execute("alice", f"/triggers test {trigger.id}")
    assert tested.success is True, tested.markdown
    assert "Deploy Hello from webhook!" in tested.markdown


def test_over_http_the_thread_gate_and_ownership_hold(http_as):
    hijack = http_as.execute(
        "alice", f"/triggers create Hijack --secret {SECRET} --thread {BOB_THREAD}"
    )
    assert hijack.success is False
    assert f"Thread '{BOB_THREAD}' not found" in hijack.markdown
    assert http_as.manager.get_triggers("alice") == []

    assert http_as.execute("alice", f"/triggers create Mine --secret {SECRET}").success
    [trigger] = http_as.manager.get_triggers("alice")
    repoint = http_as.execute("alice", f"/triggers edit {trigger.id} thread={BOB_THREAD}")
    assert repoint.success is False
    assert http_as.manager.get_trigger("alice", trigger.id).thread_id == trigger.thread_id

    foreign = http_as.execute("bob", f"/triggers edit {trigger.id} name=Stolen")
    assert foreign.success is False and f"Trigger '{trigger.id}' not found." in foreign.markdown
    assert http_as.execute("bob", f"/triggers test {trigger.id}").success is False
    assert http_as.manager.get_trigger("alice", trigger.id).name == "Mine"

"""``GET /overview``: what a client shows while no thread is open.

The property that matters most is the one a client cannot check for itself:
looking creates nothing. A thread exists from its first prompt or its first
changed setting, never from a client having been opened.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from nymeria import __version__
from nymeria.core.thread_config import ThreadConfig, ThreadLLMConfig
from nymeria.core.thread_lock_manager import ThreadLockManager
from nymeria.core.thread_starters import THREAD_STARTERS
from nymeria.core.time_utils import utc_now
from nymeria.core.todo_manager import TodoStatus
from nymeria.core.trigger_manager import TriggerAction
from tests.test_api_thread_overview import _client

DRAFT = "3f6d2f7e-0f0f-4d7b-9a53-6c2f4b1f9c11"


def _add_todo(agent, user_id: str, task: str, thread_id: str, **fields):
    with agent.todo_manager.atomic_update(user_id) as todos:
        item = todos.add_item(task, thread_id=thread_id, created_by="user", **fields)
        assert item is not None
        return item.id


def _add_trigger(agent, user_id: str, name: str, thread_id: str, *, enabled: bool = True) -> None:
    trigger = agent.trigger_manager.add_trigger(
        user_id=user_id,
        name=name,
        source_type="webhook",
        source_config={"secret": "test-secret"},
        action=TriggerAction(type="notify", config={}),
        thread_id=thread_id,
        enabled=enabled,
        created_by="user",
    )
    assert trigger is not None


def test_overview_of_an_account_with_no_threads(tmp_path: Path, api_client_builder):
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)

    response = client.get("/overview", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == {"version": __version__}
    assert body["llm"]["model"] == "gpt-5.5"
    assert body["llm"]["provider"] == "openai"
    assert body["tools"]["total_effective_count"] > 0
    assert body["skills"]["active_skill_kit_count"] == 1
    assert body["threads"] == {"total_count": 0, "working_count": 0, "active_count": 0}
    assert body["todos"]["active_count"] == 0
    assert body["triggers"]["enabled_count"] == 0
    assert body["user"] == {"id": "owner", "display_name": "Owner", "role": "user"}
    assert body["section_errors"] == {}
    # Looking created nothing.
    assert agent.accounts_repo.list_threads_for_user("owner") == []
    assert client.get("/threads", headers=headers).json()["threads"] == []


def test_overview_covers_every_thread_of_the_caller_and_nobody_elses(
    tmp_path: Path, api_client_builder
):
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.create_user("other", "other@example.com", "Other")
    for thread_id in ("mine-1", "mine-2", "mine-3"):
        agent.accounts_repo.claim_thread(thread_id, "owner")
    agent.accounts_repo.claim_thread("theirs", "other")
    now = utc_now()
    _add_todo(agent, "owner", "Later", "mine-1", scheduled_for=now + timedelta(hours=5))
    _add_todo(agent, "owner", "Soon", "mine-2", scheduled_for=now + timedelta(hours=1))
    _add_todo(agent, "owner", "Missed", "mine-1", scheduled_for=now - timedelta(hours=1))
    done = _add_todo(
        agent, "owner", "Finished", "mine-2", scheduled_for=now + timedelta(minutes=5)
    )
    with agent.todo_manager.atomic_update("owner") as todos:
        todos.update_item(done, status=TodoStatus.DONE)
    _add_todo(agent, "other", "Not yours", "theirs")
    _add_trigger(agent, "owner", "Inbox", "mine-1")
    _add_trigger(agent, "owner", "Paused", "mine-3", enabled=False)
    _add_trigger(agent, "other", "Private", "theirs")
    # A held lock is a turn at work; what a finished turn left behind is not.
    locks = agent._thread_locks = ThreadLockManager()
    for thread_id in ("mine-2", "theirs"):
        assert locks.get_lock(thread_id).acquire(blocking=False)
        locks.set_lock_info(thread_id, holder="chat")
    locks.set_lock_info("mine-1", holder="chat")

    body = client.get("/overview", headers=api_client_builder.auth(token)).json()

    assert body["threads"] == {"total_count": 3, "working_count": 1, "active_count": 1}
    assert body["todos"]["active_count"] == 3
    assert body["todos"]["done_count"] == 1
    assert body["todos"]["next_scheduled_item"]["task"] == "Soon"
    assert body["triggers"]["enabled_count"] == 1
    assert [item["name"] for item in body["triggers"]["triggers"]] == ["Inbox", "Paused"]
    assert "Not yours" not in str(body)
    assert "Private" not in str(body)


def test_overview_shows_the_defaults_not_some_threads_overrides(
    tmp_path: Path, api_client_builder
):
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.claim_thread("customised", "owner")
    agent.thread_config_manager.save_config(
        ThreadConfig(
            thread_id="customised",
            disabled_tools=["bash_execute"],
            llm_config=ThreadLLMConfig(provider="anthropic", model="claude-other"),
        )
    )
    body = client.get("/overview", headers=api_client_builder.auth(token)).json()

    thread = client.get(
        "/threads/customised/overview", headers=api_client_builder.auth(token)
    ).json()
    assert thread["llm"]["model"] == "claude-other", "the override is there to leak"
    assert body["llm"]["model"] == "gpt-5.5"
    assert body["tools"]["disabled_names"] == []


@pytest.mark.parametrize("path", ["/overview", f"/threads/{DRAFT}/overview"])
def test_a_users_own_key_is_part_of_what_a_new_thread_starts_with(
    tmp_path: Path, api_client_builder, path: str
):
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)
    agent.own_addresses = {"someone-else": "http://theirs.test/v1"}
    assert client.get(path, headers=headers).json()["llm"]["base_url_configured"] is False

    agent.own_addresses = {"owner": "http://mine.test/v1"}

    llm = client.get(path, headers=headers).json()["llm"]
    assert llm["base_url_configured"] is True
    assert llm["provider_label"] == "OpenAI compat"


def test_a_broken_section_is_named_and_the_rest_still_arrive(tmp_path: Path, api_client_builder):
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    agent.accounts_repo.claim_thread("mine", "owner")

    def broken(user_id: str):
        raise RuntimeError("todo store unreadable")

    agent.todo_manager.get_todos = broken

    response = client.get("/overview", headers=api_client_builder.auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["section_errors"] == {"todos": "todo store unreadable"}
    assert body["todos"]["active_count"] == 0
    assert body["threads"]["total_count"] == 1
    assert body["llm"]["model"] == "gpt-5.5"


def test_overview_needs_a_token(tmp_path: Path, api_client_builder):
    client, _agent, _settings, _token = _client(tmp_path, api_client_builder)

    assert client.get("/overview").status_code == 401


def test_starters_are_openings_a_user_can_finish(tmp_path: Path, api_client_builder):
    client, _agent, _settings, token = _client(tmp_path, api_client_builder)

    starters = client.get("/overview", headers=api_client_builder.auth(token)).json()["starters"]

    assert starters == [{"question": s.question, "prompt": s.prompt} for s in THREAD_STARTERS]
    assert len({s["question"] for s in starters}) == len(starters) > 1
    for starter in starters:
        # A question in the thread's voice, and a message left open: the client
        # puts the caret after it, so it ends ready for the next word.
        assert starter["question"].endswith("?"), starter
        assert starter["prompt"].endswith(" "), starter
        assert starter["prompt"].strip()[-1] not in ".?!", starter


def test_a_threads_overview_says_whether_it_has_started(tmp_path: Path, api_client_builder):
    """A client that only reserved an id learns when a command started it."""
    client, _agent, _settings, token = _client(tmp_path, api_client_builder)
    headers = api_client_builder.auth(token)

    def exists() -> bool:
        return client.get(f"/threads/{DRAFT}/overview", headers=headers).json()["thread"]["exists"]

    assert exists() is False
    # Every write to a thread claims it first; no metadata or config is needed.
    assert client.post(f"/threads/{DRAFT}/claim", headers=headers).status_code == 200
    assert exists() is True


@pytest.mark.parametrize("trace", ["title", "config", "todo", "trigger"])
def test_a_thread_with_no_owner_on_record_exists_by_what_was_written_to_it(
    tmp_path: Path, api_client_builder, trace: str
):
    """Threads older than the ownership index, or written to by a tool that
    never claimed them, are in the thread list, so they are threads here."""
    client, agent, _settings, token = _client(tmp_path, api_client_builder)
    if trace == "title":
        agent.thread_metadata_manager.upsert_thread("owner", DRAFT, title="Old one")
    elif trace == "config":
        agent.thread_config_manager.save_config(
            ThreadConfig(thread_id=DRAFT, disabled_tools=["bash_execute"])
        )
    elif trace == "todo":
        _add_todo(agent, "owner", "Look again", DRAFT)
    else:
        _add_trigger(agent, "owner", "Inbox", DRAFT)
    assert agent.accounts_repo.get_thread_owner(DRAFT) is None

    body = client.get(f"/threads/{DRAFT}/overview", headers=api_client_builder.auth(token)).json()

    assert body["thread"]["exists"] is True


@pytest.mark.parametrize(
    "path",
    [
        "/threads/{id}/overview",
        "/threads/{id}/config",
        "/threads/{id}/context",
        "/threads/{id}/status",
        "/threads/{id}/history",
        "/threads/{id}/metadata",
        "/threads/{id}/attachment_limits",
        "/threads/{id}/callable-tools",
        "/threads/{id}/chatapp/bindings",
        "/threads/{id}/notepad",
    ],
)
def test_reading_a_thread_that_has_not_started_does_not_start_it(
    path: str, tmp_path: Path, api_client_builder
):
    """A new-thread page shows a header and opens settings for an id it only
    reserved. None of the reads behind them may bring the thread into being."""
    client, agent, _settings, token = _client(tmp_path, api_client_builder)

    agent.get_conversation_history = lambda thread_id, **options: []

    response = client.get(path.format(id=DRAFT), headers=api_client_builder.auth(token))

    assert response.status_code == 200
    assert agent.accounts_repo.get_thread_owner(DRAFT) is None
    assert agent.thread_metadata_manager.get_thread("owner", DRAFT) is None
    assert agent.thread_config_manager.get_config(DRAFT) is None

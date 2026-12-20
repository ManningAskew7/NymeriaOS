"""``/thread history`` (alias ``/history``) and ``/tools search``: the
terminal client's old wrappers over ``GET /threads/{id}/history`` and
``GET /users/{id}/tools/search``, now server commands every surface answers.

Both run through the real client doors: in process (``CommandBackendClient``,
the API's own command path) and over HTTP (``CommandHttpClient`` against the
real routes). Each refusal is paired with the owner succeeding through the
same harness, so it cannot pass for an incidental reason.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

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

THREAD = "alice-thread"
INTERNAL = "[System: autonomous wake-up]"

_MESSAGES: list[dict[str, Any]] = [
    {"role": "user", "content": "first question about the launch"},
    {"role": "assistant", "content": "an early answer"},
    {"role": "user", "content": "check the calendar\nand the   mail"},
    {
        "role": "assistant",
        "content": [{"type": "text", "text": "Looking now."}],
        "tool_calls": [{"name": "calendar_list", "args": {}}, {"name": "gmail_search"}],
    },
    {"role": "tool", "content": "3 events"},
    {"role": "assistant", "content": "The launch moved to May. " + "x" * 400},
]


class _Accounts:
    def __init__(self) -> None:
        self.owners = {THREAD: "alice"}

    def claim_thread(self, thread_id: str, user_id: str) -> str:
        return self.owners.setdefault(thread_id, user_id)

    def get_thread_owner(self, thread_id: str) -> str | None:
        return self.owners.get(thread_id)


class _HistoryAgent:
    """The agent read the history door calls, filtering internal messages the
    way the real read does unless asked for them."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.accounts_repo = _Accounts()
        self.thread_config_manager = SimpleNamespace(get_config=lambda thread_id: None)
        self.messages = messages
        self.reads: list[dict[str, Any]] = []

    def get_conversation_history(self, thread_id: str, **flags: Any) -> list[dict[str, Any]]:
        self.reads.append({"thread_id": thread_id, **flags})
        internal = [{"role": "user", "content": INTERNAL}] if flags["include_internal"] else []
        return internal + list(self.messages)


def _history(
    agent: _HistoryAgent,
    user_id: str,
    command: str,
    *,
    thread_id: str = THREAD,
    actor: Literal["user", "agent"] = "user",
    surface: Literal["cli", "telegram"] = "cli",
    chat_private: bool | None = None,
):
    client = CommandBackendClient(agent, user=_CommandBackendUser(id=user_id, role="user"))
    ctx = CommandContext(
        user_id=user_id,
        thread_id=thread_id,
        actor=actor,
        surface=surface,
        is_admin=False,
        chat_private=chat_private,
    )
    return run(CommandService().execute(ctx, command, api=client))


# -- /thread history ----------------------------------------------------------


def test_history_lists_the_newest_messages_one_line_each():
    agent = _HistoryAgent(_MESSAGES)

    result = _history(agent, "alice", "/thread history")

    assert result.success is True, result.markdown
    lines = result.markdown.splitlines()
    assert lines[0] == "### History (6 of 6 messages)"
    assert "You: first question about the launch" in lines
    assert "You: check the calendar and the mail" in lines  # collapsed to one line
    assert "Nymeria: Looking now." in lines  # block-list content reads as text
    assert "  > calendar_list" in lines and "  > gmail_search" in lines
    assert "Tool: 3 events" in lines
    last = next(line for line in lines if line.startswith("Nymeria: The launch moved"))
    assert last.endswith("...") and len(last) < 230  # bounded, not the whole 400
    # Oldest first: the order the conversation happened in.
    assert lines.index("You: first question about the launch") < lines.index("Tool: 3 events")
    assert agent.reads == [
        {
            "thread_id": THREAD,
            "include_internal": False,
            "show_autonomous_prompts": False,
            "show_prompt_metadata": False,
        }
    ]


def test_history_limit_keeps_only_the_newest():
    agent = _HistoryAgent(_MESSAGES)

    two = _history(agent, "alice", "/history 2")
    floor = _history(agent, "alice", "/thread history 0")

    assert two.success is True, two.markdown
    assert two.markdown.splitlines()[0] == "### History (2 of 6 messages)"
    assert "Tool: 3 events" in two.markdown
    assert "first question" not in two.markdown
    assert floor.markdown.splitlines()[0] == "### History (1 of 6 messages)"
    assert "The launch moved" in floor.markdown
    assert "Tool: 3 events" not in floor.markdown


def test_history_shows_internal_messages_only_when_asked():
    agent = _HistoryAgent(_MESSAGES)

    plain = _history(agent, "alice", "/history 50")
    internal = _history(agent, "alice", "/history 50 --internal")

    assert INTERNAL not in plain.markdown
    assert f"You: {INTERNAL}" in internal.markdown
    assert [read["include_internal"] for read in agent.reads] == [False, True]


def test_internal_history_is_refused_in_a_shared_chat():
    """Internal messages carry TODO, webhook and compaction prompts the owner
    never typed into the chat: a group sees the reply, so it never gets them.
    The same chat's ordinary history, and a private chat's internal one, are
    unaffected."""
    agent = _HistoryAgent(_MESSAGES)

    refused = _history(
        agent, "alice", "/history 50 --internal", surface="telegram", chat_private=False
    )
    plain = _history(agent, "alice", "/history 50", surface="telegram", chat_private=False)
    private = _history(
        agent, "alice", "/history 50 --include-internal", surface="telegram", chat_private=True
    )

    assert refused.success is False
    assert "not shown in a shared chat. Ask in a private chat with Nymeria." in refused.markdown
    assert INTERNAL not in refused.markdown
    assert plain.success is True, plain.markdown
    assert private.success is True, private.markdown
    assert f"You: {INTERNAL}" in private.markdown
    # The refusal read nothing; the two that ran read as asked.
    assert [read["include_internal"] for read in agent.reads] == [False, True]


def test_history_of_an_empty_thread_says_so():
    result = _history(_HistoryAgent([]), "alice", "/history")

    assert result.success is True
    assert result.markdown.strip().endswith("No conversation history.")


def test_history_needs_an_active_thread():
    agent = _HistoryAgent(_MESSAGES)

    result = _history(agent, "alice", "/history", thread_id="")

    assert result.success is False
    assert "This command requires an active thread." in result.markdown
    assert agent.reads == []


def test_history_of_another_users_thread_is_refused_and_a_read_claims_nothing():
    agent = _HistoryAgent(_MESSAGES)

    foreign = _history(agent, "bob", "/history")
    ownerless = _history(agent, "bob", "/history", thread_id="fresh-thread")

    assert foreign.success is False
    assert "launch" not in foreign.markdown
    assert ownerless.success is True, ownerless.markdown
    assert "fresh-thread" not in agent.accounts_repo.owners
    assert [read["thread_id"] for read in agent.reads] == ["fresh-thread"]


def test_an_agent_may_read_its_thread_history():
    result = _history(_HistoryAgent(_MESSAGES), "alice", "/history 1", actor="agent")

    assert result.success is True, result.markdown
    assert "The launch moved" in result.markdown


def test_history_over_http_reads_the_route(tmp_path: Path, api_client_builder):
    from tests.test_api_threads_router import FakeAgent

    class Agent(FakeAgent):
        def get_conversation_history(self, thread_id: str, **flags: Any):
            super().get_conversation_history(thread_id, **flags)
            internal = [{"role": "user", "content": INTERNAL}] if flags["include_internal"] else []
            return internal + list(_MESSAGES)

    settings = api_client_builder.settings(tmp_path)
    agent = Agent(tmp_path)
    client, alice_token = api_client_builder.authenticated_client(agent, settings, user_id="alice")
    agent.accounts_repo.create_user("bob", "bob@example.com", "Bob", role="user")
    tokens = {"alice": alice_token, "bob": agent.accounts_repo.issue_token("bob")}
    agent.accounts_repo.claim_thread(THREAD, "alice")

    def execute(user_id: str, command: str):
        async def go():
            http = CommandHttpClient("http://api.test", tokens[user_id], use_act_as=False)
            http._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://api.test"
            )
            try:
                # A private Telegram chat: `--internal` is refused in a
                # shared one (test_internal_history_is_refused_in_a_shared_chat).
                ctx = CommandContext(
                    user_id=user_id, thread_id=THREAD, actor="user", surface="telegram",
                    is_admin=False, chat_private=True,
                )
                return await CommandService().execute(ctx, command, api=http)
            finally:
                await http.aclose()

        return run(go())

    owner = execute("alice", "/history 3 --internal")
    assert owner.success is True, owner.markdown
    assert owner.markdown.splitlines()[0] == "### History (3 of 7 messages)"
    assert "Tool: 3 events" in owner.markdown
    assert agent.history_calls[-1]["include_internal"] is True

    foreign = execute("bob", "/history")
    assert foreign.success is False
    assert "launch" not in foreign.markdown


# -- /tools search ------------------------------------------------------------


@pytest.fixture
def tools_world(tmp_path: Path, api_client_builder, monkeypatch):
    from nymeria.core import tool_search_index as search_index_module
    from nymeria.core.tool_search_index import ToolSearchIndex
    from tests.test_api_tools_router import _client, _create_user

    client, agent = _client(tmp_path, api_client_builder)
    tokens = {
        "owner": _create_user(agent, "owner"),
        "boss": _create_user(agent, "boss", role="admin"),
        "bob": _create_user(agent, "bob"),
    }
    agent.accounts_repo.claim_thread("owner-thread", "owner")
    agent.accounts_repo.claim_thread("bob-thread", "bob")
    # Lexical and keyless, like the conftest guard, but pinned per test.
    monkeypatch.setattr(search_index_module, "_DEFAULT_INDEX", ToolSearchIndex(embedding_api_key=None))

    roles: dict[str, Literal["user", "admin"]] = {"owner": "user", "boss": "admin", "bob": "user"}

    def execute(
        shape: str,
        user_id: str,
        command: str,
        *,
        thread_id: str = "",
        actor: Literal["user", "agent"] = "user",
    ):
        ctx = CommandContext(
            user_id=user_id, thread_id=thread_id, actor=actor, surface="cli",
            is_admin=roles[user_id] == "admin",
        )
        if shape == "in_process":
            door = CommandBackendClient(
                agent, user=_CommandBackendUser(id=user_id, role=roles[user_id])
            )
            return run(CommandService().execute(ctx, command, api=door))

        async def go():
            http = CommandHttpClient("http://api.test", tokens[user_id], use_act_as=False)
            http._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=client.app), base_url="http://api.test"
            )
            try:
                return await CommandService().execute(ctx, command, api=http)
            finally:
                await http.aclose()

        return run(go())

    return execute


SHAPES = ["in_process", "http"]


@pytest.mark.parametrize("shape", SHAPES)
def test_tools_search_ranks_the_catalog_with_status_and_hint(tools_world, shape):
    from nymeria.tools import SEED_TOOLS

    target = SEED_TOOLS[0].name

    result = tools_world(shape, "owner", f"/tools search {target}")

    assert result.success is True, result.markdown
    lines = result.markdown.splitlines()
    assert lines[0].startswith(f"### Tools matching '{target}': ")
    row = next(line for line in lines if line.startswith(f"- {target} ("))
    assert "): " in row  # category, status, then the one-line description
    hint = lines[lines.index(row) + 1]
    assert hint.startswith("  /tools enable") or hint.startswith("  Already enabled")


def test_tools_search_answers_the_same_on_both_shapes(tools_world):
    in_process = tools_world("in_process", "owner", "/tools search browser")
    over_http = tools_world("http", "owner", "/tools search browser")

    assert in_process.success is True, in_process.markdown
    assert in_process.markdown == over_http.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_tools_search_judges_admin_only_tools_by_the_callers_own_role(tools_world, shape):
    """The ranking lists an admin-only tool to everyone, but only an admin
    is offered the enable: the role is the authenticated identity's, never
    the caller's say-so."""
    from nymeria.tools import ADMIN_ONLY_TOOL_NAMES

    admin_only = sorted(ADMIN_ONLY_TOOL_NAMES)[0]

    def hint_for(result) -> str:
        lines = result.markdown.splitlines()
        row = next(line for line in lines if line.startswith(f"- {admin_only} ("))
        return lines[lines.index(row) + 1]

    admin = tools_world(shape, "boss", f"/tools search {admin_only}")
    user = tools_world(shape, "owner", f"/tools search {admin_only}")

    assert hint_for(admin) == f"  /tools enable {admin_only}"
    assert hint_for(user).startswith("  Admin-only; ask an admin")


def test_tools_search_without_a_match_says_so(tools_world):
    result = tools_world("in_process", "owner", "/tools search qqzzxxyyqq")

    assert result.success is True, result.markdown
    assert "No tools match 'qqzzxxyyqq'." in result.markdown


def test_tools_search_needs_a_query(tools_world):
    result = tools_world("in_process", "owner", "/tools search")

    assert result.success is False
    assert "Missing required argument: query" in result.markdown


@pytest.mark.parametrize("shape", SHAPES)
def test_tools_search_reports_status_only_for_a_thread_the_caller_can_read(tools_world, shape):
    own = tools_world(shape, "owner", "/tools search browser", thread_id="owner-thread")
    foreign = tools_world(shape, "owner", "/tools search browser", thread_id="bob-thread")

    assert own.success is True, own.markdown
    assert foreign.success is False
    assert "Tools matching" not in foreign.markdown


def test_an_agent_may_search_the_tool_catalog(tools_world):
    result = tools_world("in_process", "owner", "/tools search browser", actor="agent")

    assert result.success is True, result.markdown
    assert "Tools matching 'browser'" in result.markdown

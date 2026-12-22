"""What an agent may run through the ``slash_command`` tool.

Three levels per command (``open``, ``full``, ``never``) and one question
per call: does THIS agent have full command access? Full access needs an
admin account, the instance setting, and a thread that is not a shared
channel (or one an admin opted in). The tests drive the real tool entry
point, because the role the dispatcher sees is whatever the tool resolved.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from cli_fixtures import run
import nymeria.core.agent as agent_module
from nymeria.core import agent_command_access, command_service
from nymeria.tools.slash_command import _dispatch_command


class _AccountsRepo:
    def __init__(self, roles: dict[str, str]) -> None:
        self.roles = roles

    def get_user_by_id(self, user_id: str):
        role = self.roles.get(user_id)
        if role is None:
            return None
        return SimpleNamespace(
            id=user_id, email=f"{user_id}@example.test", display_name=user_id, role=role
        )


class _McpRegistry:
    def __init__(self, server_ids: list[str]) -> None:
        self.servers = {sid: SimpleNamespace(id=sid, name=sid) for sid in server_ids}
        self.deleted: list[str] = []

    def get_all_servers(self) -> list[Any]:
        return list(self.servers.values())

    def get_server(self, server_id: str):
        return self.servers.get(server_id)

    def delete_server(self, server_id: str) -> bool:
        if server_id in self.servers:
            self.deleted.append(server_id)
            del self.servers[server_id]
            return True
        return False


class _Agent(SimpleNamespace):
    def __init__(self, roles: dict[str, str]) -> None:
        super().__init__(accounts_repo=_AccountsRepo(roles))
        self.reloads = 0
        # What the agent's own /compact reaches: the thread's message count
        # and the turn machinery's request door.
        self.settings = SimpleNamespace(compact_keep_messages=4)
        self.message_count = 12
        self.compact_refusal: str | None = None
        self.compact_requests: list[tuple[str, bool, str | None]] = []
        self._default_graph = SimpleNamespace(
            get_state=lambda config: SimpleNamespace(
                values={"messages": [object()] * self.message_count}
            )
        )

    def reload_mcp_server_tools(self) -> None:
        self.reloads += 1

    def request_turn_compaction(self, thread_id: str, *, resume: bool, focus=None):
        if self.compact_refusal is not None:
            return self.compact_refusal
        self.compact_requests.append((thread_id, resume, focus))
        return None


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> _Agent:
    """A running instance with one admin (alice) and one regular user (bob)."""
    agent = _Agent({"alice": "admin", "bob": "user"})
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: agent)
    return agent


@pytest.fixture
def mcp_registry(monkeypatch: pytest.MonkeyPatch) -> _McpRegistry:
    registry = _McpRegistry(["alpha"])
    monkeypatch.setattr("nymeria.core.mcp_servers.get_mcp_server_registry", lambda: registry)
    return registry


def _tool(command: str, *, user: str, thread: str = "thread-1") -> str:
    """Run ``command`` exactly as the agent's tool call does."""
    config: Any = {"configurable": {"user_id": user, "thread_id": thread}}
    return run(_dispatch_command(command, config))


# ── The admin gate applies to agents ──────────────────────────────────────


def test_a_regular_users_agent_cannot_delete_an_mcp_server(
    host: _Agent, mcp_registry: _McpRegistry
) -> None:
    """``/mcp`` is admin only. The tool used to send no role at all, the
    dispatcher skipped the admin gate for "role unknown", and the handler
    has no check of its own: a regular user's agent removed the server."""
    out = _tool("/mcp delete alpha", user="bob")

    assert mcp_registry.deleted == []
    assert "alpha" in mcp_registry.servers
    assert host.reloads == 0
    assert "requires an admin user" in out


@pytest.mark.parametrize(
    "command",
    [
        "/mcp",
        "/mcp list",
        "/mcp status alpha",
        "/mcp logs alpha",
        "/mcp discover alpha",
        "/mcp test alpha",
        "/mcp delete alpha",
        "/mcp retry alpha",
    ],
)
def test_every_mcp_command_is_refused_for_a_regular_users_agent(
    host: _Agent, mcp_registry: _McpRegistry, command: str
) -> None:
    out = _tool(command, user="bob")

    assert out.startswith("[refused]\n")
    assert "requires an admin user" in out
    assert mcp_registry.deleted == [] and host.reloads == 0


def test_an_admins_agent_keeps_the_admin_commands(
    host: _Agent, mcp_registry: _McpRegistry
) -> None:
    out = _tool("/mcp delete alpha", user="alice")

    assert out.startswith("[ok]\n"), out
    assert mcp_registry.deleted == ["alpha"]
    assert host.reloads == 1


def test_an_account_whose_role_cannot_be_read_is_not_an_admin(
    host: _Agent, mcp_registry: _McpRegistry
) -> None:
    """Unknown account, and a store that raises: both read as "not admin"."""
    assert _tool("/mcp delete alpha", user="ghost").startswith("[refused]\n")

    def _broken(_user_id: str):
        raise RuntimeError("accounts.db is locked")

    host.accounts_repo.get_user_by_id = _broken  # type: ignore[method-assign]
    assert _tool("/mcp delete alpha", user="alice").startswith("[refused]\n")
    assert mcp_registry.deleted == []


# ── Full access: who has it ───────────────────────────────────────────────


class _Api:
    """The backend doors the commands under test reach."""

    def __init__(self) -> None:
        self.created: list[str | None] = []
        self.settings_writes: list[dict[str, Any]] = []

    async def create_thread(self, user_id=None, *, thread_id=None, title=None):
        self.created.append(title)
        return {"thread_id": "thread-new", "title": title or "New Chat"}

    async def update_settings(self, updates, **_kwargs):
        self.settings_writes.append(dict(updates))
        return {"updated": list(updates), "restart_required": []}

    async def close(self) -> None:
        return None


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> _Api:
    fake = _Api()
    monkeypatch.setattr(command_service, "_client_for_context", lambda ctx: fake)
    return fake


@pytest.fixture
def instance(monkeypatch: pytest.MonkeyPatch):
    """Set the two instance settings the access decision reads."""

    def configure(access: str = "full", threads: str = "") -> None:
        monkeypatch.setattr(
            agent_command_access,
            "_instance_settings",
            lambda: SimpleNamespace(
                agent_command_access=access, agent_command_access_threads=threads
            ),
        )

    configure()
    return configure


def _bind_to_discord_channel(host: _Agent, thread_id: str) -> None:
    """Make ``thread_id`` a thread a Discord channel is bound to."""
    host.chat_bindings_repo = SimpleNamespace(
        list_thread_bindings=lambda tid: (
            [SimpleNamespace(provider="discord", platform_chat_id="222")]
            if tid == thread_id
            else []
        )
    )


FULL_COMMANDS = sorted(
    "/" + cmd.name
    for cmd in command_service.CommandService().list_commands(actor="user", include_hidden=True)
    if cmd.agent_access == "full"
)
NEVER_COMMANDS = sorted(
    "/" + cmd.name
    for cmd in command_service.CommandService().list_commands(actor="user", include_hidden=True)
    if cmd.agent_access == "never"
)


def test_the_gated_sets_are_the_ones_this_file_was_written_against() -> None:
    """A command moving between levels is a decision; make it show up here."""
    assert FULL_COMMANDS == [
        "/account tokens revoke",
        "/browser default",
        "/code",
        "/compact",
        "/hooks create",
        "/hooks delete",
        "/hooks disable",
        "/hooks edit",
        "/hooks enable",
        "/hooks install",
        "/restart api",
        "/sequential-tools",
        "/thread branch",
        "/thread create",
        "/thread delete",
        "/thread pin",
        "/thread rename",
        "/tools defaults reset",
        "/tools defaults set",
        # Authoring a trigger sits at the `/hooks create|edit` level: an
        # admin's agent on a private thread, never an open one.
        "/triggers create",
        "/triggers edit",
    ]
    # The consent plane, in full: no access level opens any of these.
    assert {
        "/account tokens issue",
        "/auth",
        "/auth deny",
        "/auth list",
        "/auth set",
        "/auth show",
        "/auth test",
        "/fallback approvals",
        "/fallback approve",
        "/fallback deny",
        "/fallback revert",
        "/hooks approvals",
        "/hooks approve",
        "/hooks deny",
        "/scheduler release",
        "/provider setup",
        "/provider cliproxy",
        "/tools test",
    } <= set(NEVER_COMMANDS)


def test_a_full_access_agent_runs_everything_but_the_never_set(instance) -> None:
    """Behavior 10, over the whole catalog at the gate itself."""
    service = command_service.CommandService()
    full = agent_command_access.AgentCommandAccess("full")

    refused = sorted(
        "/" + definition.name
        for definition in service._commands.values()
        if service._agent_refusal(definition, full) is not None
    )

    assert refused == NEVER_COMMANDS


def test_an_admins_agent_on_a_private_thread_creates_a_thread(
    host: _Agent, api: _Api, instance
) -> None:
    out = _tool("/thread create Release notes", user="alice")

    assert out.startswith("[ok]\n"), out
    assert api.created == ["Release notes"]


def _standard_cases() -> list[Any]:
    return [
        pytest.param("bob", "thread-1", "full", "", False, "not an admin", id="regular-user"),
        pytest.param(
            "alice", "discord_111_222", "full", "", False, "other people can write", id="guild"
        ),
        pytest.param(
            "alice", "telegram_-100777", "full", "", False, "other people can write", id="group"
        ),
        pytest.param(
            "alice", "twitch_nova", "full", "", False, "other people can write", id="stream-chat"
        ),
        pytest.param("alice", "thread-1", "full", "", True, "other people can write", id="bound"),
        pytest.param(
            "alice", "thread-1", "standard", "", False, "AGENT_COMMAND_ACCESS=standard", id="instance"
        ),
        pytest.param(
            "alice",
            "thread-1",
            "full",
            "thread-1=standard",
            False,
            "set this thread to standard",
            id="pinned",
        ),
        pytest.param(
            "alice",
            "discord_111_222",
            "standard",
            "discord_111_222=full",
            False,
            "AGENT_COMMAND_ACCESS=standard",
            id="instance-is-a-ceiling",
        ),
    ]


@pytest.mark.parametrize(("user", "thread", "access", "threads", "bound", "why"), _standard_cases())
@pytest.mark.parametrize("command", FULL_COMMANDS)
def test_a_standard_access_agent_is_refused_every_full_command(
    host: _Agent,
    api: _Api,
    instance,
    command: str,
    user: str,
    thread: str,
    access: str,
    threads: str,
    bound: bool,
    why: str,
) -> None:
    """Behaviors 11, 12 and 13: a regular user's agent, an admin's agent on
    a thread other people write in, and any agent on a standard instance."""
    instance(access, threads)
    if bound:
        _bind_to_discord_channel(host, thread)

    out = _tool(command, user=user, thread=thread)

    assert out.startswith("[refused]\n"), out
    # A regular user is told about the admin gate when that is the first one.
    assert why in out or "requires an admin user" in out
    assert "needs full agent command access" in out or "requires an admin user" in out
    assert api.created == []


def test_the_refusal_says_why_this_agent_has_standard_access(
    host: _Agent, api: _Api, instance
) -> None:
    out = _tool("/thread create X", user="alice", thread="discord_111_222")

    assert out == (
        "[refused]\n**Error:** Command `/thread create` needs full agent command "
        "access, and you have standard access here because other people can write "
        "in this thread's chat (an admin can opt it in with "
        "AGENT_COMMAND_ACCESS_THREADS). Ask the user to run it."
    )


def test_an_admin_can_opt_a_shared_thread_in(host: _Agent, api: _Api, instance) -> None:
    instance("full", "twitch_nova=standard, discord_111_222=full")

    assert _tool("/thread create X", user="alice", thread="discord_111_222").startswith("[ok]\n")
    assert api.created == ["X"]
    # The opt-in names one thread; it is not a role bypass or a wildcard.
    assert _tool("/thread create Y", user="alice", thread="discord_111_333").startswith(
        "[refused]\n"
    )
    assert _tool("/thread create Z", user="bob", thread="discord_111_222").startswith(
        "[refused]\n"
    )
    assert api.created == ["X"]


@pytest.mark.parametrize(
    "raw",
    ["discord_111_222", "discord_111_222=", "discord_111_222=admin", "=full", "full", " , ,"],
)
def test_a_malformed_thread_entry_grants_nothing(
    host: _Agent, api: _Api, instance, raw: str
) -> None:
    instance("full", raw)

    assert agent_command_access.parse_thread_access(raw) == {}
    assert _tool("/thread create X", user="alice", thread="discord_111_222").startswith(
        "[refused]\n"
    )


def test_thread_entries_are_read_leniently_where_the_meaning_is_plain() -> None:
    assert agent_command_access.parse_thread_access(" a=FULL ,b = standard,,c=full") == {
        "a": "full",
        "b": "standard",
        "c": "full",
    }


@pytest.mark.parametrize(
    ("thread", "shared"),
    [
        ("thread-1", False),
        ("telegram_5559876543", False),
        ("discord_dm_42", False),
        ("discord_111_222", True),
        ("telegram_-100777", True),
        ("slack_T1_C1", True),
        ("twitch_nova", True),
    ],
)
def test_which_threads_count_as_shared(host: _Agent, thread: str, shared: bool) -> None:
    assert agent_command_access.thread_is_shared(thread) is shared


def test_a_thread_that_cannot_be_classified_counts_as_shared(
    host: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("binding store unreadable")

    monkeypatch.setattr("nymeria.core.credential_requests.resolve_origin", _boom)

    assert agent_command_access.thread_is_shared("thread-1") is True


def test_an_unreadable_binding_store_is_not_read_as_no_bindings(host: _Agent) -> None:
    """The store that says "this thread is bound to a guild channel" failing
    must not read as "private": that is the permissive direction, and the
    shared helper it sits behind swallows the error for its other callers."""

    def _boom(_thread_id: str):
        raise RuntimeError("accounts.db is locked")

    host.chat_bindings_repo = SimpleNamespace(list_thread_bindings=_boom)

    access = agent_command_access.resolve_agent_command_access(
        is_admin=True, thread_id="thread-1"
    )

    assert not access.full
    assert "could not be classified" in access.why_standard


def test_a_turn_shown_in_a_shared_chat_has_standard_access(host: _Agent) -> None:
    """`/quick` or `@thread` typed in a guild channel runs on a private
    thread and streams back to the channel: the access follows the turn."""
    from nymeria.core.turn_render import RenderTarget, begin_turn_render, end_turn_render

    token = begin_turn_render("thread-1", RenderTarget(thread_id="discord_111_222"))
    try:
        assert agent_command_access.thread_is_shared("thread-1") is True
    finally:
        end_turn_render("thread-1", token)
    assert agent_command_access.thread_is_shared("thread-1") is False


@pytest.mark.parametrize(
    "thread", ["spawned-worker-1a2b3c4d", "agent-researcher", "trigger-77", "dream-thread-1-x"]
)
def test_a_thread_the_owner_did_not_start_has_standard_access_until_opted_in(
    host: _Agent, api: _Api, instance, thread: str
) -> None:
    """Without this the standard tier is one hop deep: an agent held to
    standard access in a guild channel spawns a thread, and the spawned
    thread (private by its id) runs the full command surface for it."""
    out = _tool("/thread create X", user="alice", thread=thread)

    assert out.startswith("[refused]\n")
    assert "started by another thread, a trigger or a dream run" in out
    assert api.created == []

    instance("full", f"{thread}=full")
    assert _tool("/thread create X", user="alice", thread=thread).startswith("[ok]\n")
    assert api.created == ["X"]


def test_a_thread_working_for_a_standard_thread_has_standard_access(
    host: _Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A callable thread is an ordinary private thread; while it owes a
    reply to a guild channel's thread it is doing that thread's bidding."""
    from nymeria.core import thread_requests

    def _request(caller: str, kind: str = thread_requests.CALLER_THREAD) -> Any:
        return SimpleNamespace(
            target_thread_id="thread-1", caller_thread_id=caller, caller_kind=kind
        )

    owed: list[Any] = [_request("discord_111_222")]
    monkeypatch.setattr(thread_requests, "open_requests", lambda: owed)

    access = agent_command_access.resolve_agent_command_access(
        is_admin=True, thread_id="thread-1"
    )
    assert not access.full
    assert "request from a thread that has standard access" in access.why_standard

    # A request from the owner's own private thread, or from an outside
    # caller holding the account's token, changes nothing.
    owed[:] = [_request("thread-2"), _request("", thread_requests.CALLER_EXTERNAL)]
    assert agent_command_access.resolve_agent_command_access(
        is_admin=True, thread_id="thread-1"
    ).full
    # Two threads waiting on each other do not recurse forever.
    owed[:] = [
        _request("thread-2"),
        SimpleNamespace(
            target_thread_id="thread-2",
            caller_thread_id="thread-1",
            caller_kind=thread_requests.CALLER_THREAD,
        ),
    ]
    assert agent_command_access.resolve_agent_command_access(
        is_admin=True, thread_id="thread-1"
    ).full


@pytest.mark.parametrize(
    "command", ["/mcp delete alpha", "/settings reload", "/env get LLM_MODEL", "/mcp"]
)
def test_an_admins_agent_at_standard_access_is_refused_admin_commands(
    host: _Agent, mcp_registry: _McpRegistry, api: _Api, instance, command: str
) -> None:
    """Standard access is a regular user's command surface. An admin's agent
    in a guild channel used to keep every admin command (`/env get` prints
    the stored value) while `/thread rename` was held back."""
    out = _tool(command, user="alice", thread="discord_111_222")

    assert out.startswith("[refused]\n")
    assert "is an admin command" in out and "other people can write" in out
    assert list(mcp_registry.servers) == ["alpha"] and mcp_registry.deleted == []



def test_help_at_standard_access_leaves_out_the_admin_commands(
    host: _Agent, api: _Api, instance
) -> None:
    """The listing and the gate read one verdict: what `/help` shows a
    standard agent is what that agent can run."""
    service = command_service.get_command_service()

    def names(agent_full: bool) -> set[str]:
        return {
            cmd.name
            for cmd in service.list_commands(
                actor="agent", surface="agent", is_admin=True, agent_full=agent_full
            )
        }

    assert {"settings reload", "mcp delete", "env get"} <= names(True)
    assert not {"settings reload", "mcp delete", "env get"} & names(False)
    assert "status" in names(False)


def test_a_command_hook_sees_and_can_block_the_agents_compact(
    host: _Agent, api: _Api, instance, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent's `/compact` leaves the dispatcher before its hook seam, so
    its own door fires the hooks. Without that it was the one agent command
    a user's `command_submit` guard could neither see nor stop."""
    from nymeria.core import command_hooks
    from nymeria.core.hook_manager import HookManager
    from nymeria.core.thread_config import ThreadConfigManager

    hooks = HookManager(tmp_path / "hookdata")
    monkeypatch.setattr(
        command_hooks,
        "_managers",
        lambda: (
            hooks,
            ThreadConfigManager(tmp_path / "hookdata"),
            SimpleNamespace(hooks_enabled=True),
        ),
    )
    hooks.add_hook(
        "alice",
        name="no self compaction",
        event="command_submit",
        action="block_if_matches",
        params={"conditions": [], "reason": "compaction is mine to run"},
        matcher="compact",
        scope="global",
    )

    out = _tool("/compact --resume next task", user="alice")

    assert "was blocked by a lifecycle hook" in out and "compaction is mine to run" in out
    assert host.compact_requests == []


# ── Aliases share the gate ────────────────────────────────────────────────


@pytest.mark.parametrize("spelling", ["/new X", "/thread_new X", "/thread new X", "/thread n X"])
def test_an_alias_is_gated_like_the_command_it_names(
    host: _Agent, api: _Api, instance, spelling: str
) -> None:
    """Behavior 14: an alias resolves before the gates, so it can neither
    open a full command to a standard agent nor hide one from a full agent."""
    assert _tool(spelling, user="bob").startswith("[refused]\n")
    assert api.created == []

    assert _tool(spelling, user="alice").startswith("[ok]\n")
    assert api.created == ["X"]


# ── Never: refused with its reason, for every agent ───────────────────────


@pytest.mark.parametrize("command", NEVER_COMMANDS)
def test_a_never_command_is_refused_with_its_reason_even_for_full_access(
    host: _Agent, api: _Api, instance, command: str
) -> None:
    """Behavior 15, first half. The reason is the registered one, so the
    agent reads why and what to do instead, not a bare "not available"."""
    service = command_service.get_command_service()
    info = service.find_command(command[1:])
    assert info is not None and info.agent_reason

    out = _tool(command, user="alice")

    assert out == (
        f"[refused]\n**Error:** Command `{command}` is not available to the agent: "
        f"{info.agent_reason}"
    )


@pytest.mark.parametrize(
    ("command", "points_at"),
    [
        ("/skill summarize the notes", "Skill tool"),
        ("/kit browser-control 30m", "Skill tool"),
        ("/orchestrate ship the release", "Skill tool"),
        ("/orchestrate status", "Skill tool"),
        ("/prune", "/compact"),
        ("/clear", "/compact"),
        ("/thread compact", "/compact"),
    ],
)
def test_a_refusal_with_an_alternative_names_it(
    host: _Agent, api: _Api, instance, command: str, points_at: str
) -> None:
    """A command the agent has another route for says which route.

    `/skill`, `/kit` and `/orchestrate` used to be listed in the agent's
    `/help` and then always answer that they "run through chat", an error
    with nothing to correct. Each is a refusal that names the tool now.
    """
    out = _tool(command, user="alice")

    assert out.startswith("[refused]\n")
    assert "is not available to the agent" in out
    assert points_at in out
    assert host.compact_requests == []


def test_an_agent_cannot_write_its_own_command_access(
    host: _Agent, api: _Api, instance
) -> None:
    """Both settings are behind the #157 agent write block, on a full-access
    agent too: the gate must not be movable by what it gates."""
    for line in (
        "/settings set agent_command_access full",
        "/settings set AGENT_COMMAND_ACCESS_THREADS discord_111_222=full",
        "/env set AGENT_COMMAND_ACCESS_THREADS discord_111_222=full",
        "/settings clear agent_command_access_threads",
    ):
        out = _tool(line, user="alice")
        assert "cannot be changed from an agent turn" in out, (line, out)
    assert api.settings_writes == []


# ── /help shows an agent what IT can run ──────────────────────────────────


def test_help_lists_only_what_this_agent_can_run(host: _Agent, api: _Api, instance) -> None:
    """Behavior 15, second half."""
    full = _tool("/help all thread", user="alice")
    standard = _tool("/help all thread", user="bob")

    assert "/thread create" in full and "/thread delete" in full
    assert "/thread create" not in standard and "/thread delete" not in standard
    for listing in (full, standard):
        assert "/thread list" in listing  # open to every agent
        assert "/thread switch" not in listing  # never, for either
        assert "/stop" not in listing and "/clear" not in listing


def test_a_help_card_says_why_a_command_is_refused(host: _Agent, api: _Api, instance) -> None:
    never = _tool("/help thread switch", user="alice")
    full_only = _tool("/help thread create", user="bob")

    assert never.startswith("[ok]\n")
    assert "not available to the agent (it changes which thread a client is showing" in never
    assert "an agent needs full command access" in full_only


def test_the_agent_catalog_lists_full_commands_and_never_lists_never() -> None:
    """``GET /commands?actor=agent`` has no agent behind it, so it lists the
    full-access commands and lets ``agent_access`` say what each needs."""
    listed = {
        cmd.name: cmd.agent_access
        for cmd in command_service.CommandService().list_commands(actor="agent", surface="agent")
    }

    assert listed["thread create"] == "full"
    assert listed["thread list"] == "open"
    assert "never" not in listed.values()


# ── The outcome line ──────────────────────────────────────────────────────


def test_the_result_leads_with_ok_error_or_refused(host: _Agent, api: _Api, instance) -> None:
    ok = _tool("/help", user="bob")
    error = _tool("/thread rename", user="alice")  # usage error: no title
    unknown = _tool("/definitely-not-a-command", user="alice")
    refused = _tool("/stop", user="alice")

    assert ok.startswith("[ok]\n## ")
    assert error.startswith("[error]\n**Error:** ")
    assert unknown.startswith("[error]\n**Error:** Unknown command")
    assert refused.startswith("[refused]\n**Error:** ")


def test_an_agent_call_with_no_resolved_role_is_not_an_admin_call(
    host: _Agent, mcp_registry: _McpRegistry
) -> None:
    """The dispatcher's own rule, for any agent-actor caller that forgets to
    resolve the role: "unknown" must not pass the admin gate (it did)."""
    ctx = command_service.CommandContext(
        user_id="alice", thread_id="thread-1", source="agent", is_admin=None
    )

    result = run(command_service.CommandService().execute(ctx, "/mcp delete alpha"))

    assert result.success is False
    assert "requires an admin user" in result.markdown
    assert mcp_registry.deleted == []
    # A human caller with an unresolved role keeps the old reading: the
    # backend client's own role check decides for it.
    human = command_service.CommandContext(
        user_id="alice", thread_id="thread-1", actor="user", surface="cli", is_admin=None
    )
    assert run(command_service.CommandService().execute(human, "/mcp delete alpha")).success
    assert mcp_registry.deleted == ["alpha"]


# ── The agent compacts its own thread ─────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "resume", "focus"),
    [
        ("/compact --resume next: write the tests", True, "next: write the tests"),
        ("/compact next: write the tests --resume", True, "next: write the tests"),
        ("/compact --resume", True, None),
        ("/compact", False, None),
        ("/compact keep the plan", False, "keep the plan"),
        # The flag in the middle of a sentence is part of the sentence.
        ("/compact explain --resume to the user", False, "explain --resume to the user"),
        # An alias reaches the same door.
        ("/compress --resume next: ship", True, "next: ship"),
    ],
)
def test_a_full_access_agent_schedules_compaction_of_its_own_thread(
    host: _Agent, api: _Api, instance, command: str, resume: bool, focus: str | None
) -> None:
    """The worked example this pass was asked for: read /context, then
    `/compact --resume` to compact before the next task. The command only
    schedules; the running turn compacts at its next safe point."""
    out = _tool(command, user="alice")

    assert host.compact_requests == [("thread-1", resume, focus)]
    assert out.startswith("[ok]\n**Done.** Compaction scheduled")
    if resume:
        assert "when this tool batch finishes" in out and "continues from the summary" in out
    else:
        assert "once your reply is written" in out
    assert ("The summary will focus on what you wrote." in out) is (focus is not None)


def test_compaction_is_not_scheduled_on_a_thread_too_short_to_compact(
    host: _Agent, api: _Api, instance
) -> None:
    host.message_count = 3

    out = _tool("/compact --resume", user="alice")

    assert out == (
        "[error]\n**Error:** Not enough messages to compact (3, need 4). Nothing "
        "was scheduled; continue the task."
    )
    assert host.compact_requests == []


def test_the_turn_machinerys_refusal_reaches_the_agent(
    host: _Agent, api: _Api, instance
) -> None:
    host.compact_refusal = "this turn has already compacted 3 times, the limit per turn."

    out = _tool("/compact --resume", user="alice")

    assert out == (
        "[error]\n**Error:** Compaction was not scheduled: this turn has already "
        "compacted 3 times, the limit per turn."
    )


def test_a_humans_compact_is_still_the_chat_routes_to_run(host: _Agent, api: _Api) -> None:
    """The agent door must not swallow the user's command: clients read
    ``execution_kind`` here and re-send `/compact` to the chat route."""
    ctx = command_service.CommandContext(
        user_id="alice", thread_id="thread-1", actor="user", surface="cli", is_admin=True
    )

    result = run(command_service.CommandService().execute(ctx, "/compact keep the plan"))

    assert result.success is False
    assert result.data == {"execution_kind": "chat_stream"}
    assert host.compact_requests == []

"""The command vocabulary a user arriving from another agent CLI can rely on.

Industry spellings resolve to the Nymeria command that does that job, with
that command's own gates (an alias is resolved to its canonical definition
BEFORE any gate runs, so a friendlier spelling can never be a wider door).
The second half is the ratchet the rename pass promised: every spelling that
worked before still resolves, to the same command.
"""

from __future__ import annotations

import pytest

from nymeria.core.command_service import CommandService


@pytest.fixture(scope="module")
def service() -> CommandService:
    return CommandService()


@pytest.mark.parametrize(
    ("typed", "command_id", "args"),
    [
        # Session verbs every agent CLI shares.
        ("/new", "thread.create", []),
        ("/new Release notes", "thread.create", ["Release", "notes"]),
        ("/resume", "thread.switch", []),
        ("/resume inbox", "thread.switch", ["inbox"]),
        ("/switch inbox", "thread.switch", ["inbox"]),
        ("/sessions", "thread.list", []),
        ("/fork", "thread.branch", []),
        ("/branch side quest", "thread.branch", ["side", "quest"]),
        ("/rename Budget", "thread.rename", ["Budget"]),
        ("/title Budget", "thread.rename", ["Budget"]),
        ("/continue", "continue", []),
        # Context.
        ("/compact", "compact", []),
        ("/compress keep the plan", "compact", ["keep", "the", "plan"]),
        ("/stats", "usage", []),
        ("/cost", "usage", []),
        # Model.
        ("/effort high", "think", ["high"]),
        ("/reasoning off", "think", ["off"]),
        ("/btw what time is it", "quick", ["what", "time", "is", "it"]),
        ("/side quick one", "quick", ["quick", "one"]),
        # Families answer to both numbers, and the alias reaches every
        # subcommand, not only the root.
        ("/hooks", "hook", []),
        ("/hook", "hook", []),
        ("/hooks list", "hook.list", []),
        ("/hook list", "hook.list", []),
        ("/hook create greet --event done", "hook.create", ["greet", "--event", "done"]),
        ("/hook_create greet --event done", "hook.create", ["greet", "--event", "done"]),
        ("/hooks detail abc", "hook.show", ["abc"]),
        ("/hook detail abc", "hook.show", ["abc"]),
        ("/hook log", "hook.history", []),
        ("/trigger list", "triggers.list", []),
        ("/tool list", "tools.list", []),
        ("/artifact list", "artifacts.list", []),
        ("/todo list", "todos.list", []),
    ],
)
def test_spelling_resolves(
    service: CommandService, typed: str, command_id: str, args: list[str]
) -> None:
    parsed = service._parse_for_registry(typed)
    assert parsed.definition is not None, typed
    assert parsed.definition.id == command_id
    assert parsed.args == args


def test_hook_family_displays_the_plural_and_keeps_its_ids(
    service: CommandService,
) -> None:
    hook_ids = sorted(cid for cid in service._commands if cid.split(".")[0] == "hook")
    assert len(hook_ids) == 15
    for command_id in hook_ids:
        definition = service._commands[command_id]
        # Displayed and documented as /hooks ...
        assert definition.path[0] == "hooks", command_id
        assert definition.usage.startswith("/hooks"), definition.usage
    assert "hooks" not in service._commands  # ids did not move with the path
    # ... while every id a stored user alias or a hook matcher may hold
    # is the one it always was.
    assert {"hook", "hook.create", "hook.approve", "hook.history"} <= set(hook_ids)


def test_an_alias_cannot_reach_a_gate_its_target_does_not_have(
    service: CommandService,
) -> None:
    """The friendly spellings point at commands with real gates; resolution
    must hand the gate the canonical definition, never a looser parent."""
    for typed, expected_id in [
        ("/hook approve abc", "hook.approve"),
        ("/hook_approve abc", "hook.approve"),
        ("/hooks approve abc", "hook.approve"),
        ("/new", "thread.create"),
        ("/resume x", "thread.switch"),
        ("/tool enable bash", "tools.enable"),
        ("/trigger delete x", "triggers.delete"),
    ]:
        definition = service._parse_for_registry(typed).definition
        assert definition is not None, typed
        assert definition.id == expected_id, typed
        canonical = service._commands[expected_id]
        assert definition.agent_access == canonical.agent_access
        assert definition.requires_admin == canonical.requires_admin


def test_listed_aliases_are_the_everyday_verbs(service: CommandService) -> None:
    listed = {
        row["name"]: info.id
        for info in service.list_commands("user", surface="cli", is_admin=True)
        for row in info.listed_aliases
    }
    assert listed == {
        "new": "thread.create",
        "resume": "thread.switch",
        "fork": "thread.branch",
        "rename": "thread.rename",
    }


def test_listed_alias_row_shows_the_alias_with_its_arguments(
    service: CommandService,
) -> None:
    create = service.find_command("thread create")
    assert create is not None
    (row,) = create.listed_aliases
    assert row["usage"] == "/new [title]"
    assert row["description"]

    switch = service.find_command("thread switch")
    assert switch is not None
    (row,) = switch.listed_aliases
    assert row["usage"] == "/resume <id-or-title>"


def test_essential_tier_is_the_short_everyday_list(service: CommandService) -> None:
    essential = {
        cid for cid, cmd in service._commands.items() if cmd.tier == "essential"
    }
    assert essential == {
        "help",
        "status",
        "context",
        "usage",
        "model",
        "think",
        "compact",
        "clear",
        "stop",
        "thread.create",
        "thread.switch",
        "thread.branch",
    }


@pytest.mark.parametrize(
    ("typed", "canonical"),
    [
        # The chat route matches chat-stream commands by canonical word, so
        # an alias has to arrive there respelled, arguments intact.
        ("/btw what is 2+2", "/quick what is 2+2"),
        ("/side\nmulti line", "/quick multi line"),
        ("/compress Keep The Plan", "/compact Keep The Plan"),
        # A bare `/resume` on this door is an older app's Resume button.
        ("/resume", "/continue"),
        ("  /Resume  ", "/continue"),
        ("/orchestrate_clear", "/orchestrate clear"),
        # Already canonical, not a command, or not a chat-stream command:
        # the message is handed back byte for byte.
        ("/compact Keep The Plan", "/compact Keep The Plan"),
        ("/quick  two spaces", "/quick  two spaces"),
        ("/skill review\nbody's text", "/skill review\nbody's text"),
        ("/sessions", "/sessions"),
        ("/resume my-thread", "/resume my-thread"),
        # Not an alias of /compact: on a chat app this is a request to the
        # assistant, and compacting the thread would be a lossy surprise.
        ("/summarize the article above", "/summarize the article above"),
        ("/etc/passwd looks odd", "/etc/passwd looks odd"),
        ("tell me about /btw", "tell me about /btw"),
        ("", ""),
    ],
)
def test_chat_stream_alias_is_respelled_for_the_chat_route(
    service: CommandService, typed: str, canonical: str
) -> None:
    assert service.canonical_chat_stream_line("alice", typed) == canonical


def test_a_user_cannot_alias_a_chat_stream_command(service: CommandService) -> None:
    """Why the respelling above reads built-in aliases only: there is no
    user alias of a chat-stream command to expand."""
    from types import SimpleNamespace

    from cli_fixtures import run
    from nymeria.core.command_service import CommandContext

    result = run(
        service.execute(
            CommandContext(user_id="alice", thread_id="thread-1", is_admin=True),
            "/alias create squashit compact",
            api=SimpleNamespace(agent=None),
        )
    )

    assert result.success is False
    assert "runs as a chat turn" in result.markdown
    assert service.canonical_chat_stream_line("alice", "/squashit keep names") == (
        "/squashit keep names"
    )


def test_find_command_follows_a_root_alias_into_its_family(
    service: CommandService,
) -> None:
    # Handlers and form tabs look commands up by the spelling they were
    # written with; the rename must not orphan those lookups.
    found = service.find_command("hook create")
    assert found is not None and found.id == "hook.create"
    # A spelling registered token for token still wins over expansion.
    injected = service.find_command("tools core")
    assert injected is not None and injected.id == "tools.list"
    assert service.find_command("hook nonesuch") is None


# Every spelling the catalog accepted before the vocabulary pass (all 162
# paths and all 194 aliases, underscore-normalized as the registry stores
# them), with the command id each resolved to. GENERATED from origin/main at
# 3e9c09cd by walking that tree's `_path_index` and `_aliases`; do not hand
# edit. Exactly one row is expected to differ, handled below: `resume`,
# whose meaning moved (see RENAMED_SPELLINGS).
_PRE_PASS_SPELLINGS: dict[str, str] = {
    "account": "account",
    "account current": "account.show",
    "account me": "account.show",
    "account platforms": "account.platforms",
    "account show": "account.show",
    "account tokens": "account.tokens",
    "account tokens issue": "account.tokens.issue",
    "account tokens revoke": "account.tokens.revoke",
    "account_current": "account.show",
    "account_me": "account.show",
    "account_platforms": "account.platforms",
    "account_show": "account.show",
    "account_tokens": "account.tokens",
    "account_tokens_issue": "account.tokens.issue",
    "account_tokens_revoke": "account.tokens.revoke",
    "acct": "account",
    "activity": "activity",
    "activity list": "activity.list",
    "activity notifications": "activity.notifications",
    "activity recent": "activity.list",
    "activity_list": "activity.list",
    "activity_notifications": "activity.notifications",
    "activity_recent": "activity.list",
    "alias": "alias",
    "alias create": "alias.create",
    "alias delete": "alias.delete",
    "alias list": "alias.list",
    "alias_create": "alias.create",
    "alias_delete": "alias.delete",
    "alias_list": "alias.list",
    "aliases": "alias",
    "artifacts": "artifacts",
    "artifacts list": "artifacts.list",
    "artifacts recent": "artifacts.list",
    "artifacts_list": "artifacts.list",
    "artifacts_recent": "artifacts.list",
    "auth": "auth",
    "auth deny": "auth.deny",
    "auth list": "auth.list",
    "auth set": "auth.set",
    "auth show": "auth.show",
    "auth test": "auth.test",
    "auth_deny": "auth.deny",
    "auth_list": "auth.list",
    "auth_set": "auth.set",
    "auth_show": "auth.show",
    "auth_test": "auth.test",
    "background": "background",
    "background clear": "background.clear",
    "background set": "background.set",
    "background set_url": "background.set_url",
    "background show": "background",
    "branch": "thread.branch",
    "browser": "browser",
    "browser default": "browser.default",
    "browser list": "browser.list",
    "browser login": "browser.login",
    "browser rename": "browser.rename",
    "browser switch": "browser.switch",
    "browser_default": "browser.default",
    "browser_list": "browser.list",
    "browser_login": "browser.login",
    "browser_rename": "browser.rename",
    "browser_switch": "browser.switch",
    "clear": "clear",
    "code": "code",
    "compact": "compact",
    "config": "settings",
    "config get": "settings.get",
    "config reload": "settings.reload",
    "config set": "settings.set",
    "config show": "settings",
    "config_get": "settings.get",
    "config_reload": "settings.reload",
    "config_set": "settings.set",
    "config_show": "settings",
    "context": "context",
    "cost": "usage",
    "doctor": "doctor",
    "doctor auth": "doctor.auth",
    "doctor model": "doctor.model",
    "doctor_auth": "doctor.auth",
    "doctor_model": "doctor.model",
    "done": "done",
    "env": "env",
    "env clear": "settings.clear",
    "env get": "env.get",
    "env set": "env.set",
    "env show": "env.show",
    "env_clear": "settings.clear",
    "env_get": "env.get",
    "env_set": "env.set",
    "env_show": "env.show",
    "fallback": "fallback",
    "fallback add": "fallback.add",
    "fallback approvals": "fallback.approvals",
    "fallback approve": "fallback.approve",
    "fallback clear": "fallback.clear",
    "fallback deny": "fallback.deny",
    "fallback list": "fallback.list",
    "fallback remove": "fallback.remove",
    "fallback revert": "fallback.revert",
    "fallback rm": "fallback.remove",
    "fallback set": "fallback.set",
    "fallback status": "fallback.status",
    "fork": "thread.branch",
    "h": "help",
    "help": "help",
    "hook": "hook",
    "hook approvals": "hook.approvals",
    "hook approve": "hook.approve",
    "hook create": "hook.create",
    "hook delete": "hook.delete",
    "hook deny": "hook.deny",
    "hook detail": "hook.show",
    "hook disable": "hook.disable",
    "hook edit": "hook.edit",
    "hook enable": "hook.enable",
    "hook history": "hook.history",
    "hook install": "hook.install",
    "hook list": "hook.list",
    "hook log": "hook.history",
    "hook show": "hook.show",
    "hook templates": "hook.templates",
    "hook test": "hook.test",
    "hook_approvals": "hook.approvals",
    "hook_approve": "hook.approve",
    "hook_create": "hook.create",
    "hook_delete": "hook.delete",
    "hook_deny": "hook.deny",
    "hook_detail": "hook.show",
    "hook_disable": "hook.disable",
    "hook_edit": "hook.edit",
    "hook_enable": "hook.enable",
    "hook_history": "hook.history",
    "hook_install": "hook.install",
    "hook_list": "hook.list",
    "hook_log": "hook.history",
    "hook_show": "hook.show",
    "hook_templates": "hook.templates",
    "hook_test": "hook.test",
    "hooks": "hook",
    "kit": "kit",
    "mcp": "mcp",
    "mcp delete": "mcp.delete",
    "mcp discover": "mcp.discover",
    "mcp list": "mcp.list",
    "mcp logs": "mcp.logs",
    "mcp remove": "mcp.delete",
    "mcp retry": "mcp.retry",
    "mcp rm": "mcp.delete",
    "mcp status": "mcp.status",
    "mcp test": "mcp.test",
    "mcp_delete": "mcp.delete",
    "mcp_discover": "mcp.discover",
    "mcp_list": "mcp.list",
    "mcp_logs": "mcp.logs",
    "mcp_remove": "mcp.delete",
    "mcp_retry": "mcp.retry",
    "mcp_rm": "mcp.delete",
    "mcp_status": "mcp.status",
    "mcp_test": "mcp.test",
    "memory": "memory",
    "memory delete": "memory.delete",
    "memory forget": "memory.delete",
    "memory limit": "memory.limit",
    "memory list": "memory.list",
    "memory save": "memory.save",
    "memory search": "memory.search",
    "memory_delete": "memory.delete",
    "memory_forget": "memory.delete",
    "memory_limit": "memory.limit",
    "memory_list": "memory.list",
    "memory_save": "memory.save",
    "memory_search": "memory.search",
    "model": "model",
    "model list": "model.list",
    "model_list": "model.list",
    "models": "model.list",
    "new": "thread.create",
    "notepad": "notepad",
    "notepad clear": "notepad.clear",
    "notepad read": "notepad.read",
    "notepad write": "notepad.write",
    "notepad_clear": "notepad.clear",
    "notepad_read": "notepad.read",
    "notepad_write": "notepad.write",
    "orchestrate": "orchestrate",
    "orchestrate clear": "orchestrate.clear",
    "orchestrate status": "orchestrate.status",
    "orchestrate_clear": "orchestrate.clear",
    "orchestrate_status": "orchestrate.status",
    "provider": "provider",
    "provider antigravity": "provider.cliproxy",
    "provider cliproxy": "provider.cliproxy",
    "provider codex": "provider.cliproxy",
    "provider gemini_cli": "provider.cliproxy",
    "provider list": "provider.list",
    "provider passback": "provider.reasoning_passback",
    "provider reasoning_passback": "provider.reasoning_passback",
    "provider set": "provider.set",
    "provider setup": "provider.setup",
    "provider switch": "provider.switch",
    "provider test": "provider.test",
    "provider_cliproxy": "provider.cliproxy",
    "provider_list": "provider.list",
    "provider_reasoning_passback": "provider.reasoning_passback",
    "provider_set": "provider.set",
    "provider_setup": "provider.setup",
    "provider_switch": "provider.switch",
    "provider_test": "provider.test",
    "prune": "prune",
    "quick": "quick",
    "reasoning": "think",
    "restart api": "restart.api",
    "restart_api": "restart.api",
    "resume": "resume",
    "scheduler": "scheduler",
    "scheduler release": "scheduler.release",
    "scheduler status": "scheduler.status",
    "scheduler_release": "scheduler.release",
    "scheduler_status": "scheduler.status",
    "sequential_tools": "sequential_tools",
    "settings": "settings",
    "settings clear": "settings.clear",
    "settings get": "settings.get",
    "settings reload": "settings.reload",
    "settings set": "settings.set",
    "settings show": "settings",
    "settings view": "settings",
    "settings_clear": "settings.clear",
    "settings_get": "settings.get",
    "settings_reload": "settings.reload",
    "settings_set": "settings.set",
    "settings_show": "settings",
    "skill": "skill",
    "skills": "skills",
    "skills disable": "skills.disable",
    "skills enable": "skills.enable",
    "skills inspect": "skills.show",
    "skills install": "skills.install",
    "skills list": "skills.list",
    "skills off": "skills.disable",
    "skills search": "skills.search",
    "skills show": "skills.show",
    "skills_disable": "skills.disable",
    "skills_enable": "skills.enable",
    "skills_inspect": "skills.show",
    "skills_install": "skills.install",
    "skills_list": "skills.list",
    "skills_search": "skills.search",
    "skills_show": "skills.show",
    "status": "status",
    "stop": "stop",
    "t": "thread",
    "tasks": "todos.list",
    "team": "team",
    "team list": "team.list",
    "team show": "team.show",
    "team_list": "team.list",
    "team_show": "team.show",
    "teams": "team",
    "think": "think",
    "think display": "think.display",
    "thinking": "think",
    "thread": "thread",
    "thread branch": "thread.branch",
    "thread compact": "thread.compact",
    "thread config": "thread.config",
    "thread create": "thread.create",
    "thread del": "thread.delete",
    "thread delete": "thread.delete",
    "thread fork": "thread.branch",
    "thread info": "thread.show",
    "thread list": "thread.list",
    "thread n": "thread.create",
    "thread new": "thread.create",
    "thread pin": "thread.pin",
    "thread rename": "thread.rename",
    "thread rm": "thread.delete",
    "thread s": "thread.switch",
    "thread show": "thread.show",
    "thread switch": "thread.switch",
    "thread_branch": "thread.branch",
    "thread_compact": "thread.compact",
    "thread_config": "thread.config",
    "thread_create": "thread.create",
    "thread_delete": "thread.delete",
    "thread_info": "thread.show",
    "thread_list": "thread.list",
    "thread_new": "thread.create",
    "thread_pin": "thread.pin",
    "thread_rename": "thread.rename",
    "thread_show": "thread.show",
    "thread_switch": "thread.switch",
    "threads": "thread",
    "todo": "todos",
    "todo add": "todos.add",
    "todo complete": "todos.complete",
    "todo delete": "todos.delete",
    "todo done": "todos.complete",
    "todo edit": "todos.edit",
    "todo list": "todos.list",
    "todo recurrence": "todos.repeat",
    "todo remove": "todos.delete",
    "todo repeat": "todos.repeat",
    "todo rm": "todos.delete",
    "todo schedule": "todos.schedule",
    "todos": "todos",
    "todos add": "todos.add",
    "todos complete": "todos.complete",
    "todos delete": "todos.delete",
    "todos edit": "todos.edit",
    "todos list": "todos.list",
    "todos recurrence": "todos.repeat",
    "todos repeat": "todos.repeat",
    "todos schedule": "todos.schedule",
    "todos_add": "todos.add",
    "todos_complete": "todos.complete",
    "todos_delete": "todos.delete",
    "todos_edit": "todos.edit",
    "todos_list": "todos.list",
    "todos_repeat": "todos.repeat",
    "todos_schedule": "todos.schedule",
    "tokens": "usage",
    "tools": "tools",
    "tools category": "tools.list",
    "tools core": "tools.list",
    "tools disable": "tools.disable",
    "tools enable": "tools.enable",
    "tools enabled": "tools.list",
    "tools list": "tools.list",
    "tools optional": "tools.list",
    "tools_category": "tools.list",
    "tools_core": "tools.list",
    "tools_disable": "tools.disable",
    "tools_enable": "tools.enable",
    "tools_enabled": "tools.list",
    "tools_list": "tools.list",
    "tools_optional": "tools.list",
    "triggers": "triggers",
    "triggers delete": "triggers.delete",
    "triggers disable": "triggers.disable",
    "triggers enable": "triggers.enable",
    "triggers history": "triggers.history",
    "triggers list": "triggers.list",
    "triggers resume": "triggers.resume",
    "triggers_delete": "triggers.delete",
    "triggers_disable": "triggers.disable",
    "triggers_enable": "triggers.enable",
    "triggers_history": "triggers.history",
    "triggers_list": "triggers.list",
    "triggers_resume": "triggers.resume",
    "usage": "usage",
    "usage session": "usage.session",
    "usage_session": "usage.session",
}

# The deliberate exceptions to the ratchet: spelling -> the id it resolves to now.
_MEANING_MOVED: dict[str, str] = {"resume": "thread.switch"}


@pytest.mark.parametrize(("spelling", "command_id"), sorted(_PRE_PASS_SPELLINGS.items()))
def test_every_spelling_that_worked_before_still_resolves(
    service: CommandService, spelling: str, command_id: str
) -> None:
    parsed = service._parse_for_registry("/" + spelling)
    assert parsed.definition is not None, f"/{spelling} stopped resolving"
    assert parsed.definition.id == _MEANING_MOVED.get(spelling, command_id)


def test_resume_is_the_one_spelling_whose_meaning_moved(
    service: CommandService,
) -> None:
    resume = service._parse_for_registry("/resume").definition
    assert resume is not None and resume.id == "thread.switch"
    redrive = service._parse_for_registry("/continue").definition
    assert redrive is not None
    assert redrive.execution_kind == "chat_stream"
    assert "iteration limit" in redrive.description

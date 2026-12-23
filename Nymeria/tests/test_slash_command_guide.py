"""The ``slash-command-guide`` skill says what the commands really do.

The guide exists to state what ``/help`` does not: who a change affects when
no scope is given, and which commands an agent can run at all. Those are
claims about handlers, and nothing else would notice one going stale, so the
scope table is checked by running a command from every row through the
agent's own tool and looking at which store it wrote.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cli_fixtures import run
import nymeria
import nymeria.core.agent as agent_module
from nymeria.core import agent_command_access, command_service
from nymeria.core.activity_log import ActivityType
from nymeria.core.command_params import bind_args
from nymeria.core.hook_manager import HookManager
from nymeria.core.user_profile import DEFAULT_GLOBAL_SKILLS
from nymeria.skills import SkillManager
from nymeria.skills.meta_tool import create_skill_meta_tool
from nymeria.tools import static_tool_catalog
from nymeria.tools.slash_command import _dispatch_command, slash_command

GUIDE = "slash-command-guide"
BUNDLED = Path(nymeria.__file__).resolve().parent / "skills_bundled"
BODY = (BUNDLED / GUIDE / "SKILL.md").read_text(encoding="utf-8")
# Prose wraps; a claim is searched for in the unwrapped text.
FLAT = " ".join(BODY.split())


def _section(heading: str) -> str:
    return BODY.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]


def _commands_in(text: str) -> list[str]:
    return [token for token in re.findall(r"`([^`\n]+)`", text) if token.startswith("/")]


def _table_rows(text: str) -> list[tuple[str, str]]:
    """``(first cell, second cell)`` of each body row of the first table."""
    rows = [line for line in text.splitlines() if line.startswith("|")][2:]
    cells = [[cell.strip() for cell in row.strip("|").split("|")] for row in rows]
    return [(row[0], row[1]) for row in cells]


# ── A backend that records which store a command wrote ────────────────────


class _Stores:
    """Every door a scoped command can write through, and what went where."""

    def __init__(self) -> None:
        self.wrote: list[str] = []
        self.role = "admin"

    async def get_settings(self, **_kw: Any) -> dict:
        return {"llm_model": "m-old", "llm_provider": "anthropic"}

    async def get_thread_config(self, *_a: Any, **_kw: Any) -> dict:
        return {}

    async def list_available_models(self, *_a: Any, **_kw: Any) -> list:
        return []

    async def get_tool_categories(self) -> dict:
        return {"categories": {}}

    async def get_default_tools(self, _user_id: str) -> dict:
        # One tool on the list and one off it, so enable and disable both move.
        return {
            "default_tools": ["tool_on"],
            "available_tools": [{"name": "tool_on"}, {"name": "tool_off"}],
        }

    async def update_settings(self, **_kw: Any) -> dict:
        self.wrote.append("server")
        return {}

    async def update_thread_config(self, *_a: Any, **_kw: Any) -> dict:
        self.wrote.append("thread")
        return {}

    async def set_default_tools(self, *_a: Any, **_kw: Any) -> dict:
        self.wrote.append("account")
        return {}

    async def plan_llm_route(self, request: dict, **_kw: Any) -> dict:
        # The plan decides what is written; the scope asked for is the claim.
        self.wrote.append({"both": "server and thread"}.get(request["scope"], request["scope"]))
        return {"status": "refused", "reason": "stop here"}

    async def create_trigger(self, _user_id: str, request: dict, **_kw: Any) -> dict:
        self.wrote.append("new thread" if request["thread_id"] is None else request["thread_id"])
        return {"id": "t1"}

    async def close(self) -> None:
        return None


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Stores:
    fake = _Stores()

    @contextmanager
    def _profile(_user_id: str):
        yield SimpleNamespace(enabled_global_skills=[])
        fake.wrote.append("account")

    agent = SimpleNamespace(
        accounts_repo=SimpleNamespace(
            get_user_by_id=lambda uid: SimpleNamespace(id=uid, role=fake.role)
        ),
        profile_manager=SimpleNamespace(atomic_update=_profile),
        settings=SimpleNamespace(),
    )
    hooks = HookManager(tmp_path)
    added = hooks.add_hook

    def _add_hook(*args: Any, **kwargs: Any):
        fake.wrote.append("thread" if kwargs["scope"] == "thread" else "account")
        return added(*args, **kwargs)

    monkeypatch.setattr(hooks, "add_hook", _add_hook)
    monkeypatch.setattr("nymeria.tools.hooks._get_hook_manager", lambda: hooks)
    monkeypatch.setattr(agent_module, "get_current_agent", lambda: agent)
    monkeypatch.setattr(command_service, "_client_for_context", lambda ctx: fake)
    monkeypatch.setattr(
        agent_command_access,
        "_instance_settings",
        lambda: SimpleNamespace(agent_command_access="full", agent_command_access_threads=""),
    )
    return fake


def _send(line: str) -> str:
    """Send ``line`` the way the agent's tool call does."""
    config: Any = {"configurable": {"user_id": "alice", "thread_id": "thread-1"}}
    return run(_dispatch_command(line, config))


# ── The scope table ───────────────────────────────────────────────────────

GLOBAL_CLAIM = (
    "`global` on `/tools`, `/hooks` and `/skills enable` means all of this user's "
    "threads. Anywhere else, `/skills install` included, it means every user on the "
    "server."
)

# One real line per command the table names, sent with no scope word.
SCOPE_EXAMPLES = {
    "/think": "/think high",
    "/tools enable": "/tools enable tool_off",
    "/tools disable": "/tools disable tool_on",
    "/skills enable": "/skills enable some-skill",
    "/skills disable": "/skills disable some-skill",
    "/memory limit": "/memory limit 5000",
    "/sequential-tools": "/sequential-tools on",
    "/hooks create": "/hooks create note --event prompt_submit --action inject_context --text hi",
    "/model <id>": "/model m-new",
    "/provider switch <name>": "/provider switch openai",
    "/fallback": "/fallback set m-new",
    "/background": "/background set m-new",
    "/settings": "/settings set llm_model m-new",
    "/env": "/env set LLM_MODEL m-new",
    "/triggers create": "/triggers create ping --text hi",
}

# How each second cell opens, and the store that sentence promises.
SCOPE_CLAIMS = {
    "This thread": "thread",
    "**The server default**": "server",
    "The server default AND this thread": "server and thread",
    "The server;": "server",
    "Fires into a thread of its own": "new thread",
}


def _scope_table() -> dict[str, str]:
    table = {}
    for commands, effect in _table_rows(_section("Who does a change affect?")):
        for command in _commands_in(commands):
            assert command not in table, f"{command} is in two rows"
            table[command] = effect
    return table


def test_every_command_in_the_scope_table_has_a_checked_example() -> None:
    # /hooks install takes the template's scope, checked on its own below.
    assert set(_scope_table()) == {*SCOPE_EXAMPLES, "/hooks install"}


@pytest.mark.parametrize("command", sorted(SCOPE_EXAMPLES))
def test_a_command_sent_without_a_scope_writes_where_the_guide_says(
    stores: _Stores, command: str
) -> None:
    effect = _scope_table()[command]
    promised = [store for opening, store in SCOPE_CLAIMS.items() if effect.startswith(opening)]
    assert len(promised) == 1, f"no single claim reads out of {effect!r}"

    out = _send(SCOPE_EXAMPLES[command])

    assert stores.wrote == promised, out


@pytest.mark.parametrize(
    ("line", "store"),
    [
        # GLOBAL_CLAIM, first sentence: all of this user's threads.
        ("/tools enable tool_off global", "account"),
        ("/tools disable tool_on global", "account"),
        ("/skills enable some-skill global", "account"),
        (
            "/hooks create note --event prompt_submit --action inject_context "
            "--text hi --scope global",
            "account",
        ),
        # GLOBAL_CLAIM, second sentence: every user on the server.
        ("/think high global", "server"),
        ("/model m-new global", "server"),
        ("/memory limit 5000 global", "server"),
        ("/sequential-tools on global", "server"),
        ("/provider switch openai global", "global"),
        # The narrower forms the guide tells the reader to use instead.
        ("/model m-new thread", "thread"),
        ("/provider switch openai thread", "thread"),
        ("/triggers create ping --text hi --thread current", "thread-1"),
    ],
)
def test_a_scope_word_writes_where_the_guide_says(stores: _Stores, line: str, store: str) -> None:
    assert GLOBAL_CLAIM in FLAT
    out = _send(line)
    assert stores.wrote == [store], out


def test_a_non_admins_agent_cannot_reach_the_server_rows(stores: _Stores) -> None:
    assert (
        "a bare `/model <id>` is refused, a bare `/provider switch` moves only this "
        "thread, and an admin has to run the rest" in FLAT
    )
    stores.role = "user"

    assert "`/model m-new thread`" in _send("/model m-new")
    assert _send("/settings set llm_model m-new").startswith("[refused]")
    assert _send("/env set LLM_MODEL m-new").startswith("[refused]")
    assert stores.wrote == []
    _send("/provider switch openai")
    assert stores.wrote == ["thread"]


def test_a_hook_template_can_reach_every_thread_unless_told_otherwise(
    stores: _Stores,
) -> None:
    effect = _scope_table()["/hooks install"]
    assert "possibly every thread" in effect and "`--scope thread`" in effect

    template = "context-checkpoint-advisory"
    assert "for all threads" in _send(f"/hooks install {template}")
    assert "for thread thread-1" in _send(f"/hooks install {template} --scope thread")


# ── Every command the guide names ─────────────────────────────────────────

USER_ONLY = "**Only the user may run it.**"


def _resolve(line: str) -> tuple[Any, Any]:
    """``(parsed line, the catalog entry it names)``."""
    parsed = command_service.get_command_service()._parse_for_registry(line)
    assert parsed.definition is not None, f"`{line}` is not a command"
    return parsed, parsed.definition


def _literal_words(parsed: Any, params: Any) -> set[str]:
    """The argument words of a shown line that nothing declares: not a
    placeholder, an option, a scope word, a number or one of the choices."""
    declared = {"x", "global", "thread", "current", "none"}
    for param in params:
        declared |= set(param.choices or ())
    return {
        word
        for word in parsed.args
        if word not in declared and not word.startswith("--") and not word.isdigit()
    }


def test_every_line_the_guide_shows_parses_as_the_command_it_means() -> None:
    # /deep is the alias the shortcut recipe makes, not a command.
    lines = [line for line in _commands_in(FLAT.split(USER_ONLY)[0]) if line != "/deep"]
    assert len(lines) > 50, "the scan found almost nothing"
    undeclared: set[str] = set()
    for line in lines:
        parsed, command = _resolve(re.sub(r"<[^>]+>", "x", line))
        assert command.agent_access != "never", line
        if command.params is None:
            continue
        _bound, error = bind_args(command.params, parsed.rest)
        assert error is None or error.missing, f"`{line}`: {error}"
        undeclared |= _literal_words(parsed, command.params)
    # Free text binds to anything (`/model shw` sets a model called shw), so
    # the few literal words that are not declared choices are listed.
    assert undeclared == {"task_failed", "deep", "think", "high"}
    kinds = set(re.findall(r"--type (\w+)", FLAT))
    assert kinds == {"task_failed", "task_skipped"}
    assert kinds <= {member.value for member in ActivityType}


def test_the_commands_handed_to_the_user_are_ones_no_agent_may_run() -> None:
    lines = _commands_in(FLAT.split(USER_ONLY)[1])
    assert lines
    for line in lines:
        assert _resolve(line)[1].agent_access == "never", line


def test_the_alias_recipe_creates_an_alias(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[dict] = []

    def _create(**kwargs: Any):
        created.append(kwargs)
        return SimpleNamespace(name=kwargs["name"], tokens=kwargs["tokens"])

    monkeypatch.setattr(
        "nymeria.core.user_aliases.get_user_aliases_repo",
        lambda: SimpleNamespace(create_alias=_create, get_alias=lambda **_kw: None),
    )
    recipe = next(line for line in _commands_in(BODY) if line.startswith("/alias create"))
    out = _send(recipe)
    assert out.startswith("[ok]"), out
    assert created[0]["name"] == "deep" and created[0]["tokens"] == ("think", "high")


def test_the_limits_in_the_guide_are_the_real_ones(stores: _Stores) -> None:
    assert f"cut at {command_service.output_budget('agent'):,} characters" in FLAT

    async def _memories(_user_id: str) -> list[dict]:
        return [{"key": f"k{i}", "value": "v" * 500} for i in range(40)]

    stores.list_memories = _memories  # type: ignore[attr-defined]
    listing = _send("/memory list")
    assert "cuts long values and stops at 25" in FLAT
    assert listing.count("vvv...") == 25 and "v" * 500 not in listing


def test_a_todo_without_a_schedule_fires_in_a_day_and_none_never_does(
    stores: _Stores,
) -> None:
    fires: list[Any] = []

    async def _add_todo(*, scheduled_for: Any, **_kw: Any) -> dict:
        fires.append(scheduled_for)
        return {"id": "abc"}

    stores.add_todo = _add_todo  # type: ignore[attr-defined]
    _send("/todos add buy milk")
    _send("/todos add buy milk --schedule none")
    assert "Without `--schedule` the command fires in one day" in FLAT
    assert fires == ["1d", None]
    # The exception in that row: the native tool has no such form.
    native = " ".join(static_tool_catalog()["nym_todo"].description.split())
    assert "there is no unscheduled" in native


def test_think_off_then_on_returns_the_thread_to_the_servers_level(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "`/think off`, then `/think on`, returns to the server's level" in FLAT
    thread: dict[str, Any] = {"reasoning_effort": "low"}

    async def _config(*_a: Any, **_kw: Any) -> dict:
        return {"llm_config": dict(thread)}

    async def _write(*_a: Any, llm_config: dict, **_kw: Any) -> dict:
        thread.update(llm_config)
        return {}

    monkeypatch.setattr(stores, "get_thread_config", _config)
    monkeypatch.setattr(stores, "update_thread_config", _write)
    _send("/think off")
    _send("/think on")
    # "" is the stored spelling of "follow the server".
    assert thread["reasoning_effort"] == ""


# ── Reaching the guide, and living without it ─────────────────────────────


def test_the_tools_pointer_loads_the_guide_on_a_thread_that_does_not_list_it(
    tmp_path: Path,
) -> None:
    """The guide is not default-on, so the pointer is how it is reached."""
    pointer = re.findall(r'Skill\(name="([a-z0-9-]+)", ttl="(\w+)"\)', slash_command.description)
    assert pointer == [(GUIDE, "1h")]
    assert GUIDE not in DEFAULT_GLOBAL_SKILLS

    manager = SkillManager(bundled_dir=BUNDLED, data_skills_dir=tmp_path / "skills")
    listed = [skill for name in DEFAULT_GLOBAL_SKILLS if (skill := manager.get(name))]
    assert len(listed) == len(DEFAULT_GLOBAL_SKILLS)
    skill_tool = create_skill_meta_tool(listed, skill_manager=manager, user_id="alice")
    assert GUIDE not in skill_tool.description
    loaded = skill_tool.func(  # type: ignore[misc]
        GUIDE,
        ttl="1h",
        tool_call_id="call-1",
        config={"configurable": {"thread_id": "thread-1", "user_id": "alice"}},
    )
    # A kit would come back as a command that binds tools; this is text only.
    assert isinstance(loaded, str)
    assert "## Who does a change affect?" in loaded


def test_the_two_costly_defaults_are_told_without_the_guide(stores: _Stores) -> None:
    """A skill body is only read when it is loaded, so the two mistakes that
    reach other users are on the command cards and in the tool as well."""
    description = " ".join((slash_command.description or "").split())
    assert "a bare `/model <id>` changes the server default for everyone" in description
    assert "no scope: the server default" in _send("/help model")
    assert "Ends every running turn on the server" in _send("/help restart api")

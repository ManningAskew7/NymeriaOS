"""What a command does when it is sent with less than it needs, or more
danger than it should act on unasked.

Three contracts, each one behavior the dispatcher owns for the whole
catalog rather than a handler remembering to do it:

- a bare family root answers with its overview AND, on a client that can
  show one, a menu of its subcommands;
- a destructive command asks a human before it acts, and ``--yes`` skips
  the question on every such command;
- a spelling whose meaning changed says so instead of silently doing the
  new thing.

Synthetic commands prove each rule can fail; the shipped catalog is then
checked for the cases the rules exist for.
"""

from __future__ import annotations

from typing import Any

import pytest

from cli_fixtures import run
from nymeria.core.command_naming import RENAMED_SPELLINGS
from nymeria.core.command_params import CommandParam
from nymeria.core.command_service import (
    CommandContext,
    CommandService,
    _CommandExecutor,
)


def _ctx(
    *,
    forms: bool = True,
    actor: str = "user",
    surface: str = "cli",
    is_admin: bool | None = True,
) -> CommandContext:
    return CommandContext(
        user_id="alice",
        thread_id="thread-1",
        actor=actor,  # type: ignore[arg-type]
        surface=surface,  # type: ignore[arg-type]
        is_admin=is_admin,
        supports_forms=forms,
    )


def _handler(monkeypatch: pytest.MonkeyPatch, command_id: str, calls: list[Any]) -> None:
    async def _cmd(self, *args: Any):  # noqa: ANN001, ANN202
        calls.append(args)
        return f"ran {command_id}"

    monkeypatch.setattr(
        _CommandExecutor, "_cmd_" + command_id.replace(".", "_"), _cmd, raising=False
    )


def _family(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any]
) -> CommandService:
    """A synthetic family: root + three subcommands, one admin-only."""
    service = CommandService()
    service.register("zzfam", description="Family overview", category="Test", params=())
    service.register("zzfam list", description="List the things", category="Test", params=())
    service.register(
        "zzfam show",
        description="Show one thing",
        category="Test",
        params=(CommandParam("id", required=True),),
    )
    service.register(
        "zzfam purge",
        description="Purge the things",
        category="Test",
        params=(),
        requires_admin=True,
        mutates_state=True,
    )
    for command_id in ("zzfam", "zzfam.list", "zzfam.show", "zzfam.purge"):
        _handler(monkeypatch, command_id, calls)
    return service


def _menu_options(result) -> list[dict[str, Any]]:
    form = (result.data or {}).get("form")
    assert form is not None, result.markdown
    radio = next(
        field for field in form["tabs"][0]["fields"] if field["kind"] == "radio"
    )
    return radio["options"]


# -- bare family root ------------------------------------------------------


def test_bare_family_root_returns_overview_and_subcommand_menu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _family(monkeypatch, calls)

    result = run(service.execute(_ctx(), "/zzfam", api=object()))

    assert result.success is True
    # The overview still prints: the menu is in addition, not instead.
    assert "ran zzfam" in result.markdown
    options = _menu_options(result)
    assert [option["id"] for option in options] == ["list", "show", "purge"]
    show = next(option for option in options if option["id"] == "show")
    assert show["meta"] == "<id>"
    assert show["description"] == "Show one thing"
    # Selecting a row dispatches the subcommand exactly as if typed.
    form = result.data["form"]
    assert form["submit"]["command"] == "zzfam {action}"


def test_family_menu_goes_only_to_form_capable_humans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _family(monkeypatch, calls)

    formless = run(service.execute(_ctx(forms=False), "/zzfam", api=object()))
    assert formless.success is True
    assert "ran zzfam" in formless.markdown
    assert not (formless.data or {}).get("form")

    agent = run(
        service.execute(
            _ctx(forms=True, actor="agent", surface="agent"), "/zzfam", api=object()
        )
    )
    assert not (agent.data or {}).get("form")


def test_family_menu_offers_only_what_the_caller_may_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _family(monkeypatch, calls)

    result = run(service.execute(_ctx(is_admin=False), "/zzfam", api=object()))

    assert [option["id"] for option in _menu_options(result)] == ["list", "show"]


def test_family_menu_is_not_attached_when_the_root_was_given_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = CommandService()
    service.register(
        "zzopt",
        description="Root with an optional filter",
        category="Test",
        params=(CommandParam("filter"),),
    )
    service.register("zzopt list", description="List", category="Test", params=())
    service.register("zzopt show", description="Show", category="Test", params=())
    _handler(monkeypatch, "zzopt", calls)

    bare = run(service.execute(_ctx(), "/zzopt", api=object()))
    assert (bare.data or {}).get("form")

    filtered = run(service.execute(_ctx(), "/zzopt recent", api=object()))
    assert filtered.success is True
    assert not (filtered.data or {}).get("form")


def test_single_subcommand_family_gets_no_menu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = CommandService()
    service.register("zzone", description="Root", category="Test", params=())
    service.register("zzone only", description="Only", category="Test", params=())
    _handler(monkeypatch, "zzone", calls)

    result = run(service.execute(_ctx(), "/zzone", api=object()))

    assert result.success is True
    assert not (result.data or {}).get("form")


def test_rootless_family_opens_its_menu_instead_of_an_error() -> None:
    service = CommandService()

    forms = run(service.execute(_ctx(), "/restart", api=object()))
    assert forms.success is True
    assert [option["id"] for option in _menu_options(forms)] == ["api"]

    # Formless callers keep the usage error they have always had.
    formless = run(service.execute(_ctx(forms=False), "/restart", api=object()))
    assert formless.success is False
    assert "requires a subcommand" in formless.markdown


def test_rootless_family_menu_hides_what_the_caller_cannot_run() -> None:
    service = CommandService()

    result = run(service.execute(_ctx(is_admin=False), "/restart", api=object()))

    # `/restart api` is admin-only: with nothing to offer there is no menu,
    # and the caller gets the plain usage error instead of an empty panel.
    assert result.success is False
    assert not (result.data or {}).get("form")


# -- confirmation ----------------------------------------------------------


def _wipe(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any], **register: Any
) -> CommandService:
    service = CommandService()
    register.setdefault("params", ())
    service.register(
        "zzwipe",
        description="Wipe the thing",
        category="Test",
        mutates_state=True,
        confirm=True,
        **register,
    )
    _handler(monkeypatch, "zzwipe", calls)
    return service


def test_destructive_command_asks_before_acting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _wipe(monkeypatch, calls)

    result = run(service.execute(_ctx(), "/zzwipe", api=object()))

    assert calls == [], "the command ran without being confirmed"
    assert result.success is True
    form = result.data["form"]
    tab = form["tabs"][0]
    assert tab["fields"] == []
    # Confirming dispatches the same line, pre-confirmed.
    assert tab["submit"]["command"] == "zzwipe --yes"
    assert "cannot be undone" in tab["description"]


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_yes_skips_the_question(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    calls: list[Any] = []
    service = _wipe(monkeypatch, calls)

    result = run(service.execute(_ctx(), f"/zzwipe {flag}", api=object()))

    assert len(calls) == 1
    assert "ran zzwipe" in result.markdown
    assert not (result.data or {}).get("form")


def test_confirming_carries_the_typed_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _wipe(
        monkeypatch,
        calls,
        params=(CommandParam("target", required=True),),
    )

    asked = run(service.execute(_ctx(), "/zzwipe old-thing", api=object()))
    assert calls == []
    confirmed_line = asked.data["form"]["tabs"][0]["submit"]["command"]
    assert confirmed_line == "zzwipe old-thing --yes"

    run(service.execute(_ctx(), "/" + confirmed_line, api=object()))
    assert len(calls) == 1
    (bound,) = calls[0]
    # The pre-confirmation never reaches the handler as an argument.
    assert bound.get("target") == "old-thing"


def test_missing_argument_is_answered_before_any_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _wipe(
        monkeypatch,
        calls,
        params=(CommandParam("target", required=True),),
    )

    result = run(service.execute(_ctx(), "/zzwipe", api=object()))

    assert calls == []
    assert result.success is False
    assert "target" in result.markdown
    assert not (result.data or {}).get("form")


@pytest.mark.parametrize(
    ("forms", "actor", "surface"),
    [
        (False, "user", "telegram"),
        (False, "user", "desktop"),
        (False, "agent", "agent"),
        # An agent is never asked even if its caller claims forms.
        (True, "agent", "agent"),
    ],
)
def test_callers_that_cannot_be_asked_act_at_once(
    monkeypatch: pytest.MonkeyPatch, forms: bool, actor: str, surface: str
) -> None:
    calls: list[Any] = []
    service = _wipe(monkeypatch, calls)

    result = run(
        service.execute(
            _ctx(forms=forms, actor=actor, surface=surface), "/zzwipe", api=object()
        )
    )

    assert len(calls) == 1
    assert "ran zzwipe" in result.markdown


def test_yes_is_accepted_by_formless_callers_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    service = _wipe(monkeypatch, calls)

    result = run(
        service.execute(_ctx(forms=False, surface="telegram"), "/zzwipe --yes", api=object())
    )

    assert result.success is True
    assert len(calls) == 1


def test_declared_yes_flag_still_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three shipped commands declare ``--yes`` themselves; the dispatcher
    reads the bound flag for those instead of stripping the token."""
    calls: list[Any] = []
    service = _wipe(
        monkeypatch,
        calls,
        params=(
            CommandParam("target", required=True),
            CommandParam("yes", kind="flag", type="bool", aliases=("-y",)),
        ),
    )

    asked = run(service.execute(_ctx(), "/zzwipe thing", api=object()))
    assert calls == []
    assert asked.data["form"]

    run(service.execute(_ctx(), "/zzwipe thing --yes", api=object()))
    assert len(calls) == 1


def test_shipped_destructive_commands_are_confirm_gated() -> None:
    service = CommandService()
    gated = {cid for cid, cmd in service._commands.items() if cmd.confirm}
    assert gated == {
        "clear",
        "prune",
        "restart.api",
        "notepad.clear",
        "thread.delete",
        "todos.delete",
        "hook.delete",
        "triggers.delete",
        "mcp.delete",
        "memory.delete",
        "account.tokens.revoke",
        "tools.defaults.set",
        "tools.defaults.reset",
    }


def test_shipped_clear_asks_on_the_cli_and_acts_nowhere_else() -> None:
    class _Api:
        def __init__(self) -> None:
            self.cleared = 0

        async def clear_thread(self, thread_id: str) -> dict[str, Any]:
            self.cleared += 1
            return {"success": True}

        def __getattr__(self, name: str):  # any other door: not used here
            raise AttributeError(name)

    api = _Api()
    service = CommandService()

    asked = run(service.execute(_ctx(), "/clear", api=api))
    assert api.cleared == 0
    assert asked.data["form"]["tabs"][0]["submit"]["command"] == "clear --yes"

    run(service.execute(_ctx(), "/clear --yes", api=api))
    assert api.cleared == 1

    run(service.execute(_ctx(forms=False, surface="desktop"), "/clear", api=api))
    assert api.cleared == 2


# -- what a hand-declared entry says Enter does ------------------------------


def _declared(bare: str) -> list[str]:
    # The chat-stream commands run in the turn loop, not through execute().
    return sorted(
        cid
        for cid, cmd in CommandService()._commands.items()
        if cmd.bare == bare and cmd.execution_kind == "command"
    )


def _send_bare(command_id: str):
    from test_command_service import _ModelCatalogCommandApi

    service = CommandService()
    typed = f"/{service._commands[command_id].name}"
    return run(service.execute(_ctx(), typed, api=_ModelCatalogCommandApi()))


@pytest.mark.parametrize("command_id", _declared("picker"))
def test_a_command_declared_a_picker_opens_one(command_id: str) -> None:
    """``bare=`` is the author's word for what the handler does, and the menus
    repeat it; `/provider setup` said "picker" and answered a usage error."""
    result = _send_bare(command_id)

    assert result.success is True, result.markdown
    form = (result.data or {}).get("form")
    assert form is not None, f"{command_id} opened nothing: {result.markdown}"
    assert any(field.get("options") for field in form["tabs"][0]["fields"])


@pytest.mark.parametrize("command_id", _declared("view"))
def test_a_command_declared_a_view_prints_and_opens_nothing(command_id: str) -> None:
    result = _send_bare(command_id)

    assert result.success is True, result.markdown
    assert not (result.data or {}).get("form")


@pytest.mark.parametrize("command_id", _declared("args"))
def test_a_command_declared_to_need_arguments_asks_for_them(command_id: str) -> None:
    result = _send_bare(command_id)

    assert result.success is False
    assert "Usage: /" in result.markdown
    assert not (result.data or {}).get("form")


# -- renamed spellings -----------------------------------------------------


def test_bare_resume_says_what_replaced_its_old_meaning() -> None:
    result = run(
        CommandService().execute(
            _ctx(forms=False, surface="desktop"), "/resume", api=object()
        )
    )

    assert RENAMED_SPELLINGS["resume"] in result.markdown
    assert "/continue" in result.markdown


def test_resume_with_a_target_is_the_new_meaning_and_gets_no_note() -> None:
    service = CommandService()
    parsed = service._parse_for_registry("/resume my-thread")
    assert parsed.definition is not None
    assert parsed.definition.id == "thread.switch"
    assert service._renamed_spelling_note(_ctx(), "/resume my-thread") is None


def test_agents_are_not_told_about_old_habits() -> None:
    service = CommandService()
    assert (
        service._renamed_spelling_note(_ctx(actor="agent", surface="agent"), "/resume")
        is None
    )
    assert service._renamed_spelling_note(_ctx(), "/resume") is not None
    # An unrelated bare command never gets a note.
    assert service._renamed_spelling_note(_ctx(), "/status") is None

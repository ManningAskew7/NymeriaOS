"""Catalog metadata every command menu reads: the ``on_enter`` marker, the
disclosure tier, and listed aliases.

These are the facts a client needs to answer, before the user presses
Enter, "will this open a panel, ask me for something, or act?". They are
derived in ONE place (``on_enter_for``) so the CLI panel, the GUI palettes
and ``/help`` cannot disagree, and the tests here pin the derivation against
both synthetic commands (each rule able to fail) and the shipped catalog.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nymeria.api.routers.commands import create_commands_router
from nymeria.core.accounts import AuthenticatedUser
from nymeria.core.command_form_generation import can_generate_param_form
from nymeria.core.command_params import CommandParam
from nymeria.core.command_service import (
    FAMILY_MENU_MIN_SUBCOMMANDS,
    CommandService,
    on_enter_for,
)


def _registered(service: CommandService, name: str, **kwargs):
    kwargs.setdefault("description", "test command")
    kwargs.setdefault("category", "Test")
    service.register(name, **kwargs)
    return service._commands[".".join(name.split())]


def _marker(cmd, *, forms: bool, children: bool = False) -> str:
    return on_enter_for(cmd, has_children=children, supports_forms=forms)


# -- the derivation, one rule at a time -----------------------------------


def test_read_only_command_with_no_arguments_is_a_view() -> None:
    cmd = _registered(CommandService(), "zzview", params=())
    assert _marker(cmd, forms=True) == "view"
    assert _marker(cmd, forms=False) == "view"


def test_state_changing_command_with_no_arguments_acts() -> None:
    cmd = _registered(CommandService(), "zzact", params=(), mutates_state=True)
    assert _marker(cmd, forms=True) == "acts"
    assert _marker(cmd, forms=False) == "acts"


def test_required_free_text_argument_needs_typed_input_everywhere() -> None:
    cmd = _registered(
        CommandService(),
        "zzargs",
        params=(CommandParam("title", required=True),),
        mutates_state=True,
    )
    assert _marker(cmd, forms=True) == "args"
    assert _marker(cmd, forms=False) == "args"


def test_required_choice_argument_is_a_picker_only_for_form_callers() -> None:
    cmd = _registered(
        CommandService(),
        "zzpick",
        params=(CommandParam("mode", required=True, choices=("a", "b")),),
    )
    assert _marker(cmd, forms=True) == "picker"
    # A formless caller gets the usage error, so it must be told to type.
    assert _marker(cmd, forms=False) == "args"


def test_declared_picker_still_prints_its_readout_for_formless_callers() -> None:
    # The /model shape: bare is valid, prints the current state, and a
    # form-capable caller also gets the picker.
    cmd = _registered(
        CommandService(),
        "zzdeclared",
        params=(CommandParam("name"),),
        bare="picker",
    )
    assert _marker(cmd, forms=True) == "picker"
    assert _marker(cmd, forms=False) == "view"


def test_family_root_is_a_menu_for_forms_and_a_view_without() -> None:
    cmd = _registered(CommandService(), "zzfamily", params=())
    assert _marker(cmd, forms=True, children=True) == "menu"
    assert _marker(cmd, forms=False, children=True) == "view"


def test_confirm_gated_command_confirms_for_forms_and_acts_without() -> None:
    cmd = _registered(
        CommandService(), "zzwipe", params=(), mutates_state=True, confirm=True
    )
    assert _marker(cmd, forms=True) == "confirm"
    assert _marker(cmd, forms=False) == "acts"


def test_missing_argument_outranks_the_confirmation() -> None:
    # `/thread delete` bare cannot confirm anything yet: it has no target.
    cmd = _registered(
        CommandService(),
        "zzdelete",
        params=(CommandParam("id", required=True),),
        mutates_state=True,
        confirm=True,
    )
    assert _marker(cmd, forms=True) == "args"


def test_declared_bare_wins_over_every_derived_rule() -> None:
    cmd = _registered(
        CommandService(),
        "zzoverride",
        params=(CommandParam("mode", choices=("on", "off")),),
        mutates_state=True,
        bare="view",
    )
    assert _marker(cmd, forms=True) == "view"
    assert _marker(cmd, forms=True, children=True) == "view"


# -- the shipped catalog ---------------------------------------------------


def _catalog(*, forms: bool):
    service = CommandService()
    return service, {
        info.id: info
        for info in service.list_commands(
            "user", surface="cli", is_admin=True, supports_forms=forms
        )
    }


def test_generated_picker_marker_only_where_a_form_can_be_generated() -> None:
    service, infos = _catalog(forms=True)
    pickers = [cid for cid, info in infos.items() if info.on_enter == "picker"]
    assert pickers, "the catalog lost every picker"
    for command_id in pickers:
        definition = service._commands[command_id]
        assert definition.bare == "picker" or can_generate_param_form(definition), (
            f"{command_id} is marked 'picker' but nothing produces its form"
        )


def test_menu_marker_is_exactly_the_families_with_a_real_choice() -> None:
    service, infos = _catalog(forms=True)
    menus = {cid for cid, info in infos.items() if info.on_enter == "menu"}
    expected = {
        cid
        for cid, definition in service._commands.items()
        if definition.bare is None
        and len(service._subcommands_for_path(definition.path))
        >= FAMILY_MENU_MIN_SUBCOMMANDS
    }
    assert menus == expected
    assert "thread" in menus and "todos" in menus
    # One subcommand is not a choice worth a panel.
    assert infos["usage"].on_enter == "view"


def test_formless_callers_are_never_promised_a_panel() -> None:
    _, infos = _catalog(forms=False)
    promised = {
        cid
        for cid, info in infos.items()
        if info.on_enter in {"picker", "menu", "confirm"}
    }
    assert promised == set()


@pytest.mark.parametrize(
    ("command_id", "forms", "expected"),
    [
        # Hand-authored bare pickers.
        ("model", True, "picker"),
        ("model", False, "view"),
        ("think", True, "picker"),
        # Generated rescue pickers.
        ("thread.switch", True, "picker"),
        ("thread.switch", False, "args"),
        ("tools.enable", True, "picker"),
        # Free-text required argument.
        ("thread.rename", True, "args"),
        ("quick", True, "args"),
        # Optional mode whose bare form reports the current value.
        ("sequential_tools", True, "view"),
        ("think.display", True, "view"),
        ("memory.limit", True, "view"),
        # Act-now commands.
        ("compact", True, "acts"),
        ("stop", True, "acts"),
        ("thread.create", True, "acts"),
        # Destructive: asks first where it can, acts where it cannot.
        ("clear", True, "confirm"),
        ("clear", False, "acts"),
        ("notepad.clear", True, "confirm"),
        ("restart.api", True, "confirm"),
        # Read-only.
        ("status", True, "view"),
        ("context", True, "view"),
        ("thread.list", True, "view"),
    ],
)
def test_shipped_markers(command_id: str, forms: bool, expected: str) -> None:
    _, infos = _catalog(forms=forms)
    assert infos[command_id].on_enter == expected


# -- registration rules ----------------------------------------------------


def test_listed_alias_resolves_and_carries_its_own_row() -> None:
    service = CommandService()
    _registered(
        service,
        "zzthing make",
        params=(CommandParam("title", kind="rest"),),
        listed_aliases={"zzmake": "Make a thing"},
    )
    parsed = service._parse_for_registry("/zzmake hello there")
    assert parsed.definition is not None
    assert parsed.definition.id == "zzthing.make"
    assert parsed.rest == "hello there"

    info = service.find_command("zzthing make")
    assert info is not None
    assert info.listed_aliases == [
        {
            "name": "zzmake",
            # The alias spelling with the arguments it takes, not the path
            # it resolves to.
            "usage": "/zzmake [title]",
            "description": "Make a thing",
        }
    ]


def test_listed_alias_keeps_its_position_among_plain_aliases() -> None:
    # Telegram names a menu entry after the FIRST single-token alias, so
    # promoting an existing alias must not reorder the tuple.
    service = CommandService()
    cmd = _registered(
        service,
        "zzthing open",
        params=(),
        aliases=("zzthing_open", "zzopen", "zzo"),
        listed_aliases={"zzopen": "Open the thing"},
    )
    assert cmd.aliases == (("zzthing_open",), ("zzopen",), ("zzo",))


def test_listed_alias_needs_a_description() -> None:
    with pytest.raises(ValueError, match="needs a description"):
        _registered(
            CommandService(), "zzbad", params=(), listed_aliases={"zzb": "  "}
        )


def test_listed_alias_cannot_also_inject_arguments() -> None:
    with pytest.raises(ValueError, match="injected alias"):
        _registered(
            CommandService(),
            "zzinj",
            params=(CommandParam("mode"),),
            listed_aliases={"zzi": "Inject"},
            injected_aliases={"zzi": "on"},
        )


def test_listed_alias_cannot_take_another_commands_spelling() -> None:
    with pytest.raises(ValueError, match="conflicts with command path"):
        _registered(
            CommandService(), "zzsteal", params=(), listed_aliases={"status": "x"}
        )


def test_legacy_agent_allowed_false_means_never() -> None:
    cmd = _registered(CommandService(), "zzlegacy", params=(), agent_allowed=False)
    assert cmd.agent_access == "never"
    assert cmd.agent_allowed is False


def test_agent_access_and_legacy_flag_together_is_a_contradiction() -> None:
    with pytest.raises(ValueError, match="not both"):
        _registered(
            CommandService(),
            "zzboth",
            params=(),
            agent_allowed=True,
            agent_access="full",
        )


def test_agent_reason_on_an_open_command_is_rejected() -> None:
    with pytest.raises(ValueError, match="open to every agent"):
        _registered(
            CommandService(), "zzreason", params=(), agent_reason="because"
        )


def test_built_in_hand_parsed_command_must_declare_its_bare_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command with no declared params gives the marker nothing to derive
    from. The rule is build-failing for the shipped catalog and deliberately
    silent for runtime registrations (plugins and tests)."""
    from nymeria.core import command_service as module

    original = module.register_default_commands

    def _with_undeclared(service: CommandService) -> None:
        original(service)
        service.register("zzundeclared", description="x", category="Test")

    monkeypatch.setattr(module, "register_default_commands", _with_undeclared)
    with pytest.raises(ValueError, match="declare bare="):
        CommandService()

    monkeypatch.setattr(module, "register_default_commands", original)
    service = CommandService()
    service.register("zzruntime", description="x", category="Test")
    service.validate_registry()


# -- the wire --------------------------------------------------------------


def _client() -> TestClient:
    app = FastAPI()

    async def verify_api_key() -> AuthenticatedUser:
        return AuthenticatedUser(
            id="admin",
            email="admin@example.test",
            display_name="Admin",
            role="admin",
        )

    app.include_router(create_commands_router(verify_api_key))
    return TestClient(app)


def test_commands_api_reports_markers_for_the_callers_capability() -> None:
    client = _client()
    headers = {"Authorization": "Bearer token"}

    plain = {
        item["id"]: item
        for item in client.get(
            "/commands", params={"surface": "desktop"}, headers=headers
        ).json()
    }
    forms = {
        item["id"]: item
        for item in client.get(
            "/commands",
            params={"surface": "cli", "supports_forms": "true"},
            headers=headers,
        ).json()
    }

    assert plain["thread"]["on_enter"] == "view"
    assert forms["thread"]["on_enter"] == "menu"
    assert plain["thread.switch"]["on_enter"] == "args"
    assert forms["thread.switch"]["on_enter"] == "picker"
    assert plain["clear"]["on_enter"] == "acts"
    assert forms["clear"]["on_enter"] == "confirm"
    assert forms["status"]["tier"] in {"essential", "standard", "power"}
    assert forms["status"]["agent_access"] == "open"
    assert isinstance(forms["status"]["listed_aliases"], list)

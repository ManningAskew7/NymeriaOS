from __future__ import annotations

from nymeria.triggers.cli.commands import Command, CommandRegistry
from nymeria.triggers.cli.rendering.slash_panel import (
    ON_ENTER_MARKERS,
    filter_commands,
    slash_panel_fragments,
    slash_panel_height,
    slash_usage_hint,
    slash_panel_visible,
)


def _registry() -> CommandRegistry:
    registry = CommandRegistry()
    registry.register(
        Command(
            name="loop",
            description="Run a prompt on a recurring interval",
            handler=lambda _s, _a: None,
            aliases=["/l"],
        )
    )
    registry.register(
        Command(
            name="login",
            description="Authenticate with the API",
            handler=lambda _s, _a: None,
        )
    )
    registry.register(
        Command(
            name="model",
            description="Change the active LLM",
            handler=lambda _s, _a: None,
            subcommands={
                "gpt-5.5": Command(
                    name="gpt-5.5",
                    description="Switch to GPT-5.5",
                    handler=lambda _s, _a: None,
                ),
                "claude": Command(
                    name="claude",
                    description="Switch to Claude",
                    handler=lambda _s, _a: None,
                ),
            },
        )
    )
    return registry


def test_visibility_requires_leading_slash() -> None:
    assert slash_panel_visible("/") is True
    assert slash_panel_visible("  /loop") is False
    assert slash_panel_visible("") is False
    assert slash_panel_visible("hello") is False
    assert slash_panel_visible(" hi /loop") is False


def test_filter_shows_all_roots_for_bare_slash() -> None:
    matches = filter_commands("/", _registry())
    names = {match.text for match in matches}
    assert {"/loop", "/login", "/model"}.issubset(names)
    # No aliases shown in the panel
    assert "/l" not in names
    # No subcommands until space is typed
    assert "/model gpt-5.5" not in names


def test_filter_prefix_narrows_root_commands() -> None:
    matches = filter_commands("/lo", _registry())
    names = sorted(match.text for match in matches)
    assert names == ["/login", "/loop"]


def test_filter_switches_to_subcommands_on_space() -> None:
    matches = filter_commands("/model ", _registry())
    names = [match.text for match in matches]
    # The command typed leads its subcommands.
    assert names[0] == "/model"
    assert sorted(names[1:]) == ["/model claude", "/model gpt-5.5"]


def test_filter_narrows_subcommands_by_suffix() -> None:
    matches = filter_commands("/model gpt", _registry())
    names = [match.text for match in matches]
    assert names == ["/model gpt-5.5"]


def test_usage_hint_uses_exact_command_usage_suffix() -> None:
    registry = CommandRegistry()
    registry.register(
        Command(
            name="model",
            description="Change the active LLM",
            usage="/model [name] [global|thread]",
            handler=lambda _s, _a: None,
            subcommands={
                "set": Command(
                    name="set",
                    description="Set model",
                    usage="set <model-id>",
                    handler=lambda _s, _a: None,
                )
            },
        )
    )

    assert slash_usage_hint("/help", registry) == " [query]"
    assert slash_usage_hint("/help ", registry) == "[query]"
    assert slash_usage_hint("/model", registry) == " [name] [global|thread]"
    assert slash_usage_hint("/model ", registry) == "[name] [global|thread]"
    assert slash_usage_hint("/model set", registry) == " <model-id>"
    assert slash_usage_hint("/model set ", registry) == "<model-id>"


def test_usage_hint_ignores_non_exact_or_hidden_commands() -> None:
    registry = CommandRegistry()
    registry.register(
        Command(
            name="color",
            description="Set session color",
            usage="/color [red|blue|default]",
            handler=lambda _s, _a: None,
        )
    )
    registry.register(
        Command(
            name="secret",
            description="Hidden command",
            usage="/secret <value>",
            handler=lambda _s, _a: None,
            hidden=True,
        )
    )

    assert slash_usage_hint("/co", registry) == ""
    assert slash_usage_hint("/color red", registry) == ""
    assert slash_usage_hint(" /color", registry) == ""
    assert slash_usage_hint("/secret", registry) == ""
    assert slash_usage_hint("/cls", registry) == ""


def test_height_matches_visible_rows() -> None:
    registry = _registry()
    assert slash_panel_height("", registry) == 0
    assert slash_panel_height("/zzz", registry) == 1  # "no matches" hint
    assert slash_panel_height("/lo", registry) == 2  # /login + /loop
    # The bare "/" height should equal the number of visible root commands
    # (registry includes built-in /help and /quit alongside our test commands)
    assert slash_panel_height("/", registry) == len(filter_commands("/", registry))


def test_height_caps_with_overflow_hint() -> None:
    registry = CommandRegistry()
    for index in range(15):
        registry.register(
            Command(
                name=f"cmd{index:02d}",
                description=f"Command {index}",
                handler=lambda _s, _a: None,
            )
        )
    # Default max_rows=10 visible + 1 overflow hint
    assert slash_panel_height("/", registry) == 11


def test_fragments_render_panel_width() -> None:
    fragments = slash_panel_fragments("/lo", _registry(), width=60)
    assert fragments  # non-empty when visible
    # Each line should pad to panel width (verified by no fragment exceeding it)
    line_widths: list[int] = []
    accumulator = 0
    for _style, text in fragments:
        if "\n" in text:
            line_widths.append(accumulator)
            accumulator = 0
        else:
            accumulator += len(text)
    line_widths.append(accumulator)
    assert all(width <= 60 for width in line_widths)
    assert all(width > 0 for width in line_widths)


def test_fragments_include_command_text() -> None:
    fragments = slash_panel_fragments("/loo", _registry(), width=80)
    rendered = "".join(text for _style, text in fragments)
    assert "/loop" in rendered
    assert "recurring interval" in rendered


def test_fragments_mark_selected_row() -> None:
    fragments = slash_panel_fragments("/lo", _registry(), width=80, selected_index=1)

    selected_names = [
        text
        for style, text in fragments
        if style == "class:slash-panel.selected.name"
    ]

    assert selected_names
    assert selected_names[0].strip() == "/loop"


def test_fragments_scroll_window_to_selected_overflow_row() -> None:
    registry = CommandRegistry()
    for index in range(15):
        registry.register(
            Command(
                name=f"cmd{index:02d}",
                description=f"Command {index}",
                handler=lambda _s, _a: None,
            )
        )

    target_index = next(
        index
        for index, item in enumerate(filter_commands("/", registry))
        if item.text == "/cmd14"
    )
    fragments = slash_panel_fragments(
        "/",
        registry,
        width=80,
        selected_index=target_index,
    )
    rendered = "".join(text for _style, text in fragments)
    selected_names = [
        text
        for style, text in fragments
        if style == "class:slash-panel.selected.name"
    ]

    assert "/cmd14" in rendered
    assert "/cmd00" not in rendered
    assert selected_names[0].strip() == "/cmd14"


def test_fragments_empty_when_panel_hidden() -> None:
    assert slash_panel_fragments("", _registry(), width=80) == []
    assert slash_panel_fragments(" /lo", _registry(), width=80) == []
    assert slash_panel_fragments("hello", _registry(), width=80) == []


# ── Family expansion, alias rows, Enter markers (slash-command level-up) ────
#
# The catalog below is shaped like `GET /commands` (the plan's wire
# contract: `on_enter`, `tier`, `listed_aliases`, displayed `aliases`) and
# goes through the real registration path, so these pin what the panel makes
# of the contract, independent of what the shipped registry lists today.
# Edges deliberately not swept: unicode spellings (the registry casefolds
# names on registration, covered by its own tests) and a catalog with no
# commands at all (the panel then shows only the local builtins).


def _info(
    *path: str,
    usage: str = "",
    on_enter: str = "view",
    tier: str = "standard",
    aliases: tuple[str, ...] = (),
    listed: tuple[tuple[str, str, str], ...] = (),
    user_aliases: tuple[str, ...] = (),
) -> dict:
    name = " ".join(path)
    return {
        "id": ".".join(path),
        "name": name,
        "path": list(path),
        "usage": usage or f"/{name}",
        "description": f"About {name}",
        "category": "Thread",
        "execution_kind": "command",
        "aliases": list(aliases),
        "user_aliases": list(user_aliases),
        "listed_aliases": [
            {"name": alias, "usage": alias_usage, "description": description}
            for alias, alias_usage, description in listed
        ],
        "on_enter": on_enter,
        "tier": tier,
    }


_CATALOG = [
    _info("thread", on_enter="menu", aliases=("/threads", "/t")),
    _info("thread", "list", aliases=("/sessions",)),
    _info(
        "thread", "switch",
        usage="/thread switch <id-or-title>",
        on_enter="picker",
        tier="essential",
        aliases=("/switch", "/resume"),
        listed=(("resume", "/resume <id-or-title>", "Open another thread"),),
    ),
    _info(
        "thread", "create",
        usage="/thread create [title]",
        on_enter="acts",
        tier="essential",
        aliases=("/thread new", "/new"),
        listed=(("new", "/new [title]", "Start a new thread"),),
    ),
    _info("thread", "rename", usage="/thread rename <title>", on_enter="args", aliases=("/title",)),
    _info("thread", "delete", usage="/thread delete <id> [--yes]", on_enter="confirm"),
    _info(
        "think",
        usage="/think [level]",
        on_enter="picker",
        tier="essential",
        aliases=("/effort",),
        user_aliases=("/deep",),
    ),
    _info("tools", on_enter="menu", aliases=("/tool",)),
    _info("tools", "list"),
    _info("tools", "enable", usage="/tools enable <name>", on_enter="args"),
    _info("skill", usage="/skill <name> [prompt]", on_enter="args"),
    _info("skills", on_enter="menu"),
    _info("skills", "list"),
    _info("todos", on_enter="menu"),
    _info("todos", "add", usage="/todos add <task>", on_enter="args"),
    _info("clear", on_enter="confirm", tier="essential"),
    _info("status", tier="essential"),
    _info("debug", tier="power"),
]


def _catalog_registry() -> CommandRegistry:
    from nymeria.triggers.cli.commands.backend import BackendCommandProvider

    registry = CommandRegistry(include_builtins=False)
    provider = BackendCommandProvider(_CATALOG)
    provider.register(registry)
    # A CLI-local root sharing the `/tool` prefix, as /toolicon does.
    registry.register(
        Command(
            name="toolicon",
            description="Customize the tool-row icon",
            usage="/toolicon <glyph>",
            handler=lambda _s, _a: None,
            on_enter="view",
        )
    )
    provider.register_user_alias_proxies(registry)
    return registry


def _texts(query: str, registry: CommandRegistry | None = None) -> list[str]:
    return [row.text for row in filter_commands(query, registry or _catalog_registry())]


def _rendered_rows(query: str, *, width: int = 100) -> list[tuple[str, str]]:
    return _rendered_rows_for(query, _catalog_registry(), width=width)


def _rendered_rows_for(
    query: str, registry: CommandRegistry, *, width: int = 100
) -> list[tuple[str, str]]:
    """(row text, marker style) for each rendered panel line."""
    fragments = slash_panel_fragments(query, registry, width=width, max_rows=50)
    rows: list[tuple[str, str]] = []
    text, marker_style = "", ""
    for style, chunk in fragments:
        if chunk == "\n":
            rows.append((text, marker_style))
            text, marker_style = "", ""
            continue
        text += chunk
        if "slash-panel.marker" in style:
            marker_style = style
    rows.append((text, marker_style))
    return rows


def test_a_family_root_lists_its_subcommands_before_any_space() -> None:
    rows = filter_commands("/thread", _catalog_registry())

    assert [row.text for row in rows] == [
        "/thread",
        # Essentials lead the family, then the rest alphabetically.
        "/thread create",
        "/thread switch",
        "/thread delete",
        "/thread list",
        "/thread rename",
    ]
    hints = {row.text: row.hint for row in rows}
    assert hints["/thread switch"] == " <id-or-title>"
    assert hints["/thread delete"] == " <id> [--yes]"
    rendered = "\n".join(text for text, _style in _rendered_rows("/thread"))
    assert "/thread switch <id-or-title>" in rendered


def test_a_unique_prefix_expands_the_same_family() -> None:
    texts = _texts("/thr")
    assert texts[0] == "/thread"
    assert "/thread switch" in texts
    assert texts == _texts("/thread")
    # `/threads` is an alias of the root already listed: no second row.
    assert "/threads" not in texts


def test_a_prefix_several_roots_share_lists_roots_only() -> None:
    texts = _texts("/t")

    assert {"/thread", "/think", "/tools", "/todos", "/toolicon"} <= set(texts)
    assert not [text for text in texts if " " in text], texts
    # `/t` is also an alias of /thread here (as in the shipped catalog): a
    # lone letter is the start of every word, so it does not take the panel
    # over with one family, but its exact row leads so Enter runs it.
    assert texts[0] == "/t"


def test_an_exact_root_expands_and_the_root_it_prefixes_still_appears() -> None:
    texts = _texts("/skill")
    assert texts[0] == "/skill"
    assert "/skills" in texts
    # The longer root is listed, not expanded.
    assert "/skills list" not in texts

    # `/tool` spells the tools family (an alias of the root): the family
    # opens under `/tools`, and `/toolicon` is still offered.
    assert _texts("/tool") == [
        "/tool",
        "/tools",
        "/tools enable",
        "/tools list",
        "/toolicon",
    ]


def test_a_typed_alias_is_labelled_as_typed_and_names_its_target() -> None:
    registry = _catalog_registry()

    (row,) = filter_commands("/sessions", registry)
    assert (row.text, row.target, row.alias) == ("/sessions", "/thread list", True)
    rendered = "".join(
        chunk for _style, chunk in slash_panel_fragments("/sessions", registry, width=100)
    )
    assert "/sessions" in rendered
    assert "→ /thread list" in rendered

    # The user's own alias is labelled the same way.
    (mine,) = filter_commands("/deep", registry)
    assert (mine.text, mine.target) == ("/deep", "/think")


def test_listed_aliases_are_rows_of_their_own() -> None:
    rows = {row.text: row for row in filter_commands("/", _catalog_registry())}

    new = rows["/new"]
    assert new.description == "Start a new thread"
    assert new.hint == " [title]"
    assert new.target == "/thread create"
    assert rows["/resume"].hint == " <id-or-title>"
    # The user's own alias is offered like one too.
    assert "/deep" in rows
    assert slash_usage_hint("/new", _catalog_registry()) == " [title]"


def test_plain_aliases_appear_only_once_typed_and_after_first_class_rows() -> None:
    bare = _texts("/")
    for plain in ("/sessions", "/switch", "/title", "/effort", "/threads", "/t"):
        assert plain not in bare, plain

    assert _texts("/ef") == ["/effort"]
    texts = _texts("/s")
    # Canonical rows first, plain aliases after them.
    assert texts == ["/status", "/skill", "/skills", "/sessions", "/switch"]


def test_every_row_carries_the_marker_for_what_enter_does() -> None:
    expected = {
        "/thread": "menu",
        "/thread create": "runs",
        "/thread switch": "panel",
        "/thread delete": "asks",
        "/thread list": "shows",
        "/thread rename": "input",
    }
    rows = filter_commands("/thread", _catalog_registry())
    rendered = _rendered_rows("/thread")
    assert [row.text for row in rows] == list(expected)
    for row, (line, marker_style) in zip(rows, rendered, strict=True):
        word = expected[row.text]
        assert word in line.split(), (row.text, line)
        # Commands that change something are styled apart from the rest.
        mutating = word in {"runs", "asks"}
        assert ("marker.mutates" in marker_style) is mutating, (row.text, marker_style)


def test_a_narrow_panel_drops_the_description_before_the_marker() -> None:
    rows = filter_commands("/thread", _catalog_registry())
    for width in (20, 30, 40):
        rendered = _rendered_rows("/thread", width=width)
        assert all(len(line) <= width for line, _style in rendered), width
        for row, (line, _style) in zip(rows, rendered, strict=True):
            word = ON_ENTER_MARKERS[row.on_enter or ""]
            assert word in line.split(), (width, row.text, line)


def test_a_bare_slash_leads_with_essentials_then_standard_then_power() -> None:
    rows = filter_commands("/", _catalog_registry())
    tiers = [row.tier for row in rows]

    # `/deep` is the user's alias for /think: it ranks with its target.
    assert [row.text for row in rows[:6]] == [
        "/clear",
        "/deep",
        "/new",
        "/resume",
        "/status",
        "/think",
    ]
    assert tiers == sorted(tiers, key=["essential", "standard", "power"].index)
    assert rows[-1].text == "/debug"


def test_after_a_space_subcommands_filter_with_markers_and_hints() -> None:
    registry = _catalog_registry()
    rows = filter_commands("/thread ", registry)
    # The root still leads, so an unmoved Enter sends /thread itself.
    assert [row.text for row in rows] == _texts("/thread")
    assert {row.text: row.on_enter for row in rows}["/thread rename"] == "args"

    assert _texts("/thread sw") == ["/thread switch"]
    # A typed subcommand alias shows its row and its target.
    (alias,) = filter_commands("/thread new", registry)
    assert (alias.text, alias.target) == ("/thread new", "/thread create")
    # A root alias reads as the root it names, and leads as typed.
    assert _texts("/threads ") == ["/threads", *_texts("/thread ")[1:]]
    # Nothing can follow a leaf: what comes next is its arguments.
    assert _texts("/thread rename ") == []


def test_a_user_alias_never_promises_to_wait_for_input() -> None:
    """The client cannot see whether the user's alias already carries the
    arguments its target needs, so Enter sends it and its marker must not
    say it waits for input, in either marker mode."""
    from nymeria.triggers.cli.commands.backend import BackendCommandProvider

    catalog = [
        _info("todos", on_enter="menu"),
        _info("todos", "add", usage="/todos add <task>", on_enter="args", user_aliases=("/standup",)),
    ]
    registry = CommandRegistry(include_builtins=False)
    provider = BackendCommandProvider(catalog)
    provider.register(registry)
    provider.register_user_alias_proxies(registry)

    def standup() -> tuple[str, str]:
        (row,) = filter_commands("/standup", registry)
        (line,) = (
            line
            for line, _style in _rendered_rows_for("/standup", registry)
            if line.startswith("/standup")
        )
        return row.on_enter or "", line

    for remark in (False, True):
        if remark:
            # What mark_for_forms does once the Rich renderer is known.
            provider.apply_on_enter(registry)
        on_enter, line = standup()
        assert on_enter != "args", remark
        assert "input" not in line.split(), (remark, line)
        assert ON_ENTER_MARKERS[on_enter] in line.split(), (remark, line)
    # The target itself still waits for its task.
    assert {row.text: row.on_enter for row in filter_commands("/todos", registry)}[
        "/todos add"
    ] == "args"


def test_a_hidden_command_hides_its_subcommands_too() -> None:
    registry = CommandRegistry(include_builtins=False)
    registry.register(
        Command(
            name="secret",
            description="Not for the menu",
            handler=lambda _s, _a: None,
            hidden=True,
            on_enter="view",
            subcommands={
                "peek": Command(
                    name="peek",
                    description="Peek",
                    usage="peek <what>",
                    handler=lambda _s, _a: None,
                    on_enter="args",
                ),
            },
        )
    )

    assert filter_commands("/secret ", registry) == []
    assert filter_commands("/secret pe", registry) == []
    assert slash_usage_hint("/secret peek", registry) == ""
    # Still typeable: Tab completion knows every spelling.
    completions = [row.text for row in registry.get_completion_items()]
    assert "/secret peek" in completions


def test_tab_completes_with_a_trailing_space_only_when_input_can_follow() -> None:
    rows = {row.text: row for row in filter_commands("/", _catalog_registry())}
    family = {row.text: row for row in filter_commands("/thread", _catalog_registry())}

    assert family["/thread"].takes_input is True  # subcommands follow
    assert family["/thread switch"].takes_input is True  # arguments follow
    assert family["/thread list"].takes_input is False
    assert rows["/status"].takes_input is False
    assert rows["/new"].takes_input is True

    # A usage that names the root's default subcommand is not an argument.
    registry = CommandRegistry(include_builtins=False)
    registry.register(
        Command(
            name="theme",
            description="Customize colors",
            usage="/theme show",
            handler=lambda _s, _a: None,
            subcommands={
                "show": Command(name="show", description="Show", handler=lambda _s, _a: None),
            },
        )
    )
    (theme,) = [row for row in filter_commands("/theme", registry) if row.text == "/theme"]
    assert theme.hint == ""
    assert theme.takes_input is True


def test_overflow_line_counts_the_rows_left_out() -> None:
    fragments = slash_panel_fragments("/", _catalog_registry(), width=80, max_rows=4)
    more = [chunk for style, chunk in fragments if style == "class:slash-panel.more"]
    total = len(filter_commands("/", _catalog_registry()))
    assert more and more[0].startswith(f"+{total - 4} more, keep typing to filter")


def test_every_row_the_running_cli_offers_declares_its_marker() -> None:
    """The ratchet: no row without a marker, over the registry a running
    CLI builds (catalog proxies, alias proxies, local commands), in both
    marker modes. A new CLI-local command must declare ``on_enter``."""
    from cli_fixtures import FakeTerminalCapabilities  # type: ignore[import-not-found]

    from nymeria.triggers.cli.app import CLIApp

    app = CLIApp(None, thread_id="thread-1")

    def undeclared() -> list[str]:
        rows = [row for row in app.registry.get_completion_items() if not row.hidden]
        return sorted(row.text for row in rows if row.on_enter is None)

    assert not undeclared(), f"rows without an Enter marker: {undeclared()}"
    app._mark_commands_for(FakeTerminalCapabilities(renderer="rich"))
    assert not undeclared(), f"rows without an Enter marker: {undeclared()}"


def test_markers_match_what_the_renderer_does_with_forms() -> None:
    """The Rich REPL renders forms, so it reads the catalog with
    ``supports_forms`` and its markers say panel and menu; every other
    renderer keeps the formless markers, where the same commands print."""
    from cli_fixtures import FakeTerminalCapabilities  # type: ignore[import-not-found]

    from nymeria.triggers.cli.app import CLIApp

    def markers(app: "CLIApp") -> dict[str, str | None]:
        return {row.text: row.on_enter for row in app.registry.get_completion_items()}

    plain = CLIApp(None, thread_id="thread-1")
    plain._mark_commands_for(FakeTerminalCapabilities(renderer="plain"))
    assert markers(plain)["/thread"] == "view"
    assert markers(plain)["/model"] == "view"

    rich = CLIApp(None, thread_id="thread-1")
    rich._mark_commands_for(FakeTerminalCapabilities(renderer="rich"))
    assert markers(rich)["/thread"] == "menu"
    assert markers(rich)["/model"] == "picker"
    # Alias proxies carry their target's marker in either mode.
    assert markers(rich)["/new"] == markers(rich)["/thread create"]
    # CLI-local commands keep their own.
    assert markers(rich)["/exit"] == markers(plain)["/exit"] == "acts"

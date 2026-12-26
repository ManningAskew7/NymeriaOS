"""The terminal window or tab is named after the thread open in the REPL.

Three layers: the title control (what reaches the terminal, and what is put
back on leaving), the app (which title it asks for as the open thread
changes), and the REPL's entry and exit.

Not covered here: the real console API beyond one round trip on Windows
(there is no console to assert against elsewhere), a process killed without
unwinding (the title then stays, as with any terminal state), and the Rich
REPL without prompt_toolkit, which never reads a turn's title.
"""

from __future__ import annotations

import io
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cli_fixtures import FakeAgentClient, FakeTerminalCapabilities, run
from test_cli_lifecycle import make_shell_harness

from nymeria.triggers.cli import app as cli_app_module
from nymeria.triggers.cli import terminal_title
from nymeria.triggers.cli.app import CLIApp, CLIRuntimeConfig
from nymeria.triggers.cli.autonomous import decide_autonomous_event
from nymeria.triggers.cli.events import DoneEvent, normalize_stream_event
from nymeria.triggers.cli.input import ComposerSubmission
from nymeria.triggers.cli.terminal_title import (
    APP_TITLE,
    TerminalTitle,
    clean_title,
    terminal_title_for,
)

PUSH = "\x1b[22;0t"
POP = "\x1b[23;0t"


def osc(title: str) -> str:
    return f"\x1b]0;{title}\x07"


class Terminal(io.StringIO):
    """A stream that says it is a terminal and keeps what it was sent.

    ``refusing`` makes every write fail, as a closed terminal's does.
    """

    refusing = False

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if self.refusing:
            raise OSError("closed")
        return super().write(text)

    def sent(self) -> str:
        """What arrived since the last call."""

        value = self.getvalue()
        self.truncate(0)
        self.seek(0)
        return value


class Console:
    """The Windows console's title, as its API reads and sets it."""

    def __init__(self, title: str | None = "PowerShell") -> None:
        self.title = title
        self.set_calls: list[str] = []
        self.refusing = False

    def read(self) -> str | None:
        return self.title

    def write(self, title: str) -> None:
        if self.refusing:
            raise OSError("refused")
        self.set_calls.append(title)
        self.title = title


class Titles:
    """A title backend that records what the terminal was asked to do."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def save(self) -> None:
        self.events.append("save")

    def set(self, title: str) -> None:
        self.events.append(title)

    def restore(self) -> None:
        self.events.append("restore")

    @property
    def shown(self) -> list[str]:
        return [event for event in self.events if event not in {"save", "restore"}]


def posix_title(stream: Terminal, **capabilities: Any) -> TerminalTitle:
    return terminal_title_for(
        FakeTerminalCapabilities(**capabilities), platform="linux", stream=stream
    )


# --------------------------------------------------------------------------
# What reaches the terminal
# --------------------------------------------------------------------------


def test_the_first_title_saves_the_old_one_then_sets_the_new() -> None:
    terminal = Terminal()

    posix_title(terminal).show("Budget review")

    assert terminal.getvalue() == PUSH + osc("Budget review")


def test_a_second_title_replaces_the_first_without_saving_again() -> None:
    terminal = Terminal()
    title = posix_title(terminal)

    title.show("Budget review")
    title.show("Holiday plans")

    assert terminal.getvalue() == PUSH + osc("Budget review") + osc("Holiday plans")


def test_the_same_title_is_written_once() -> None:
    terminal = Terminal()
    title = posix_title(terminal)

    title.show("Budget review")
    title.show("Budget review")
    title.show("  Budget   review ")

    assert terminal.getvalue() == PUSH + osc("Budget review")


def test_leaving_clears_the_title_and_pops_the_saved_one() -> None:
    terminal = Terminal()
    title = posix_title(terminal)
    title.show("Budget review")
    terminal.sent()

    title.restore()
    title.restore()

    assert terminal.getvalue() == osc("") + POP


def test_leaving_without_ever_showing_a_title_writes_nothing() -> None:
    terminal = Terminal()

    posix_title(terminal).restore()

    assert terminal.getvalue() == ""


def test_a_title_shown_after_leaving_saves_the_old_one_again() -> None:
    terminal = Terminal()
    title = posix_title(terminal)
    title.show("Budget review")
    title.restore()
    terminal.sent()

    title.show("Budget review")

    assert terminal.getvalue() == PUSH + osc("Budget review")


def test_control_characters_in_a_title_never_reach_the_terminal() -> None:
    terminal = Terminal()
    # A title that tries to end the sequence early and start its own, by
    # every route: BEL, ESC, the one-byte string terminator, a newline.
    hostile = "safe\x07\x1b]0;owned\x1b\\ \x9c\x9b2J\nnext line\ttab\x7f\x00end"

    posix_title(terminal).show(hostile)

    written = terminal.getvalue()
    assert written == PUSH + osc("safe ]0;owned \\ 2J next line tab end")
    payload = written[len(PUSH) + len("\x1b]0;") : -1]
    assert not any(ord(char) < 0x20 or 0x7F <= ord(char) < 0xA0 for char in payload)


def test_a_lone_surrogate_cannot_leave_as_a_raw_control_byte() -> None:
    # Under a C locale stdout encodes U+DC9C as the single byte 0x9C, the
    # 8-bit string terminator, and U+DC9B as 0x9B, the 8-bit CSI.
    cleaned = clean_title("x\udc9cy\udc9b2J")

    assert cleaned == "xy2J"
    assert cleaned.encode("utf-8", "surrogateescape") == b"xy2J"


def test_direction_overrides_cannot_make_a_title_read_backwards() -> None:
    # Written as escapes: the characters themselves reorder this source line.
    overridden = "Budget \u202ereview\u202c \u2066x\u2069 \u200fy"

    assert clean_title(overridden) == "Budget review x y"


def test_separators_that_end_a_line_become_spaces() -> None:
    assert clean_title("one\u2028two\u2029three\x85four\r\nfive") == "one two three four five"


def test_a_long_title_is_cut_to_a_bounded_length() -> None:
    cleaned = clean_title("word " * 100)

    assert len(cleaned) == 120
    assert cleaned.startswith("word word")
    assert cleaned.endswith("...")
    assert clean_title("a" * 120) == "a" * 120
    assert clean_title("a" * 121) == "a" * 117 + "..."


def test_an_empty_title_is_not_shown() -> None:
    terminal = Terminal()
    title = posix_title(terminal)

    title.show("")
    title.show(" \n ")

    assert terminal.getvalue() == ""


@pytest.mark.parametrize(
    "capabilities",
    [
        {"renderer": "plain"},
        {"stdout_isatty": False},
        {"stdin_isatty": False},
        {"term": "dumb"},
        {"term": "linux"},
        {"term": "linux-16color"},
        {"term": "eterm-color"},
    ],
)
def test_no_title_is_written_where_a_terminal_would_not_take_one(
    capabilities: dict[str, Any],
) -> None:
    terminal = Terminal()
    title = posix_title(terminal, **capabilities)

    title.show("Budget review")
    title.restore()

    assert terminal.getvalue() == ""


def test_no_title_is_written_to_a_stream_that_is_not_a_terminal() -> None:
    pipe = io.StringIO()
    title = terminal_title_for(
        FakeTerminalCapabilities(), platform="linux", stream=pipe
    )

    title.show("Budget review")

    assert pipe.getvalue() == ""


def test_a_title_the_terminal_refused_is_tried_again_in_full() -> None:
    terminal = Terminal()
    title = posix_title(terminal)
    terminal.refusing = True

    title.show("Budget review")

    # Nothing was shown, so the next attempt starts from the beginning: the
    # old title is saved first, and the same title is not taken as a repeat.
    terminal.refusing = False
    title.show("Budget review")
    assert terminal.getvalue() == PUSH + osc("Budget review")


def test_leaving_after_a_refused_title_restores_nothing() -> None:
    terminal = Terminal()
    title = posix_title(terminal)
    terminal.refusing = True
    title.show("Budget review")
    terminal.refusing = False

    title.restore()

    assert terminal.getvalue() == ""


def test_a_terminal_that_goes_away_before_the_restore_does_not_raise() -> None:
    terminal = Terminal()
    title = posix_title(terminal)
    title.show("Budget review")
    terminal.refusing = True

    title.restore()

    assert terminal.getvalue() == PUSH + osc("Budget review")


# --------------------------------------------------------------------------
# The Windows console
# --------------------------------------------------------------------------


def windows_title(
    monkeypatch: pytest.MonkeyPatch, console: Console, stream: Terminal | None = None
) -> TerminalTitle:
    monkeypatch.setattr(terminal_title, "_read_console_title", console.read)
    monkeypatch.setattr(terminal_title, "_write_console_title", console.write)
    return terminal_title_for(
        FakeTerminalCapabilities(), platform="win32", stream=stream or Terminal()
    )


def test_windows_sets_the_title_through_the_console_and_not_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = Console()
    stream = Terminal()
    title = windows_title(monkeypatch, console, stream)

    title.show("Budget review")

    assert console.title == "Budget review"
    assert stream.getvalue() == ""


def test_windows_puts_back_the_title_it_found(monkeypatch: pytest.MonkeyPatch) -> None:
    console = Console("PowerShell")
    title = windows_title(monkeypatch, console)

    title.show("Budget review")
    title.show("Holiday plans")
    title.restore()

    assert console.set_calls == ["Budget review", "Holiday plans", "PowerShell"]


def test_windows_puts_back_an_empty_title(monkeypatch: pytest.MonkeyPatch) -> None:
    console = Console("")
    title = windows_title(monkeypatch, console)

    title.show("Budget review")
    title.restore()

    assert console.set_calls == ["Budget review", ""]


def test_windows_leaves_the_title_alone_when_the_old_one_could_not_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = Console(None)
    title = windows_title(monkeypatch, console)

    title.show("Budget review")
    title.restore()

    assert console.set_calls == ["Budget review"]


def test_a_title_the_console_refused_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    console = Console()
    title = windows_title(monkeypatch, console)
    console.refusing = True

    title.show("Budget review")

    console.refusing = False
    title.show("Budget review")
    title.restore()
    assert console.set_calls == ["Budget review", "PowerShell"]


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows console API")
def test_the_real_console_title_round_trips() -> None:
    before = terminal_title._read_console_title()
    if before is None:
        pytest.skip("no console is attached to this process")
    try:
        terminal_title._write_console_title("nymeria title probe")
        assert terminal_title._read_console_title() == "nymeria title probe"
    finally:
        terminal_title._write_console_title(before)
    assert terminal_title._read_console_title() == before


# --------------------------------------------------------------------------
# Which title the app asks for
# --------------------------------------------------------------------------


def titled_app(
    label: str | None = None, *, thread_id: str = "thread-1"
) -> tuple[CLIApp, Titles]:
    app = CLIApp(
        agent=None,
        thread_id=thread_id,
        runtime_config=CLIRuntimeConfig(renderer="rich", transport="local"),
    )
    titles = Titles()
    app._terminal_title = TerminalTitle(titles)
    app._repl_thread_label = label
    return app, titles


def test_switching_thread_retitles_the_terminal() -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(
        app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2", "thread_label": "Holiday plans"}
        )
    )

    assert titles.shown == ["Budget review", "Holiday plans"]


def test_renaming_the_open_thread_retitles_the_terminal() -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(
        app._dispatch_repl_action(
            {"type": "set_thread_label", "thread_label": "Budget review 2027"}
        )
    )

    assert titles.shown == ["Budget review", "Budget review 2027"]


def test_an_action_that_leaves_the_thread_alone_does_not_rewrite_the_title() -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(app._dispatch_repl_action({"type": "set_model", "model": "some-model"}))

    assert titles.shown == ["Budget review"]


def test_switching_user_drops_the_old_users_thread_title() -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(app._dispatch_repl_action({"type": "switch_user", "user_id": "bob"}))

    assert titles.shown == ["Budget review", APP_TITLE]


@pytest.mark.parametrize("label", [None, "", "New Chat", "thread-1", "\x1b\x00"])
def test_a_thread_with_no_title_of_its_own_shows_the_app_name(label: str | None) -> None:
    app, titles = titled_app(label)

    app._sync_terminal_title()

    assert titles.shown == [APP_TITLE]


@pytest.mark.parametrize("label", ["New Chat", "\x1b\x00"])
def test_switching_to_an_untitled_thread_drops_the_old_threads_title(label: str) -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(
        app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2", "thread_label": label}
        )
    )

    assert titles.shown == ["Budget review", APP_TITLE]


def test_a_thread_known_only_by_its_id_shows_the_app_name() -> None:
    app, titles = titled_app("Budget review")
    app._sync_terminal_title()

    run(
        app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "cli-20261209-4f1c9a7e"}
        )
    )

    assert app._repl_thread_label == "cli-20261209-4f1c9a7e"
    assert titles.shown == ["Budget review", APP_TITLE]


@pytest.mark.parametrize("label", [None, "New Chat"])
def test_the_in_process_client_reads_the_title_from_the_local_store(
    label: str | None,
) -> None:
    # A long id: the local store names an untitled thread by its first
    # eight characters, which is no more a title than the whole id.
    app, titles = titled_app(label, thread_id="cli-20261209-4f1c9a7e")
    store = SimpleNamespace(threads={})
    app.state.agent = SimpleNamespace(
        thread_metadata_manager=SimpleNamespace(get_store=lambda _user_id: store)
    )

    app._sync_terminal_title()
    store.threads["cli-20261209-4f1c9a7e"] = SimpleNamespace(title="Budget review")
    app._sync_terminal_title()

    assert titles.shown == [APP_TITLE, "Budget review"]


# --------------------------------------------------------------------------
# A title the thread is given while it is open
# --------------------------------------------------------------------------


class TurnClient(FakeAgentClient):
    """Streams one scripted turn, running ``midway`` before its last event."""

    def __init__(self, events: Sequence[Any]) -> None:
        super().__init__()
        self._events = list(events)
        self.midway: Any = None

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[Any]:
        for index, event in enumerate(self._events):
            if self.midway is not None and index == len(self._events) - 1:
                await self.midway()
            yield event


def one_turn(
    tmp_path: Path,
    done: Any,
    *,
    label: str | None = None,
    switch_away_midway: bool = False,
) -> tuple[CLIApp, Titles, Any]:
    """Run one turn whose stream ends with ``done``, on a thread labelled ``label``."""

    client = TurnClient([{"type": "response", "content": "Hello."}, done])
    app, runtime, shell, _buffer = make_shell_harness(client, tmp_path)
    titles = Titles()
    app._terminal_title = TerminalTitle(titles)
    app._repl_thread_label = label
    app._sync_terminal_title()

    async def switch_away() -> None:
        await app._dispatch_repl_action(
            {"type": "switch_thread", "thread_id": "thread-2", "thread_label": "Holiday plans"}
        )

    if switch_away_midway:
        client.midway = switch_away

    async def exercise() -> None:
        await app._submit_rich_submission_async(
            ComposerSubmission("plan my budget"), shell.renderer, runtime=runtime
        )
        task = runtime.current_turn_task
        assert task is not None
        await task

    run(exercise())
    return app, titles, runtime


FIRST_TURN_DONE = {"type": "done", "title": "Plan my budget", "title_source": "auto"}


@pytest.mark.parametrize(
    "done",
    [
        FIRST_TURN_DONE,
        # What both real transports yield: the event already normalized.
        DoneEvent(thread_id="thread-1", title="Plan my budget", title_source="auto"),
    ],
    ids=["wire", "normalized"],
)
def test_the_title_a_first_turn_gives_the_thread_reaches_the_terminal(
    tmp_path: Path, done: Any
) -> None:
    _app, titles, runtime = one_turn(tmp_path, done)

    assert titles.shown == [APP_TITLE, "Plan my budget"]
    # One label, shown in both places.
    assert runtime._status_context().thread_label == "Plan my budget"


def test_a_turn_that_brings_no_title_leaves_the_threads_title_alone(
    tmp_path: Path,
) -> None:
    app, titles, _runtime = one_turn(tmp_path, {"type": "done"}, label="Budget review")

    assert titles.shown == ["Budget review"]
    assert app._repl_thread_label == "Budget review"


def test_a_title_from_a_turn_on_another_thread_is_not_taken(tmp_path: Path) -> None:
    # A turn sent to another thread reports that thread's new title.
    _app, titles, _runtime = one_turn(
        tmp_path,
        {
            "type": "done",
            "title": "Someone else's thread",
            "dispatched_to": {"thread_id": "thread-9", "title": "Someone else's thread"},
        },
    )

    assert titles.shown == [APP_TITLE]


def test_a_title_for_a_thread_the_user_left_mid_turn_is_not_taken(
    tmp_path: Path,
) -> None:
    app, titles, _runtime = one_turn(tmp_path, FIRST_TURN_DONE, switch_away_midway=True)

    assert titles.shown == [APP_TITLE, "Holiday plans"]
    assert app._repl_thread_label == "Holiday plans"


def retitled(title: Any, *, thread_id: str = "thread-1", **fields: Any) -> Any:
    """A ``thread_updated`` sync event as a transport hands it to the feed."""

    payload: dict[str, Any] = {"type": "thread_updated", "thread_id": thread_id, **fields}
    if title is not None:
        payload["title"] = title
    return normalize_stream_event(payload)


def test_a_retitle_from_elsewhere_reaches_the_terminal_and_the_status_bar(
    tmp_path: Path,
) -> None:
    app, runtime, shell, _buffer = make_shell_harness(FakeAgentClient(), tmp_path)
    titles = Titles()
    app._terminal_title = TerminalTitle(titles)
    app._repl_thread_label = "plan my budget for next year"
    app._sync_terminal_title()

    decision = decide_autonomous_event(
        retitled("Budget planning 2027", title_source="auto"),
        active_thread_id=app.state.thread_id,
    )
    assert decision.accepted is True
    run(runtime._apply_autonomous_event(decision.event))

    assert titles.shown == ["plan my budget for next year", "Budget planning 2027"]
    assert runtime._status_context().thread_label == "Budget planning 2027"
    # A title is not transcript content.
    assert list(shell.renderer.state.messages) == []
    assert list(shell.renderer.state.diagnostics) == []


@pytest.mark.parametrize(
    "event",
    [
        retitled("Someone else's thread", thread_id="thread-9"),
        retitled(None, pinned=True),
        retitled("   "),
        normalize_stream_event(
            {"type": "thread_created", "thread_id": "thread-1", "title": "Not a retitle"}
        ),
    ],
    ids=["another-thread", "pin-only", "blank-title", "another-event"],
)
def test_the_feed_drops_what_is_not_a_retitle_of_the_open_thread(event: Any) -> None:
    decision = decide_autonomous_event(event, active_thread_id="thread-1")

    assert decision.accepted is False
    assert decision.event is None


# --------------------------------------------------------------------------
# Entering and leaving the REPL
# --------------------------------------------------------------------------


class Repl:
    """``CLIApp._run_repl`` with everything around the title stubbed out."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app = CLIApp(
            agent=None,
            thread_id="thread-1",
            runtime_config=CLIRuntimeConfig(renderer="plain", transport="local"),
        )
        self.titles = Titles()
        self.title_controls_made = 0
        self.lists_threads_and_exits = False
        self.loop_error: Exception | None = None
        self.during: list[list[str]] = []
        app = self.app

        async def select_client() -> FakeAgentClient:
            return FakeAgentClient()

        async def startup_intents(_capabilities: Any) -> bool:
            app._repl_thread_label = "Budget review"
            return self.lists_threads_and_exits

        async def close_client() -> None:
            return None

        def no_prompt_toolkit(*_args: Any, **_kwargs: Any) -> Any:
            # The basic-input REPL: no terminal is needed to reach the loop.
            raise ImportError("prompt_toolkit")

        def loop(*_args: Any, **_kwargs: Any) -> None:
            self.during.append(list(self.titles.events))
            if self.loop_error is not None:
                raise self.loop_error

        def title_control(_capabilities: Any) -> TerminalTitle:
            self.title_controls_made += 1
            return TerminalTitle(self.titles)

        monkeypatch.setattr(app, "_select_agent_client", select_client)
        monkeypatch.setattr(app, "_handle_startup_thread_intents_async", startup_intents)
        monkeypatch.setattr(app, "_close_selected_client", close_client)
        monkeypatch.setattr(app, "_resolve_atomic_repaint", lambda _capabilities: None)
        monkeypatch.setattr(app, "_repl_loop", loop)
        monkeypatch.setattr("nymeria.triggers.cli.input.create_session", no_prompt_toolkit)
        monkeypatch.setattr(cli_app_module, "terminal_title_for", title_control)

    def run(self) -> None:
        self.app._run_repl(FakeTerminalCapabilities(renderer="plain"))


def test_the_repl_titles_the_terminal_on_entry_and_restores_it_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repl = Repl(monkeypatch)

    repl.run()

    assert repl.during == [["save", "Budget review"]]
    assert repl.titles.events == ["save", "Budget review", "restore"]


def test_a_repl_that_dies_still_restores_the_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repl = Repl(monkeypatch)
    repl.loop_error = RuntimeError("the loop died")

    with pytest.raises(RuntimeError, match="the loop died"):
        repl.run()

    assert repl.titles.events == ["save", "Budget review", "restore"]


def test_a_start_that_never_reaches_the_repl_leaves_the_title_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repl = Repl(monkeypatch)
    repl.lists_threads_and_exits = True

    repl.run()

    assert repl.during == []
    assert repl.titles.events == []
    assert repl.title_controls_made == 0


@pytest.mark.parametrize("renderer", ["plain", "rich"])
@pytest.mark.parametrize(
    ("platform", "words"),
    [
        ("linux", "Install it with: curl -fsSL https://nymeriaos.com/install.sh | sh -s -- --nym"),
        ("darwin", "Install it with: curl -fsSL https://nymeriaos.com/install.sh | sh -s -- --nym"),
        ("win32", "Install it in PowerShell with: & ([scriptblock]::Create((irm https://nymeriaos.com/install.ps1))) -Nym"),
    ],
)
def test_the_retired_notice_gives_the_install_command_until_nym_is_here(
    capsys, monkeypatch: pytest.MonkeyPatch, renderer: str, platform: str, words: str
) -> None:
    # Whole and on one line, brackets included: it is there to be copied.
    monkeypatch.setattr("nymeria.terminal_client.sys.platform", platform)
    monkeypatch.setattr("nymeria.terminal_client.shutil.which", lambda _name: None)
    repl = Repl(monkeypatch)
    repl.app._render_retired_notice(FakeTerminalCapabilities(renderer=renderer))
    captured = capsys.readouterr()
    assert f"{words}\n" in captured.out + captured.err

    monkeypatch.setattr("nymeria.terminal_client.shutil.which", lambda _name: "/bin/nym")
    repl.app._render_retired_notice(FakeTerminalCapabilities(renderer=renderer))
    captured = capsys.readouterr()
    assert "Install" not in captured.out + captured.err
    assert "Use nym" in " ".join((captured.out + captured.err).split())


def test_an_interactive_start_says_the_client_is_retired_and_names_nym(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    repl = Repl(monkeypatch)
    repl.run()
    captured = capsys.readouterr()
    assert captured.err.count("retired") == 1
    assert "Use nym" in captured.err
    assert "retired" not in captured.out

    # `nymeria cli list` prints and exits: a script may be reading it.
    listing = Repl(monkeypatch)
    listing.lists_threads_and_exits = True
    listing.run()
    assert "retired" not in capsys.readouterr().err

    repl.app._render_retired_notice(FakeTerminalCapabilities(renderer="rich"))
    captured = capsys.readouterr()
    assert "Use nym" in " ".join(captured.out.split())
    assert captured.err == ""

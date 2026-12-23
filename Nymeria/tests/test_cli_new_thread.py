"""A terminal session that has no thread yet.

Opening the CLI reserves an id and writes nothing. The thread starts with its
first message, and until then the startup panel is about the account.
"""

from __future__ import annotations

import asyncio
import builtins
import copy
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from rich.cells import cell_len
from rich.console import Console

from cli_fixtures import FakeAgentClient, FakeTerminalCapabilities, run
from nymeria.triggers.api_client import NymeriaAPIClient
from nymeria.triggers.cli.app import CLIApp, CLIRuntimeConfig
from nymeria.triggers.cli.commands import CommandResult
from nymeria.triggers.cli.header import CLIHeaderSnapshot, build_header_snapshot
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.rendering.welcome import _local_time, render_welcome
from nymeria.triggers.cli.repl_runtime import _RichReplPromptToolkitShell, _RichReplRuntime
from nymeria.triggers.cli.transport.api import APIAgentClient

NEXT_TASK_AT = "2031-05-01T22:00:00+00:00"

ACCOUNT_OVERVIEW: dict[str, Any] = {
    "backend": {"version": "0.9.1"},
    "llm": {
        "provider": "anthropic",
        "provider_label": "Claude API",
        "model": "claude-opus-5-5",
        "api_mode_label": "messages/v1",
        "thinking_label": "high",
    },
    "tools": {"effective_builtin_count": 31, "effective_mcp_count": 2},
    "skills": {"active_skill_count": 6, "active_skill_kit_count": 3},
    "threads": {"total_count": 38, "working_count": 2},
    "todos": {
        "active_count": 5,
        "first_labels": ["Morning brief"],
        "next_scheduled_item": {"task": "Morning brief", "scheduled_for": NEXT_TASK_AT},
    },
    "triggers": {"enabled_count": 3, "first_labels": ["Invoices"]},
    "user": {"id": "alice", "display_name": "Alice", "role": "admin"},
    "starters": [
        {"question": "What's my role?", "prompt": "Your role in this thread: "},
        {"question": "What should I remember?", "prompt": "Remember this for all my threads: "},
    ],
    "section_errors": {},
}


def thread_overview(thread_id: str, *, exists: bool) -> dict[str, Any]:
    return {
        "thread": {
            "thread_id": thread_id,
            "title": "Supplier emails" if exists else None,
            "platform": "cli",
            "exists": exists,
        },
        "context": {"model": "claude-opus-5-5", "total_tokens": 0, "context_limit": 200000},
        "config_summary": {},
        "llm": copy.deepcopy(ACCOUNT_OVERVIEW["llm"]),
        "callable": {},
        "tools": {"effective_builtin_count": 31, "effective_mcp_count": 2},
        "skills": {"active_skill_count": 6, "active_skill_kit_count": 3},
        "todos": {"active_count": 0},
        "triggers": {"enabled_count": 0},
        "user": {"id": "alice", "display_name": "Alice", "role": "admin"},
        "section_errors": {},
    }


class Backend:
    """The HTTP side of a launch: it answers, and it remembers what was asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.account: dict[str, Any] | int = copy.deepcopy(ACCOUNT_OVERVIEW)
        self.exists: set[str] = set()
        self.claim_status = 200

    @property
    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (request.url.path, json.loads(request.content or b"{}"))
            for request in self.requests
            if request.method != "GET"
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/me":
            return httpx.Response(200, json={"id": "alice", "role": "admin"})
        if path == "/overview":
            if isinstance(self.account, int):
                return httpx.Response(self.account, json={"detail": "no"})
            return httpx.Response(200, json=self.account)
        if path.endswith("/overview"):
            thread_id = path.split("/")[2]
            return httpx.Response(
                200, json=thread_overview(thread_id, exists=thread_id in self.exists)
            )
        if path.endswith("/claim"):
            if self.claim_status != 200:
                return httpx.Response(self.claim_status, json={"detail": "busy"})
            thread_id = path.split("/")[2]
            self.exists.add(thread_id)
            return httpx.Response(200, json={"thread_id": thread_id, "platform": "cli"})
        if path == "/chat":
            events = [
                {"type": "response", "content": "Hello from Nymeria."},
                {"type": "done", "tool_call_count": 0},
            ]
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def backend(monkeypatch) -> Backend:
    served = Backend()
    real_client = httpx.AsyncClient

    def client_on_the_backend(**options: Any) -> httpx.AsyncClient:
        options.pop("transport", None)
        return real_client(transport=httpx.MockTransport(served), **options)

    monkeypatch.setattr(httpx, "AsyncClient", client_on_the_backend)
    return served


def make_app(**options: Any) -> CLIApp:
    """A CLI on an API-backed client, as ``nymeria cli`` builds one."""

    options.setdefault("runtime_config", CLIRuntimeConfig(renderer="plain", transport="api"))
    app = CLIApp(agent=None, user_id="alice", **options)
    client = APIAgentClient(
        NymeriaAPIClient(base_url="http://api.test", api_key="t"), default_user_id="alice"
    )

    async def select() -> APIAgentClient:
        app._client = client
        return client

    app._select_agent_client = select  # type: ignore[method-assign]
    return app


def type_lines(monkeypatch, *lines: str) -> None:
    """Drive the plain REPL as a terminal with these lines typed into it."""

    def no_prompt_toolkit(*_args: Any, **_kwargs: Any) -> None:
        raise ImportError("no prompt_toolkit in this terminal")

    typed = iter(lines)

    def read(_prompt: str = "") -> str:
        try:
            return next(typed)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("nymeria.triggers.cli.input.create_session", no_prompt_toolkit)
    monkeypatch.setattr(builtins, "input", read)


def launch(app: CLIApp) -> None:
    app._run_repl(FakeTerminalCapabilities(renderer="plain"))  # type: ignore[arg-type]


# --- when the thread starts ---------------------------------------------------


def test_opening_and_closing_the_cli_writes_nothing(backend, monkeypatch) -> None:
    type_lines(monkeypatch)
    app = make_app()

    launch(app)
    run(app._select_agent_client())
    app._refresh_header_snapshot(FakeTerminalCapabilities(width=100))

    assert backend.requests, "the panel was read from the backend"
    assert backend.writes == []


def test_the_first_message_starts_the_thread_and_the_second_only_sends(
    backend, monkeypatch, capsys
) -> None:
    type_lines(monkeypatch, "hello", "again")
    app = make_app()
    reserved = app.state.thread_id

    launch(app)

    paths = [path for path, _body in backend.writes]
    assert paths == [f"/threads/{reserved}/claim", "/chat", "/chat"]
    claim, first, second = (body for _path, body in backend.writes)
    assert claim["platform"] == "cli"
    assert [first["message"], second["message"]] == ["hello", "again"]
    assert first["thread_id"] == second["thread_id"] == reserved
    assert capsys.readouterr().out.count("Hello from Nymeria.") == 2


def test_a_message_goes_out_when_its_thread_could_not_be_registered(
    backend, monkeypatch, capsys
) -> None:
    backend.claim_status = 503
    type_lines(monkeypatch, "hello", "again")
    app = make_app()
    reserved = app.state.thread_id

    launch(app)

    # The send creates the thread too; what the claim adds is its label, so
    # the next message asks for it again.
    claim = f"/threads/{reserved}/claim"
    assert [path for path, _body in backend.writes] == [
        claim,
        "/chat",
        claim,
        "/chat",
    ]
    assert capsys.readouterr().out.count("Hello from Nymeria.") == 2


def test_a_thread_that_was_named_is_never_registered_again(backend, monkeypatch) -> None:
    type_lines(monkeypatch, "hello")

    launch(make_app(thread_id="thread-9"))

    assert [path for path, _body in backend.writes] == ["/chat"]


def test_a_one_shot_message_is_filed_as_a_terminal_thread(backend, capsys) -> None:
    app = make_app(
        runtime_config=CLIRuntimeConfig(transport="api", oneshot_message="hello"),
    )
    reserved = app.state.thread_id

    assert app.run_oneshot() is True

    assert [path for path, _body in backend.writes] == [
        f"/threads/{reserved}/claim",
        "/chat",
    ]
    assert backend.writes[0][1]["platform"] == "cli"
    assert "Hello from Nymeria." in capsys.readouterr().out


class SlowToRegister(FakeAgentClient):
    """Registering a thread is a round trip; this one waits for the test."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = asyncio.Event()
        self.answer = asyncio.Event()

    async def create_thread(self, user_id: str, *, thread_id: str) -> dict[str, Any]:
        self.asked.set()
        await self.answer.wait()
        return {"thread_id": thread_id}


def rich_session(client: FakeAgentClient) -> tuple[CLIApp, _RichReplRuntime]:
    app = CLIApp(
        agent=None,
        runtime_config=CLIRuntimeConfig(renderer="rich", transport="api", user_id="alice"),
    )
    app._client = client  # type: ignore[assignment]
    renderer = RichReplRenderer(
        capabilities=FakeTerminalCapabilities(supports_color=False),
        stdout=io.StringIO(),
        width=100,
    )
    runtime = _RichReplRuntime(
        app=app,
        renderer=renderer,
        capabilities=FakeTerminalCapabilities(width=120, supports_color=False),
    )
    return app, runtime


@pytest.mark.parametrize("live_prompt", [True, False])
def test_switching_threads_while_the_new_one_registers_does_not_redirect_the_message(
    live_prompt: bool,
) -> None:
    async def exercise() -> tuple[str, SlowToRegister, CLIApp]:
        client = SlowToRegister()
        app, runtime = rich_session(client)
        reserved = app.state.thread_id
        sending = asyncio.create_task(
            app._render_message_stream(
                "hello", runtime.renderer, runtime=runtime if live_prompt else None
            )
        )
        await client.asked.wait()
        await app._dispatch_repl_action({"type": "switch_thread", "thread_id": "thread-2"})
        client.answer.set()
        await sending
        return reserved, client, app

    reserved, client, app = run(exercise())

    assert [request.thread_id for request in client.chat_requests] == [reserved]
    assert app.state.thread_id == "thread-2"


def test_a_change_of_user_or_backend_meanwhile_does_not_split_the_message() -> None:
    """The one who registers the thread is the one who speaks in it."""

    async def exercise(action: str) -> tuple[str, SlowToRegister, FakeAgentClient, CLIApp]:
        client, other = SlowToRegister(), FakeAgentClient()
        app, runtime = rich_session(client)
        reserved = app.state.thread_id
        sending = asyncio.create_task(
            app._render_message_stream("hello", runtime.renderer, runtime=runtime)
        )
        await client.asked.wait()
        if action == "user":
            await app._dispatch_repl_action({"type": "switch_user", "user_id": "bob"})
        else:
            app._client = other  # type: ignore[assignment]
        client.answer.set()
        await sending
        return reserved, client, other, app

    for action in ("user", "backend"):
        reserved, client, other, app = run(exercise(action))
        sent = [(request.thread_id, request.user_id) for request in client.chat_requests]
        assert sent == [(reserved, "alice")], action
        assert other.chat_requests == [], action
        # The session's own thread is still to come.
        assert app.state.thread_is_draft, action
        assert (app.state.thread_id == reserved) is (action == "backend")


def test_a_registration_that_hangs_does_not_hold_the_message(monkeypatch) -> None:
    monkeypatch.setattr("nymeria.triggers.cli.app.THREAD_CLAIM_TIMEOUT_SECONDS", 0.01)

    async def exercise() -> SlowToRegister:
        client = SlowToRegister()
        app, runtime = rich_session(client)
        sending = app._render_message_stream("hello", runtime.renderer, runtime=runtime)
        await asyncio.wait_for(sending, timeout=5)
        return client

    assert [request.message for request in run(exercise()).chat_requests] == ["hello"]


def shell_for(app: CLIApp, runtime: _RichReplRuntime, tmp_path) -> _RichReplPromptToolkitShell:
    return _RichReplPromptToolkitShell(
        cli_app=app,
        renderer=runtime.renderer,
        capabilities=runtime.capabilities,
        runtime=runtime,
        history_path=tmp_path / "history",
    )


def test_a_stop_before_the_thread_is_registered_takes_the_message_back(tmp_path) -> None:
    async def exercise() -> tuple[SlowToRegister, str, str, CLIApp, _RichReplRuntime]:
        client = SlowToRegister()
        app, runtime = rich_session(client)
        shell = shell_for(app, runtime, tmp_path)
        composer = SimpleNamespace(text="", cursor_position=0)
        runtime.composer_controller = SimpleNamespace(  # type: ignore[assignment]
            text_area=SimpleNamespace(buffer=composer)
        )
        app._start_submission_chain(
            SimpleNamespace(message="read this", attachments=(), raw_text="read this @notes.md"),
            runtime.renderer,
            runtime=runtime,
        )
        chain = runtime.current_turn_task
        assert chain is not None
        await client.asked.wait()
        await shell._stop_current_turn()
        await asyncio.wait_for(chain, timeout=5)
        notice = runtime._status_notice
        return client, composer.text, notice.message if notice else "", app, runtime

    client, composer, notice, app, runtime = run(exercise())

    assert client.chat_requests == []
    assert client.stop_requests == [], "nothing ran for a stop to reach"
    assert "read this" in composer
    assert "@notes.md" in composer, "as typed, its file included"
    assert notice == "Stopped before it was sent; 1 message returned to the composer."
    assert not runtime.turn_open_on_screen(), "and its turn is over on screen"
    assert app.state.thread_is_draft


class Written:
    """A command that writes to the thread to be, and says nothing of it."""

    def __init__(self, app: CLIApp, backend: Backend) -> None:
        self.app, self.backend = app, backend

    async def __call__(self, _context: Any, _line: str) -> CommandResult:
        self.backend.exists.add(self.app.state.thread_id)
        return CommandResult()


@pytest.mark.parametrize("claim_status", [200, 503])
def test_a_command_that_started_the_thread_leaves_one_to_come_back_to(
    backend, tmp_path, monkeypatch, claim_status: int
) -> None:
    backend.claim_status = claim_status
    app, runtime = rich_session(FakeAgentClient())
    app._client = run(make_app()._select_agent_client())
    shell = shell_for(app, runtime, tmp_path)
    reserved = app.state.thread_id

    def type_command(line: str, dispatch: Any) -> None:
        monkeypatch.setattr(app.registry, "dispatch_async", dispatch)
        run(
            app._dispatch_command_async(
                line, runtime.capabilities, runtime.renderer, runtime=runtime
            )
        )

    async def read(_context: Any, _line: str) -> CommandResult:
        return CommandResult()

    type_command("/help", read)
    assert backend.writes == [], "reading starts nothing"
    assert shell._resume_hint_text() is None
    assert "new thread" in runtime.status_text()

    type_command("/notepad write x", Written(app, backend))

    # Filed as a terminal's thread, and there to come back to even when that
    # could not be done.
    assert [path for path, _body in backend.writes] == [f"/threads/{reserved}/claim"]
    assert f"--resume {reserved} " in (shell._resume_hint_text() or "")
    assert "new thread" not in runtime.status_text()


def test_the_plain_terminal_files_a_thread_a_command_started(backend, monkeypatch) -> None:
    type_lines(monkeypatch, "/notepad write x")
    app = make_app()
    monkeypatch.setattr(app.registry, "dispatch_async", Written(app, backend))

    launch(app)

    claim = f"/threads/{app.state.thread_id}/claim"
    assert [(path, body["platform"]) for path, body in backend.writes] == [(claim, "cli")]


def test_a_message_whose_thread_was_never_registered_leaves_one_to_come_back_to(
    backend, tmp_path
) -> None:
    backend.claim_status = 503
    app, runtime = rich_session(FakeAgentClient())
    app._client = run(make_app()._select_agent_client())
    shell = shell_for(app, runtime, tmp_path)
    reserved = app.state.thread_id
    # The send makes the thread too.
    backend.exists.add(reserved)

    run(app._send_message_async("hello", runtime.renderer, runtime=runtime))

    assert "/chat" in [path for path, _body in backend.writes]
    assert f"--resume {reserved} " in (shell._resume_hint_text() or "")


def test_leaving_names_the_thread_to_come_back_to_only_when_there_is_one(
    backend, tmp_path
) -> None:
    app, runtime = rich_session(FakeAgentClient())
    app._client = run(make_app()._select_agent_client())
    shell = shell_for(app, runtime, tmp_path)
    app._refresh_header_snapshot(FakeTerminalCapabilities(width=100))
    assert shell._resume_hint_text() is None

    # A command wrote to it, so it is there to come back to.
    backend.exists.add(app.state.thread_id)
    app._refresh_header_snapshot(FakeTerminalCapabilities(width=100))
    assert app.state.thread_id in (shell._resume_hint_text() or "")

    app._header_snapshot = None
    app.state.switch_thread("thread-9")
    assert "--resume thread-9 " in (shell._resume_hint_text() or "")


def test_the_status_line_calls_it_a_new_thread_until_it_is_one() -> None:
    async def exercise() -> tuple[str, str, str]:
        client = SlowToRegister()
        client.answer.set()
        app, runtime = rich_session(client)
        before = runtime.status_text()
        await app._render_message_stream("hello", runtime.renderer, runtime=runtime)
        return app.state.thread_id, before, runtime.status_text()

    reserved, before, after = run(exercise())

    assert "new thread" in before
    assert reserved not in before
    assert "new thread" not in after


# --- the panel ----------------------------------------------------------------


def panel(app: CLIApp, *, width: int = 100) -> str:
    """What the startup panel prints for this session right now."""

    async def build() -> CLIHeaderSnapshot:
        client = await app._select_agent_client()
        try:
            return await build_header_snapshot(app.state, client)
        finally:
            await client.close()

    out = io.StringIO()
    console = Console(file=out, width=width, force_terminal=False, color_system=None)
    render_welcome(
        SimpleNamespace(console=console),
        run(build()),
        capabilities=FakeTerminalCapabilities(width=width),
    )
    return out.getvalue()


def rows(text: str) -> dict[str, str]:
    """The panel's labelled rows, whichever column the values start in."""

    labels = (
        "Thread",
        "Provider",
        "Model",
        "Context",
        "Tools",
        "Skills",
        "Threads",
        "Todos",
        "Triggers",
        "User",
        "Backend",
    )
    found: dict[str, str] = {}
    for line in text.splitlines():
        words = line.strip("│ ").split()
        for index, word in enumerate(words):
            if word in labels and word not in found:
                found[word] = " ".join(words[index + 1 :])
                break
    return found


def test_the_panel_of_a_new_session_is_about_the_account(backend) -> None:
    app = make_app()

    text = panel(app)
    shown = rows(text)

    assert "Thread" not in shown
    assert "Context" not in shown
    assert app.state.thread_id not in text
    assert "claude-opus-5-5" in shown["Model"]
    assert shown["Tools"].startswith("31 tools")
    assert shown["Threads"] == "38 · 2 working now"
    assert shown["Todos"].startswith("5 open · next ")
    assert "Morning brief" in shown["Todos"]
    assert shown["Triggers"] == "3 on"
    assert "Alice" in shown["User"]
    # The version last: a panel too narrow for the row cuts it before the state.
    assert re.fullmatch(r"http://api\.test · api ok \d+ms · v0\.9\.1", shown["Backend"])
    assert "A new thread starts with your first message." in text
    assert all(cell_len(line) <= 79 for line in text.splitlines())
    assert backend.writes == []


def test_the_panel_offers_one_way_to_begin_and_keeps_it_for_the_session(backend) -> None:
    openings = {
        "What's my role?": "Your role in this thread: …",
        "What should I remember?": "Remember this for all my threads: …",
    }

    def offered(text: str) -> list[str]:
        return [question for question in openings if question in text]

    app = make_app()
    first = panel(app)

    assert len(offered(first)) == 1
    assert openings[offered(first)[0]] in first
    assert offered(panel(app)) == offered(first)
    # One session after another does not keep meeting the same one.
    assert {offered(panel(make_app()))[0] for _ in range(24)} == set(openings)


def test_an_account_with_nothing_in_it_says_so(backend) -> None:
    assert isinstance(backend.account, dict)
    backend.account.update(
        threads={"total_count": 0, "working_count": 0},
        todos={"active_count": 0, "next_scheduled_item": None},
        triggers={"enabled_count": 0},
    )

    shown = rows(panel(make_app()))

    assert (shown["Threads"], shown["Todos"], shown["Triggers"]) == ("none yet", "none", "none")


@pytest.mark.parametrize("status", [404, 500])
def test_without_account_figures_the_panel_leaves_those_rows_out(backend, status: int) -> None:
    """A zero there would read as an account with nothing in it."""

    backend.account = status

    text = panel(make_app())
    shown = rows(text)

    assert not {"Thread", "Context", "Threads", "Todos", "Triggers"} & set(shown)
    assert "claude-opus-5-5" in shown["Model"]
    assert "A new thread starts with your first message." in text
    # Only a failure is one: an older backend has no such endpoint.
    assert ("account overview" in text) is (status == 500)


def test_a_command_that_wrote_to_the_new_thread_makes_the_panel_its_own(backend) -> None:
    app = make_app()
    backend.exists.add(app.state.thread_id)

    text = panel(app)
    shown = rows(text)

    assert "Supplier emails" in shown["Thread"]
    assert "Context" in shown
    assert "Threads" not in shown
    assert "A new thread starts" not in text


def test_what_agents_wrote_stays_on_its_row_and_reaches_no_terminal_code(backend) -> None:
    hostile = "Pay\x1b[2J the\nrent\x1b]0;owned\x07\u202e now"
    backend.account["todos"]["next_scheduled_item"]["task"] = hostile
    backend.account["starters"] = [{"question": hostile, "prompt": hostile}]

    text = panel(make_app(), width=100)

    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f\u202e]", text)
    assert "Pay [2J the rent" in rows(text)["Todos"]
    assert "Triggers" in rows(text), "the rows after it are where they were"


@pytest.mark.parametrize("section", ["threads", "todos", "triggers"])
def test_a_figure_that_could_not_be_read_is_not_told_as_none(backend, section: str) -> None:
    backend.account["section_errors"] = {section: "disk on fire"}
    backend.account["threads"] = {"total_count": 0, "working_count": 0}
    backend.account["todos"] = {"active_count": 0}
    backend.account["triggers"] = {"enabled_count": 0}

    text = panel(make_app())

    missing = {"Threads", "Todos", "Triggers"} - set(rows(text))
    assert missing == {section.title()}
    assert f"fetch incomplete: {section}" in text


def test_a_session_on_a_thread_never_asks_for_the_account(backend) -> None:
    backend.exists.add("thread-9")

    shown = rows(panel(make_app(thread_id="thread-9")))

    assert "Supplier emails" in shown["Thread"]
    assert "/overview" not in [request.url.path for request in backend.requests]


def test_clear_shows_the_thread_once_it_has_started(backend, monkeypatch) -> None:
    type_lines(monkeypatch, "hello")
    app = make_app()
    launch(app)
    run(app._select_agent_client())
    app.state.console = Console(file=io.StringIO(), width=100, force_terminal=False)

    app._apply_repl_command_result(CommandResult.clear(), FakeTerminalCapabilities(width=100))  # type: ignore[arg-type]
    app._refresh_and_render_pending_header(FakeTerminalCapabilities(width=100))  # type: ignore[arg-type]

    assert app._header_snapshot is not None
    assert app._header_snapshot.draft is False
    assert app._header_snapshot.thread_title == "Supplier emails"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the zone is set by TZ on POSIX only")
@pytest.mark.parametrize("zone", ["Australia/Sydney", "America/Los_Angeles"])
def test_the_next_task_is_told_in_local_time(monkeypatch, request, zone: str) -> None:
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    request.addfinalizer(time.tzset)
    request.addfinalizer(monkeypatch.undo)
    now = datetime.now(timezone.utc).astimezone().replace(hour=9, minute=0)
    today = now.replace(hour=14, minute=30)
    thursday = datetime(2031, 5, 1, 8, 5).astimezone()

    assert _local_time(today.astimezone(timezone.utc).isoformat(), now=now) == "14:30"
    assert _local_time((today + timedelta(days=1)).isoformat(), now=now).endswith(" 14:30")
    assert _local_time((today + timedelta(days=1)).isoformat(), now=now) != "14:30"
    assert _local_time(thursday.astimezone(timezone.utc).isoformat()) == "Thu 1 May 08:05"
    assert _local_time("2031-05-01T22:00:00Z") == _local_time(NEXT_TASK_AT)
    assert _local_time("soon") == ""

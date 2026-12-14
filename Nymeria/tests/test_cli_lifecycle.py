from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cli_fixtures import (
    CapturedRenderOutput,
    ChatRequest,
    FakeAgentClient,
    FakeTerminalCapabilities,
    run,
)

from nymeria.triggers.cli.app import CLIApp, CLIRuntimeConfig, _RichReplRuntime
from nymeria.triggers.cli.capabilities import replace_unencodable_output
from nymeria.triggers.cli.input import ComposerSubmission
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.repl_runtime import _RichReplPromptToolkitShell
from nymeria.triggers.cli.state import (
    select_activity_phase,
    select_last_assistant_message,
    select_response_content,
)
from nymeria.triggers.cli.state.model import SystemMessage
from nymeria.triggers.cli.transport.api import APITransportStartupError


class DummyAgent:
    pass


def make_rich_harness(
    client: FakeAgentClient,
    *,
    stdout: Any = None,
) -> tuple[CLIApp, RichReplRenderer, _RichReplRuntime]:
    """Rich-runtime harness mirroring the live REPL wiring (no pt Application)."""
    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(renderer="rich", transport="local"),
    )
    app._client = client
    app._maybe_auto_title = lambda _message: None
    renderer = RichReplRenderer(
        capabilities=FakeTerminalCapabilities(supports_color=False),
        stdout=stdout if stdout is not None else CapturedRenderOutput().stdout,
        width=100,
    )
    runtime = _RichReplRuntime(
        app=app,
        renderer=renderer,
        capabilities=FakeTerminalCapabilities(width=120, supports_color=False),
    )
    return app, renderer, runtime


async def _submit_and_wait(
    app: CLIApp,
    renderer: RichReplRenderer,
    runtime: _RichReplRuntime,
    message: str,
) -> None:
    await app._submit_rich_submission_async(
        ComposerSubmission(message), renderer, runtime=runtime
    )
    task = runtime.current_turn_task
    assert task is not None
    await task


class RaisingStreamClient(FakeAgentClient):
    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.chat_requests.append(
            ChatRequest(
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                attachments=tuple(attachments or ()),
                options=options,
            )
        )
        raise RuntimeError("network dropped")
        yield {}


def test_rich_stream_exception_keeps_prompt_alive_with_status_notice() -> None:
    """A raw stream exception must not kill the turn task or the prompt.

    Rehosted from the legacy shell (which converted the exception into a
    transcript error event): the Rich runtime instead surfaces a status-bar
    notice and frees the prompt.
    """

    async def exercise() -> tuple[RaisingStreamClient, _RichReplRuntime]:
        client = RaisingStreamClient()
        app, renderer, runtime = make_rich_harness(client)

        await app._submit_rich_submission_async(
            ComposerSubmission("hello"), renderer, runtime=runtime
        )
        task = runtime.current_turn_task
        assert task is not None
        await task
        return client, runtime

    client, runtime = run(exercise())

    assert client.chat_requests[0].message == "hello"
    assert client.stop_count == 0
    assert runtime.busy is False
    assert runtime.current_turn_task is None
    assert "Stream failed: network dropped" in runtime.status_text()


class FailsOnceClient(FakeAgentClient):
    """The first request's stream raises; later ones stream normally."""

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        if not self.chat_requests:
            self.chat_requests.append(
                ChatRequest(message=message, thread_id=thread_id, user_id=user_id)
            )
            raise RuntimeError("network dropped")
        async for event in super().stream_chat(
            message, thread_id, user_id, attachments, **options
        ):
            yield event


def test_a_stream_that_raises_ends_its_turn_and_the_next_message_runs() -> None:
    """A failed turn is over: it says why, and stops claiming to be working.

    Left open, its assistant message stays ``streaming``, which is what the
    activity indicator reads: "Formulating..." with nothing behind it, and no
    stop to clear it, because the backend has nothing running.
    """

    stdout = io.StringIO()

    async def exercise() -> tuple[FailsOnceClient, Any, Any, RichReplRenderer]:
        client = FailsOnceClient()
        app, renderer, runtime = make_rich_harness(client, stdout=stdout)

        await _submit_and_wait(app, renderer, runtime, "hello")
        failed = renderer.state
        failed_output = stdout.getvalue()
        await _submit_and_wait(app, renderer, runtime, "again")
        return client, failed, failed_output, renderer

    client, failed, failed_output, renderer = run(exercise())

    assert select_activity_phase(failed) is None
    assert failed.turn_status == "error"
    assert "Error: Stream failed: network dropped" in failed_output
    assert [request.message for request in client.chat_requests] == ["hello", "again"]
    assert renderer.state.turn_status == "complete"
    assert "Hello from Nymeria." in stdout.getvalue()[len(failed_output) :]


def test_a_turn_that_cannot_be_written_to_the_terminal_still_ends() -> None:
    """When the failure IS the rendering, the error cannot be rendered either.

    A strict UTF-8 stream refuses a lone surrogate, and Rich keeps what it
    could not write in its buffer, so the next print fails the same way. The
    turn has to end in state regardless.
    """

    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")

    async def exercise() -> tuple[RichReplRenderer, _RichReplRuntime]:
        app, renderer, runtime = make_rich_harness(FakeAgentClient(), stdout=stream)
        await _submit_and_wait(app, renderer, runtime, "half an emoji \ud83d")
        return renderer, runtime

    renderer, runtime = run(exercise())

    assert select_activity_phase(renderer.state) is None
    assert renderer.state.turn_status == "error"
    assert runtime.busy is False
    assert "Stream failed" in runtime.status_text()


@pytest.mark.parametrize(
    ("encoding", "errors", "written"),
    [
        ("utf-8", "strict", b"a\xf0\x9f\x93\x84 b??"),
        ("cp1252", "strict", b"a? b??"),
        # What stdout gets under UTF-8 mode or a C locale: it refuses a high
        # half and writes a low one as a raw byte.
        ("utf-8", "surrogateescape", b"a\xf0\x9f\x93\x84 b??"),
    ],
)
def test_repl_output_replaces_what_the_stream_cannot_encode(
    encoding: str, errors: str, written: bytes
) -> None:
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding=encoding, errors=errors)

    replace_unencodable_output(stream)
    stream.write("a\N{PAGE FACING UP} b\ud83d")
    stream.write("\udcc4")
    stream.flush()

    assert raw.getvalue() == written


def test_an_error_handler_that_cannot_raise_is_kept() -> None:
    """Only the handlers that raise are replaced (PYTHONIOENCODING is theirs)."""

    raw = io.BytesIO()
    chosen = io.TextIOWrapper(raw, encoding="utf-8", errors="backslashreplace")
    not_reconfigurable = io.StringIO()

    replace_unencodable_output(chosen, not_reconfigurable)
    chosen.write("half \ud83d")
    chosen.flush()
    not_reconfigurable.write("still writable")

    assert raw.getvalue() == b"half \\ud83d"
    assert not_reconfigurable.getvalue() == "still writable"


def test_starting_the_repl_makes_the_terminal_streams_tolerant(monkeypatch) -> None:
    """Model and tool output can hold anything; printing it must not raise."""

    raw_out, raw_err = io.BytesIO(), io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw_out, encoding="utf-8"))
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(raw_err, encoding="utf-8"))
    app = CLIApp(
        DummyAgent(),  # type: ignore[bad-argument-type]
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(renderer="plain", transport="local"),
    )

    async def backend_is_down() -> Any:
        raise APITransportStartupError(
            message="backend down", code="unreachable", api_url="http://127.0.0.1:1"
        )

    app._select_agent_client = backend_is_down  # type: ignore[method-assign]
    app._run_repl(FakeTerminalCapabilities(renderer="plain"))  # type: ignore[arg-type]

    sys.stdout.write("out \ud83d")
    sys.stdout.flush()
    sys.stderr.write("err \ud83d")
    sys.stderr.flush()
    assert raw_out.getvalue().endswith(b"out ?")
    assert raw_err.getvalue().endswith(b"err ?")


class IdleStopClient(FakeAgentClient):
    """The backend's answer to a stop when nothing runs on the thread."""

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        return {**result, "status": "idle"}


def test_stop_answered_idle_ends_a_turn_left_open_on_screen(tmp_path: Path) -> None:
    """Stop is the way out of a turn the screen still shows as running.

    The backend says nothing runs, so nothing will ever end that turn: the
    stop does, with the marker a stopped turn gets.
    """

    async def exercise() -> tuple[Any, _RichReplRuntime]:
        app, runtime, shell, _buffer = make_shell_harness(IdleStopClient(), tmp_path)
        runtime.renderer.start_turn("hello", thread_id="thread-1")
        assert select_activity_phase(runtime.renderer.state) is not None

        await shell._stop_current_turn()
        return runtime.renderer.state, runtime

    state, runtime = run(exercise())

    assert select_activity_phase(state) is None
    assert state.turn_status == "complete"
    assert [
        message.kind for message in state.messages if isinstance(message, SystemMessage)
    ] == ["turn_stopped"]
    assert "Nothing is running on this thread" in runtime.status_text()


def test_stop_answered_idle_leaves_a_request_in_flight_alone(tmp_path: Path) -> None:
    """A request sent from here ends its own turn; "idle" can race its start."""

    async def exercise() -> Any:
        app, runtime, shell, _buffer = make_shell_harness(IdleStopClient(), tmp_path)
        runtime.renderer.start_turn("hello", thread_id="thread-1")
        runtime.set_busy(True)

        await shell._stop_current_turn()
        return runtime.renderer.state

    state = run(exercise())

    assert select_activity_phase(state) is not None
    assert not any(isinstance(message, SystemMessage) for message in state.messages)


def test_stop_answered_idle_leaves_a_request_about_to_start_alone(tmp_path: Path) -> None:
    """A submission's task exists before it marks the prompt busy."""

    async def exercise() -> Any:
        app, runtime, shell, _buffer = make_shell_harness(IdleStopClient(), tmp_path)
        runtime.renderer.start_turn("hello", thread_id="thread-1")
        starting: Any = asyncio.get_running_loop().create_future()
        runtime.current_turn_task = starting

        await shell._stop_current_turn()
        starting.cancel()
        return runtime.renderer.state

    state = run(exercise())

    assert select_activity_phase(state) is not None
    assert not any(isinstance(message, SystemMessage) for message in state.messages)


def test_stop_answered_idle_credits_the_turn_it_ends_with_nothing(tmp_path: Path) -> None:
    """The turn it ends reported nothing: no usage, and no rate on its summary.

    The last real turn's figures are still in the state. Its tokens must not
    be counted again, and its rate must not print on the stopped turn's
    summary line, which stays in the transcript. Context occupancy is the
    thread's and stays.
    """

    stdout = io.StringIO()
    real_turn = [
        {"type": "response", "content": "answer", "thread_id": "thread-1"},
        {
            "type": "done",
            "thread_id": "thread-1",
            "model": "test-model",
            "context_stats": {
                "total_tokens": 4200,
                "context_limit": 10000,
                "input_tokens": 100,
                "output_tokens": 50,
                "tokens_per_second": 988.0,
            },
        },
    ]

    async def exercise() -> tuple[Any, Any, str]:
        client = IdleStopClient(default_stream=real_turn)
        app, runtime, shell, _buffer = make_shell_harness(
            client, tmp_path, stdout=stdout
        )
        await _submit_and_wait(app, runtime.renderer, runtime, "real")
        before = runtime.renderer.state
        # A reply with something in it: only such a turn gets a summary line.
        runtime.renderer.start_turn("stuck", thread_id="thread-1")
        runtime.renderer.render_event(
            {"type": "response", "content": "partial", "thread_id": "thread-1"}
        )
        shown_before = stdout.getvalue()

        await shell._stop_current_turn()
        return before, runtime.renderer.state, shown_before

    before, after, shown_before = run(exercise())
    shown_by_stop = stdout.getvalue()[len(shown_before) :]

    assert "988" in shown_before
    assert "stopped after" in shown_by_stop
    assert "988" not in shown_by_stop
    assert before.session_usage.turn_count == 1
    assert after.session_usage == before.session_usage
    assert after.context_stats["total_tokens"] == 4200


class GatedClient(FakeAgentClient):
    """Each request waits for its gate; "first" then fails, the rest answer."""

    def __init__(self) -> None:
        super().__init__()
        self.gates: dict[str, asyncio.Event] = {}

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.chat_requests.append(
            ChatRequest(message=message, thread_id=thread_id, user_id=user_id)
        )
        await self.gates.setdefault(message, asyncio.Event()).wait()
        if message == "first":
            raise RuntimeError("connection reset")
        yield {"type": "response", "content": f"{message} answered", "thread_id": thread_id}
        yield {"type": "done", "thread_id": thread_id}


async def _until(condition: Any) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


def test_a_failed_turn_does_not_end_one_that_opened_after_it() -> None:
    """The failure ends its own turn, not whichever reply is last on screen.

    A command sent while a turn runs renders beside it, and its reply is
    the transcript's last. When the older stream then fails, that reply is
    still being written and has to stay so.
    """

    async def exercise() -> tuple[Any, Any, _RichReplRuntime]:
        client = GatedClient()
        app, renderer, runtime = make_rich_harness(client)
        await app._submit_rich_submission_async(
            ComposerSubmission("first"), renderer, runtime=runtime
        )
        first = runtime.current_turn_task
        assert first is not None
        await _until(lambda: len(client.chat_requests) == 1)
        second = asyncio.create_task(
            app._send_message_async("second", renderer, runtime=runtime)
        )
        await _until(lambda: len(client.chat_requests) == 2)

        client.gates["first"].set()
        await first
        while_second_runs = renderer.state
        client.gates["second"].set()
        await second
        return while_second_runs, renderer.state, runtime

    while_second_runs, finished, runtime = run(exercise())

    assert select_activity_phase(while_second_runs) is not None
    assert while_second_runs.errors == ()
    assert "Stream failed: connection reset" in runtime.status_text()
    assert finished.turn_status == "complete"
    reply = select_last_assistant_message(finished)
    assert reply is not None
    assert select_response_content(reply) == "second answered"


def test_stop_answered_idle_adds_no_marker_when_no_turn_is_open(tmp_path: Path) -> None:
    async def exercise() -> Any:
        app, runtime, shell, _buffer = make_shell_harness(IdleStopClient(), tmp_path)
        await _submit_and_wait(app, runtime.renderer, runtime, "hello")
        before = runtime.renderer.state

        await shell._stop_current_turn()
        return before, runtime.renderer.state

    before, after = run(exercise())

    assert before.turn_status == "complete"
    assert after.messages == before.messages


class StopAwareDisconnectClient(FakeAgentClient):
    def __init__(self) -> None:
        super().__init__()
        self.stop_event = asyncio.Event()

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.chat_requests.append(
            ChatRequest(
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                attachments=tuple(attachments or ()),
                options=options,
            )
        )
        await self.stop_event.wait()
        raise RuntimeError("stream closed after stop")
        yield {}

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        self.stop_event.set()
        return result


def test_rich_explicit_stop_reaches_client_once_and_frees_prompt() -> None:
    """Explicit stop wiring on the Rich path: one client.stop, prompt recovers.

    Rehosted from the legacy shell's stop tests. Pins the live Rich wiring
    end to end: exactly one stop call reaches the client and the prompt
    returns to idle. (The old TurnLifecycleController and its unit tests were
    removed 2026-07-04; the Rich path owns stop semantics directly in
    app._stop_current_turn_async.)
    """

    async def exercise() -> tuple[StopAwareDisconnectClient, _RichReplRuntime]:
        client = StopAwareDisconnectClient()
        app, renderer, runtime = make_rich_harness(client)

        await app._submit_rich_submission_async(
            ComposerSubmission("slow"), renderer, runtime=runtime
        )
        task = runtime.current_turn_task
        assert task is not None
        for _ in range(10):
            await asyncio.sleep(0)
            if runtime.busy:
                break
        assert runtime.busy is True

        await app._stop_current_turn_async()
        await task
        return client, runtime

    client, runtime = run(exercise())

    assert client.stop_count == 1
    assert runtime.busy is False
    assert runtime.current_turn_task is None


def make_shell_harness(
    client: FakeAgentClient, tmp_path: Path, *, stdout: Any = None
) -> tuple[CLIApp, _RichReplRuntime, _RichReplPromptToolkitShell, Any]:
    """Harness plus the pt shell (not built) and a fake composer buffer."""
    app, renderer, runtime = make_rich_harness(client, stdout=stdout)
    shell = _RichReplPromptToolkitShell(
        cli_app=app,
        runtime=runtime,
        renderer=renderer,
        capabilities=FakeTerminalCapabilities(width=120, supports_color=False),
        history_path=tmp_path / "history",
    )
    buffer = SimpleNamespace(text="", cursor_position=0)
    runtime.composer_controller = SimpleNamespace(
        text_area=SimpleNamespace(buffer=buffer)
    )
    return app, runtime, shell, buffer


class RestoringStopClient(FakeAgentClient):
    """Fake client whose stop response hands a queued prompt back."""

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        return {
            **result,
            "status": "stopping",
            "restored_prompts": [
                {"text": "from server", "source_label": "U", "user_id": "u1"}
            ],
        }


def test_rich_stop_restores_server_and_local_queued_texts(tmp_path: Path) -> None:
    """Stop hands queued prompts back to the composer instead of discarding.

    Backlog #16: server-restored texts come first, then the client-side
    deque entries (which never reached the backend), joined by --- lines.
    """

    async def exercise() -> tuple[_RichReplRuntime, Any]:
        client = RestoringStopClient()
        app, runtime, shell, buffer = make_shell_harness(client, tmp_path)
        runtime.queue_submission(ComposerSubmission("local one"))
        runtime.queue_submission(ComposerSubmission("local two"))

        await shell._stop_current_turn()
        return runtime, buffer

    runtime, buffer = run(exercise())

    assert buffer.text == "from server\n---\nlocal one\n---\nlocal two"
    assert runtime.queued_count == 0
    assert "returned to the composer" in runtime.status_text()


def test_rich_stop_preserves_existing_composer_draft(tmp_path: Path) -> None:
    async def exercise() -> Any:
        client = RestoringStopClient()
        app, runtime, shell, buffer = make_shell_harness(client, tmp_path)
        buffer.text = "half-typed draft"

        await shell._stop_current_turn()
        return buffer

    buffer = run(exercise())

    assert buffer.text == "half-typed draft\n---\nfrom server"


def test_rich_stop_prevents_queued_auto_send(tmp_path: Path) -> None:
    """After a stop, the submission chain must NOT auto-send queued entries.

    Pre-#16 behavior: _run_rich_submission_chain drained the deque when the
    halted turn ended, silently sending the next queued message.
    """

    async def exercise() -> tuple[StopAwareDisconnectClient, _RichReplRuntime, Any]:
        client = StopAwareDisconnectClient()
        app, runtime, shell, buffer = make_shell_harness(client, tmp_path)

        await app._submit_rich_submission_async(
            ComposerSubmission("slow"), shell.renderer, runtime=runtime
        )
        task = runtime.current_turn_task
        assert task is not None
        for _ in range(10):
            await asyncio.sleep(0)
            if runtime.busy:
                break
        assert runtime.busy is True

        # Queue while busy, then stop: the queued entry must be restored,
        # not sent as the next turn.
        runtime.queue_submission(ComposerSubmission("queued while busy"))
        await shell._stop_current_turn()
        await task
        return client, runtime, buffer

    client, runtime, buffer = run(exercise())

    assert [request.message for request in client.chat_requests] == ["slow"]
    assert buffer.text == "queued while busy"
    assert runtime.queued_count == 0


def test_rich_repeat_stop_presses_schedule_one_backend_stop(tmp_path: Path) -> None:
    """_request_stop is idempotent while a stop task is in flight (backlog #11)."""

    async def exercise() -> tuple[FakeAgentClient, _RichReplRuntime]:
        client = FakeAgentClient()
        app, runtime, shell, _buffer = make_shell_harness(client, tmp_path)

        assert shell._request_stop() is True
        assert shell._request_stop() is True  # swallowed: stop already pending
        stop_task = runtime._stop_task
        assert stop_task is not None
        await stop_task
        return client, runtime

    client, runtime = run(exercise())

    assert client.stop_count == 1
    # Terminal copy: the in-progress "Stopping..." must not be the resting
    # status-bar state after the stop completes with nothing to restore.
    assert "Stop requested." in runtime.status_text()


class SlowStopRestoringClient(FakeAgentClient):
    """Stop releases the stream immediately but its RPC response lags.

    Models the production ordering where the backend abort kills the SSE
    stream well before the POST /stop HTTP response arrives.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release_stream = asyncio.Event()
        self.release_stop = asyncio.Event()

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.chat_requests.append(
            ChatRequest(
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                attachments=tuple(attachments or ()),
                options=options,
            )
        )
        await self.release_stream.wait()
        raise RuntimeError("stream closed after stop")
        yield {}

    async def stop(self, thread_id: str, user_id: str | None = None) -> dict[str, Any]:
        result = await super().stop(thread_id, user_id)
        self.release_stream.set()
        await self.release_stop.wait()
        return {**result, "status": "stopping", "restored_prompts": []}


def test_rich_stop_race_stream_closes_before_stop_rpc_resolves(tmp_path: Path) -> None:
    """No auto-send while a stop is in flight, even if the stream dies first.

    Backlog #16 race: the halted turn's stream can close BEFORE the stop
    RPC response arrives; the submission chain used to pop and send the
    next queued entry inside that window. The chain now skips its drain
    while runtime._stop_task is pending, and the stop's drain restores the
    entry to the composer once the RPC resolves.
    """

    async def exercise() -> tuple[SlowStopRestoringClient, _RichReplRuntime, Any]:
        client = SlowStopRestoringClient()
        app, runtime, shell, buffer = make_shell_harness(client, tmp_path)

        await app._submit_rich_submission_async(
            ComposerSubmission("slow"), shell.renderer, runtime=runtime
        )
        task = runtime.current_turn_task
        assert task is not None
        for _ in range(10):
            await asyncio.sleep(0)
            if runtime.busy:
                break
        assert runtime.busy is True

        runtime.queue_submission(ComposerSubmission("queued while busy"))
        assert shell._request_stop() is True

        # Let the stop task reach client.stop(): the stream is released
        # (backend abort) while the RPC response stays in flight.
        for _ in range(10):
            await asyncio.sleep(0)
        await task  # the turn ends with the stop still pending

        # The chain must NOT have auto-sent the queued entry in the window.
        assert [request.message for request in client.chat_requests] == ["slow"]

        client.release_stop.set()
        stop_task = runtime._stop_task
        assert stop_task is not None
        await stop_task
        return client, runtime, buffer

    client, runtime, buffer = run(exercise())

    assert [request.message for request in client.chat_requests] == ["slow"]
    assert buffer.text == "queued while busy"
    assert runtime.queued_count == 0


class ToolCallOnlyClient(FakeAgentClient):
    """Streams a tool CALL and then dies, the shape that orphans a live row."""

    async def stream_chat(
        self,
        message: str,
        thread_id: str,
        user_id: str = "default",
        attachments: Sequence[Mapping[str, Any]] | None = None,
        **options: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        self.chat_requests.append(
            ChatRequest(
                message=message,
                thread_id=thread_id,
                user_id=user_id,
                attachments=tuple(attachments or ()),
                options=options,
            )
        )
        yield {"type": "tool_call", "id": "call-1", "name": "slow_tool", "args": {}}
        raise RuntimeError("stream dropped mid-tool")


def test_rich_turn_end_drops_orphaned_live_tool_rows() -> None:
    """A dropped stream must not leave a row ticking a timer all session.

    The reducer keeps the step `running` when a stream dies (only an explicit
    cancel updates running tools), so the turn seam is what has to clear it.
    It sits on `_send_message_async`, not on the submission chain, because
    chat_stream slash commands run full agentic turns without a chain.
    """

    async def exercise() -> tuple[RichReplRenderer, _RichReplRuntime]:
        client = ToolCallOnlyClient()
        app, renderer, runtime = make_rich_harness(client)
        # Pretend the footer is pinned so the row registers as live.
        renderer.live_row_context = lambda: (20, 1)

        await app._send_message_async("use a tool", renderer, runtime=runtime)
        return renderer, runtime

    renderer, runtime = run(exercise())

    assert renderer.state.active_tool_calls["call-1"].status == "running"
    assert renderer.has_live_tool_rows() is False
    assert runtime.busy is False


def test_atomic_repaint_gate_requires_the_static_follow_footer_conditions() -> None:
    """The verdict is resolved once, so its gate must not read live state.

    Terminal HEIGHT is deliberately absent: a terminal that starts too short
    to pin a footer can be resized into one, and the probe never re-runs.
    """

    def make_app(*, scroll_region: bool) -> CLIApp:
        return CLIApp(
            DummyAgent(),
            thread_id="thread-1",
            runtime_config=CLIRuntimeConfig(
                renderer="rich",
                transport="local",
                rich_scroll_region=scroll_region,
            ),
        )

    app = make_app(scroll_region=True)
    rich_caps = FakeTerminalCapabilities(supports_color=False)
    calls: list[bool] = []

    import nymeria.triggers.cli.app as app_module

    original = app_module.resolve_atomic_repaint_support
    try:
        app_module.resolve_atomic_repaint_support = lambda: (
            calls.append(True) or True
        )
        assert app._resolve_atomic_repaint(rich_caps) is True
        assert len(calls) == 1

        # A tiny terminal still gets a verdict (no height in the gate).
        assert app._resolve_atomic_repaint(FakeTerminalCapabilities(height=4)) is True

        # Anything that rules out a follow footer must not touch the tty.
        assert (
            make_app(scroll_region=False)._resolve_atomic_repaint(rich_caps) is False
        )
        assert app._resolve_atomic_repaint(FakeTerminalCapabilities(renderer="plain")) is False
        assert (
            app._resolve_atomic_repaint(FakeTerminalCapabilities(stdin_isatty=False))
            is False
        )
        # A console that cannot host the pinned footer (bare Windows conhost)
        # has no use for the verdict either.
        assert (
            app._resolve_atomic_repaint(FakeTerminalCapabilities(scroll_region_safe=False))
            is False
        )
        assert len(calls) == 2

        # A probe fault resolves conservatively instead of killing startup.
        def boom() -> bool:
            raise OSError("no tty for you")

        app_module.resolve_atomic_repaint_support = boom
        assert app._resolve_atomic_repaint(rich_caps) is False
    finally:
        app_module.resolve_atomic_repaint_support = original


def test_the_terminal_probe_runs_before_the_command_markers_are_read(monkeypatch) -> None:
    """The probe reads the terminal's reply off stdin, and whatever is typed
    before that reply lands is lost with it, so it runs before any other
    startup work, the catalog read that sets the slash panel's markers too."""
    import nymeria.triggers.cli.app as app_module
    from nymeria.triggers.cli.commands import backend

    order: list[str] = []
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    monkeypatch.setattr(
        app_module, "resolve_atomic_repaint_support", lambda: order.append("probe") or True
    )
    monkeypatch.setattr(backend, "mark_for_forms", lambda _registry: order.append("markers"))
    app = CLIApp(
        DummyAgent(),  # type: ignore[bad-argument-type]
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(
            renderer="rich", transport="local", rich_scroll_region=True
        ),
    )

    async def backend_is_down() -> Any:
        raise APITransportStartupError(
            message="backend down", code="unreachable", api_url="http://127.0.0.1:1"
        )

    app._select_agent_client = backend_is_down  # type: ignore[method-assign]
    app._run_repl(FakeTerminalCapabilities(renderer="rich"))  # type: ignore[arg-type]

    assert order == ["probe", "markers"]


def test_explicit_rich_fallback_is_announced_once_on_stderr(capsys) -> None:
    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(renderer="rich", transport="local"),
    )

    app._warn_renderer_fallback(
        FakeTerminalCapabilities(
            requested_renderer="rich", renderer="plain", renderer_reason="stdout-not-tty"
        )
    )
    captured = capsys.readouterr()

    assert captured.out == ""
    assert captured.err == (
        "Rich renderer unavailable (stdout is not a terminal); using the plain renderer.\n"
    )


def test_renderer_fallback_notice_is_silent_unless_rich_was_asked_for(capsys) -> None:
    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(transport="local"),
    )

    # The default (auto) choosing plain is not a fallback worth a line...
    app._warn_renderer_fallback(
        FakeTerminalCapabilities(
            requested_renderer="auto", renderer="plain", renderer_reason="dumb-terminal"
        )
    )
    # ...and an honoured explicit request has nothing to explain.
    app._warn_renderer_fallback(
        FakeTerminalCapabilities(
            requested_renderer="rich", renderer="rich", renderer_reason="rich-requested"
        )
    )

    assert capsys.readouterr().err == ""


# --- #101 entry 15a (CLI half) ---------------------------------------------------


def test_oneshot_reports_why_it_is_not_connected(capsys) -> None:
    # A rejected token used to surface in oneshot as the generic "Not
    # connected" chat error; the actual reason is on the placeholder.
    from nymeria.triggers.cli.transport.disconnected import DisconnectedAgentClient

    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(transport="api", oneshot_message="hello"),
    )
    placeholder = DisconnectedAgentClient(startup_error="http://x rejected the token in FOO.")
    chats: list[str] = []
    placeholder.stream_chat = lambda *a, **k: chats.append("chat")  # type: ignore[method-assign]

    async def select():
        return placeholder

    app._select_agent_client = select  # type: ignore[method-assign]

    assert app.run_oneshot() is False
    err = capsys.readouterr().err
    assert "Error: http://x rejected the token in FOO." in err
    assert "Not connected" not in err
    assert chats == []


def test_the_startup_notice_goes_where_the_renderer_writes(capsys) -> None:
    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(transport="api"),
    )
    client = SimpleNamespace(startup_notice="Using NYMERIA_SERVICE_TOKEN from /x/.env.docker.")

    app._render_startup_notice(client, FakeTerminalCapabilities(renderer="plain"))
    assert capsys.readouterr().err == "Using NYMERIA_SERVICE_TOKEN from /x/.env.docker.\n"

    app._render_startup_notice(SimpleNamespace(startup_notice=""), FakeTerminalCapabilities(renderer="plain"))
    app._render_startup_notice(SimpleNamespace(), FakeTerminalCapabilities(renderer="plain"))
    assert capsys.readouterr().err == ""

    # Rich: on the console, a path's brackets survive as text, not markup.
    app._render_startup_notice(
        SimpleNamespace(startup_notice="Using TOKEN from /srv/[prod]/.env."),
        FakeTerminalCapabilities(renderer="rich"),
    )
    assert "Using TOKEN from /srv/[prod]/.env." in " ".join(capsys.readouterr().out.split())


def test_the_disconnected_notice_keeps_a_bracketed_path_as_text(capsys) -> None:
    from nymeria.triggers.cli.transport.disconnected import DisconnectedAgentClient

    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(transport="api"),
    )
    client = DisconnectedAgentClient(
        startup_error="Rejected the token in NYMERIA_SERVICE_TOKEN (set in /srv/[prod]/.env.docker)."
    )

    app._render_disconnected_notice(client, FakeTerminalCapabilities(renderer="rich"))

    assert "(set in /srv/[prod]/.env.docker)." in " ".join(capsys.readouterr().out.split())


def test_oneshot_says_what_the_repl_would_when_not_connected(capsys) -> None:
    # Any placeholder, not only one carrying a startup_error: a detected
    # alternate backend is the most actionable thing to say (review finding).
    from nymeria.triggers.cli.transport.disconnected import DisconnectedAgentClient

    app = CLIApp(
        DummyAgent(),
        thread_id="thread-1",
        runtime_config=CLIRuntimeConfig(transport="api", oneshot_message="hello"),
    )

    async def select():
        return DisconnectedAgentClient(suggested_url="http://localhost:8010")

    app._select_agent_client = select  # type: ignore[method-assign]

    assert app.run_oneshot() is False
    err = capsys.readouterr().err
    assert "Error: A Nymeria backend is running at http://localhost:8010" in err
    assert "/login http://localhost:8010" in err

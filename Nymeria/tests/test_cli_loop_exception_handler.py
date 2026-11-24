"""The Rich REPL keeps a peer's connection reset off the screen.

On Windows the proactor loop raises ``WinError 10054`` from
``_call_connection_lost`` when the backend drops an idle connection, and
prompt_toolkit's default handler painted that traceback over a live turn with
"Press ENTER to continue...". The REPL now installs its own loop handler that
drops connection resets and hands every other exception to prompt_toolkit.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from cli_fixtures import FakeAgentClient, run
from test_cli_lifecycle import make_shell_harness

from nymeria.triggers.cli.repl_runtime import _loop_exception_handler


class RecordingApp:
    def __init__(self) -> None:
        self.handled: list[dict[str, Any]] = []

    def _handle_exception(self, loop: Any, context: dict[str, Any]) -> None:
        self.handled.append(context)


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
        ConnectionAbortedError(10053, "aborted"),
        BrokenPipeError(32, "broken pipe"),
    ],
)
def test_peer_connection_resets_are_dropped(exc: OSError) -> None:
    app = RecordingApp()
    context = {
        "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)",
        "exception": exc,
    }

    _loop_exception_handler(app, object(), context)  # type: ignore[arg-type]

    assert app.handled == []


def test_other_loop_exceptions_still_reach_prompt_toolkit() -> None:
    app = RecordingApp()
    context = {"message": "boom", "exception": RuntimeError("real bug")}

    _loop_exception_handler(app, object(), context)  # type: ignore[arg-type]

    assert app.handled == [context]


def test_shell_runs_with_its_own_handler_and_restores_the_previous_one(
    tmp_path: Path,
) -> None:
    _cli_app, _runtime, shell, _buffer = make_shell_harness(FakeAgentClient(), tmp_path)
    seen: dict[str, Any] = {}

    class FakeApplication(RecordingApp):
        async def run_async(self, **kwargs: Any) -> None:
            seen["kwargs"] = kwargs
            loop = asyncio.get_running_loop()
            handler = loop.get_exception_handler()
            assert handler is not None
            handler(loop, {"message": "reset", "exception": ConnectionResetError()})
            handler(loop, {"message": "boom", "exception": RuntimeError("x")})

    fake = FakeApplication()
    shell.application = fake

    def sentinel(loop: Any, context: dict[str, Any]) -> None:
        raise AssertionError("the REPL's handler should be active during the run")

    async def drive() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(sentinel)
        await shell.run_async()
        seen["after"] = loop.get_exception_handler()

    run(drive())

    assert seen["kwargs"]["set_exception_handler"] is False
    assert [c["message"] for c in fake.handled] == ["boom"]
    assert seen["after"] is sentinel

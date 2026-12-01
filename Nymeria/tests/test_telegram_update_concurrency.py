"""Telegram bot update concurrency: handlers never block the fetcher, turns
serialize per chat.

Regression for the 2026-10-26 incident: python-telegram-bot's update fetcher
awaits each handler before dequeuing the next update, and a chat turn runs
inside its handler, so a parked fallback-consent prompt on a Telegram-initiated
turn could never be answered from Telegram (the ``/fallback deny`` sat in the
queue behind the very turn it was meant to resolve, and the prompt auto-swapped
at 180s). The Stop button, ``/stop``, hook-approval buttons and every other
chat on the bot waited the same way.

Fix shape (pass note ``shipped/06``, 2026-10-26): every handler
registers ``block=False`` so the fetcher moves on, and the turn-running paths
take a per-chat lock so one chat still runs one turn at a time, in order.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder

from nymeria.triggers.telegram_bot import NymeriaTelegramBot


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeAPI:
    """Just enough NymeriaAPIClient for the catch-all command passthrough."""

    def __init__(self) -> None:
        self.command_calls: list[dict[str, Any]] = []

    async def execute_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        self.command_calls.append({"command": command, **kwargs})
        if command.startswith("/skill"):
            # The backend's "this one runs through the chat stream" answer.
            return {"success": False, "data": {"execution_kind": "chat_stream"}}
        return {"success": True, "markdown": f"ran {command}"}


class _FakeContextBot:
    """The ``context.bot`` the handlers talk to."""

    id = 999
    username = "nymeria_test_bot"

    def __init__(self, *, reactions_fail: bool = False) -> None:
        self.sent: list[tuple[int, str]] = []
        self.reactions: list[tuple[int, int, str]] = []
        self.reactions_fail = reactions_fail

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        return None

    async def set_message_reaction(
        self, chat_id: int, message_id: int, reaction: str, **kwargs: Any
    ) -> None:
        if self.reactions_fail:
            raise RuntimeError("REACTION_INVALID")
        self.reactions.append((chat_id, message_id, reaction))


class _FakeMessage:
    def __init__(self, text: str, chat_id: int, message_id: int = 1) -> None:
        self.text = text
        self.caption = None
        self.chat_id = chat_id
        self.message_id = message_id
        self.reply_to_message = None
        self.replies: list[str] = []

    async def reply_text(self, text: str, **kwargs: Any) -> None:
        self.replies.append(text)


def _update(
    *, chat_id: int = 1, text: str = "hello", user_id: int = 42, message_id: int = 1
) -> Any:
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, first_name="Tester"),
        effective_chat=SimpleNamespace(id=chat_id, type="private"),
        message=_FakeMessage(text, chat_id, message_id),
        callback_query=None,
    )


class _BlockingTurns:
    """Stand-in for ``_stream_to_chat`` that parks until released.

    Records every turn start so a test can see WHEN a turn started relative
    to the others, which is the whole subject here.
    """

    def __init__(self) -> None:
        self.started: list[tuple[int, str]] = []
        self.release: dict[tuple[int, str], asyncio.Event] = {}
        self.fail: set[str] = set()

    async def __call__(self, *, chat_id: int, message: str, **kwargs: Any) -> None:
        key = (chat_id, message)
        self.started.append(key)
        if message in self.fail:
            raise RuntimeError(f"turn failed: {message}")
        event = asyncio.Event()
        self.release[key] = event
        await event.wait()

    def finish(self, chat_id: int, message: str) -> None:
        self.release[(chat_id, message)].set()


def _make_bot(api: _FakeAPI | None = None) -> tuple[NymeriaTelegramBot, _BlockingTurns]:
    bot = NymeriaTelegramBot(api=api or _FakeAPI(), bot_token="test-token")
    # Bound private chats: an UNBOUND one is a router whose every message
    # must lead with @thread (``test_telegram_router_dm.py``); these tests
    # are about the ordinary turn flow.
    bot._bindings.update({1: "thread-chat-1", 2: "thread-chat-2"})

    async def resolve_user_id(telegram_user_id: int) -> str:
        return "user-1"

    async def collect(update: Any, context: Any) -> tuple[list, list]:
        # "first" is the slow one (think: a download). The chat lock must
        # already be held by then: a lock taken only around the stream,
        # after these awaits, would let the next message overtake it.
        if update.message.text == "first":
            for _ in range(3):
                await asyncio.sleep(0)
        return [], []

    async def transcribe(update: Any, context: Any, *, user_id: str) -> tuple[None, list]:
        return None, []

    bot.resolve_user_id = resolve_user_id  # type: ignore[method-assign]
    bot._collect_attachments = collect  # type: ignore[method-assign]
    bot._transcribe_inbound_audio = transcribe  # type: ignore[method-assign]
    turns = _BlockingTurns()
    bot._stream_to_chat = turns  # type: ignore[method-assign]
    return bot, turns


async def _settle(rounds: int = 25) -> None:
    """Let every ready task run to its next suspension point."""
    for _ in range(rounds):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Per-chat serialization (handler level)
# ---------------------------------------------------------------------------


def test_same_chat_turns_run_one_at_a_time_in_order_while_other_chats_proceed():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = SimpleNamespace(bot=_FakeContextBot(), args=[])
        first = asyncio.create_task(bot._on_message(_update(chat_id=1, text="first"), ctx))
        second = asyncio.create_task(bot._on_message(_update(chat_id=1, text="second"), ctx))
        other = asyncio.create_task(
            bot._on_message(_update(chat_id=2, text="other chat"), ctx)
        )
        await _settle()

        # Chat 1's second message waits even though "first" is slower to
        # reach its turn; chat 2 is not held up by chat 1 at all.
        assert sorted(turns.started) == [(1, "first"), (2, "other chat")]

        turns.finish(1, "first")
        await first
        await _settle()
        assert len(turns.started) == 3
        assert turns.started[-1] == (1, "second")

        turns.finish(2, "other chat")
        turns.finish(1, "second")
        await asyncio.gather(second, other)

    asyncio.run(scenario())


def test_a_failed_turn_releases_the_chat_lock():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = SimpleNamespace(bot=_FakeContextBot(), args=[])
        turns.fail.add("boom")
        with pytest.raises(RuntimeError):
            await bot._on_message(_update(chat_id=1, text="boom"), ctx)

        after = asyncio.create_task(bot._on_message(_update(chat_id=1, text="after"), ctx))
        await _settle()
        assert turns.started == [(1, "boom"), (1, "after")]
        turns.finish(1, "after")
        await after

    asyncio.run(scenario())


def test_ask_and_compact_commands_serialize_with_the_chat_too():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = SimpleNamespace(bot=_FakeContextBot(), args=["tell", "me"])
        plain = asyncio.create_task(bot._on_message(_update(chat_id=1, text="plain"), ctx))
        await _settle()
        asked = asyncio.create_task(bot._cmd_ask(_update(chat_id=1, text="/ask tell me"), ctx))
        compacted = asyncio.create_task(
            bot._cmd_compact(_update(chat_id=1, text="/compact tell me"), ctx)
        )
        await _settle()
        assert turns.started == [(1, "plain")]

        turns.finish(1, "plain")
        await plain
        await _settle()
        assert len(turns.started) == 2  # exactly one of the two commands started
        assert turns.started[1] in {(1, "tell me"), (1, "/compact tell me")}

        for key in list(turns.release):
            turns.release[key].set()
        await _settle()
        for key in list(turns.release):
            turns.release[key].set()
        await asyncio.gather(asked, compacted)
        assert sorted(turns.started[1:]) == sorted([(1, "tell me"), (1, "/compact tell me")])

    asyncio.run(scenario())


def test_passthrough_commands_bypass_the_lock_but_chat_stream_commands_queue():
    async def scenario() -> None:
        api = _FakeAPI()
        bot, turns = _make_bot(api)
        ctx_bot = _FakeContextBot()
        ctx = SimpleNamespace(bot=ctx_bot, args=[])
        inflight = asyncio.create_task(bot._on_message(_update(chat_id=1, text="first"), ctx))
        await _settle()
        assert turns.started == [(1, "first")]

        # A passthrough command answers while the turn is in flight.
        await asyncio.wait_for(
            bot._on_unregistered_command(_update(chat_id=1, text="/model"), ctx), timeout=1
        )
        assert api.command_calls[-1]["command"] == "/model"
        assert ctx_bot.sent == [(1, "ran /model")]

        # A chat-stream command consults the backend now but its turn waits.
        skill = asyncio.create_task(
            bot._on_unregistered_command(_update(chat_id=1, text="/skill research"), ctx)
        )
        await _settle()
        assert api.command_calls[-1]["command"] == "/skill research"
        assert turns.started == [(1, "first")]

        turns.finish(1, "first")
        await inflight
        await _settle()
        assert turns.started == [(1, "first"), (1, "/skill research")]
        turns.finish(1, "/skill research")
        await skill

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Queued-message acknowledgement
# ---------------------------------------------------------------------------


def test_a_message_that_waits_on_the_chat_lock_gets_an_eyes_reaction_at_once():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx_bot = _FakeContextBot()
        ctx = SimpleNamespace(bot=ctx_bot, args=[])
        first = asyncio.create_task(
            bot._on_message(_update(chat_id=1, text="first", message_id=10), ctx)
        )
        await _settle()
        assert ctx_bot.reactions == []  # an idle chat: the turn is the ack

        second = asyncio.create_task(
            bot._on_message(_update(chat_id=1, text="second", message_id=11), ctx)
        )
        await _settle()
        assert ctx_bot.reactions == [(1, 11, "👀")]  # before the turn ends
        assert turns.started == [(1, "first")]

        turns.finish(1, "first")
        await first
        await _settle()
        assert turns.started == [(1, "first"), (1, "second")]
        turns.finish(1, "second")
        await second
        assert ctx_bot.reactions == [(1, 11, "👀")]  # exactly once

    asyncio.run(scenario())


def test_commands_that_queue_get_the_reaction_but_a_passthrough_does_not():
    async def scenario() -> None:
        api = _FakeAPI()
        bot, turns = _make_bot(api)
        ctx_bot = _FakeContextBot()
        inflight = asyncio.create_task(
            bot._on_message(
                _update(chat_id=1, text="first", message_id=10),
                SimpleNamespace(bot=ctx_bot, args=[]),
            )
        )
        await _settle()

        asked = asyncio.create_task(
            bot._cmd_ask(
                _update(chat_id=1, text="/ask x", message_id=20),
                SimpleNamespace(bot=ctx_bot, args=["x"]),
            )
        )
        compacted = asyncio.create_task(
            bot._cmd_compact(
                _update(chat_id=1, text="/compact", message_id=21),
                SimpleNamespace(bot=ctx_bot, args=[]),
            )
        )
        skill = asyncio.create_task(
            bot._on_unregistered_command(
                _update(chat_id=1, text="/skill research", message_id=22),
                SimpleNamespace(bot=ctx_bot, args=[]),
            )
        )
        await bot._on_unregistered_command(
            _update(chat_id=1, text="/model", message_id=23),
            SimpleNamespace(bot=ctx_bot, args=[]),
        )
        await _settle()
        assert sorted(ctx_bot.reactions) == [
            (1, 20, "👀"),
            (1, 21, "👀"),
            (1, 22, "👀"),
        ]  # the passthrough answered instead of queueing: no reaction on 23
        assert ctx_bot.sent == [(1, "ran /model")]
        assert turns.started == [(1, "first")]

        turns.finish(1, "first")
        await inflight
        for _ in range(3):
            await _settle()
            for key in list(turns.release):
                turns.release[key].set()
        await asyncio.gather(asked, compacted, skill)

    asyncio.run(scenario())


def test_a_failed_reaction_neither_delays_nor_breaks_the_queued_message():
    async def scenario() -> None:
        bot, turns = _make_bot()
        ctx = SimpleNamespace(bot=_FakeContextBot(reactions_fail=True), args=[])
        first = asyncio.create_task(bot._on_message(_update(chat_id=1, text="first"), ctx))
        await _settle()
        second = asyncio.create_task(bot._on_message(_update(chat_id=1, text="second"), ctx))
        await _settle()
        turns.finish(1, "first")
        await first
        await _settle()
        assert turns.started == [(1, "first"), (1, "second")]
        turns.finish(1, "second")
        await second

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Registration gate
# ---------------------------------------------------------------------------


def test_every_registered_handler_is_non_blocking():
    """A handler left on PTB's default would block the fetcher again."""

    class _RecordingApp:
        def __init__(self) -> None:
            self.handlers: list[Any] = []
            self.error_handlers: list[Any] = []

        def add_handler(self, handler: Any, group: int = 0) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, callback: Any) -> None:
            self.error_handlers.append(callback)

    bot = NymeriaTelegramBot(api=_FakeAPI(), bot_token="test-token")
    app = _RecordingApp()
    bot._register_handlers(app)

    assert len(app.handlers) > 40  # the whole catalog, not a stub
    blocking = [
        f"{type(h).__name__}({getattr(h, 'commands', None) or getattr(h, 'pattern', None) or h.callback.__name__})"
        for h in app.handlers
        if h.block is not False
    ]
    assert blocking == []


# ---------------------------------------------------------------------------
# Through a real python-telegram-bot Application
# ---------------------------------------------------------------------------


class _FakePTBBot:
    """A ``telegram.Bot`` stand-in that never touches the network."""

    id = 999
    username = "nymeria_test_bot"
    defaults = None

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def send_message(self, chat_id: int = 0, text: str = "", **kwargs: Any) -> Any:
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))

    async def send_chat_action(self, *args: Any, **kwargs: Any) -> None:
        return None


def _ptb_update(update_id: int, *, chat_id: int, text: str, bot: Any) -> Update:
    message: dict[str, Any] = {
        "message_id": update_id,
        "date": 1_700_000_000,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": 42, "is_bot": False, "first_name": "Tester"},
        "text": text,
    }
    if text.startswith("/"):
        message["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
        ]
    update = Update.de_json({"update_id": update_id, "message": message}, bot)
    assert update is not None
    return update


def test_real_application_dispatches_a_deny_while_the_turn_is_blocked():
    """The incident shape, end to end through PTB's own fetcher.

    A message update starts a turn that parks (as on a consent prompt); a
    ``/fallback deny`` update queued behind it must be dispatched while the
    turn is still parked. With blocking handlers the fetcher sits on the first
    update and the deny only runs after the turn ends.
    """

    async def scenario() -> None:
        ptb_bot = _FakePTBBot()
        app = ApplicationBuilder().bot(ptb_bot).updater(None).job_queue(None).build()
        bot, turns = _make_bot()
        backend_commands: list[tuple[str, list[str]]] = []
        deny_seen = asyncio.Event()

        async def send_backend_command(
            update: Any, context: Any, command_path: str, **kwargs: Any
        ) -> None:
            backend_commands.append((command_path, list(context.args or [])))
            deny_seen.set()

        bot._send_backend_command = send_backend_command  # type: ignore[method-assign]
        bot._register_handlers(app)

        await app.initialize()
        await app.start()
        try:
            await app.update_queue.put(_ptb_update(1, chat_id=1, text="hello", bot=ptb_bot))
            await app.update_queue.put(
                _ptb_update(2, chat_id=1, text="/fallback deny abc123", bot=ptb_bot)
            )
            # With blocking handlers the fetcher sits on the parked turn and
            # this wait expires instead.
            await asyncio.wait_for(deny_seen.wait(), timeout=5)
            assert turns.started == [(1, "hello")]
            assert backend_commands == [("fallback", ["deny", "abc123"])]
        finally:
            turns.finish(1, "hello")
            await app.stop()
            await app.shutdown()

    asyncio.run(scenario())

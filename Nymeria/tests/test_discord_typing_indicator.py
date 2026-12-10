"""The Discord bot shows a typing indicator while a turn works (#652).

The bot called ``channel.trigger_typing()``, which discord.py removed in 2.0,
and swallowed the ``AttributeError`` at debug level, so Discord showed nothing
for the bot's whole life. Every Discord test fake carried its own
``trigger_typing``, so the suite agreed with the bug.

The channel here is therefore a real ``discord.abc.Messageable``: the bot's
call goes through discord.py's OWN ``typing()`` down to the HTTP layer, and a
call the installed library does not have fails these tests.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import discord
import pytest

from nymeria.triggers import discord_bot as discord_bot_module
from nymeria.triggers.discord_bot import NymeriaDiscordBot
from nymeria.triggers.sse_consumer import dispatch_event


class _SentMessage:
    def __init__(self, content) -> None:
        self.content = content
        self.edits = 0

    async def edit(self, content=None, **kwargs) -> None:
        self.content = content
        self.edits += 1


class _LibraryChannel(discord.abc.Messageable):
    """A Messageable whose only fake parts are the HTTP call at the bottom of
    ``typing()`` and ``send`` (which these tests need only as an event)."""

    def __init__(self, *, send_typing_error: Exception | None = None) -> None:
        self.id = 456
        self.typing_posts: list[int] = []
        self.sent: list[_SentMessage] = []

        async def send_typing(channel_id: int) -> None:
            if send_typing_error is not None:
                raise send_typing_error
            self.typing_posts.append(channel_id)

        self._state = SimpleNamespace(
            loop=None, http=SimpleNamespace(send_typing=send_typing)
        )

    async def _get_channel(self):
        return self

    async def send(self, content=None, **kwargs) -> _SentMessage:
        message = _SentMessage(content)
        self.sent.append(message)
        return message


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(discord_bot_module.time, "monotonic", clock.monotonic)
    return clock


def _interactive(channel) -> NymeriaDiscordBot._InteractiveChatHandler:
    bot = NymeriaDiscordBot.__new__(NymeriaDiscordBot)
    bot._show_tool_calls = {channel.id: False}

    return NymeriaDiscordBot._InteractiveChatHandler(bot, channel, channel.send)


def _autonomous(channel) -> NymeriaDiscordBot._AutonomousSSEHandler:
    bot = NymeriaDiscordBot.__new__(NymeriaDiscordBot)
    bot._show_tool_calls = {channel.id: False}
    return NymeriaDiscordBot._AutonomousSSEHandler(bot, channel, channel.id)


@pytest.mark.parametrize("make_handler", [_interactive, _autonomous])
def test_a_thinking_event_shows_the_typing_indicator(make_handler, clock):
    channel = _LibraryChannel()
    handler = make_handler(channel)

    asyncio.run(dispatch_event({"type": "thinking", "content": "hm"}, handler, 0))

    assert channel.typing_posts == [456]


@pytest.mark.parametrize("make_handler", [_interactive, _autonomous])
def test_a_tool_call_shows_the_typing_indicator(make_handler, clock):
    channel = _LibraryChannel()
    handler = make_handler(channel)

    asyncio.run(handler.on_tool_call("web_search", {"q": "x"}, "call-1", 1))

    assert channel.typing_posts == [456]


def test_a_burst_of_reasoning_chunks_sends_one_indicator_then_refreshes(clock):
    # Reasoning streams as many chunks a second. Each one asks for the
    # indicator; Discord must be asked once per refresh window, not per chunk.
    channel = _LibraryChannel()
    handler = _interactive(channel)

    async def run() -> None:
        for _ in range(50):
            await handler.on_thinking()
        assert channel.typing_posts == [456]

        clock.now += discord_bot_module.TYPING_REFRESH_SECONDS - 0.1
        await handler.on_thinking()
        assert channel.typing_posts == [456]

        # One indicator lasts about ten seconds, so a long turn re-sends it.
        clock.now += 0.2
        await handler.on_thinking()
        assert channel.typing_posts == [456, 456]

    asyncio.run(run())


@pytest.mark.parametrize("make_handler", [_interactive, _autonomous])
def test_a_tool_call_after_the_bot_posts_text_shows_the_indicator_again(
    make_handler, clock
):
    # Discord drops the indicator when the bot's own message arrives. A turn
    # that reasons, writes a short preface and calls a tool, all inside one
    # refresh window, must still show typing for the tool run.
    channel = _LibraryChannel()
    handler = make_handler(channel)

    async def run() -> None:
        await handler.on_thinking()
        clock.now += 2
        await handler.on_response_chunk("Let me check that.")
        await handler.flush_text()
        assert len(channel.sent) == 1
        clock.now += 2
        await handler.on_tool_call("web_search", {"q": "x"}, "call-1", 1)

    asyncio.run(run())

    assert channel.typing_posts == [456, 456]


def test_editing_the_streamed_message_does_not_reopen_the_throttle(clock):
    # Only a NEW message clears the indicator. The progressive edits of a
    # streaming reply must not turn every reasoning chunk into a POST.
    channel = _LibraryChannel()
    handler = _interactive(channel)

    async def run() -> None:
        await handler.on_response_chunk("Working")
        await handler.flush_text()
        await handler.on_thinking()
        assert channel.typing_posts == [456]

        for _ in range(5):
            clock.now += 1
            await handler.on_response_chunk(" on it")
            await handler.flush_text()
            await handler.on_thinking()

    asyncio.run(run())

    assert len(channel.sent) == 1 and channel.sent[0].edits >= 5
    assert channel.typing_posts == [456]


def test_a_shown_tool_embed_is_a_message_so_typing_follows_it(clock):
    channel = _LibraryChannel()
    handler = _interactive(channel)
    handler._bot._show_tool_calls = {channel.id: True}

    async def run() -> None:
        await handler.on_thinking()
        clock.now += 1
        await handler.on_tool_call("web_search", {"q": "x"}, "call-1", 1)

    asyncio.run(run())

    assert len(channel.sent) == 1  # the embed
    assert channel.typing_posts == [456, 456]


@pytest.mark.parametrize("make_handler", [_interactive, _autonomous])
@pytest.mark.parametrize(
    "post_a_notice",
    [
        lambda handler: handler.on_tool_reload(["web_search"], "5 turns"),
        lambda handler: handler._send_compaction_embed("summary", 12),
        lambda handler: handler.on_iteration_limit("limit reached, continuing"),
    ],
    ids=["tool-reload", "compaction", "iteration-limit"],
)
def test_a_mid_turn_notice_is_a_message_so_typing_follows_it(
    make_handler, post_a_notice, clock
):
    # Every message the bot posts clears its indicator, the notices too: the
    # turn goes on working after each of these.
    channel = _LibraryChannel()
    handler = make_handler(channel)

    async def run() -> None:
        await handler.on_thinking()
        clock.now += 1
        await post_a_notice(handler)
        clock.now += 1
        await handler.on_thinking()

    asyncio.run(run())

    assert len(channel.sent) == 1
    assert channel.typing_posts == [456, 456]


def test_two_streams_in_one_channel_keep_separate_throttles(clock):
    channel = _LibraryChannel()
    first, second = _interactive(channel), _interactive(channel)

    async def run() -> None:
        await first.on_thinking()
        await second.on_thinking()

    asyncio.run(run())

    assert channel.typing_posts == [456, 456]


def test_a_refused_indicator_is_quiet_and_never_breaks_the_turn(clock, caplog):
    refused = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), "Missing Access"
    )
    handler = _interactive(_LibraryChannel(send_typing_error=refused))

    with caplog.at_level(logging.WARNING, logger=discord_bot_module.logger.name):
        asyncio.run(handler.on_thinking())

    assert caplog.records == []


def test_a_broken_typing_call_is_logged_loudly_but_does_not_break_the_turn(
    clock, caplog
):
    # The fault that hid for the bot's whole life: a method the library no
    # longer has. It must be visible in the log, and the turn must go on.
    handler = _interactive(SimpleNamespace(id=456, send=None))  # no typing() at all

    with caplog.at_level(logging.WARNING, logger=discord_bot_module.logger.name):
        asyncio.run(handler.on_thinking())

    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "typing indicator" in caplog.records[0].getMessage()

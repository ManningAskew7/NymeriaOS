"""The Discord bot runs exactly one autonomous firehose listener per process.

Regression for the 2026-10-09 mates incident: discord.py re-fires
``on_ready`` whenever a gateway reconnect cannot RESUME, and the bot spawned
a fresh ``/autonomous/stream`` listener on every one. Seven re-identifies
over five weeks left eight live listeners, so one TODO turn's
``task_completed`` reached the channel eight times.

The fake firehose below stands in for the API event bus: every live
consumer receives its own copy of every published event, exactly like
``core/event_bus.py`` fans out to each subscriber queue.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional, cast

import pytest

import nymeria.triggers.discord_bot as discord_bot_module
from nymeria.triggers.discord_bot import NymeriaDiscordBot

THREAD_ID = "discord_123_456"
_STOP = object()


class _FakeFirehose:
    """In-memory autonomous event bus with one queue per live consumer."""

    def __init__(self) -> None:
        self.queues: list[asyncio.Queue] = []
        self.consumes_started = 0

    async def consume(self, *, on_event: Any, **_: Any) -> None:
        self.consumes_started += 1
        queue: asyncio.Queue = asyncio.Queue()
        self.queues.append(queue)
        try:
            while True:
                event = await queue.get()
                try:
                    if event is _STOP:
                        return
                    await on_event(event)
                finally:
                    queue.task_done()
        finally:
            self.queues.remove(queue)

    def publish(self, event: Any) -> None:
        for queue in list(self.queues):
            queue.put_nowait(event)

    async def drain(self) -> None:
        for queue in list(self.queues):
            await queue.join()


class _FakeMessage:
    def __init__(self, content: Optional[str]) -> None:
        self.content = content or ""

    async def edit(self, content: Optional[str] = None, **_: Any) -> None:
        if content is not None:
            self.content = content


class _FakeChannel:
    def __init__(self, channel_id: int = 456) -> None:
        self.id = channel_id
        self.messages: list[_FakeMessage] = []

    async def send(self, content: Optional[str] = None, **_: Any) -> _FakeMessage:
        msg = _FakeMessage(content)
        self.messages.append(msg)
        return msg


class _FakeAPI:
    base_url = "http://nymeria.test"
    api_key = "service-token"

    def __init__(self) -> None:
        self.delivery_reports: list[tuple[str, str]] = []

    async def report_todo_delivery(self, todo_id: str, *, outcome: str, **_: Any) -> dict:
        self.delivery_reports.append((todo_id, outcome))
        return {}


class _FakeTree:
    def __init__(self, sync_error: Optional[Exception] = None) -> None:
        self.sync_error = sync_error
        self.synced: list[Any] = []

    def copy_global_to(self, *, guild: Any) -> None:
        pass

    async def sync(self, *, guild: Any) -> list:
        if self.sync_error is not None:
            raise self.sync_error
        self.synced.append(guild)
        return []


class _FakeHTTP:
    async def bulk_upsert_global_commands(self, application_id: int, payload: list) -> list:
        return []


class _Guild:
    id = 123
    name = "Guild"


class _User:
    id = 100000000000000004

    def __str__(self) -> str:
        return "TestBot#0001"


class _ReadyBot(NymeriaDiscordBot):
    """The real bot with discord.py's connection-backed properties stubbed."""

    user = _User()
    guilds = [_Guild()]
    application_id = 42
    tree: Any = None  # set per instance

    def _start_health_heartbeat(self) -> None:
        pass  # writes a heartbeat file and polls the API; not under test


def _ready_bot(channel: _FakeChannel, api: _FakeAPI, tree: _FakeTree) -> Any:
    # The real constructor, so the bot's own initial state is what on_ready
    # meets; only discord.py's connection-backed pieces are swapped out.
    bot: Any = _ReadyBot(api=cast(Any, api), respond_mode="mention")
    bot.loop = asyncio.get_running_loop()
    bot.http = _FakeHTTP()
    bot.tree = tree
    bot.get_channel = lambda cid: channel if cid == channel.id else None

    async def _fetch_channel(cid: int) -> Optional[_FakeChannel]:
        return channel if cid == channel.id else None

    bot.fetch_channel = _fetch_channel
    return bot


async def _settle() -> None:
    """Let freshly created listener tasks run up to their first await."""
    for _ in range(5):
        await asyncio.sleep(0)


def _completed(content: str) -> dict:
    return {
        "type": "task_completed",
        "thread_id": THREAD_ID,
        "task_id": "task-1",
        "todo_id": "2d70f9c7",
        "content": content,
    }


async def _shutdown(bus: _FakeFirehose) -> None:
    bus.publish(_STOP)
    await _settle()


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> _FakeFirehose:
    firehose = _FakeFirehose()
    monkeypatch.setattr(
        discord_bot_module, "consume_autonomous_firehose", firehose.consume
    )
    return firehose


def test_reready_keeps_one_listener_and_delivers_completion_once(bus):
    """A second on_ready (gateway re-identify) must not add a listener."""
    channel = _FakeChannel()
    api = _FakeAPI()

    async def scenario() -> None:
        bot = _ready_bot(channel, api, _FakeTree())
        await bot.on_ready()
        await _settle()
        await bot.on_ready()  # gateway reconnect that could not RESUME
        await _settle()
        await bot.on_ready()
        await _settle()

        assert bus.consumes_started == 1
        assert len(bus.queues) == 1

        bus.publish(_completed("AIRWARS Gold Bar rate: $447,691/bar."))
        await bus.drain()
        await _settle()  # the delivery report is fire-and-forget
        await _shutdown(bus)

    asyncio.run(scenario())

    assert [m.content for m in channel.messages] == [
        "AIRWARS Gold Bar rate: $447,691/bar."
    ]
    assert api.delivery_reports == [("2d70f9c7", "delivered")]


def test_reready_restarts_a_listener_that_has_ended(bus):
    """A listener that stopped must not be mistaken for a live one."""
    channel = _FakeChannel()
    api = _FakeAPI()

    async def scenario() -> None:
        bot = _ready_bot(channel, api, _FakeTree())
        await bot.on_ready()
        await _settle()
        await _shutdown(bus)  # the first listener returns
        assert bus.queues == []

        await bot.on_ready()
        await _settle()
        assert bus.consumes_started == 2
        assert len(bus.queues) == 1

        bus.publish(_completed("Back after the reconnect."))
        await bus.drain()
        await _settle()
        await _shutdown(bus)

    asyncio.run(scenario())

    assert [m.content for m in channel.messages] == ["Back after the reconnect."]


def test_listener_starts_even_when_slash_command_sync_fails(bus):
    """A Discord error in the command sync must not cost autonomous delivery."""
    channel = _FakeChannel()
    api = _FakeAPI()

    async def scenario() -> None:
        bot = _ready_bot(
            channel, api, _FakeTree(sync_error=RuntimeError("503 Service Unavailable"))
        )
        with pytest.raises(RuntimeError, match="503"):
            await bot.on_ready()
        await _settle()
        assert len(bus.queues) == 1

        bus.publish(_completed("Delivered despite the sync failure."))
        await bus.drain()
        await _settle()
        await _shutdown(bus)

    asyncio.run(scenario())

    assert [m.content for m in channel.messages] == [
        "Delivered despite the sync failure."
    ]
